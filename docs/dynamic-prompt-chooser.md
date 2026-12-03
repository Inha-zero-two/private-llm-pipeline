# DynamicPromptChooser 사용과 확장 가이드

**대상:** [dynamic_prompt_chooser.py](../server/app/data/dynamic_prompt_chooser.py)의 `DynamicPromptChooser`와 [dynamic_prompts.json](../server/app/prompts/dynamic_prompts.json).

**목적:** `PromptManager`가 보관하는 고정 시스템 프롬프트 뒤에 사용자 입력과 의미적으로 가장 유사한 후보 프롬프트(예: 도메인별 퓨샷 예시)를 CPU 임베딩 모델로 선택해 붙여 준다.

**기준:** 최신 dev에 V5(`d491fa9232be792038a9fcf37d3e94c7c856b9ff`)와 #75의 선택기·기존 확장을 통합한다. V5의 기본 프롬프트 0~13은 문구와 고정 예시를 그대로 보존한다. 전 단계의 입력·동적 예시는 V5 계약에 맞추며 이전 PR #86의 예시를 그대로 덧붙이지 않는다.

## 파일 형식 (`server/app/prompts/dynamic_prompts.json`)

- 최상위 키는 `version`과 `candidates` 두 개만 둔다.
- `candidates`는 `PromptIdx` 단계 이름을 키로 하는 사전이며, 각 항목은 유사도 비교용 기준 문장(`query`)과 실제 프롬프트에 붙일 내용(`prompt`, 문자열 또는 줄 단위 문자열 배열)으로 구성한다.
- `NEEDS`는 V5에 따라 모든 후보가 2~4개 주제를 반환한다. 기존 후보 중 이메일·문장 다듬기·요약 요청에 빈 배열을 주던 4개를 수정했다. 기본 지시문은 실제 질문의 언어로 주제를 쓰도록 요구하며, 다국어 임베딩으로 유사한 예시를 선택한다.
- 모든 단계의 `query`에는 해당 예시의 실제 입력을 넣는다. 자연어 질문뿐 아니라 규칙 JSON, 금지 목록과 요청문, 질문과 메모 등 각 단계에서 받는 형식을 유지한다. `prompt`에는 같은 입력과 올바른 출력을 함께 기록한다. 실제 개인정보 대신 작성한 예시 데이터를 사용한다.
- 예시에는 판정에 필요한 수치·규칙·조건을 구체적으로 남기고 관계없는 배경은 줄인다. 한국어·영어·일본어 사례를 포함하며, 특정 언어의 예시가 실제 출력 언어를 바꾸는지는 생성 평가로 따로 확인한다.

```json
{
  "version": "0.8",
  "candidates": {
    "NEEDS": [
      {
        "query": "Compare TTL expiration and invalidation on writes.",
        "prompt": [
          "Example:",
          "Input: Compare TTL expiration and invalidation on writes.",
          "Output: {\"needs\": [\"TTL expiration tradeoffs\", \"Write invalidation tradeoffs\"]}"
        ]
      }
    ]
  }
}
```

## 주요 API

| 메서드 | 설명 |
| --- | --- |
| `select_similar(target, candidates, top_n) -> list[str]` | 타겟 문장과 후보 문자열 목록을 코사인 유사도로 비교해 상위 `top_n`개 반환 |
| `build_prompt(prompt_idx, target, top_n, *, run_id=None) -> tuple[str, str]` | 고정 시스템 프롬프트에 유사한 단계별 후보 `top_n`개를 결합한 `(프롬프트, 버전)` 반환. 등록되지 않은 단계는 고정 프롬프트 그대로 반환 |
| `warmup(*, stages=None) -> bool` | 기본은 전체 후보 사전 캐싱. 단계 목록을 지정하면 해당 단계의 `query`만 준비하며, 나머지 단계는 호출 시 캐싱 |
| `close() -> None` | 모델 참조 및 벡터 캐시 정리 |

