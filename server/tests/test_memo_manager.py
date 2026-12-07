"""MemoManager의 공유 답변 그룹 압축 및 기존 압축 동작 단위 테스트."""

from __future__ import annotations

import asyncio
from unittest.mock import Mock

import pytest

from app.data.memo_manager import (
    COMPACTION_REMAINING_TOKENS,
    MemoManager,
    _shared_need_group,
)
from app.models.errors import ErrorCode, PipelineError


@pytest.fixture
def prompt_manager() -> Mock:
    """요약 프롬프트와 버전을 제공하는 모의 PromptManager."""
    pm = Mock()
    pm.get_prompt.return_value = "Summarize memo"
    pm.get_version.return_value = "v1"
    return pm


@pytest.fixture
def runner() -> Mock:
    """공백 기준 토큰 수와 요약 응답을 제어하는 모의 LocalLLMRunner."""
    mock_runner = Mock()
    mock_runner.tokenize.side_effect = str.split
    mock_runner.get_input_limit.return_value = 26_000
    mock_runner.chat_manager = None
    mock_runner.request.return_value = ("short summary", True, 10, 2, "stop")
    return mock_runner


def _words(prefix: str, count: int) -> str:
    return " ".join(f"{prefix}{i}" for i in range(count))


def _make_manager(
    runner: Mock,
    prompt_manager: Mock,
    needs: list[str],
    *,
    max_tokens: int = 26_000,
) -> MemoManager:
    manager = MemoManager(runner, prompt_manager, max_tokens=max_tokens)
    manager.start(1, "Question")
    manager.set_needs(needs)
    return manager


def test_shared_need_group_finds_transitive_component_in_order() -> None:
    """공유 답변 연결 요소는 빈 문자열을 무시하고 order 순서를 유지한다."""
    answers = {
        "n1": ["shared-a", ""],
        "n2": ["", "shared-b"],
        "n3": ["shared-a", "shared-b"],
        "n4": ["isolated"],
    }
    order = ["n2", "n1", "n4", "n3"]

    assert _shared_need_group(answers, order, "n2") == ["n2", "n1", "n3"]
    assert _shared_need_group(answers, order, "n4") == ["n4"]


def test_shared_answer_compaction_summarizes_group_together(
    runner: Mock, prompt_manager: Mock
) -> None:
    """동일한 긴 답변을 공유하는 n1, n2는 함께 요약되어야 예산을 통과한다."""
    long_answer = _words("long", 80)
    summary_1 = _words("sum_a", 15)
    summary_2 = _words("sum_b", 15)

    probe = _make_manager(runner, prompt_manager, ["n1", "n2"])
    probe.add_answer(["n1", "n2"], long_answer)
    shared_tokens = len(probe.read_all().split())

    runner.request.reset_mock()
    runner.request.side_effect = [
        (summary_1, True, 80, 15, "stop"),
        (summary_2, True, 80, 15, "stop"),
    ]
    # 공유 상태의 토큰 수와 같은 여유만 주어 1개만 요약(오히려 증가)하면 실패하고
    # 둘 다 요약해야만 임계값을 넘도록 설정한다.
    manager = _make_manager(
        runner,
        prompt_manager,
        ["n1", "n2"],
        max_tokens=COMPACTION_REMAINING_TOKENS + shared_tokens,
    )

    manager.add_answer(["n1", "n2"], long_answer)

    memo = manager._require_memo()
    assert memo.answers == {"n1": [summary_1], "n2": [summary_2]}
    assert runner.request.call_count == 2


def test_within_budget_memo_skips_summarization(
    runner: Mock, prompt_manager: Mock
) -> None:
    """여유 공간이 임계값보다 크면 요약을 호출하지 않는다."""
    manager = _make_manager(runner, prompt_manager, ["n1", "n2"])

    manager.add_answer(["n1"], "short answer")

    runner.request.assert_not_called()
    assert manager._require_memo().answers == {"n1": ["short answer"], "n2": []}


