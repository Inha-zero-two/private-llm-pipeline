# LocalLLMRunner 사용과 처리 흐름

**대상:** [local_llm_runner.py](../server/app/runtime/local_llm_runner.py)의 `LocalLLMRunner`. 설계 5.1의 모델 준비, 응답 요청, 결과 파싱, 재생성 및 중지 처리.

**객체 수:** 프로그램당 LocalLLMRunner 1개를 생성해 공유. `run_id`는 작업 실행 ID로 요청마다 전달. 사용자 대화는 [채팅별 ContextManager](context-manager.md)에서 DB 복원하고 내부 작업용 호출 이력은 실행별 임시 공간에서 관리. 생성자에서 짧은 응답으로 연결 확인 후 사용하고, 프로그램 종료 시 `close()` 호출.

선택 인자 `dynamic_prompt_chooser`, `dynamic_top_n`은 생성하는 ContextManager의 대화 압축에 전달한다. 각 업무 단계의 예시 선택은 해당 모듈이 수행하며, Runner는 전달받은 시스템 프롬프트를 사용한다. 직접 조립한 수동 요청도 `manual_request(prompt_version=...)`로 버전을 기록할 수 있다. [동적 프롬프트 가이드](dynamic-prompt-chooser.md)에 전체 연결을 정리했다.

| 토큰 길이 한도 | 값 |
| --- | --- |
| 전체 컨텍스트(입력 + 출력) | 32,768토큰 |
| 연결 확인·일반 요청·수동 요청·재생성의 출력 상한 | 각각 5,000토큰 |
| 컨텍스트 압축 목표 / 출력 상한 | 5,000토큰 / 5,000토큰 |
| 자동 압축 기준 | 21,744토큰 |
| 채팅 형식 등 여유분 | 1,024토큰 |

## 처리 흐름

```mermaid
flowchart TD
    A["request: 실행 ID, 작업 종류 및 입력"] --> Q["요청 순서대로 대기하며 중지·종료·대기 시간 초과 확인"]
    Q --> B["실행 ID 등록 후 이전 대화 사용 여부에 따라 입력 구성"]
    B --> C["_generate로 응답 요청"]
    C -->|응답 성공| D["parser로 출력 형식 검사"]
    C -->|연결·수신 오류, length 종료 또는 생성 실패| E
    D -->|형식 오류| E["요청 로그 함수 호출 후 같은 입력으로 재생성"]
    E -->|최초 포함 3회 미만| C
    E -->|3회 실패| F["length_failed, parse_failed, timeout 또는 unavailable 반환"]
    D -->|정상| G["요청 로그 함수 호출 후 입력과 최종 답변 저장"]
    G --> H["실행 ID 정리 후 파싱 결과와 토큰 사용량 반환"]
```