## 임베딩 모델과 설정 (`server/.env`)

- `EmbeddingGemma 2` 텍스트 전용 INT8 ONNX 모델인 `surus-ai/embeddinggemma-2-onnx` (CPU 실행, 768차원)만 사용한다. 모델 교체 설정은 제공하지 않는다.
- 질문에는 `task: search result | query: `, 후보에는 `title: none | text: ` 접두사를 적용한다.
- `DYNAMIC_PROMPT_ENABLED`: `false` / `0` / `no` / `off` 시 동적 프롬프트 비활성화 (기본 `true`)
- `DYNAMIC_PROMPT_TOP_N`: 모든 동적 단계에서 선택할 후보 개수 (기본 `3`). 단계별 후보 수보다 크면 있는 후보만 붙인다.
- 후보 임베딩은 최대 8개씩 나누어 계산하고 캐싱한다. 긴 예시를 전체 단계에서 한꺼번에 패딩·추론할 때 발생하는 시작 시 메모리 급증을 줄인다.

## 적용 단계와 선택 입력

기본 프롬프트 버전은 `0.10`, 현재 후보 데이터 버전은 `0.8`이다. NEEDS 29개를 포함해 총 134개의 예시를 제공한다. 이 중 DECIDE_CONTEXT 4개는 현재 실행 경로에서 사용하지 않는다. 최초 V5 비교는 후보 `0.5`로 실행했고, 후속 조정은 CONTEXT_SUMMARY[2] 한 예시만 대상으로 했다. `0.6`의 출력 문구 수정은 효과가 없었고, `0.7`에서는 다음 요청의 재동의를 묻는 후속 발화를 입력/query에도 포함했다. [대화 요약 조정 결과](evaluations/context-scope-20261203/README.md)를 참고한다. `0.8`에서는 기존 130개를 유지하고 DETECT에 영문 인물명·bare domain·일반 채용 역량의 대조 사례 4개를 추가했다. [공통 236개 입력의 비교 결과와 한계](evaluations/detect-examples-round1-20261203/README.md)를 함께 확인한다.

| 모듈 | 단계 | 선택에 사용하는 현재 입력 | 예시 수 |
| --- | --- | --- | ---: |
| PDDetector | DETECT | 질문 원문 | 14 |
| Planner | NEEDS | 질문 원문 | 29 |
| Planner | JUDGE | 질문·번호가 붙은 필요 정보·메모·개인정보 | 8 |
| RequestWriter | WRITE | 질문·필요 정보·메모·허용/금지 개인정보 | 8 |
| RequestWriter | REWRITE | 직전 요청문·누출 항목·필요 정보·허용 개인정보 | 6 |
| LeakGuard | GUARD | 사전 검사 후 남은 금지 항목 최대 8개·검사할 요청문 | 8 |
| AnswerGenerator | ANSWER | 질문·수집한 메모 | 7 |
| PrivacySettings | PARSE_RULES | 설정문 JSON | 9 |
| PrivacySettings | MATCH_RULES | 개인정보 항목과 고정된 설정 규칙 JSON | 9 |
| ConsentManager | CONSENT | 동의 후보와 필요 정보 JSON | 6 |
| ConsentManager | INTERPRET_CONSENT | 동의 후보와 사용자 응답 JSON | 8 |
| MemoManager | MEMO_SUMMARY | 해당 need와 그 need에 수집한 답변 | 6 |
| ContextManager | CONTEXT_SUMMARY | 압축할 이전 대화 | 6 |
| FrontierClient | FRONTIER | LeakGuard를 통과한 요청문 | 6 |
| 현재 미사용 | DECIDE_CONTEXT | 이전 대화와 새 요청 형식의 예시만 준비 | 4 |

