# DB 스키마

구현 기준은 `server/app/data/schema.sql`이다.
최신 화면 API에 맞춰 모든 ID와 참조 ID는 INTEGER로 통일한다. 시간은 UTC 오프셋을 포함한 ISO 8601 TEXT다.
사용법과 저장 책임은 [ChatManager](chat-manager.md)를 참고한다.

설정은 새 버전을 추가하고 기존 실행이 참조하는 settingId는 유지한다.
pd_items의 allowed/allowedBy는 사전 설정 상태만 저장한다. 임시 동의는 실행별 메모리에만 적용하고,
전송 당시 허용 상태는 query_items에 보존한다. 항목별 동의 결정은 JSON으로 저장한다.
오류는 status=finished, endReason=NULL, errorCode/errorStage/notice로 기록한다. [오류 계약](errors.md)을 따른다.

빈 DB의 스키마 버전은 5다. 버전 1은 runs.errorStage TEXT를 트랜잭션으로 추가하며 기존 데이터를 보존한다.
기존 버전 0은 최초 연결 시 개인정보 ID와 전송 기록을
보존하면서 `기타` 분류를 허용하도록 1로 갱신한 뒤 2로 갱신한다. 버전 2는 컨텍스트 테이블 생성·기존 user/assistant 메시지 연결·버전 3 확정을 한 트랜잭션으로 수행한다. 버전 3은 비교 기능 테이블 2개를 추가해 4로 갱신한다. 버전 4는 답변 평가 테이블을 추가해 5로 갱신한다. 공개 설정의 영문 검출 설명은
`privacy_settings.rules` JSON의 `detect_en`에 저장한다.

실행 종료 후 채팅을 삭제할 때 runs를 먼저 삭제하고 chats를 삭제한다.
채팅 관련 하위 기록은 ON DELETE CASCADE로 제거한다. 앱 공통 privacy_settings는 유지한다.
아래 표는 실제 스키마에서 추출했다. INTEGER PRIMARY KEY는 SQLite가 ID를 자동 발급한다.

## chats

| 컬럼 | 타입 | 제약 | 참조 / 삭제 정책 | 기본값 |
| --- | --- | --- | --- | --- |
| `chatId` | INTEGER | PK / AUTOINCREMENT | — | — |
| `title` | TEXT | NOT NULL | — | '' |
| `createdAt` | TEXT | NOT NULL | — | — |
| `updatedAt` | TEXT | NOT NULL | — | — |

## messages

| 컬럼 | 타입 | 제약 | 참조 / 삭제 정책 | 기본값 |
| --- | --- | --- | --- | --- |
| `messageId` | INTEGER | PK / AUTOINCREMENT | — | — |
| `chatId` | INTEGER | NOT NULL | chats / CASCADE | — |
| `role` | TEXT | NOT NULL | — | — |
| `content` | TEXT | NOT NULL | — | — |
| `createdAt` | TEXT | NOT NULL | — | — |

## privacy_settings

| 컬럼 | 타입 | 제약 | 참조 / 삭제 정책 | 기본값 |
| --- | --- | --- | --- | --- |
| `settingId` | INTEGER | PK / AUTOINCREMENT | — | — |
| `text` | TEXT | NOT NULL | — | — |
| `rules` | TEXT | NOT NULL | — | — |
| `updatedAt` | TEXT | NOT NULL | — | — |

## pd_items

| 컬럼 | 타입 | 제약 | 참조 / 삭제 정책 | 기본값 |
| --- | --- | --- | --- | --- |
| `pdId` | INTEGER | PK / AUTOINCREMENT | — | — |
| `chatId` | INTEGER | NOT NULL | chats / CASCADE | — |
| `messageId` | INTEGER | NOT NULL | messages / CASCADE | — |
| `text` | TEXT | NOT NULL | — | — |
| `category` | INTEGER | NOT NULL | — | — |
| `allowed` | INTEGER | NOT NULL | — | 0 |
| `allowedBy` | TEXT | NOT NULL | — | 'none' |
| `createdAt` | TEXT | NOT NULL | — | — |

## runs

| 컬럼 | 타입 | 제약 | 참조 / 삭제 정책 | 기본값 |
| --- | --- | --- | --- | --- |
| `runId` | INTEGER | PK / AUTOINCREMENT | — | — |
| `chatId` | INTEGER | NOT NULL | chats / CASCADE | — |
| `userMessageId` | INTEGER | NOT NULL | messages / NO ACTION | — |
| `answerMessageId` | INTEGER | NULL 허용 | messages / NO ACTION | — |
| `settingId` | INTEGER | NULL 허용 | privacy_settings / NO ACTION | — |
| `config` | TEXT | NOT NULL | — | — |
| `status` | TEXT | NOT NULL | — | 'running' |
| `endReason` | TEXT | NULL 허용 | — | — |
| `notice` | TEXT | NULL 허용 | — | — |
| `errorCode` | TEXT | NULL 허용 | — | — |
| `errorStage` | TEXT | NULL 허용 | — | — |
| `frontierCalls` | INTEGER | NOT NULL | — | 0 |
| `regenerations` | INTEGER | NOT NULL | — | 0 |
| `spentCost` | REAL | NOT NULL | — | 0 |
| `memoFinal` | TEXT | NULL 허용 | — | — |
| `startedAt` | TEXT | NOT NULL | — | — |
| `endedAt` | TEXT | NULL 허용 | — | — |