- `use_context`는 내부 작업용 임시 호출 이력의 조회·저장 여부다. Main이 연결한 채팅의 사용자 질문·최종 답변은 NEEDS/JUDGE/WRITE와 ANSWER에 별도로 자동 주입한다.
- 요청마다 `_log_call()`로 DB에 새 입력·출력·시도 결과를 저장한다. 이전 대화 전체 대신 chat_id/context_key/through_seq/compaction_id/history_tokens 참조를 남긴다.
- 일반 응답 생성 중 중지하면 중지 전까지 받은 답변 반환. 모델 요청 오류도 로그 함수 호출 후 재시도하고, 최대 횟수 도달 시 실패값 반환
- `manual_request()`와 `regen()`은 `_generate()`로 응답을 요청하고 결과 파싱과 이전 대화 저장은 생략
- 원격 wrapper의 `EXPERIMENTAL_BUILD = True`이면 Runner는 기본 4개 요청을 동시에 처리한다. 생성자의 `max_concurrent_requests`로 상한을 지정한다. 같은 `run_id`는 파싱·재생성·대화 저장까지 순서를 보존하며, `run_id=None`인 호출들은 독립 요청으로 처리한다. 네이티브 모델 또는 실험 플래그가 꺼진 wrapper는 한 번에 하나씩 처리한다.
- `ContextManager` 초기화의 원격 토큰화는 내부 작업은 실행별로, DB 복원용 캐시는 채팅별로 동기화한다. 한 실행·채팅의 초기화가 지연돼도 다른 실행·채팅의 컨텍스트 조회나 초기화를 막지 않는다. 같은 키의 객체는 초기화 완료 후 한 번만 등록하며, 실패 시 다음 조회에서 다시 시도한다. 채팅 캐시는 최대 8개의 LRU 정책을 유지한다.
- 요청 대기 상한은 생성자의 `timeout`초이며 개별 생성의 응답 제한과 별도로 계산한다. Runner 종료 또는 대기 시간 초과는 `RunnerUnavailableError`로 전달한다. `ConnectionError`의 하위 종류이므로 설정 API는 `503 LOCAL_LLM_UNAVAILABLE`로 처리할 수 있다. 다른 내부 `RuntimeError`를 일괄 변환하지 않는다.
- 대기 중인 요청도 `stop(run_id)`로 취소할 수 있으며 모델을 호출하지 않고 `stopped`를 반환한다. 중지는 같은 ID의 진행·대기 요청에만 적용하고 이후 새 요청에는 남기지 않는다. `close()`는 대기 요청을 깨워 종료 오류를 전달한다.
- 대화 압축의 중첩 요청은 같은 스레드·실행의 `interruptible=False` 호출만 허용한다. 기존 중지 신호를 공유하고 대기열에 다시 들어가지 않으므로 압축과 상위 요청 사이의 교착을 피한다.
- 재시도 대상은 출력 형식 오류, 연결·수신 오류, 타임아웃, 무응답, 응답 도중 연결 종료, length 종료 및 생성 실패. 같은 입력으로 최초 요청 포함 최대 3회 시도하며 중지는 제외
- 원격 생성 한 번의 `timeout`에는 해당 생성의 토큰화, 서버 큐 대기와 생성·수신이 포함된다. `use_context=True`의 입력 준비 및 `ContextManager`가 직접 호출하는 토큰화에도 호출별 전체 시간 제한을 적용한다. 본문 청크가 계속 들어와도 이 제한은 연장되지 않는다. 입력 준비 토큰화는 실행별 중지 신호도 처리한다.
- 타임아웃·중지 시 헤더 대기 또는 본문 수신 중인 해당 HTTP 전송을 취소하고, 실제 소켓 정리가 끝나면 수신 슬롯을 반환한다. 공유 HTTP 클라이언트와 다른 요청은 유지하므로 같은 Runner로 다시 요청할 수 있다. 대화 저장·압축은 기존처럼 완료 후 중지한다. 네이티브 모델은 이전 수신이 끝날 때까지 다음 생성을 시작하지 않는다.

### 병렬 실험

독립 사례를 별도 스레드에서 호출한다. 서버 큐 대기가 길면 `timeout`도 충분히 늘린다.

```python
from concurrent.futures import ThreadPoolExecutor
from app.runtime.local_llm_runner import LocalLLMRunner

questions = ["첫 번째 질문", "두 번째 질문", "세 번째 질문"]
with LocalLLMRunner(max_concurrent_requests=4, timeout=300) as runner:
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [
            pool.submit(runner.manual_request, question, "Answer briefly.", run_id=i)
            for i, question in enumerate(questions)
        ]
        results = [future.result() for future in futures]
```

이 설정은 Runner 요청의 병렬 처리에 적용된다. 웹 API의 `Pipeline.start()`는 여전히 실행 하나만 허용한다. 웹 API로 여러 전체 파이프라인을 동시에 실행하려면 공유 `MemoManager` 등의 실행별 상태 분리가 먼저 필요하다.

## 사용법과 입출력

저장소 루트에서 실행. `app`과 래퍼의 `src`를 모두 찾을 수 있도록 Python 경로 지정. 별도 패키지 추가는 불필요.

```powershell
$repo_root = (Get-Location).Path
$env:PYTHONPATH = "$repo_root;$repo_root\server"
uv run --project server python
```

위 Python 실행 환경에서 다음 코드 사용.