`DECIDE_CONTEXT`는 현재 모델을 호출하지 않는다. `FrontierClient.decide_context()`의 기존 need 비교를 유지한다. ChatManager, Main, PromptManager 등 모델에 판단을 요청하지 않는 모듈에는 추가 모델 호출이 필요하지 않다.

`CONTEXT_SUMMARY`는 기존 번호 뒤의 `idx=14`로 추가한 대화 압축 전용 키다. V5의 내장 압축 지시문을 같은 내용으로 등록하고 `{target_tokens}`를 현재 목표로 치환한다. 고정 경로의 내장 지시문과 동적 경로의 기본 부분이 동일한지 테스트한다. need별 수집 답변을 압축하는 MEMO_SUMMARY와 역할이 다르다.

V5 입력 헤더는 `[Question]`, `[Required Info]`, `[Memo]`, `[Personal Data]`처럼 영어로 통일한다. 헤더의 언어가 사용자 질문·답변의 언어를 바꾸는 것은 아니다. 메모 본문은 `Need:` / `Content:` / `[Answer N]` 형식을 사용한다.

## 조립과 의존성 주입

`Pipeline.startup()`은 PromptManager와 ChatManager를 만든 뒤 선택기를 한 번 생성한다. 같은 선택기와 후보 개수를 각 모듈에 주입하며, LocalLLMRunner가 만드는 실행별·채팅별 ContextManager에도 전달한다. 초기화 실패 시 생성한 선택기·실행기·저장소를 정리하고 종료 시에도 공유 자원을 닫는다.

```python
writer = RequestWriter(
    runner,
    dynamic_prompt_chooser=chooser,
    dynamic_top_n=top_n,
)
```

`Planner`는 기존 `needs_top_n`을 유지하고 판단 단계의 `judge_top_n`을 추가했다. 서버는 두 값 모두 `DYNAMIC_PROMPT_TOP_N`으로 설정한다. 다른 모듈은 `dynamic_top_n`을 사용한다. 선택기를 생략하면 기존 고정 프롬프트 호출 경로를 사용한다.

테스트·QA에서 `runner_factory` 또는 `frontier_factory`를 교체할 경우 전달되는 `dynamic_prompt_chooser`, `dynamic_top_n` 키워드를 받아 생성자에 넘겨야 한다. `prompt_chooser_factory(prompts, chat_manager)` 계약은 그대로다.

- DETECT는 먼저 예시를 결합한 뒤 현재 실행의 추가 보호 규칙을 붙인다. 예시와 사용자 규칙을 함께 보존하고 category 3 검출 조건도 유지한다.
- JUDGE 예시는 답변이 없는 첫 라운드에서 `enough=false`, `needConsent=false`와 모든 need 인덱스를 반환한다. 수집 답변으로 충분한 가명·빈칸 초안은 완료로 처리하고, 이미 수집한 답변이 보호 정보 때문에 구체화되지 못했을 때만 필요한 동의를 요청한다.
- GUARD는 V5의 결정론적 일치 검사를 먼저 적용한다. 남은 항목을 최대 8개씩 나누고 각 묶음의 실제 입력으로 예시를 선택한다. 묶음별 0부터 시작하는 인덱스를 PDId로 바꾼 후 사전 검출 결과와 원래 순서로 합친다. 예시의 `check`와 `hits`도 일치해야 한다.
- MATCH_RULES 예시는 category 3을 범용 숫자·나머지 정보 허용으로 공개하지 않는다. PARSE_RULES의 ‘X만 허용’과 ‘X만 금지하고 나머지 허용’을 구분하는 예시를 포함한다.
- WRITE/REWRITE는 예시를 포함한 최종 시스템 프롬프트로 입력 예산을 계산한다. 메모·대화 요약도 동적으로 조립한 프롬프트의 실제 예산을 검사하며 원문을 잘라내지 않는다.
- CONSENT와 INTERPRET_CONSENT는 이전 대화 없이 호출한다. 비동기 동의 해석의 선택·추론은 작업 스레드에서 수행한다. 빠른 전체 허용·거절 버튼은 모델과 임베딩을 호출하지 않는다.
- ANSWER는 선택한 지시문으로 V5의 수식 정리·스트리밍·길이 초과 복구를 유지한다. 일반 응답과 긴 메모의 두 생성 경로 모두 `manual_request(prompt_version=...)`로 조립 버전을 기록한다. V5의 줄 단위 처리 때문에 수신 토큰 조각과 화면으로 나가는 조각의 경계는 같지 않을 수 있다.
- FRONTIER의 선택 입력에는 검사된 요청문만 전달한다. 로컬 질문 원문이나 개인정보 테이블은 선택 입력과 외부 시스템 프롬프트에 추가하지 않는다.