def test_single_need_compaction_stops_after_first_fit(
    runner: Mock, prompt_manager: Mock
) -> None:
    """첫 번째 need 요약만으로 예산을 충족하면 다음 need는 요약하지 않는다."""
    long_a = _words("alpha", 60)
    long_b = _words("beta", 60)

    manager = _make_manager(runner, prompt_manager, ["n1", "n2"])
    manager.add_answer(["n1"], long_a)
    manager.add_answer(["n2"], long_b)
    total_tokens = len(manager.read_all().split())

    manager._max_tokens = COMPACTION_REMAINING_TOKENS + total_tokens
    runner.request.reset_mock()
    runner.request.return_value = ("brief", True, 60, 1, "stop")

    manager.compact_answer()

    assert runner.request.call_count == 1
    assert manager._require_memo().answers == {"n1": ["brief"], "n2": [long_b]}


def test_unshrinkable_single_need_raises_compaction_failed(
    runner: Mock, prompt_manager: Mock
) -> None:
    """단일 need 요약이 크기를 줄이지 못하면 COMPACTION_FAILED를 발생시킨다."""
    answer = _words("orig", 20)
    longer_summary = _words("expanded", 30)

    probe = _make_manager(runner, prompt_manager, ["n1"])
    probe.add_answer(["n1"], answer)
    total_tokens = len(probe.read_all().split())

    runner.request.reset_mock()
    runner.request.return_value = (longer_summary, True, 20, 30, "stop")
    manager = _make_manager(
        runner,
        prompt_manager,
        ["n1"],
        max_tokens=COMPACTION_REMAINING_TOKENS + total_tokens,
    )

    with pytest.raises(PipelineError) as exc_info:
        manager.add_answer(["n1"], answer)

    assert exc_info.value.code == ErrorCode.COMPACTION_FAILED
    assert manager._require_memo().answers == {"n1": []}


def test_stopped_during_shared_group_compaction_raises_cancelled_without_mutation(
    runner: Mock, prompt_manager: Mock
) -> None:
    """공유 그룹 압축 중 stopped 응답이 오면 메모를 바꾸지 않고 CancelledError를 던진다."""
    long_answer = _words("shared", 80)

    probe = _make_manager(runner, prompt_manager, ["n1", "n2"])
    probe.add_answer(["n1"], "existing")
    probe.add_answer(["n1", "n2"], long_answer)
    total_tokens = len(probe.read_all().split())

    manager = _make_manager(
        runner,
        prompt_manager,
        ["n1", "n2"],
        max_tokens=COMPACTION_REMAINING_TOKENS + total_tokens,
    )
    manager.add_answer(["n1"], "existing")
    before_answers = {k: list(v) for k, v in manager._require_memo().answers.items()}

    runner.request.reset_mock()
    runner.request.side_effect = [
        (_words("s1", 10), True, 80, 10, "stop"),
        (None, False, 80, 0, "stopped"),
    ]

    with pytest.raises(asyncio.CancelledError):
        manager.add_answer(["n1", "n2"], long_answer)

    assert manager._require_memo().answers == before_answers
    assert runner.request.call_count == 2


def test_shared_group_partial_failure_marks_attempted_unshrinkable(
    runner: Mock, prompt_manager: Mock
) -> None:
    """공유 그룹 중 일부가 실패해 전체가 줄지 않으면 시도한 항목을 모두 unshrinkable로 표시한다."""
    long_answer = _words("shared", 80)

    probe = _make_manager(runner, prompt_manager, ["n1", "n2"])
    probe.add_answer(["n1", "n2"], long_answer)
    total_tokens = len(probe.read_all().split())

    runner.request.reset_mock()
    runner.request.side_effect = [
        (_words("s1", 10), True, 80, 10, "stop"),
        (None, False, 80, 0, "timeout"),
    ]
    manager = _make_manager(
        runner,
        prompt_manager,
        ["n1", "n2"],
        max_tokens=COMPACTION_REMAINING_TOKENS + total_tokens,
    )

    with pytest.raises(PipelineError) as exc_info:
        manager.add_answer(["n1", "n2"], long_answer)

    assert exc_info.value.code == ErrorCode.LOCAL_LLM_TIMEOUT
    assert manager._unshrinkable == {
        "n1": (long_answer,),
        "n2": (long_answer,),
    }
    assert manager._require_memo().answers == {"n1": [], "n2": []}