```python
from app.runtime.local_llm_runner import LocalLLMRunner

runner = LocalLLMRunner()  # 프로그램 시작 시 한 번 생성
run_id = 1

# 취소 버튼 등 다른 스레드에서 호출할 함수
def cancel_request() -> None:
    runner.stop(run_id)

result = runner.request(
    run_id, "처리할 글", "ANSWER", 1,
    use_context=True,
    system_prompt="한국어로 답하세요.",
    prompt_version="v1",
    on_token=lambda chunk: print(chunk, end="", flush=True),
)
# 프로그램 종료 시 runner.close()
```

| 호출 | 사용 방법 |
| --- | --- |
| `request(run_id, input_, prompt_idx, chat_id, ...)` | 작업별 응답을 요청하고 [파싱 결과](local-res-parser.md) 반환. 이전 대화 사용 여부는 기본 False. True일 때 chat_id 필요 |
| `manual_request(input_, system_prompt, run_id=..., ...)` | 직접 지정한 프롬프트로 응답 요청 후 답변 문자열 반환. 중지하려면 stop에 전달할 ID와 같은 run_id 지정 |
| `regen(input_, system_prompt, run_id=..., ...)` | 같은 입력으로 답변 재생성. 이전 대화 사용 시 use_context=True와 context_id 필요. 중지하려면 같은 run_id 지정 |
| `get_context_manager(run_id)` | 해당 실행의 ContextManager 조회 또는 생성 |
| `stop(run_id)` | 실행 ID가 일치하는 진행·대기 요청에 중지 신호 전달 후 즉시 None 반환. 해당 요청이 없으면 생략 |
| `close()` | 진행 중인 수신이 끝날 때까지 기다린 뒤 모델 자원 해제. `with` 사용 시 자동 호출 |

- 중지는 요청이 진행 중일 때 다른 스레드에서 호출. 요청 종료 후 실행 ID와 중지 신호 정리
- 진행·대기 요청이 없을 때 보낸 중지 신호는 이후 요청에 적용하지 않음

**반환 순서:** `(결과, 성공 여부, 입력 토큰 수, 출력 토큰 수, 종료 사유)`

- 작업 성공: 첫 값은 파싱 결과. `manual_request()`와 `regen()`의 첫 값은 답변 문자열
- 최대 3회 시도 후 실패하면 `(None, False, 총 입력 토큰 수, 총 출력 토큰 수, 종료 사유)`를 반환한다. 출력 상한은 length_failed, 시간 초과는 timeout, 연결·수신 장애는 unavailable, 출력 형식 오류는 parse_failed다. llm_call에 시도 번호·실패 이유·안전한 오류 정보를 보존한다.
- 설정 해석(PARSE_RULES)은 실행 밖의 작업이므로 `run_id=None`, `chat_id=None`, `use_context=False`로 호출한다.
- 입력·대화 압축 실패는 출력 길이 실패와 구분한다. ContextManager의 원인별 예외를 전달하며 기존 대화를 유지한다. 저장 실패에 따른 재생성은 생략한다.
- `manual_request()`와 `regen()`도 length 종료만 최대 3회 재시도. 모두 실패하면 첫 값은 빈 문자열, 성공 여부는 False, 종료 사유는 `"length_failed"`. 나머지 요청 오류는 예외 전달
- `context_full`: 시스템 프롬프트·입력·채팅 형식 여유분·최대 출력의 합계가 32,768토큰을 초과. 모델 요청 없이 실패값 반환
- 중지: 중지 전까지 받은 답변, False, `"stopped"` 반환. 재생성 답변을 아직 받지 못했다면 직전 답변 유지
- 토큰 수: 재생성을 포함한 총 사용량. 사용량을 받지 못한 요청이 있으면 해당 합계는 None
- `max_tokens`: 응답의 최대 토큰 수. 연결 확인·일반 요청·재생성·요약 모두 상한 5,000. 요청별로 더 낮은 값은 지정 가능하며 5,000 초과는 ValueError
- 자동 압축 기준은 21,744토큰. 일반 답변 5,000토큰과 요약 5,000토큰의 공간을 각각 확보
- 요청 입력 예산: `32,768 - max_tokens - 1,024 - 시스템 프롬프트 토큰 수`. 채팅 형식 여유분 1,024토큰 확보. `get_input_limit(system_prompt)`로 조회
- 이전 대화를 포함한 입력 예산이 넘으면 먼저 압축한다. 압축의 모델 장애·출력 길이·공간 확보 실패는 [오류 계약](errors.md)의 원인별 오류와 COMPACTION 단계로 전달한다.
- `on_token`: 답변 일부를 받을 때 실행할 함수. 한 번에 전달되는 문자열에 여러 토큰이 포함될 수 있음
- 빈 답변이나 공백만 있는 답변도 재시도 횟수에 포함. 입력 설정, 화면 출력 함수 및 파서 내부 코드의 오류는 재시도 없이 예외 전달
- 대화 압축 중 중지 신호를 받으면 [요약 저장을 마친 뒤](context-manager.md) 중지 처리. 이 경우 이미 완성된 대화도 유지