## 장애 폴백과 로그 기록

- 임베딩 로드나 추론에 실패하면 파이프라인을 중단하지 않고 해당 단계의 앞 `top_n`개 기본 후보로 폴백(`fallback=True`, 버전 접미사 `:fallback`)한다.
- `ChatManager`와 `run_id`가 주어지면 `run_events` 표에 `type="dynamic_prompt"`로 `prompt_idx`, `base_version`, `dynamic_version`, `top_n`, `selected_indices`, `scores`, `elapsed_ms`, `fallback`을 기록한다. (`SCREEN_EVENTS`에 포함되지 않으므로 화면 SSE로는 전송되지 않는다.)
- 설정 저장의 PARSE_RULES처럼 `run_id`가 없는 호출은 실행 이벤트를 남기지 않는다. 빈 입력·후보가 없는 단계·`top_n <= 0`은 기본 프롬프트와 버전을 반환한다.

## 검증

`server/`에서 잠금 파일의 개발 의존성을 설치한 뒤 실행한다. 실제 모델·API 키 없이 테스트 대역으로 계약과 전체 파이프라인 흐름을 확인한다.

```powershell
uv sync --locked
uv run ruff check .
uv run ruff format --check .
uv run pytest -q tests
uv run pytest -q ../tests/server
```

- 전체 예시 출력은 기존 파서로 검사하고, 개인정보 원문 포함 여부·필요 정보 인덱스·규칙 인덱스·동의 ID가 각 예시 입력을 참조하는지 확인한다.
- 모든 단계에서 선택된 예시의 격리와 임베딩 장애 폴백을 확인한다. 확장 후보의 사전 계산은 배치 크기와 캐시 순서도 검사한다.
- 실제 Runner·파서·DB·API를 연결해 공통 후보 개수, 비활성화, 동의·재작성, 스트리밍과 버전 로그를 검증한다. QA 하네스의 모델 대역도 결합된 프롬프트를 인식하며 외부 다운로드 없이 실행한다.
- V5 기본 프롬프트 0~13의 승인된 내용 해시를 검사한다. NEEDS의 2~4개 주제, JUDGE의 라운드·동의 경계, GUARD의 모든 항목 판정과 hits 일치, category 3 허용 금지, 메모 형식 및 스트리밍 복구 버전 전달을 검사한다.

V5가 추가한 서버 메모 테스트와 기존 공용 메모 테스트의 파일 이름이 같으므로 두 묶음은 별도 pytest 프로세스로 실행한다. Windows에서 어댑터 TLS 테스트를 실행할 때는 임시 인증서 생성용 OpenSSL 실행 파일이 PATH에 있어야 한다. 이전 버전의 테스트·생성 결과를 현재 V5 성능으로 해석하지 않는다.

