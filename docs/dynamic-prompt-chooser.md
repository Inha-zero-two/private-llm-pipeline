# DynamicPromptChooser 사용과 확장 가이드

**대상:** [dynamic_prompt_chooser.py](../server/app/data/dynamic_prompt_chooser.py)의 `DynamicPromptChooser`와 [dynamic_prompts.json](../server/app/prompts/dynamic_prompts.json).

**목적:** `PromptManager`가 보관하는 고정 시스템 프롬프트 뒤에 사용자 입력과 의미적으로 가장 유사한 후보 프롬프트(예: 도메인별 퓨샷 예시)를 CPU 임베딩 모델로 선택해 붙여 준다.

## 파일 형식 (`server/app/prompts/dynamic_prompts.json`)

- 최상위 키는 `version`과 `candidates` 두 개만 둔다.
- `candidates`는 `PromptIdx` 단계 이름을 키로 하는 사전이며, 각 항목은 유사도 비교용 기준 문장(`query`)과 실제 프롬프트에 붙일 내용(`prompt`, 문자열 또는 줄 단위 문자열 배열)으로 구성한다.
- `NEEDS` 고정 프롬프트에는 범용 예시 2개(외부 정보 필요 / 로컬 직답 가능 시 `{"needs": []}`)를 유지하고, 후보 풀은 PUPA 데이터셋 기반 도메인 유형과 일반 LLM 다빈도 질문 유형을 포괄하는 영어 퓨샷 예시(직답 가능 유형은 `{"needs": []}` 포함)로 구성한다. 다국어 임베딩으로 사용자 질문의 언어와 무관하게 유사한 예시를 선택해 뒤에 붙인다.
- 확장 단계의 `query`에는 해당 예시의 실제 입력을 넣는다. 자연어 질문뿐 아니라 규칙 JSON, 금지 목록과 요청문, 질문과 메모 등 각 단계에서 받는 형식을 유지한다. `prompt`에는 같은 입력과 올바른 출력을 함께 기록한다. 실제 개인정보 대신 작성한 예시 데이터를 사용한다.

```json
{
  "version": "0.4",
  "candidates": {
    "NEEDS": [
      {
        "query": "corporate strategy business plan market expansion competition analysis",
        "prompt": [
          "Example:",
          "Input: ...",
          "Output: {\"needs\": [...]}"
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
| `warmup() -> bool` | 임베딩 모델 초기화 및 등록된 후보 `query` 벡터 사전 캐싱 |
| `close() -> None` | 모델 참조 및 벡터 캐시 정리 |

## 임베딩 모델과 설정 (`server/.env`)

- `EmbeddingGemma 2` 텍스트 전용 INT8 ONNX 모델인 `surus-ai/embeddinggemma-2-onnx` (CPU 실행, 768차원)만 사용한다. 모델 교체 설정은 제공하지 않는다.
- 질문에는 `task: search result | query: `, 후보에는 `title: none | text: ` 접두사를 적용한다.
- `DYNAMIC_PROMPT_ENABLED`: `false` / `0` / `no` / `off` 시 동적 프롬프트 비활성화 (기본 `true`)
- `DYNAMIC_PROMPT_TOP_N`: 모든 동적 단계에서 선택할 후보 개수 (기본 `3`). 단계별 후보 수보다 크면 있는 후보만 붙인다.
- 후보 임베딩은 최대 8개씩 나누어 계산하고 캐싱한다. 긴 예시를 전체 단계에서 한꺼번에 패딩·추론할 때 발생하는 시작 시 메모리 급증을 줄인다.

## 적용 단계와 선택 입력

기본 프롬프트 버전은 `0.9`, 후보 데이터 버전은 `0.4`다. `NEEDS` 29개를 유지하고 83개를 추가해 총 112개의 예시를 제공한다.

| 모듈 | 단계 | 선택에 사용하는 현재 입력 | 예시 수 |
| --- | --- | --- | ---: |
| PDDetector | DETECT | 질문 원문 | 8 |
| Planner | NEEDS | 질문 원문 | 29 |
| Planner | JUDGE | 질문·번호가 붙은 필요 정보·메모·개인정보 | 6 |
| RequestWriter | WRITE | 질문·필요 정보·메모·허용/금지 개인정보 | 6 |
| RequestWriter | REWRITE | 직전 요청문·누출 항목·필요 정보·허용 개인정보 | 5 |
| LeakGuard | GUARD | 번호가 붙은 금지 목록·검사할 요청문 | 7 |
| AnswerGenerator | ANSWER | 질문·수집한 메모 | 6 |
| PrivacySettings | PARSE_RULES | 설정문 JSON | 7 |
| PrivacySettings | MATCH_RULES | 개인정보 항목과 고정된 설정 규칙 JSON | 7 |
| ConsentManager | CONSENT | 동의 후보와 필요 정보 JSON | 5 |
| ConsentManager | INTERPRET_CONSENT | 동의 후보와 사용자 응답 JSON | 7 |
| MemoManager | MEMO_SUMMARY | 해당 need와 그 need에 수집한 답변 | 5 |
| ContextManager | CONTEXT_SUMMARY | 압축할 이전 대화 | 5 |
| FrontierClient | FRONTIER | LeakGuard를 통과한 요청문 | 5 |
| 현재 미사용 | DECIDE_CONTEXT | 이전 대화와 새 요청 형식의 예시만 준비 | 4 |

`DECIDE_CONTEXT`는 현재 모델을 호출하지 않는다. `FrontierClient.decide_context()`의 기존 need 비교를 유지한다. ChatManager, Main, PromptManager 등 모델에 판단을 요청하지 않는 모듈에는 추가 모델 호출이 필요하지 않다.

`CONTEXT_SUMMARY`는 기존 번호 뒤의 `idx=14`로 추가한 대화 압축 전용 키다. `{target_tokens}`를 현재 압축 목표로 치환한다. 수집 답변을 need별로 압축하는 `MEMO_SUMMARY`와 역할이 다르다. 기존 프롬프트 파일의 필수 키 0~13은 그대로 유지하며, 선택기가 없는 ContextManager는 기존 내장 압축 지시문을 사용한다.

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
- WRITE/REWRITE는 예시를 포함한 최종 시스템 프롬프트로 입력 예산을 계산한다. 메모·대화 요약도 동적으로 조립한 프롬프트의 실제 예산을 검사하며 원문을 잘라내지 않는다.
- CONSENT와 INTERPRET_CONSENT는 이전 대화 없이 호출한다. 비동기 동의 해석의 선택·추론은 작업 스레드에서 수행한다. 빠른 전체 허용·거절 버튼은 모델과 임베딩을 호출하지 않는다.
- ANSWER는 선택한 지시문으로 기존 토큰 스트리밍을 유지한다. `manual_request(prompt_version=...)`를 통해 조립 버전을 `llm_call` 로그에 남긴다.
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
uv run pytest -q tests ../tests/server
```

