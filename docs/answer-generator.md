# AnswerGenerator 사용과 처리 흐름

**대상:** [answer_generator.py](../server/app/pipeline/answer_generator.py)의 `AnswerGenerator`. 설계 3.4의 최종 답변 생성(`generate`)과 제한 안내(`notify_limited`).

**객체 수:** 프로그램당 1개. 생성자에 공유 `LocalLLMRunner`와 `PromptManager`를 넘김(`PromptManager`를 생략하면 Runner에 연결된 것을 씀). 상태를 저장하지 않음.

**역할:** 질문 원문과 메모(프론티어에서 모은 답)를 로컬 모델로 종합해 최종 답변을 토큰 단위로 내보냄. 로컬에서 처리하므로 질문의 개인정보를 그대로 써서 사용자 상황에 맞춘 답을 만들 수 있음. 답변 저장·동의 복구·메모 정리·실행 기록은 Main이 맡음.

선택 인자 `dynamic_prompt_chooser`, `dynamic_top_n`을 받으면 질문·메모로 ANSWER 예시를 선택한다. 조립한 프롬프트는 기존 스트리밍 경로에 전달하고 `manual_request(prompt_version=...)`로 버전을 기록한다. 설정과 후보는 [동적 프롬프트 가이드](dynamic-prompt-chooser.md)를 참고한다.

프롬프트 0.8부터 사용자에게 누락 정보를 다시 묻거나 추가 정보를 받으면 답하겠다는 안내를 작성하지 않는다. 질문·이전 대화·메모로 확인할 수 없는 주제나 사실은 추측하지 않고, 가용 정보로 답할 수 있는 부분과 한계를 설명한다. 메모에 외부 모델의 되묻기가 있어도 그대로 사용자에게 전달하지 않는다. #60의 WRITE 단독 수정 후 실제 실행에서도 최종 답변의 추가 정보 요구가 남아 이 규칙을 추가했다. 사용자 추가 응답을 기다리는 분기는 도입하지 않는다.

프롬프트 0.9의 `ANSWER`는 소형 4B 로컬 모델에 맞춰 도메인 독립적인 일반 원칙 중심으로 간결하게 구성한다. `[질문]`을 절대적 기준(source of truth)으로 삼아 `[메모]`의 모순 가정·잘못된 수치·3인칭 시점·시제 왜곡·허위 정보 누락 면책 문구를 바로잡고, 의존하는 표·비율·합계·체크리스트를 `[질문]` 기준으로 재계산한다. `[메모]`의 일반화 표현이나 자리표시자(`[성명]`, `[회사명]` 등)는 `[질문]`의 실제 개체·수치(외국어 초안 시 한국어 성명의 자연스러운 로마자 표기 포함)로 치환하되, 문서 성격과 무관한 개인 배경(연령·집 주소 등)을 공고문·업무 메일·서두에 불필요하게 넣지 않으며 공문의 `발신명의`(기관장)와 `담당자` 역할을 구분한다. 또한 모든 Need와 회차(다회차 시 실제 사용자 수치가 반영된 회차 우선)의 유효한 전문 내용·요청된 항목별 수치·계산 전제·유의사항·실행 가능한 전체 코드 블록을 약 95% 이상 보존하면서 자릿수·합계·논리 오류를 검산하고, 선행 Need 참조 표기(`(앞선 '...'의 [답변 N]과 동일)`)는 최종 답변에 노출하지 않는다. 다중 산출물 요청은 최상위 마크다운 제목(`### 1.`, `### 2.`, …)과 구분선(`---`)으로 명확히 분리하고, 표 앞 빈 줄 유지·체크리스트의 `- [ ] **핵심 항목:**` 형식·단계별 목록 유지·일반 본문 및 표의 평문 유니코드 수식(`×`, `÷`, `→`, `≈`) 사용·메모가 비어 있을 때의 구체적 직접 작성을 일관되게 적용한다.

## 함수

| 함수 | 입력 | 반환 | 내용 |
| --- | --- | --- | --- |
| `generate()` | `question`, `memo`, `run_id=""`, `chat_id=None` | `Iterator[str]` | 최종 답변 토큰을 순서대로 내보내는 반복자 |
| `notify_limited()` | `end_reason` | `str \| None` | 종료 사유별 안내 문구. `info_enough`는 None |

## generate() 동작

