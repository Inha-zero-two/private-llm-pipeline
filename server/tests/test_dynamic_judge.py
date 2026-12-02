"""동적 판단에도 need 인덱스 재시도와 동의 대상 필터링을 유지한다."""

from unittest.mock import Mock

from app.data.dynamic_prompt_chooser import DynamicPromptChooser
from app.models.enums import PromptIdx
from app.models.llm_results import JudgeResult
from app.pipeline.planner import Planner


def test_judge_retries_keep_dynamic_prompt_and_current_memo(
    dynamic_chooser: DynamicPromptChooser,
) -> None:
    runner = Mock()
    runner.request.side_effect = [
        (JudgeResult(enough=False, need_idx=[99]), True, 1, 1, "stop"),
        (
            JudgeResult(
                enough=False, need_consent=True, consent_items=[108, 999], need_idx=[1]
            ),
            True,
            1,
            1,
            "stop",
        ),
    ]
    table = [{"pd_id": 108, "text": "가온전자", "category": 2, "allowed": False}]
    plan = Planner(runner, dynamic_chooser, judge_top_n=2).judge(
        "공고를 확인해 줘", "개념 설명은 확보함", table, 7, 3, ["개념", "실제 공고"]
    )
    assert plan.need == ["실제 공고"] and plan.consent_items == [108]
    assert runner.request.call_count == 2
    for call in runner.request.call_args_list:
        assert call.args[2] == PromptIdx.JUDGE
        assert "개념 설명은 확보함" in call.args[1]
        assert "1. 실제 공고" in call.args[1]
        assert "+dyn:" in call.kwargs["prompt_version"]
    assert (
        dynamic_chooser.build_prompt.call_args.args[1]
        == runner.request.call_args.args[1]
    )
    assert dynamic_chooser.build_prompt.call_args.args[2] == 2


def test_supplied_plan_skips_dynamic_selection(
    dynamic_chooser: DynamicPromptChooser,
) -> None:
    plan = Planner(dynamic_prompt_chooser=dynamic_chooser).judge(
        "질문", "메모", [], raw_plan=JudgeResult(enough=True)
    )
    assert plan.enough
    dynamic_chooser.build_prompt.assert_not_called()