2026-12-03 V5 통합판 검증: 서버 708개·공용 38개·어댑터 95개 테스트 통과. 서버·공용·어댑터 Ruff 및 포맷 검사 통과. 실제 생성 모델 A/B는 연결 오류 복구 후 비교 응답 128건을 채웠고, 원래 PoolTimeout 3건을 포함한 전체 132회 시도를 따로 보존했다. 고정/동적 우위가 모듈마다 달랐으며 [실제 평가 결과와 한계](prompt-ab.md#v5-통합판-검증-2026-12-03)를 함께 확인한다.

CONSENT·MATCH_RULES·MEMO_SUMMARY·CONTEXT_SUMMARY에서 실제 생성 모델로 동적 예시 추가 효과를 비교하는 절차는 [고정·동적 프롬프트 A/B 평가](prompt-ab.md)에 정리한다. 기본 프롬프트의 고정 예시 수는 단계마다 다르므로, 모든 단계에 이미 고정 예시가 있다는 전제로 해석하지 않는다.

DETECT의 최초 예시 추가 전 기준선 `0.7`은 [PUPA TNB 평가 도구](pupa-detect-baseline.md)로 별도 측정했다. 당시 예시 10개 중 실제 상위 3개 선택과 Runner 재시도 경로를 사용해 237개 입력을 스킵 없이 완료했다. [결과·정답 표기 및 범위 차이](evaluations/pupa-tnb-detect-20261203/README.md)를 함께 확인한다. 평가 도구 추가 당시 서버 테스트는 718개가 통과했고 DETECT 지시문과 후보 데이터는 변경하지 않았다.

후속 후보 `0.8`은 DETECT 가상 예시 4개를 추가하고, 메모리로 미평가한 218행을 양쪽에서 제외한 공통 236행에서 비교했다. 엄격 정밀도 26.92%→28.56%, 재현율 57.76%→58.85%, F1 36.72%→38.46%, 포함 재현율 69.88%→70.96%였다. 개발용 범위에서 추가 후보를 유지하며 전체 237행·새 데이터·분류 정확성이 검증됐다고 표시하지 않는다. 도메인을 기본 지시문의 0 대신 2로 분류한 사례 등 [미해결 문제](evaluations/detect-examples-round1-20261203/spot-checks.json)를 함께 기록했다. 서버 테스트 723개가 통과했다.

MATCH_RULES는 별도 24문제·두 seed에서 동적 예시 4개를 추가한 `0.9`, query 한 개와 예시 3개를 더 보완한 `0.10`을 시험했다. 세 버전 합계 288응답을 보존했다. 동적 전체 규칙 일치는 29/48→35/48→38/48, 실제 허용·금지 일치는 75/94→79/94→88/94로 개선됐지만 오허용이 6→6→4개로 남았다. 두 번째 안에서 새 category=3 허용 오류도 발생해 두 추가안 모두 미채택했고 **실제 후보 파일은 원래 0.8로 복원했다. 현재 MATCH_RULES는 9개 중 3개이며 고정 예시 6개는 그대로다.** 기존 안도 안전성을 입증한 것은 아니다. [추가 예시 7개·선택 결과·실패와 복원 판단](evaluations/match-rules-round2-20261203/README.md)을 함께 확인한다. 최종 서버 테스트 730개가 통과했다.

## 다른 모듈로 확장하기

1. [dynamic_prompts.json](../server/app/prompts/dynamic_prompts.json)의 `candidates` 아래에 대상 단계 키(예: `"DETECT"`, `"JUDGE"`)와 `{query, prompt}` 목록을 추가한다.
2. 대상 모듈 생성자에 선택 인자 `dynamic_prompt_chooser: DynamicPromptChooser | None = None`를 추가하고, [services.py](../server/app/api/services.py) `Pipeline.startup()`에서 공유 `chooser` 인스턴스를 주입한다.
3. 대상 모듈의 모델 호출 직전에 `chooser.build_prompt(PromptIdx.<STAGE>, stage_input, top_n, run_id=run_id)`를 호출해 받은 `(system_prompt, prompt_version)`을 `LocalLLMRunner.request()` 또는 `manual_request()`에 전달한다. 새 단계의 입력 형식과 의미에 맞는 현재 입력을 사용한다.
