# LeakGuard 사용과 처리 흐름

**대상:** [leak_guard.py](../server/app/pipeline/leak_guard.py)의 `LeakGuard`. 설계 3.3의 요청문 누출 검사.

**객체 수:** 프로그램당 1개. 생성자에 공유 `LocalLLMRunner`를 넘김. 상태를 저장하지 않음.

V5는 결정론적 원문 일치 검사를 먼저 적용하고, 남은 항목을 8개씩 나눠 검사한다. 선택 인자 `dynamic_prompt_chooser`, `dynamic_top_n`을 받으면 각 묶음의 금지 목록과 요청문으로 GUARD 예시를 선택한다. 검사 대상이 없거나 모두 사전 검사로 검출되면 모델과 선택기를 호출하지 않는다. [동적 프롬프트 가이드](dynamic-prompt-chooser.md)에 후보와 설정을 정리했다.

**역할:** RequestWriter가 쓴 요청문에 허용되지 않은 개인정보가 드러났는지 로컬 모델이 판단. `passed=True`인 요청문만 Main이 FrontierClient로 보냄.

## 함수

| 함수 | 입력 | 반환 | 내용 |
| --- | --- | --- | --- |
| `detect()` | `run_id`, `request_text`, `pd_table`, `chat_id=None` | `GuardResult` | 비허용 항목을 사전 검사하고 남은 항목을 묶음별로 모델 검사 |
| `build_guard_input()` | `request_text`, `target_items` | `str` | 묶음 내 금지 항목에 0부터 번호를 붙인 목록 + 요청문. 종류 태그는 붙이지 않음 |
| `to_guard_result()` | `hit_idx`, `target_items` | `GuardResult` | 모델이 돌려준 번호를 PDId로 변환 |

`GuardResult`(`passed: bool`, `hits: list[int]`)는 Main과 함께 쓰므로 [llm_results.py](../server/app/models/llm_results.py)에 둠.

## 처리 흐름

```mermaid
flowchart TD
    A["detect(run_id, request_text, pd_table)"] --> B{"비허용 항목이 있나"}
    B -->|없음| P["passed=True, hits=[] (모델 호출 없음)"]
    B -->|있음| S["결정론적 일치 검사, 검출 PDId 보관"]
    S --> R{"모델로 검사할 항목이 남았나"}
    R -->|없음| H["passed=False, hits=[PDId...]"]
    R -->|있음| C["최대 8개씩 build_guard_input → 예시 선택 → request(GUARD)"]
    C -->|검사 장애·형식 실패| F["오류 전파, 외부 전송 금지"]
    C -->|"{hits: [번호]}"| D["to_guard_result"]
    D -->|번호 → PDId| M["모든 묶음과 사전 검출 결과를 합침"]
    M -->|검출 없음| P2["passed=True"]
    M -->|검출 있음| H
    D -->|번호가 모두 범위 밖| F
```

모델 입력 예:

```text
[Forbidden List]
0. 25살
1. 김민수

[Request]
...
```

- 검사 대상은 `allowed=False`인 항목. 사전 검사 후 각 묶음 안에서 다시 0부터 번호를 붙이며 결과를 원래 PDId로 변환한다.
- V5 지시문은 `{"check":"0:- | 1:+ 근거","hits":[1]}`을 요구한다. LocalResParser는 `hits`를 추출·검사하며 `check`의 의미까지 검증하지는 않는다. 후보 데이터는 모든 인덱스의 check 판정과 hits가 일치하는지 별도 테스트한다. 형식 오류 재시도(최대 3회)는 Runner가 처리한다.
- 번호는 중복 제거한다. 범위 밖 번호·잘못된 번호·누락된 PDId는 MODEL_RESPONSE_INVALID / GUARD로 처리한다.
- 모델 연결·시간 초과·출력 형식 실패를 실제 누출 검출과 구분한다. [오류 계약](errors.md)을 따른다.
- 잘못된 호출(빈 요청문, 표 형식 오류)은 예외

## Main 연결

Main의 `_write_safe_request()`는 정상 검사 결과와 검사 장애를 구분한다.

| 결과 | Main 동작 |
| --- | --- |
| `passed=True` | 프론티어로 전송 |
| `passed=False`, hits 있음 | `RequestWriter.rewrite()`로 고친 뒤 다시 검사 |
| 검사 자체 실패 또는 `passed=False`, hits 없음 | 해당 오류를 전파하고 전송하지 않음. regen_limit으로 오분류하지 않음 |

- 동작 로그(`log_event(run_id, "guard", ...)`)는 ChatManager 구현 후 연결. 지금은 주석으로 위치만 표시

## 사용법

```python
from app.pipeline.leak_guard import LeakGuard

guard = LeakGuard(runner)
result = guard.detect(run_id, request_text, pd_table)
if result.passed:
    ...  # 전송
else:
    ...  # result.hits로 재작성 (비어 있으면 실패 처리)
```
