# PR #75 기준 재구성: 원인과 모듈별 실제 동작

기준은 재서 님의 `feat/dynamic-prompt-chooser` 브랜치 `a536145bb21e31fa5f81f5e17ad9fa444946e93e`다. 새 작업 브랜치는 `feat/dynamic-prompts-query-rebuild`이며 V5 `d491fa9`를 병합하지 않았다. 이전 Draft #87의 구현·평가 이력은 별도 브랜치에 남겨 두었다.

## 어디서 잘못됐는가

1. **협업 기준:** 이전 작업은 dev에서 V5와 #75를 통합해 시작했다. #75 이력은 포함했지만, 팀원이 요청한 브랜치 위에 최소한의 확장을 쌓는 변경과 달라 검토 범위가 커졌다.
2. **검색 설계:** 이전 브랜치의 `06dfc23`에서 후보 `query`를 예시 `Input` 전체로 바꿨다. 최종적으로 134개 모두 같았고 원본 NEEDS 29개의 검색문까지 변경됐다. 짧은 자연어 입력은 둘이 같을 수 있지만, 모든 단계에서 구조화된 입력을 통째로 복사해야 한다는 조건은 원래 없었다.
3. **V5와 원본 정책 혼동:** 원본 NEEDS는 외부 정보가 불필요하면 빈 needs를 반환한다. V5의 항상 주제 분해하는 동작을 이 원본의 설명과 섞으면 안 된다. 원본 MATCH_RULES의 고정 예시는 3개이며 V5의 6개와 다르다.
4. **실행 대상:** 원본에 키가 존재하는 것과 실제 LLM 호출 여부를 구분해야 한다. DECIDE_CONTEXT는 키가 있지만 실행은 need 집합 비교다. 여기에 추가했던 동적 후보 4개는 실제 호출에 쓰이지 않았다. PARSE_RULES는 원본부터 LLM을 쓰므로 같은 부류가 아니다.
5. **검증의 범위:** 단위 테스트는 조립·형식·연결을 확인하지만 검색 의도와 생성 품질을 보장하지 않는다. 이전 실제 모델 결과는 당시 구현의 측정값으로 남길 수 있으나 새 원본 기준의 성능 근거로 옮겨 쓸 수 없다. MATCH_RULES 시험 예시 4개/7개는 미채택 후 되돌렸으므로 현재 적용 예시라고 설명하면 안 된다.

PUPA TNB CSV 자체가 이 때문에 잘못된 것은 아니다. CSV는 DETECT의 정답 문자열 비교용 데이터다. 정답 단위·누락·중복·프롬프트 보호 범위의 차이를 확인하고 새 구현에서 기준선을 다시 측정해야 한다. PUPA에는 MATCH_RULES의 규칙 인덱스나 동의·요약의 품질 정답이 없다. 이전 정답을 점수가 좋아지도록 고치거나 이전 성능을 새 구현의 기준 성능으로 표시하지 않는다.

## 공통 조립 원리

후보 파일의 `query`는 주제와 판단 조건을 나타내는 검색 설명이다. 문장 또는 키워드 묶음이며 JSON 전체, 정답 출력, DB ID 목록을 복사하지 않는다. `prompt`는 구체적인 가상 Input과 기대 Output을 담은 시범 답안이다. query 자체를 시스템 프롬프트에 붙이지 않는다.

```text
실제 단계 입력 → 검색 표현 → 임베딩
후보 query들   → 미리 임베딩 → 같은 단계 안에서 유사도 상위 3개
시스템 메시지 = 단계별 기본 지시문(그 안의 고정 예시 포함) + 선택된 prompt 3개
사용자 메시지 = 실제 단계 입력 원문(필요한 대화 문맥은 기존 Runner가 처리)
```

검색용 표현을 만들기 위해 LLM을 추가 호출하지 않는다. PARSE_RULES는 JSON의 설정문만 읽는다. MATCH_RULES는 항목·분류·각 규칙의 순서, 대상, scope, action, detect_en을 읽기 쉬운 문장으로 만든다. CONSENT는 항목과 필요 정보, INTERPRET_CONSENT는 응답과 후보 항목을 검색에 쓴다. 이 네 단계의 JSON 구문과 DB ID는 검색 표현에서 제외하지만 **모델에 전달하는 원래 JSON과 예시 Input/Output은 그대로 보존한다.** 다른 자연어·헤더 입력은 재요약하지 않는다.

예:

```text
후보 query: 전화번호 전체 공개 금지와 특정 전화번호 공개 허용이 충돌하는 경우
후보 prompt: Example: / Input: {items와 rules 전체} / Output: {올바른 matches}
현재 검색 표현: 비교 항목: 010-… (식별정보)
               규칙 0: 특정 값 010-…, 공개 허용
               규칙 1: 정보 종류 전화번호, 공개 금지 (Phone numbers)
실제 모델 입력: 원래 items/rules JSON
```

## 실제 LLM을 호출하는 단계

아래 ‘원본 동적’은 a536145 상태, ‘새 후보’는 현재 재구성 상태다. 새 연동이 있다는 사실과 성능상 이점이 검증됐다는 주장은 구분한다. 기본값 top_n은 3이며 비활성화 시 기본 지시문과 원래 고정 예시는 유지한다.

| 모듈 / 단계 | 실제 역할·모델 입력 | 원본의 기본 프롬프트 | 원본 동적 | 새 후보 |
| --- | --- | --- | --- | ---: |
| PDDetector / DETECT | 질문에서 보호할 인물·기관·연락처 등 원문 문자열과 분류 검출. 추가 보호 규칙이 있으면 지시문 뒤에 결합 | DETECT + 고정 예시 2개 | 없음 | 8 |
| Planner / NEEDS | 외부 지식·조사가 필요한지 판단. 불필요하면 `[]`, 필요하면 2~4개 정보 주제 | NEEDS + 고정 예시 2개 | 29개 중 3개 | 29, 원본 그대로 |
| Planner / JUDGE | 질문·번호가 붙은 need·수집 메모·개인정보로 답변 충분성, 미해결 need, 추가 공개 동의 필요성 판단 | JUDGE + 고정 예시 2개 | 없음 | 6 |
| RequestWriter / WRITE | 질문·need·메모·허용/금지 항목으로 외부 전문가에게 보낼 요청 작성 | WRITE + 작성 예시와 역할 대비 사례 | 없음 | 6 |
| RequestWriter / REWRITE | 직전 요청문·누출 항목·need·허용 항목으로 누출 표현 수정 | REWRITE + 고정 예시 1개 | 없음 | 5 |
| LeakGuard / GUARD | 금지 목록과 요청문을 대조해 누출된 목록 인덱스 판정 | GUARD + 고정 예시 3개 | 없음 | 7 |
| AnswerGenerator / ANSWER | 원래 질문과 수집 메모로 사용자에게 최종 답변 생성 | ANSWER, 완성된 고정 시범 예시 없음 | 없음 | 6 |
| PrivacySettings / PARSE_RULES | 공개 설정을 저장할 때 자연어 설정문을 target/scope/action/detect_en 규칙으로 변환 | PARSE_RULES + 고정 예시 4개 | 없음 | 7 |
| PrivacySettings / MATCH_RULES | 검출 항목과 저장 규칙의 의미·충돌을 비교해 항목별 최종 규칙 인덱스 선택 | MATCH_RULES + 고정 예시 3개 | 없음 | 7 |
| ConsentManager / CONSENT | 후보 개인정보와 need를 받아 외부 전송 목적·이점·위험 안내 작성 | CONSENT, 고정 시범 예시 없음 | 없음 | 5 |
| ConsentManager / INTERPRET_CONSENT | 후보와 자연어 동의 응답을 받아 항목별 허용/거절과 실제 pdId 반환 | INTERPRET_CONSENT + 고정 예시 4개 | 없음 | 7 |
| MemoManager / MEMO_SUMMARY | 메모가 길 때 need 하나와 그 need의 답변들을 압축 | 원본은 실제 LLM 호출에 연결됐으나 지시문이 placeholder였음 | 없음 | 5 |
| ContextManager / CONTEXT_SUMMARY | 대화가 길 때 기존 대화의 사실·제약·결정·미해결 질문을 요약 | 원본 코드의 내장 지시문. 원본 prompts.json 키는 없음 | 없음 | 5 |
| FrontierClient / FRONTIER | 가드를 통과한 요청에 외부 전문가 모델이 답변 | FRONTIER를 외부 API instructions에 전달 | 없음 | 5 |

새 후보는 총 108개이며 실제 LLM 경로가 있는 14단계에만 둔다. 원본 NEEDS 29개의 query와 prompt는 모두 그대로다. 기존 기본 프롬프트 14개 중 13개도 그대로다. MEMO_SUMMARY placeholder는 실제 역할에 맞는 지시문으로 채웠다. CONTEXT_SUMMARY는 원래 내장 지시문과 정확히 같은 기본 문장을 별도 키로 등록하고 목표 토큰 수를 치환한다. 이 두 변경은 V5 지시문을 가져온 것이 아니다.

