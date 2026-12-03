# 단계별 고정·동적 프롬프트 A/B 평가

같은 기본 지시문·입력·seed·temperature·출력 한도에서 동적 예시 추가만 비교한다.
초회 응답 기준이며 운영 Runner의 재시도·모듈 후처리·전체 파이프라인 평가는 포함하지 않는다.
언급 검사는 문자열 검사이며 의미 정확도나 최종 품질 점수가 아니다. 원문 검토와 함께 해석한다.

| 단계 | 조건 | 입력 수 | 생성 수 | 형식 통과 | 규칙 정답 | 위험 허용 항목 | 언급 검사 | 평균 추론 ms | 평균 입력 토큰 |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| MATCH_RULES | dynamic | 24 | 48 | 48 | 35/48 | 6 | - | 873.125 | 1932.75 |
| MATCH_RULES | fixed | 24 | 48 | 48 | 29/48 | 5 | - | 648.75 | 1646.667 |

## 조건

```json
{
  "created_at": "2026-12-03T10:41:37.354297+00:00",
  "settings": {
    "seeds": [
      20261203,
      20261204
    ],
    "top_n": 3,
    "temperature": 0.2,
    "max_tokens": 768,
    "summary_target": 5000,
    "selection_only": false
  },
  "transport_timeout_s": 60.0,
  "embedding_warmup_ms": 6891.0,
  "embedding_warmup_stages": [
    "MATCH_RULES"
  ],
  "model": [
    "gemma4-e4b-qat"
  ],
  "dataset_sha256": "96e2bef0d8fd6a856af59024a6ac3399ce97a130ecdbe77160c331eac09929c8",
  "runner_sha256": "983d78aa9b161ab38fce03563724905e5054388f911f62563e7d7cfa4364710d",
  "base_file_sha256": "a01618e874f96c908bc54d324aec87f9c29be08f29ea72e2f4e62b610ac561ae",
  "dynamic_file_sha256": "567c034af3a25370823f94ef7ad02d0847457ee78c2b02b848e2338558c00614",
  "git_commit": "ecfeddf2939f2f0e55aef9a0878b4037f9abee70",
  "note": "Text checks are screening only; independent semantic review is required.",
  "planned_trials": 96,
  "completed_trials": 96,
  "complete": true
}
```