## run_events

| 컬럼 | 타입 | 제약 | 참조 / 삭제 정책 | 기본값 |
| --- | --- | --- | --- | --- |
| `eventId` | INTEGER | 복합 PK / NOT NULL / 실행별 순번 | — | — |
| `runId` | INTEGER | 복합 PK / NOT NULL | runs / CASCADE | — |
| `type` | TEXT | NOT NULL | — | — |
| `payload` | TEXT | NOT NULL | — | — |
| `createdAt` | TEXT | NOT NULL | — | — |

## consent_requests

| 컬럼 | 타입 | 제약 | 참조 / 삭제 정책 | 기본값 |
| --- | --- | --- | --- | --- |
| `consentId` | INTEGER | PK / AUTOINCREMENT | — | — |
| `runId` | INTEGER | NOT NULL | runs / CASCADE | — |
| `items` | TEXT | NOT NULL | — | — |
| `purpose` | TEXT | NOT NULL | — | — |
| `benefit` | TEXT | NOT NULL | — | — |
| `risk` | TEXT | NOT NULL | — | — |
| `result` | TEXT | NULL 허용 | — | — |
| `responseText` | TEXT | NULL 허용 | — | — |
| `decisions` | TEXT | NOT NULL | — | '[]' |
| `createdAt` | TEXT | NOT NULL | — | — |
| `respondedAt` | TEXT | NULL 허용 | — | — |

## frontier_queries

| 컬럼 | 타입 | 제약 | 참조 / 삭제 정책 | 기본값 |
| --- | --- | --- | --- | --- |
| `queryId` | INTEGER | PK / AUTOINCREMENT | — | — |
| `runId` | INTEGER | NOT NULL | runs / CASCADE | — |
| `round` | INTEGER | NOT NULL | — | — |
| `request` | TEXT | NOT NULL | — | — |
| `answer` | TEXT | NULL 허용 | — | — |
| `status` | TEXT | NOT NULL | — | — |
| `contextMode` | TEXT | NULL 허용 | — | — |
| `inputTokens` | INTEGER | NULL 허용 | — | — |
| `outputTokens` | INTEGER | NULL 허용 | — | — |
| `cost` | REAL | NOT NULL | — | 0 |
| `elapsedMs` | REAL | NULL 허용 | — | — |
| `createdAt` | TEXT | NOT NULL | — | — |

## query_items

| 컬럼 | 타입 | 제약 | 참조 / 삭제 정책 | 기본값 |
| --- | --- | --- | --- | --- |
| `itemId` | INTEGER | PK / AUTOINCREMENT | — | — |
| `queryId` | INTEGER | NOT NULL | frontier_queries / CASCADE | — |
| `pdId` | INTEGER | NOT NULL | pd_items / CASCADE | — |
| `allowed` | INTEGER | NOT NULL | — | — |
| `allowedBy` | TEXT | NOT NULL | — | — |

## JSON 필드

- privacy_settings.rules: `[{target, scope: item|category, action: allow|deny}]`
- runs.config: `{callLimit, regenLimit, budgetLimit}`
- consent_requests.items: `[{pdId, label, text, category}]`의 요청 시점 복사본
- consent_requests.decisions: `[{pdId, allow}]`. 미응답·취소는 빈 배열
- run_events.payload: JSON 값. eventId 이후 로그를 순서대로 조회

## 추가 제약과 인덱스

- pd_items: `(chatId, text, category)` 유일. category는 0~3(3은 기타), allowed는 0/1
- consent_requests: result는 NULL/answered/cancelled. 미응답 요청은 runId마다 하나만 허용하는 부분 유일 인덱스
- runs: status는 running/finished
- frontier_queries: `(runId, round)` 유일. status는 ok/failed/uncertain
- query_items: `(queryId, pdId)` 유일, allowed는 0/1
- messages(chatId, messageId), runs(chatId, runId), run_events(runId, eventId),
  consent_requests(runId, consentId), frontier_queries(runId, round)에 조회 인덱스

## context_entries / context_compactions

context_entries는 실제 반영 대상인 사용자 질문·최종 답변 메시지를 참조한다.

| 컬럼 | 제약 / 의미 |
| --- | --- |
| chatId | chats 참조, ON DELETE CASCADE |
| contextKey | NOT NULL, 현재 영속 사용자 대화는 conversation |
| contextSeq | 양의 정수, (chatId, contextKey)별 단조 증가 |
| messageId | messages 참조, ON DELETE CASCADE |