```mermaid
flowchart TD
    A["generate(question, memo, run_id)"] --> B["[질문] + [메모]로 입력 구성"]
    B --> C["작업 스레드: Runner.manual_request(ANSWER 프롬프트, on_token=큐에 넣기)"]
    C -->|토큰| Q["큐"]
    Q --> M["Main이 next()로 하나씩 꺼내 SSE token 전송"]
    C -->|정상 끝| E["반복 종료"]
    C -->|stop(run_id)| S["받은 토큰까지만 내보내고 조용히 종료"]
    C -->|실패·빈 답변·예외| X["반복 도중 예외 → Main이 SSE error와 종료 정리"]
```

- 생성은 `generate()`를 부르는 즉시 별도 스레드에서 시작. Main은 지금처럼 `next(tokens, None)`으로 하나씩 꺼냄
- **중지:** Main이 `run_id`를 넘기므로 `LocalLLMRunner.stop(run_id)`가 생성을 끊음. 반복자는 예외 없이 끝나고, 이미 나온 토큰은 Main의 `answer_parts`에 남아 부분 답변으로 저장됨
- **오류:** 모델 실패(`length_failed` 등)나 빈 답변은 `AnswerGenerationError`(`RuntimeError`), Runner에서 난 예외는 그대로, 반복 도중에 전달. 이미 내보낸 토큰은 그대로 둠
- 잘못된 호출(빈 질문, memo 자료형 오류)과 Runner·PromptManager 미연결은 `generate()` 호출 시점에 예외
- `chat_id`는 다른 모듈과 호출 규격을 맞추기 위한 자리이며 이전 대화는 쓰지 않음

## notify_limited() 문구

`LIMITED_MESSAGES` 상수가 단일 기준(설계 3.4 표). SSE `done`의 `limited` 필드 값.

| EndReason | 안내 |
| --- | --- |
| `info_enough` | 없음 (None) |
| `call_limit` | 질문 횟수 한도에 도달해 지금까지 모은 정보로 답했습니다. |
| `regen_limit` | 개인정보가 포함되지 않은 질문을 만들지 못해 외부 모델에 묻지 못했습니다. |
| `budget_limit` | 사용 비용 한도에 도달해 지금까지 모은 정보로 답했습니다. |
| `offline` | 외부 모델에 연결할 수 없어 현재까지 취합한 정보를 바탕으로 로컬 모델로 답했습니다. |
| `stopped` | 중지되었습니다. |
| `consent_denied` | 공개 동의가 필요한 정보는 보내지 않고 지금까지 모은 정보로 답했습니다. |

설계서 `offline` 문구의 "타방으로"는 "바탕으로"의 오타로 보고 고쳐 씀.

## Main 연결

| Main 위치 | 호출 |
| --- | --- |
| 7) 최종 답변 | `generate(question, memo, run_id, chat_id)` → 토큰마다 SSE `token` |
| 7) 정상 종료가 아닐 때 | `state.limited = notify_limited(end_reason)` → SSE `done`의 `limited`로 보낼 값 |

- 생성 동작 로그(`log_event`)는 ChatManager 구현 후 연결. 지금은 주석으로 위치만 표시

## 알려진 한계

- Runner의 `manual_request`는 `on_token` 스트리밍 콜백으로 이미 출력을 내보낸 시도가 출력 상한(`length`)으로 끝나면 중복 생성이 이어 붙지 않도록 재시도하지 않고 `length_failed`를 반환함. 이때 `AnswerGenerator`는 버퍼에 남은 부분 텍스트를 비운 뒤 출력 상한 오류(`length_failed` / `MODEL_OUTPUT_LIMIT`)를 전달함. 다만 메모가 `OVERSIZED_MEMO_CHARS`(12,000자)를 넘거나 반복 요청으로 판정된 경우에는 스트리밍 없이 간결화 예산 프롬프트(`_COMPACT_BUDGET_SUFFIX`)로 호출하고, `length_failed` 시 `_STRICT_RECOVERY_SUFFIX`로 1회 복구 재시도한 뒤 결과를 전송함
- 메모는 Main이 `memo_manager.read_all()`로 받은 그대로 넣음. 메모가 모델 입력 한도를 넘으면 Runner가 실패를 돌려주고 오류로 처리됨

## 사용법

```python
from app.pipeline.answer_generator import AnswerGenerator

gen = AnswerGenerator(runner, prompts)
for token in gen.generate(question, memo, run_id):
    print(token, end="")
limited = gen.notify_limited(end_reason)  # info_enough면 None
```
