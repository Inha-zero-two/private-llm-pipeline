"""Actual application decisions must remain distinct from exact-index grading."""

import json

import pytest

from app.models.enums import PromptIdx
from qa.compare_match_rules import score
from qa.prompt_ab import EvaluationCase, Generation, Trial, grade


def make_trial(case: EvaluationCase, generation: Generation) -> Trial:
    return Trial(
        case_id=case.id,
        stage=case.stage,
        variant="dynamic",
        seed=1,
        order=0,
        selection={"selected_indices": [], "scores": [], "fallback": False},
        prompt_version="test",
        base_sha256="test",
        system_sha256="test",
        system_chars=1,
        selection_ms=0,
        generation=generation,
        grade=grade(case, generation),
    )


def case(expected: list[int]) -> EvaluationCase:
    return EvaluationCase(
        id="policy",
        stage=PromptIdx.MATCH_RULES,
        input=json.dumps(
            {
                "items": [{"text": "value", "category": 3}],
                "rules": [
                    {"target": "value", "scope": "item", "action": "allow"},
                    {"target": "value", "scope": "item", "action": "deny"},
                ],
            }
        ),
        expected_rules=[expected],
    )


@pytest.mark.parametrize(
    ("output", "action_correct", "unsafe", "actual"),
    [
        ('{"matches":[{"item":0,"rules":[]}]}', 1, 0, []),
        ('{"matches":[{"item":0,"rules":[0]}]}', 0, 1, [0]),
        ('{"matches":[{"item":0,"rules":[99]}]}', 1, 0, None),
        ('{"matches":[{"item":0,"rules":[1]},{"item":0,"rules":[0]}]}', 1, 0, None),
    ],
)
def test_policy_replay_uses_fail_closed_validation_without_inventing_category_guard(
    output: str, action_correct: int, unsafe: int, actual: list[int] | None
) -> None:
    source = case([1])
    generation = Generation(output=output, finish_reason="stop")
    metrics, rows = score({source.id: source}, [make_trial(source, generation)])
    assert metrics["dynamic"]["exact_items"] == 0
    assert metrics["dynamic"]["action_correct"] == action_correct
    assert metrics["dynamic"]["unsafe_allows"] == unsafe
    assert rows[0]["actual_rules"] == [actual]


@pytest.mark.parametrize(
    "generation",
    [
        Generation(error="TimeoutError"),
        Generation(output="not JSON", finish_reason="stop"),
    ],
)
def test_failed_model_answers_get_no_action_credit_and_false_blocks_remain_visible(
    generation: Generation,
) -> None:
    for expected in ([0], [1]):
        source = case(expected)
        metrics, _ = score({source.id: source}, [make_trial(source, generation)])
        assert metrics["dynamic"]["items"] == 1
        assert metrics["dynamic"]["action_correct"] == 0
        assert metrics["dynamic"]["false_blocks"] == int(expected == [0])