- 전체 예시 출력은 기존 파서로 검사하고, 개인정보 원문 포함 여부·필요 정보 인덱스·규칙 인덱스·동의 ID가 각 예시 입력을 참조하는지 확인한다.
- 모든 단계에서 선택된 예시의 격리와 임베딩 장애 폴백을 확인한다. 확장 후보의 사전 계산은 배치 크기와 캐시 순서도 검사한다.
- 실제 Runner·파서·DB·API를 연결해 공통 후보 개수, 비활성화, 동의·재작성, 스트리밍과 버전 로그를 검증한다. QA 하네스의 모델 대역도 결합된 프롬프트를 인식하며 외부 다운로드 없이 실행한다.
- 실제 CPU ONNX 임베딩으로 확장 단계별 한국어 대표 입력 13건을 점검했다. 기대한 예시가 각 입력의 상위 3개 후보에 모두 포함됐다. 이는 소규모 검색 점검이며 실제 LLM 답변 품질 평가는 별도로 수행해야 한다.

2026-12-02 검증 결과: 서버·공용 테스트 667개와 Llama 어댑터 테스트 93개가 통과했다. 서버와 어댑터의 Ruff·포맷 검사도 통과했다. Windows에서 어댑터 TLS 테스트를 실행할 때는 임시 인증서 생성용 OpenSSL 실행 파일이 PATH에 있어야 한다.

CONSENT·MATCH_RULES·MEMO_SUMMARY·CONTEXT_SUMMARY에서 실제 생성 모델로 동적 예시 추가 효과를 비교하는 절차는 [고정·동적 프롬프트 A/B 평가](prompt-ab.md)에 정리한다. 기본 프롬프트의 고정 예시 수는 단계마다 다르므로, 모든 단계에 이미 고정 예시가 있다는 전제로 해석하지 않는다.

## 다른 모듈로 확장하기

1. [dynamic_prompts.json](../server/app/prompts/dynamic_prompts.json)의 `candidates` 아래에 대상 단계 키(예: `"DETECT"`, `"JUDGE"`)와 `{query, prompt}` 목록을 추가한다.
2. 대상 모듈 생성자에 선택 인자 `dynamic_prompt_chooser: DynamicPromptChooser | None = None`를 추가하고, [services.py](../server/app/api/services.py) `Pipeline.startup()`에서 공유 `chooser` 인스턴스를 주입한다.
3. 대상 모듈의 모델 호출 직전에 `chooser.build_prompt(PromptIdx.<STAGE>, stage_input, top_n, run_id=run_id)`를 호출해 받은 `(system_prompt, prompt_version)`을 `LocalLLMRunner.request()` 또는 `manual_request()`에 전달한다. 새 단계의 입력 형식과 의미에 맞는 현재 입력을 사용한다.
