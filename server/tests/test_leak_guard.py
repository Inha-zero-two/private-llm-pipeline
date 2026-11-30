"""Tests for LeakGuard deterministic pre-filter, chunking, input formatting, and DETECT parser repair."""

from __future__ import annotations

from unittest.mock import Mock

from app.models.enums import PromptIdx
from app.pipeline.leak_guard import LeakGuard
from app.runtime.local_res_parser import OutputFormatError, parser
import pytest


def test_deterministic_prefilter_catches_cjk_boundaries_and_digits() -> None:
    runner = Mock()
    runner.request.return_value = ([], True, 10, 5, "stop")
    guard = LeakGuard(runner)
    table = [
        {"pd_id": 1, "text": "당뇨", "category": 1, "allowed": False},
        {"pd_id": 2, "text": "Elle", "category": 0, "allowed": False},
        {"pd_id": 3, "text": "Mark", "category": 0, "allowed": False},
        {"pd_id": 4, "text": "PR", "category": 2, "allowed": False},
        {"pd_id": 5, "text": "BX", "category": 2, "allowed": False},
        {"pd_id": 6, "text": "010-1234-5678", "category": 0, "allowed": False},
        {"pd_id": 7, "text": "AllowedOrg", "category": 2, "allowed": True},
    ]
    req = (
        "당뇨 전단계 식단과 marketing project PR team 안내. "
        "Note BX team and contact 010 1234 5678 for AllowedOrg."
    )
    res = guard.detect(1, req, table)
    assert res.passed is False
    assert res.hits == [1, 4, 5, 6]
    # Only non-deterministic remaining items (Elle, Mark) go to LLM without [<kind>] brackets.
    assert runner.request.call_count == 1
    sent_input = runner.request.call_args.args[1]
    assert "0. Elle" in sent_input
    assert "1. Mark" in sent_input
    assert "[identifier]" not in sent_input
    assert "[attribute]" not in sent_input


def test_deterministic_match_avoids_subword_false_positives_and_all_hit_skips_llm() -> None:
    runner = Mock()
    guard = LeakGuard(runner)
    table = [
        {"pd_id": 10, "text": "당뇨", "category": 1, "allowed": False},
        {"pd_id": 11, "text": "Elle", "category": 0, "allowed": False},
    ]
    res = guard.detect(1, "당뇨 관리와 Elle 담당자 확인", table)
    assert res.passed is False
    assert res.hits == [10, 11]
    runner.request.assert_not_called()


def test_chunked_guard_splits_long_lists_and_remaps_ids() -> None:
    runner = Mock()
    runner.request.side_effect = [
        ([1, 7], True, 10, 5, "stop"),
        ([2], True, 10, 5, "stop"),
    ]
    guard = LeakGuard(runner)
    table = [
        {"pd_id": 100 + i, "text": f"EntityUnmatched{i}", "category": 2, "allowed": False}
        for i in range(12)
    ]
    res = guard.detect(1, "Clean generic summary request.", table)
    assert res.passed is False
    assert res.hits == [101, 107, 110]
    assert runner.request.call_count == 2
    chunk1 = runner.request.call_args_list[0].args[1]
    chunk2 = runner.request.call_args_list[1].args[1]
    assert "0. EntityUnmatched0" in chunk1 and "7. EntityUnmatched7" in chunk1
    assert "8. EntityUnmatched8" not in chunk1
    assert "0. EntityUnmatched8" in chunk2 and "3. EntityUnmatched11" in chunk2


def test_build_guard_input_strips_kind_brackets() -> None:
    guard = LeakGuard(Mock())
    from app.privacy.pd_detector import PDItem

    rendered = guard.build_guard_input(
        "Check this request",
        [PDItem(pd_id=1, text="Heliodor Pharma", category=2, allowed=False)],
    )
    assert rendered == "[Forbidden List]\n0. Heliodor Pharma\n\n[Request]\nCheck this request"


def test_detect_parser_repairs_stray_quote_after_category_int_but_keeps_strict_types() -> None:
    malformed = '{"items": [{"text": "김수현", "category": 0"}, {"text": "인천 부평구", "category": 2"}]}'
    parsed = parser(malformed, PromptIdx.DETECT)
    assert len(parsed) == 2
    assert parsed[0].text == "김수현" and parsed[0].category == 0
    assert parsed[1].text == "인천 부평구" and parsed[1].category == 2

    invalid_str_cat = '{"items": [{"text": "김수현", "category": "0"}]}'
    with pytest.raises(OutputFormatError):
        parser(invalid_str_cat, PromptIdx.DETECT)
