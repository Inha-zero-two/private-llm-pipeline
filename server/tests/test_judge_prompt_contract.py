"""Focused contract tests for the tuned JUDGE prompt and Planner.judge invariants."""

from __future__ import annotations

import json
import re
from unittest.mock import Mock

import pytest

from app.data.prompt_manager import PromptManager
from app.models.enums import PromptIdx
from app.models.llm_results import JudgeResult
from app.pipeline.planner import Planner
from app.runtime.local_res_parser import OutputFormatError, parser

HANGUL_RE = re.compile(r"[\uAC00-\uD7A3]")


def test_judge_prompt_is_language_neutral_and_encodes_two_question_checklist() -> None:
    prompt = PromptManager().get_prompt(PromptIdx.JUDGE)
    assert not HANGUL_RE.search(prompt), (
        "JUDGE prompt must remain language-neutral (0 Hangul)"
    )
    for required_key in ('"enough"', '"needConsent"', '"consentItems"', '"needIdx"'):
        assert required_key in prompt
    assert "RULE 0" not in prompt
    assert "Round 0" not in prompt
    assert "Round >= 1" not in prompt
    assert "RULE 1" in prompt
    assert "RULE 2" in prompt
    assert "allowed=False" in prompt
    assert "allowed=True" in prompt


def test_judge_parser_requires_all_four_fields() -> None:
    valid = json.dumps(
        {"enough": False, "needConsent": True, "consentItems": [2], "needIdx": [1]}
    )
    parsed = parser(valid, PromptIdx.JUDGE)
    assert isinstance(parsed, JudgeResult)
    assert parsed.enough is False
    assert parsed.need_consent is True
    assert parsed.consent_items == [2]
    assert parsed.need_idx == [1]

    with pytest.raises(OutputFormatError):
        parser(json.dumps({"enough": True}), PromptIdx.JUDGE)


def test_planner_judge_filters_allowed_and_denied_consent_candidates() -> None:
    runner = Mock()
    runner.request.return_value = (
        {
            "enough": False,
            "needConsent": True,
            "consentItems": [1, 2, 3, 2],
            "needIdx": [0],
        },
        True,
        10,
        5,
        "stop",
    )
    planner = Planner(runner)
    pd_table = [
        {
            "pd_id": 1,
            "text": "Allowed Org",
            "category": 2,
            "allowed": True,
            "allowed_by": "user",
        },
        {
            "pd_id": 2,
            "text": "Denied By User",
            "category": 2,
            "allowed": False,
            "allowed_by": "denied",
        },
        {
            "pd_id": 3,
            "text": "Target Org",
            "category": 2,
            "allowed": False,
            "allowed_by": "none",
        },
    ]
    plan = planner.judge(
        "Question",
        "Question: Question\nNeeds:\n- Need A\nAnswers:\nNeed:\nNeed A\nContent:\n",
        pd_table,
        run_id=1,
        chat_id=1,
        needs=["Need A"],
    )
    assert plan.enough is False
    assert plan.need_consent is True
    assert plan.consent_items == [3]
    assert plan.need == ["Need A"]
