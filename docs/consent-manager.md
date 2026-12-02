# ConsentManager 사용과 처리 흐름

상세설계서 4.3과 [화면 API 명세](screen-api-spec.md)의 API-06·08에 따라 실행 중 개인정보 공개 동의를 처리한다. 최신 `dev`를 기준으로 구현했으며, 저장소는 PR #34의 ChatManager 계약을 주입받는다. PR #35의 영구 공개 설정과 별도로 동작한다.

## 생성과 연결

`dynamic_prompt_chooser`, `dynamic_top_n`을 선택 인자로 주입하면 CONSENT와 INTERPRET_CONSENT가 각각 현재 입력 JSON으로 예시를 선택한다. 비동기 응답 해석은 선택·추론을 작업 스레드에서 처리하며 빠른 전체 허용·거절은 그대로 모델 없이 처리한다. [동적 프롬프트 가이드](dynamic-prompt-chooser.md)에 데이터와 설정을 정리했다.

```python
from app.privacy.consent_manager import ConsentManager

# send_event(event, data, event_id)는 저장을 반복하지 않고 SSE 전송 큐에 넣는다.
consent_manager = ConsentManager(chat_manager, runner, emit=send_event)
# 같은 인스턴스를 Main의 consent_manager 인자로 전달한다.
```

프로그램에서 인스턴스 하나를 같은 이벤트 루프에서 공유한다. `build_message()`와 `apply()`는 동기 함수이며, `request()`, `receive()`, `cancel()`, `release()`, `get_pending()`은 비동기 함수다. Main의 `_call()`은 동기·비동기 함수를 모두 처리한다. DB와 모델의 동기 호출은 별도 스레드에서 실행한다.

| 함수 | 처리 |
| --- | --- |
| `build_message(run_id, consent_items, need, pd_table)` | 아직 허용되지 않았고 이번 실행에서 거절하지 않은 항목의 안내를 만든다. 항목이 없으면 None, 모델 생성 실패 시 고정 안내를 반환한다. |
| `await request(message)` | DB 저장으로 consent_id를 발급하고 요청 이벤트를 저장·전달한 뒤 사용자 응답까지 기다린다. 자동 응답과 대기 시간 제한은 없다. |
| `await receive(run_id, consent_id, text)` | 빠른 응답 버튼 문장은 바로, 그 밖의 자연어는 로컬 모델로 해석해 요청 항목의 결정을 저장·발행한다. 성공 시 request의 대기를 풀어 실행을 재개한다. |
| `apply(result, message, pd_table)` | 이 인스턴스에서 확정한 결과만 메모리 테이블에 적용한다. 허용은 consent, 거절은 denied로 표시한다. |
| `await cancel(run_id)` | 진행 중인 해석 결과를 무효화하고 취소를 저장·발행한다. request의 대기는 CancelledError로 종료한다. |
| `await release(run_id, pd_table)` | 변경한 항목을 원래 allowed·allowed_by로 복구하고 남은 대기를 취소한다. 반복 호출할 수 있다. |
| `await get_pending(run_id)` | 재접속 복원을 위해 DB의 현재 대기 요청을 조회한다. |

`ConsentMessage`는 저장 전 안내이며 요청 후 consent_id가 채워진다. 저장 계층의 `ConsentRequest`는 요청 시각·응답 시각·결과를 포함하는 이력이다. 전자의 자료형과 `ConsentResult`, `ConsentReply`, 모델 해석 결과는 `app/models/consent_results.py`에 정의한다. 저장 계층의 파일이나 스키마를 이 브랜치로 복사하지 않는다.

## 자연어 해석 계약

`CONSENT`는 안내 전용이다. 입력은 items·need, 출력은 `ConsentText(purpose, benefit, risk)`다. 목적과 현실적인 이점, 외부 모델 전송의 위험, 실행 동안만 유효한 허용과 거절 선택을 안내한다. 생성에 실패해도 동의 대상과 고정 안내를 사용자에게 보여주며 자동으로 응답하지 않는다.

`INTERPRET_CONSENT`는 별도 작업으로 추가했다. 기존 프롬프트 번호 0~12는 유지하고 13에 등록한다. 입력은 요청의 items와 사용자 text이며 이전 대화는 사용하지 않는다.

```json
{"decisions":[{"pdId":11,"allow":true}]}
```

모델 출력은 결정 목록 한 가지 형식뿐이다. 성공 여부(`ok`)와 안내 문장(`message`)은 모델이 만들지 않는다. 출력을 짧게 유지해 해석 시간을 줄이기 위해서다. 모델은 명확히 언급한 항목만 반환하고, 모호한 응답은 빈 목록 `{"decisions":[]}`을 반환한다. 서버는 미언급 항목에 false를 채워 요청 항목마다 정확히 하나의 결정을 만든다. 프롬프트는 소형 모델이 따르기 쉽도록 영어와 긍정형 지시(“~할 때 ~를 출력한다”)로 작성했다.

화면의 빠른 응답 버튼(`모두 공개해도 돼`, `모두 공개하지 마`)이 보내는 문장은 답이 정해져 있으므로 모델을 부르지 않고 바로 전체 허용·전체 거절로 처리한다. 문장은 `consent_manager.QUICK_ANSWERS`에 있으며 `web/src/components/ConsentPrompt.tsx`의 `QUICK_ANSWERS`와 같아야 한다. 정확히 같은 문장만 해당하며, 그 밖의 입력에서 키워드로 허용을 추정하지 않는다.