PK는 (chatId, contextKey, contextSeq), 고유 키는 (chatId, contextKey, messageId)다. 메시지 저장과 순번 발급은 같은 쓰기 트랜잭션이다.

context_compactions는 실제 채택된 요약과 포함 경계를 기록한다.

| 컬럼 | 제약 / 의미 |
| --- | --- |
| compactionId | PK / AUTOINCREMENT |
| chatId / contextKey | 컨텍스트 구분 |
| coveredThroughSeq | 양의 정수, context_entries의 복합 키 참조 / CASCADE |
| summary | 공백이 아닌 요약 |
| runId | 요약 호출의 현재 실행, runs 참조 / SET NULL |
| createdAt | UTC ISO 8601 |

압축 기록에는 새 contextSeq를 발급하지 않는다. 최신 유효 요약과 포함 순번 이후의 증분을 복원하며, 최신 compactionId를 비교해 stale 저장을 거부한다. compaction 이벤트와 요약은 함께 커밋한다.

## comparison_chats / comparisons

비교 기능이 쓰는 테이블이다. 테이블은 ChatManager가 만들고 갱신하며, 읽기·쓰기는 `server/comparison/store.py`만 한다. 비교 코드는 다른 테이블을 조회하지 않으므로 질문 원문도 저장한다. [비교 기능](comparison.md)을 참고한다.

comparison_chats는 비교 대상 채팅이다.

| 컬럼 | 제약 / 의미 |
| --- | --- |
| chatId | PK, chats 참조, ON DELETE CASCADE |

comparisons는 질문 하나·모델 하나의 결과다. 재시도는 같은 줄을 고친다.

| 컬럼 | 제약 / 의미 |
| --- | --- |
| comparisonId | PK / AUTOINCREMENT |
| chatId | chats 참조, ON DELETE CASCADE |
| runId | runs 참조, ON DELETE CASCADE. (runId, kind) 유일 |
| kind | local / frontier |
| question | 질문 원문 |
| answer | 답변. 잘림·중지·실패면 받은 데까지, 없으면 NULL |
| status | running / ok / truncated / failed / stopped. ok만 다음 질문의 앞 대화에 쓴다 |
| errorCode | 실패 코드, 그 외 NULL |
| modelName | 프론티어는 설정한 모델, 로컬은 응답의 model 값 |
| attempts | 실행한 횟수. 재시도마다 1 증가하며 자동 재시도는 세지 않는다 |
| droppedPairs | 길이 때문에 뺀 앞 질문·답변 쌍의 수 |
| inputTokens / outputTokens | 모델이 알려 준 토큰 수, 모르면 NULL |
| cost | 프론티어만 기록(달러). 토큰 수나 단가를 모르면 NULL |
| elapsedMs | 시작부터 끝까지. 자동 재시도 대기를 포함한다 |
| createdAt / endedAt | UTC ISO 8601 |

답변은 끝났을 때 한 번만 저장한다. 서버가 다시 시작되면 running으로 남은 줄을 failed / INTERRUPTED로 정리한다. comparisons(chatId, kind, runId)에 조회 인덱스가 있다.

## answer_ratings

답변 평가 기능이 쓰는 테이블이다. ChatManager가 만들고 읽고 쓴다. 실행이 지워지면 함께 지운다. 평가는 오류 없이 최종 답변이 저장된 종료 실행에만 받는다.

파이프라인 최종 답변에 대한 👍/👎다. 실행마다 하나이며 다시 평가하면 고친다.

| 컬럼 | 제약 / 의미 |
| --- | --- |
| runId | PK, runs 참조, ON DELETE CASCADE |
| score | 1(👍) 또는 -1(👎) |
| reason | 👎 사유. NULL 또는 inaccurate / incomplete / irrelevant / other. 👍이면 NULL |
| createdAt / updatedAt | UTC ISO 8601 |

### 기존 DB 갱신 절차

기존 DB를 삭제하거나 schema.sql을 다시 실행하지 않는다. 서버를 정상 종료하고 DB를 백업한 뒤 새 버전으로 기동하면 ChatManager가 PRAGMA user_version에 따라 0→1→2→3→4→5 갱신을 순서대로 적용한다. 버전 5 DB는 이전 코드에서 열리지 않으므로, 이전 브랜치를 오갈 때는 개발용 DB를 따로 복사해 둔다. WAL을 사용하는 실행 중 DB 파일 하나만 복사하는 방식은 피하고, 정상 종료 후 백업하거나 SQLite backup API를 사용한다.

각 갱신은 트랜잭션이며 실패하면 해당 단계 전체를 롤백하고 서버 시작을 중단한다. 원인을 해결하고 재기동하면 마지막 완료 버전부터 재시도한다. 버전 5에서 반복 기동해도 메시지를 다시 연결하거나 테이블을 다시 만들지 않는다. 질문·답변·실행·개인정보 설정·전송·동의 이력과 기존 ID는 보존한다. 이전 context_compacted 메시지는 보존하되 경계 정보가 없으므로 체크포인트로 재사용하지 않는다.
