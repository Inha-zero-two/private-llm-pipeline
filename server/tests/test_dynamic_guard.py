"""동적 누출 검사가 입력 인덱스를 개인정보 ID로 정확히 바꾼다."""

from unittest.mock import Mock

from app.data.dynamic_prompt_chooser import DynamicPromptChooser
from app.models.enums import PromptIdx
from app.pipeline.leak_guard import LeakGuard
from app.privacy.pd_detector import PDItem


def test_guard_selects_using_both_forbidden_values_and_request(
    dynamic_chooser: DynamicPromptChooser,
) -> None:
    runner = Mock()
    runner.request.return_value = ([0], True, 1, 1, "stop")
    table = [
        PDItem(pd_id=11, text="김하늘", category=0, allowed=True),
        PDItem(pd_id=91, text="인하대", category=2),
    ]
    result = LeakGuard(runner, dynamic_chooser, dynamic_top_n=2).detect(
        7, "Inha University 학생의 지원동기", table, 3
    )
    assert not result.passed and result.hits == [91]
    request = runner.request.call_args
    dynamic_chooser.build_prompt.assert_called_once_with(
        PromptIdx.GUARD, request.args[1], 2, run_id=7
    )
    assert "[Forbidden List]\n0. 인하대" in request.args[1]
    assert "김하늘" not in request.args[1]
    assert "+dyn:" in request.kwargs["prompt_version"]


def test_guard_without_forbidden_items_skips_selection(
    dynamic_chooser: DynamicPromptChooser,
) -> None:
    runner = Mock()
    assert LeakGuard(runner, dynamic_chooser).detect(7, "일반 요청", []).passed
    runner.request.assert_not_called()
    dynamic_chooser.build_prompt.assert_not_called()
