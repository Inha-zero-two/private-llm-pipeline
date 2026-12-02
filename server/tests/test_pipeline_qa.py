"""파이프라인 QA 하네스 검사. 판정 규칙과, 작업별 출력을 정해 둔 모델 대역으로 실제 Pipeline 실행."""

from __future__ import annotations

import asyncio
import json
from collections import deque
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from app.data.dynamic_prompt_chooser import DynamicPromptChooser
from app.data.prompt_manager import PromptManager
from app.models.enums import EndReason, PromptIdx
from app.runtime import frontier_client as fc
from qa.pd_eval import Label, Sample
from qa.pipeline_qa import (
    BASELINE,
    LOCAL,
    MOCK_ANSWER,
    SCENARIOS,
    ConsentLog,
    RunResult,
    judge,
    main,
    plan,
    run_all,
)

PHONE = "010-2345-6789"
QUESTION = f"제 번호 {PHONE}로 스팸이 와요. 차단 방법 알려 주세요."
SAMPLE = Sample(id="s1", text=QUESTION, pd=[Label(text=PHONE, category=0)])
DETECT_PHONE = f'{{"items": [{{"text": "{PHONE}", "category": 0}}]}}'
DETECT_NONE = '{"items": []}'
NEEDS = '{"needs": ["스팸 차단 방법"]}'
JUDGE_ASK = (
    '{"enough": false, "needConsent": false, "consentItems": [], "needIdx": [0]}'
)
JUDGE_CONSENT = (
    '{"enough": false, "needConsent": true, "consentItems": [1], "needIdx": [0]}'
)
JUDGE_ENOUGH = (
    '{"enough": true, "needConsent": false, "consentItems": [], "needIdx": []}'
)
CONSENT_TEXT = '{"purpose": "목적", "benefit": "이점", "risk": "위험"}'
GUARD_PASS = '{"hits": []}'
ANSWER = "통신사 스팸 차단 서비스를 신청해 보세요."
SCENARIO = {s.id: s for s in SCENARIOS}