API-08 응답의 `message`는 확정된 결정으로 서버가 만든다. 예: `공개: 27세 · 비공개: 가상기업A`, 모두 허용이면 `모든 항목을 이번 질문에만 공개합니다.` 해석 실패 안내는 고정 문구 `공개할 정보를 명확히 답해 주세요.`다.

형식 오류, 빈 결정, 중복 ID, 요청에 없는 ID는 해석 실패다. 빈 사용자 입력은 검증 오류다. 해석 실패에는 결과 이벤트를 보내거나 실행을 재개하지 않는다. 수정한 응답을 다시 제출할 수 있다. 허용 여부의 의미 판단은 로컬 모델이 담당하며 서버는 키워드로 허용을 추정하지 않는다.

## API와 SSE 연결 계약

API-08 핸들러는 실행 존재·종료 상태를 먼저 확인한 뒤 다음 함수를 호출한다. 현재 dev에는 HTTP 라우터와 SSE 재전송 계층이 없으므로 이 모듈은 서비스 진입점과 저장·전송 콜백을 제공한다.

```python
reply = await consent_manager.receive(run_id, body.consent_id, body.text)
return reply.model_dump(by_alias=True, exclude_none=True)
```

| 결과·예외 | HTTP 처리 |
| --- | --- |
| ConsentReply(ok=True) | 200, 요청 항목 전체의 decisions 포함 |
| ConsentReply(ok=False) | 200, decisions 생략, 입력과 동의 대기 유지 |
| NoPendingConsentError | 409 NO_PENDING_CONSENT. 요청 불일치·중복·처리 중 응답도 포함 |
| ValueError | 422 VALIDATION_ERROR |
| ConnectionError / TimeoutError | 503 LOCAL_LLM_UNAVAILABLE, 대기 유지 |
| 저장 실패 등 그 밖의 예외 | 500 INTERNAL_ERROR, 기록과 스트림을 조회하여 상태 확인 |

Runner의 요청 대기·충돌 처리는 PR #35의 요청 대기열을 따른다. 대기 시간 초과·종료는 Runner가 `ConnectionError`의 하위 종류로 전달하므로 그대로 503이 된다. 연결·수신 실패는 Runner의 `unavailable`(PR #35), 출력 형식 실패는 `parse_failed`로 구분한다. 이 브랜치는 Runner를 수정하지 않는다. 의미 해석 실패와 모델 장애를 같은 자동 거절로 처리하지 않는다.

요청·결과는 ChatManager에 저장하고 `log_event()`로 발급한 ID를 `emit(event, data, event_id)`에 그대로 전달한다. payload는 API-06의 camelCase 필드와 일치한다. 콜백은 이미 저장한 이벤트를 다시 저장하지 않으며, 실행별 전송 큐를 선택하도록 구성한다. 연결 끊김과 전송 시간 초과는 저장된 이벤트의 재전송으로 복구한다. 결과 이벤트 전달을 시도한 후에 request의 대기를 푼다.

재접속에서는 ChatManager의 이벤트와 `get_pending_consent()`를 이용해 API-06의 재전송·`replay_complete` 흐름을 구성한다. 서비스는 DB의 요청 ID를 복원하며, 프론트엔드는 재전송 완료 전 입력을 활성화하지 않는다. 프로세스 재시작 후 실행 재개는 지원하지 않는다. PR #34의 `recover_interrupted_runs()`가 대기 요청을 취소하고 중단된 실행을 종료한다.

PR #34는 동의 이력 갱신과 이벤트 저장을 별도 트랜잭션으로 제공한다. 이벤트 저장까지 실패하면 500으로 처리하며 자동 허용하지 않는다. 요청·결과 이력은 실행 상세에서도 조회할 수 있다. 이력과 이벤트의 원자적 저장 및 연결 시점의 이벤트·대기 요청 스냅샷은 저장·SSE 계층의 후속 통합 대상이다.

## 실행 적용과 종료

Main은 항목별 결정을 이번 실행의 개인정보 테이블에 적용한다. 하나라도 거절하면 Planner가 다시 판단한다. 외부 정보가 더 필요하면 거절된 정보를 제외해 요청문을 작성하고 누출 검사를 통과한 뒤 전송한다. 거절된 항목은 같은 실행에서 다시 묻지 않는다. 전체 허용이면 기존 계획으로 진행한다.

임시 상태를 `update_pd_allowed()`나 영구 설정에 저장하지 않는다. Main의 finally에서 release를 호출하므로 정상 종료·오류·중지에서 모두 원래 상태로 복구한다. 다음 실행에는 거절 이력도 넘기지 않는다. 저장·발행 중 HTTP 작업이 취소돼도 시작한 처리를 끝내 상태를 맞춘 뒤 취소를 전달한다. 중지가 모델 해석보다 먼저 반영되면 늦게 도착한 결과는 폐기한다.

## 검증

저장소 안의 단위 테스트는 `server/tests/test_consent_manager.py`다. 저장소 대역과 스크립트 모델로 문구 생성과 대체 안내, 빠른 응답, 자연어 해석과 미언급 항목 금지, 해석 실패 후 재응답, 모델 장애, 잘못된 요청 ID, 중지, 실행 테이블 반영과 복구를 확인한다.

이와 별도로 개발 중에는 저장소 밖에서 실제 SQLite ChatManager(PR #34), 실제 Runner·Parser·Planner·Main과 모델 전송 대역으로 항목별 해석, 재판단, 종료 시 복구, 저장 실패, 중복 응답, 재접속 조회, 해석 중 중지와 반복 취소를 검증했다. 기존·외부 테스트 총 106개가 통과했다.

HTTP·브라우저 SSE 동작은 이번 검증에 포함하지 않았다.
