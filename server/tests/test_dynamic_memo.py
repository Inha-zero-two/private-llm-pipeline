"""need별 요약 예시와 실제 프롬프트 예산을 사용하며 원문을 보존한다."""

from unittest.mock import Mock

from app.data.dynamic_prompt_chooser import DynamicPromptChooser
from app.data.memo_manager import SUMMARY_MAX_TOKENS, MemoManager
from app.data.prompt_manager import PromptManager
from app.models.enums import PromptIdx


def test_memo_summary_uses_only_current_need_and_its_answers(
    dynamic_chooser: DynamicPromptChooser,
) -> None:
    runner = Mock()
    runner.tokenize.side_effect = str.split
    runner.get_input_limit.return_value = 26_000
    runner.request.return_value = ("압축된 답변", True, 1, 1, "stop")
    manager = MemoManager(
        runner, PromptManager(), dynamic_prompt_chooser=dynamic_chooser, dynamic_top_n=2
    )
    manager.start(7, "요약에 포함되면 안 되는 질문 개인정보")
    manager.set_needs(["필요 정보", "다른 정보"])
    assert manager._summarize("필요 정보", ["첫 답변", "둘째 답변"]) == (
        "압축된 답변",
        "stop",
    )
    call = runner.request.call_args
    assert "첫 답변" in call.args[1] and "둘째 답변" in call.args[1]
    assert "질문 개인정보" not in call.args[1] and "다른 정보" not in call.args[1]
    dynamic_chooser.build_prompt.assert_called_once_with(
        PromptIdx.MEMO_SUMMARY, call.args[1], 2, run_id=7
    )
    runner.get_input_limit.assert_called_with(
        call.kwargs["system_prompt"], max_tokens=SUMMARY_MAX_TOKENS
    )
    assert call.kwargs["use_context"] is False
    assert "+dyn:" in call.kwargs["prompt_version"]
    runner.get_input_limit.return_value = 1
    runner.request.reset_mock()
    assert manager._summarize("필요 정보", ["긴 원문 내용"]) == (None, "context_full")
    runner.request.assert_not_called()