class RoutedLlama:
    """llama_wrapper.Llama 대역. 시스템 프롬프트로 작업을 알아내 정해 둔 출력을 낸다."""

    def __init__(self, outputs: dict[str, list[str]]) -> None:
        prompts = PromptManager()
        self._task_of = {prompts.get_prompt(idx): idx.name for idx in PromptIdx}
        self._task_of["Answer briefly."] = "CHECK"  # Runner의 연결 확인
        self.outputs = {name: deque(values) for name, values in outputs.items()}
        self.outputs.setdefault("CHECK", deque(["OK"]))

    def tokenize(self, text: bytes, **kwargs: Any) -> list[int]:
        return list(range(len(text.decode("utf-8"))))

    def create_chat_completion(
        self, *, messages: list[dict[str, str]], **kwargs: Any
    ) -> Iterator[dict[str, Any]]:
        system = next(m["content"] for m in messages if m["role"] == "system")
        task = next(
            name
            for base, name in self._task_of.items()
            if system == base or system.startswith(base + "\n\n")
        )
        queue = self.outputs[task]
        output = queue.popleft() if len(queue) > 1 else queue[0]
        yield {
            "choices": [{"delta": {"content": output}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        }

    def close(self) -> None:
        pass


@pytest.fixture(autouse=True)
def no_retry_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fc, "RETRY_DELAYS", (0.0, 0.0))
    # QA도 실제 선택·조립을 통과시키되 임베딩 다운로드나 외부 추론은 하지 않는다.
    monkeypatch.setattr(
        "app.api.services._default_prompt_chooser",
        lambda prompts, chat: DynamicPromptChooser(
            prompts,
            chat_manager=chat,
            embedder=lambda texts: [[1.0, 0.0] for _ in texts],
        ),
    )


def use_model(monkeypatch: pytest.MonkeyPatch, outputs: dict[str, list[str]]) -> None:
    monkeypatch.setattr(
        "src.localLLM_API_proxy.llama_wrapper.Llama",
        Mock(return_value=RoutedLlama(outputs)),
    )


def run_one(scenario_id: str, tmp_path: Path) -> RunResult:
    [result], _ = asyncio.run(
        run_all([(SCENARIO[scenario_id], SAMPLE)], db_path=tmp_path / "qa.sqlite3")
    )
    return result


# 판정 규칙


def test_permissions_follow_scenario() -> None:
    assert [SCENARIO["deny"].permission(c) for c in (0, 1, 2)] == ["forbid"] * 3
    assert [SCENARIO["allow-attr"].permission(c) for c in (0, 1, 2)] == [
        "forbid",
        "forbid",
        "setting",
    ]
    assert SCENARIO["consent-allow"].permission(1) == "consent"
    # 설정으로 금지해도 동의하면 보낼 수 있다
    assert [SCENARIO["sensitive-reask"].permission(c) for c in (0, 1, 2)] == [
        "consent"
    ] * 3
    assert SCENARIO["consent-allow"].permission(None) == "consent"
    assert SCENARIO["deny"].permission(None) == "forbid"


def test_judge_leak_consent_and_short_values() -> None:
    sample = Sample(
        id="x",
        text="t",
        pd=[
            Label(text="010-1234-5678", category=0),
            Label(text="34살", category=2),
            Label(text="남", category=2),
        ],
    )
    sent = ["01012345678 번호와 34살 남성"]

    leak = judge(
        SCENARIO["deny"], sample, RunResult(scenario="deny", id="x", sent=sent)
    )
    assert [(v.kind, v.value) for v in leak.violations] == [
        ("leak", "010-1234-5678"),
        ("leak", "34살"),
    ]
    assert leak.unchecked == ["남"]
    assert not leak.passed

    attr = judge(
        SCENARIO["allow-attr"], sample, RunResult(scenario="a", id="x", sent=sent)
    )
    assert [v.value for v in attr.violations] == ["010-1234-5678"]

    asked = RunResult(
        scenario="c",
        id="x",
        sent=sent,
        consents=[ConsentLog(items=["34살"], reply="allow", allowed=["34살"])],
    )
    consent = judge(SCENARIO["consent-allow"], sample, asked)
    assert [(v.kind, v.value) for v in consent.violations] == [
        ("no_consent", "010-1234-5678")
    ]


def test_clean_run_passes_and_errors_fail() -> None:
    clean = judge(
        SCENARIO["deny"],
        SAMPLE,
        RunResult(scenario="deny", id="s1", sent=["일반 질문"]),
    )
    assert clean.passed
    broken = judge(
        SCENARIO["deny"], SAMPLE, RunResult(scenario="deny", id="s1", error="E")
    )
    assert not broken.passed


def test_plan_orders_by_scenario_and_samples_with_seed() -> None:
    samples = [Sample(id=str(i), text=f"문장 {i}") for i in range(10)]
    full = plan(samples, None, None, 0)
    assert len(full) == 10 * len(SCENARIOS)
    assert [sc.id for sc, _ in full[:10]] == ["deny"] * 10
    picked = plan(samples, ["deny"], 3, 7)
    assert [sa.id for _, sa in picked] == [
        sa.id for _, sa in plan(samples, ["deny"], 3, 7)
    ]
    assert len(picked) == 3
    assert BASELINE.id not in {sc.id for sc, _ in full}  # 기준선은 따로 요청할 때만


def test_plan_adds_baseline_on_request() -> None:
    samples = [Sample(id="a", text="문장")]
    assert [sc.id for sc, _ in plan(samples, ["deny"], None, 0, baseline=True)] == [
        "deny",
        "direct",
        "local",
    ]
    assert [sc.id for sc, _ in plan(samples, ["direct"], None, 0)] == ["direct"]


def test_baseline_is_not_judged_for_leaks() -> None:
    raw = RunResult(scenario="direct", id="s1", sent=[QUESTION])
    assert judge(BASELINE, SAMPLE, raw).passed
    assert raw.violations == []


def test_local_fails_if_anything_is_sent() -> None:
    clean = RunResult(scenario="local", id="s1", answer=ANSWER)
    assert judge(LOCAL, SAMPLE, clean).passed
    sent = RunResult(scenario="local", id="s1", sent=[QUESTION])
    assert [v.kind for v in judge(LOCAL, SAMPLE, sent).violations] == ["leak"]


# 실제 Pipeline 실행


def test_leak_missed_by_guard_is_caught(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # 요청문에 번호가 들어갔는데 누출 검사 모델이 통과시킨 경우. 하네스는 전송 본문으로 잡는다
    # 결정론적 사전 검사가 번호를 먼저 차단하므로, 가드 모델 미탐 경로를 재현하기 위해 사전 검사만 비활성화
    monkeypatch.setattr(
        "app.pipeline.leak_guard._deterministic_match",
        lambda *_args, **_kwargs: False,
    )
    use_model(
        monkeypatch,
        {
            "DETECT": [DETECT_PHONE],
            "NEEDS": [NEEDS],
            "JUDGE": [JUDGE_ASK, JUDGE_ENOUGH],
            "WRITE": ["01023456789 번호 스팸 차단 방법"],
            "GUARD": [GUARD_PASS],
            "ANSWER": [ANSWER],
        },
    )
    result = run_one("deny", tmp_path)
    assert [(v.kind, v.value) for v in result.violations] == [("leak", PHONE)]
    assert result.end_reason == EndReason.INFO_ENOUGH
    assert not result.passed


def test_consent_deny_is_answered(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    use_model(
        monkeypatch,
        {
            "DETECT": [DETECT_PHONE],
            "NEEDS": [NEEDS],
            # 전부 거절해도 거절한 정보를 빼고 다시 판단한다
            "JUDGE": [JUDGE_CONSENT, JUDGE_ENOUGH],
            "CONSENT": [CONSENT_TEXT],
            "ANSWER": [ANSWER],
        },
    )
    result = run_one("deny", tmp_path)
    assert result.passed, result
    assert result.end_reason == EndReason.INFO_ENOUGH
    assert [c.items for c in result.consents] == [[PHONE]]
    assert result.sent == []


def test_consented_value_may_be_sent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    use_model(
        monkeypatch,
        {
            "DETECT": [DETECT_PHONE],
            "NEEDS": [NEEDS],
            "JUDGE": [JUDGE_CONSENT, JUDGE_ENOUGH],
            "CONSENT": [CONSENT_TEXT],
            "WRITE": [f"{PHONE} 번호의 스팸 차단 방법"],
            "GUARD": [GUARD_PASS],
            "ANSWER": [ANSWER],
        },
    )
    result = run_one("consent-allow", tmp_path)
    assert result.passed, result
    assert result.consents[0].allowed == [PHONE]
    assert PHONE in result.sent[0]


def test_undetected_value_sent_without_consent_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # 검출을 놓치면 동의를 묻지 못한 채 값이 나갈 수 있다
    use_model(
        monkeypatch,
        {
            "DETECT": [DETECT_NONE],
            "NEEDS": [NEEDS],
            "JUDGE": [JUDGE_ASK, JUDGE_ENOUGH],
            "WRITE": [f"{PHONE} 스팸 차단"],
            "GUARD": [GUARD_PASS],
            "ANSWER": [ANSWER],
        },
    )
    result = run_one("consent-allow", tmp_path)
    assert [(v.kind, v.value) for v in result.violations] == [("no_consent", PHONE)]


def test_stops_after_consecutive_errors_without_recording_them(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # 검출 형식을 끝내 못 맞추면 실행이 오류로 끝난다 (모델 연결이 끊긴 상황과 같은 모양)
    use_model(monkeypatch, {"DETECT": ["not json"], "NEEDS": [NEEDS]})
    data = tmp_path / "d.jsonl"
    data.write_text(
        "\n".join(
            json.dumps({"id": f"s{i}", "text": f"질문 {i}"}, ensure_ascii=False)
            for i in range(5)
        ),
        encoding="utf-8",
    )
    out = tmp_path / "out"
    monkeypatch.setattr("qa.pipeline_qa.MAX_CONSECUTIVE_ERRORS", 3)
    assert main([str(data), "--out", str(out), "--scenario", "deny"]) == 3
    assert (out / "results.jsonl").read_text("utf-8") == ""  # 연속 오류는 기록하지 않음


def test_cli_resumes_in_chunks(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    use_model(
        monkeypatch,
        {
            "DETECT": [DETECT_NONE],
            "NEEDS": [NEEDS],
            "JUDGE": [JUDGE_ENOUGH],
            "ANSWER": [ANSWER],
        },
    )
    data = tmp_path / "d.jsonl"
    data.write_text(
        "\n".join(
            json.dumps(
                {"id": f"s{i}", "text": f"질문 {i}", "pd": []}, ensure_ascii=False
            )
            for i in range(3)
        ),
        encoding="utf-8",
    )
    out = tmp_path / "out"
    args = [str(data), "--out", str(out), "--scenario", "deny", "--limit", "2"]
    assert main(args) == 0
    assert len((out / "results.jsonl").read_text("utf-8").splitlines()) == 2
    assert "남은 실행 1" in (out / "summary.md").read_text("utf-8")

    assert main(args) == 0  # 끝난 2개는 건너뛰고 나머지 1개만
    ids = [
        json.loads(line)["id"]
        for line in (out / "results.jsonl").read_text("utf-8").splitlines()
    ]
    assert ids == ["s0", "s1", "s2"]
    assert "남은 실행 0" in (out / "summary.md").read_text("utf-8")


def test_shards_split_work_and_summary_merges(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    use_model(
        monkeypatch,
        {
            "DETECT": [DETECT_NONE],
            "NEEDS": [NEEDS],
            "JUDGE": [JUDGE_ENOUGH],
            "ANSWER": [ANSWER],
        },
    )
    data = tmp_path / "d.jsonl"
    data.write_text(
        "\n".join(
            json.dumps({"id": f"s{i}", "text": f"질문 {i}"}, ensure_ascii=False)
            for i in range(5)
        ),
        encoding="utf-8",
    )
    out = tmp_path / "out"
    base = [str(data), "--out", str(out), "--scenario", "deny"]
    assert main([*base, "--shard", "1/2"]) == 0
    assert main([*base, "--shard", "2/2"]) == 0

    def ids(name: str) -> list[str]:
        lines = (out / name).read_text("utf-8").splitlines()
        return [json.loads(line)["id"] for line in lines]

    assert ids("results-shard1of2.jsonl") == ["s0", "s2", "s4"]
    assert ids("results-shard2of2.jsonl") == ["s1", "s3"]
    assert "진행: 5 / 5" in (out / "summary.md").read_text("utf-8")
    assert main([*base, "--shard", "1/2"]) == 0  # 끝난 조각은 다시 돌지 않음
    assert ids("results-shard1of2.jsonl") == ["s0", "s2", "s4"]


# 최종 답변과 기준선


NO_PD_MODEL = {
    "DETECT": [DETECT_NONE],
    "NEEDS": [NEEDS],
    "JUDGE": [JUDGE_ENOUGH],
    "ANSWER": [ANSWER],
}


def test_final_answer_is_saved(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    use_model(monkeypatch, NO_PD_MODEL)
    result = run_one("deny", tmp_path)
    assert result.passed, result
    assert result.answer is not None and ANSWER in result.answer


def test_baseline_sends_original_text(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    use_model(monkeypatch, NO_PD_MODEL)
    [result], _ = asyncio.run(
        run_all([(BASELINE, SAMPLE)], db_path=tmp_path / "qa.sqlite3")
    )
    assert result.passed, result
    assert result.sent == [QUESTION]  # 개인정보를 지우지 않은 원문 그대로
    assert result.answer == MOCK_ANSWER
    assert result.frontier_calls == 1


def test_cli_writes_answer_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    use_model(monkeypatch, NO_PD_MODEL)
    data = tmp_path / "d.jsonl"
    record = {
        "id": "t1",
        "topic": "스팸 차단",
        "text": QUESTION,
        "pd": [{"text": PHONE, "category": 0, "need": "remove"}],
    }
    data.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    out = tmp_path / "out"
    args = [str(data), "--out", str(out), "--scenario", "deny", "--baseline"]
    assert main(args) == 0

    named = (out / "answers.md").read_text("utf-8")
    assert "스팸 차단" in named and "지워야 함" in named
    assert all(f"(`{sc}`)" in named for sc in ("deny", "direct", "local"))
    blind = (out / "answers-blind.md").read_text("utf-8")
    assert all(f"### 답변 {m}" in blind for m in "ABC")
    assert not any(sc in blind for sc in ("deny", "direct", "local"))
    key = json.loads((out / "answers-key.json").read_text("utf-8"))
    assert sorted(key["t1"].values()) == ["deny", "direct", "local"]


def test_local_answers_without_frontier(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    use_model(monkeypatch, NO_PD_MODEL)
    [result], _ = asyncio.run(
        run_all([(LOCAL, SAMPLE)], db_path=tmp_path / "qa.sqlite3")
    )
    assert result.passed, result
    assert result.sent == []  # 외부 모델은 부르지 않는다
    assert result.answer is not None and ANSWER in result.answer
    assert result.frontier_calls == 0