## 설계서 대비 추가 및 변경

- **반환값:** 설계 5.1의 성공 여부·결과에 토큰 사용량·종료 사유 추가. 결과를 튜플의 첫 값으로 반환
- **최종 실패:** 결과는 None, 성공 여부는 False이며 출력 길이·형식·시간 초과·연결·입력 초과를 위 반환 규격으로 구분한다. 호출 모듈이 원인별 코드와 작업 단계를 보존한다.
- **응답 생성:** `manual_request()`, `request()`, `regen()`에서 `_generate()`를 공유. request 안에서 다른 공개 요청 함수를 호출하는 방식은 사용하지 않음
- **재생성:** 설계 30쪽의 이전 출력·오류·수정 지시 추가 없이 같은 입력으로 요청. 파싱 오류뿐 아니라 모델 요청·수신 실패도 재시도하고 종류를 합쳐 최초 요청 포함 최대 3회 시도. 최종 성공한 입력·답변만 한 번 저장. manual_request와 regen은 length 종료만 최대 3회 요청
- **이전 대화 사용:** 사용자 대화는 chat_id별 최대 8개 LRU 캐시이며 DB의 요약과 증분으로 복원한다. 내부 작업용 use_context 이력은 실행·채팅·작업별로 분리하고 end_turn_context에서 제거한다.
- **중지:** `stop(run_id)`로 실행 ID가 일치하는 요청만 중지. 생성·파싱·재생성·대화 저장까지 같은 중지 신호를 공유하고 요청 종료 시 실행 ID 정리. Event와 별도 수신 스레드로 중지 처리. 원격 서버에서 진행 중인 생성 작업 취소는 별도 기능
- **모델 실행:** 기존 로컬 모델 래퍼를 사용하고 인증키 검색도 래퍼에서 처리. llama-cpp-python 직접 사용 시 Llama import 변경. 설계 31쪽의 세부 그래픽카드 설정 중 일부만 현재 생성자에 지정
- **연결 확인:** 생성자에서 실제 응답 확인 후 사용. 응답 대기 시간은 요청 한 번당 기본 120초. request의 최종 실패는 반환값으로 전달. 생성자 확인과 manual_request는 오류 발생 시 즉시 예외 전달
- **프롬프트와 로그:** LocalLLMRunner가 생성자로 받은 PromptManager의 `get_prompt()`로 본문을, `get_version()`으로 버전을 조회. 로그 항목은 실행 ID·작업 종류·버전·소요 시간·검사 결과·새 입력·생성된 답변. ChatManager에 저장하며 이전 대화 전체는 참조 메타데이터로 대체

## 채팅 실행 연결

Main은 start_turn 직후 begin_turn_context(run_id, chat_id, user_message_id)를 호출하고 종료 정리에서 end_turn_context(run_id)를 호출한다. 이 경계로 NEEDS/JUDGE/WRITE 및 stage=ANSWER인 manual_request 입력을 구성한다. 현재 질문 이후 기록은 이번 실행의 이력에 다시 포함하지 않는다. forget_chat(chat_id)는 삭제된 채팅 캐시를 제거한다.

DETECT/GUARD/REWRITE/설정/동의에는 과거 대화를 자동 주입하지 않는다. 과거 대화를 현행 규칙으로 재검출하지 않으며 프론티어 이력·중지·비용·일시적 동의는 run_id 기준이다. 요약의 실패·저장 원자성과 분할 정책은 [ContextManager](context-manager.md)를 참고한다.
