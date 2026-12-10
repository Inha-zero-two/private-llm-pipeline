"""Tests for LeakGuard deterministic pre-filter, chunking, input formatting, and DETECT parser repair."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from app.models.enums import PromptIdx
from app.pipeline.leak_guard import LeakGuard
from app.runtime.local_res_parser import OutputFormatError, parser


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


def test_deterministic_match_avoids_subword_false_positives_and_all_hit_skips_llm() -> (
    None
):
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
        {
            "pd_id": 100 + i,
            "text": f"EntityUnmatched{i}",
            "category": 2,
            "allowed": False,
        }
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
    assert (
        rendered
        == "[Forbidden List]\n0. Heliodor Pharma\n\n[Request]\nCheck this request"
    )


def test_detect_parser_repairs_stray_quote_after_category_int_but_keeps_strict_types() -> (
    None
):
    malformed = '{"items": [{"text": "김수현", "category": 0"}, {"text": "인천 부평구", "category": 2"}]}'
    parsed = parser(malformed, PromptIdx.DETECT)
    assert len(parsed) == 2
    assert parsed[0].text == "김수현" and parsed[0].category == 0
    assert parsed[1].text == "인천 부평구" and parsed[1].category == 2

    invalid_str_cat = '{"items": [{"text": "김수현", "category": "0"}]}'
    with pytest.raises(OutputFormatError):
        parser(invalid_str_cat, PromptIdx.DETECT)


def test_ambiguous_two_syllable_hangul_name_uses_particle_gate() -> None:
    table = [{"pd_id": 20, "text": "하나", "category": 0, "allowed": False}]

    defer_runner = Mock()
    defer_runner.request.return_value = ([], True, 10, 5, "stop")
    defer_guard = LeakGuard(defer_runner)
    deferred = defer_guard.detect(1, "하나의 예시로 퀵 정렬을 설명해 줘.", table)
    assert deferred.passed is True
    assert deferred.hits == []
    assert defer_runner.request.call_count == 1
    assert "0. 하나" in defer_runner.request.call_args.args[1]

    hit_runner = Mock()
    hit_guard = LeakGuard(hit_runner)
    caught = hit_guard.detect(1, "하나에게 보낼 편지", table)
    assert caught.passed is False
    assert caught.hits == [20]
    hit_runner.request.assert_not_called()


def test_digit_separator_match_avoids_alnum_prefix_and_hangul_interleaving() -> None:
    alnum_table = [{"pd_id": 30, "text": "AB1234567", "category": 0, "allowed": False}]

    defer_runner = Mock()
    defer_runner.request.return_value = ([], True, 10, 5, "stop")
    defer_guard = LeakGuard(defer_runner)
    deferred = defer_guard.detect(1, "CD1234567의 사양을 설명해 줘.", alnum_table)
    assert deferred.passed is True
    assert defer_runner.request.call_count == 1
    assert "0. AB1234567" in defer_runner.request.call_args.args[1]

    hit_runner = Mock()
    hit_guard = LeakGuard(hit_runner)
    caught = hit_guard.detect(1, "AB1234567의 사양", alnum_table)
    assert caught.passed is False
    assert caught.hits == [30]
    hit_runner.request.assert_not_called()

    phone_table = [
        {"pd_id": 31, "text": "010-1234-5678", "category": 0, "allowed": False}
    ]
    phone_runner = Mock()
    phone_runner.request.return_value = ([], True, 10, 5, "stop")
    phone_guard = LeakGuard(phone_runner)
    non_phone = phone_guard.detect(1, "010명 1234팀 5678번", phone_table)
    assert non_phone.passed is True
    assert phone_runner.request.call_count == 1

    compact_runner = Mock()
    compact_guard = LeakGuard(compact_runner)
    compact_hit = compact_guard.detect(1, "연락처는 01012345678입니다.", phone_table)
    assert compact_hit.passed is False
    assert compact_hit.hits == [31]
    compact_runner.request.assert_not_called()


def test_parser_strips_fenced_json_whitespace_before_period_repair() -> None:
    fenced = '```json\n  {"needs": ["Topic"]}. \n```'
    assert parser(fenced, PromptIdx.NEEDS) == ["Topic"]

    prose_wrapped = 'Here is the result:\n```json\n{"needs": ["Topic"]}\n```'
    with pytest.raises(OutputFormatError):
        parser(prose_wrapped, PromptIdx.NEEDS)


@pytest.mark.parametrize(
    "runner_return",
    [
        (None, False, 10, 5, "parse_failed"),
        (None, False, 10, 5, "length_failed"),
        ("not-a-list", True, 10, 5, "stop"),
        ([99], True, 10, 5, "stop"),
    ],
)
def test_guard_format_or_index_failure_returns_unpassed_without_hits(
    runner_return: tuple[object, ...],
) -> None:
    runner = Mock()
    runner.request.return_value = runner_return
    guard = LeakGuard(runner)
    table = [{"pd_id": 1, "text": "UnmatchedSecret", "category": 2, "allowed": False}]
    res = guard.detect(1, "Clean request.", table)
    assert res.passed is False
    assert res.hits == []


def test_chunk2_format_failure_is_not_masked_by_chunk1_hits() -> None:
    runner = Mock()
    runner.request.side_effect = [
        ([0], True, 10, 5, "stop"),
        (None, False, 10, 5, "parse_failed"),
    ]
    guard = LeakGuard(runner)
    table = [
        {
            "pd_id": 100 + i,
            "text": f"EntityUnmatched{i}",
            "category": 2,
            "allowed": False,
        }
        for i in range(10)
    ]
    res = guard.detect(1, "Clean generic summary request.", table)
    assert res.passed is False
    assert res.hits == []
    assert runner.request.call_count == 2