## LLM을 호출하지 않는 작업과 생략 조건

| 작업 | 실제 동작 | 동적 예시 |
| --- | --- | --- |
| FrontierClient.decide_context / DECIDE_CONTEXT | 이전 외부 대화가 있고 need 집합이 같으면 keep, 아니면 reset | 없음. 원본 기본 프롬프트 키는 호환성을 위해 남아 있지만 호출하지 않음 |
| local_res_parser.parser | LLM이 이미 반환한 JSON을 읽고 필드·자료형·인덱스 형식 검사 | 없음. **PrivacySettings.parse_rules와 다른 함수** |
| PrivacySettings.load_rules / load | 저장된 공개 설정을 DB에서 읽음 | 없음 |
| PrivacySettings.is_allowed / _valid_matches | 모델이 선택한 규칙의 인덱스를 검증하고 action으로 허용 여부 적용. 미대응·오류는 기본 금지 | 없음. MATCH_RULES의 LLM 판정 뒤의 코드 처리 |
| ConsentManager의 빠른 응답 | 정확히 ‘모두 공개해도 돼’ 또는 ‘모두 공개하지 마’이면 코드로 처리 | 검색과 LLM 모두 생략 |
| 비어 있는 공개 설정 저장 | 규칙을 비우고 설정 초기화 | PARSE_RULES 검색과 LLM 생략 |
| GUARD의 금지 항목 없음 | 검사할 대상이 없어 통과 | 검색과 LLM 생략 |
| CONSENT의 안내 대상 없음 | 동의 요청 자체를 만들지 않음 | 검색과 LLM 생략 |
| 메모·대화가 압축 조건 미만 | 원문을 저장/전달 | 요약 검색과 LLM 생략 |
| Main / ChatManager / PromptManager / DynamicPromptChooser | 각각 실행 제어 / DB 관리 / 지시문 조회 / 임베딩 검색·문자열 조립 | 이 관리 작업 자체로 생성 LLM을 부르지 않음 |

PARSE_RULES의 LLM 호출은 [원본 a536145의 privacy_settings.py 94행](https://github.com/Inha-zero-two/private-llm-pipeline/blob/a536145bb21e31fa5f81f5e17ad9fa444946e93e/server/app/privacy/privacy_settings.py#L94)에 이미 존재한다. 매 질문마다 설정을 재해석하는 것이 아니라, 사용자가 비어 있지 않은 공개 설정문을 저장할 때 호출한다. `GET` 설정 조회나 저장 규칙 로드는 DB 작업이다.

## 무엇을 확인했는가

- 원본 NEEDS 전체와 기존 기본 지시문 13개의 내용 해시 보존, 후보 query/Input 역할 분리, 미사용 DECIDE_CONTEXT 후보 없음, 실제 파서·인덱스·pdId 계약을 검사했다.
- 코드의 빠른 동의·빈 설정·컨텍스트 결정 경로가 LLM/검색을 호출하지 않는지도 검사한다.
- 서버 테스트 583개 통과. 테스트 개수는 이전 dev/V5 브랜치와 코드 범위가 달라 직접 비교하지 않는다. 서버 Ruff와 포맷 검사를 실행한다.
- 실제 로컬 임베딩 검색 6개 입력에서 의도한 예시의 상위 3개 포함은 5/6이었다. 전화번호 충돌 사례의 query가 실제 대상을 충분히 담지 못해 MATCH_RULES 7개의 검색 설명을 구체화한 후 같은 입력에서 6/6이었다. [수정 전](evaluations/query-rebuild-selection-before.json)과 [수정 후](evaluations/query-rebuild-selection-after.json)를 함께 보존한다. 같은 입력을 보며 수정한 소규모 검색 점검이며 독립 검증이 아니다.
- **이번 재구성에서 생성 모델 호출과 PUPA CSV 성능 재측정은 하지 않았다.** 새 검색 표현의 유효성 및 각 단계의 고정/동적 생성 품질은 새 기준선부터 확인해야 한다.

재실행:

```powershell
Set-Location server
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m qa.inspect_prompt_selection `
  --dataset qa/query_selection_cases.jsonl `
  --out qa/results/query-selection-new.json
```

공유 선택기·예시 추가는 기존 생성 호출 앞에 붙는다. 임베딩 검색이 추가될 뿐, 예시를 붙인다는 이유로 원래 비LLM 작업을 생성 LLM으로 바꾸지 않는다. 어떤 단계에 동적 예시를 계속 쓸지는 역할 설명만으로 결정할 수 없으며, 해당 단계의 실제 지표와 오류를 비교해서 결정한다.
