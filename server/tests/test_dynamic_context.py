"""대화 압축의 동적 예시, 목표 토큰 치환 및 실패 시 원문 보존."""

from unittest.mock import Mock

import pytest

from app.data.dynamic_prompt_chooser import DynamicPromptChooser
from app.data.prompt_manager import PromptManager
from app.models.enums import PromptIdx
from app.models.errors import ErrorCode, PipelineError
from app.runtime.context_manager import ContextManager


def test_registered_context_base_is_exactly_the_pr75_inline_prompt() -> None:
    runner = Mock(chat_manager=None)
    runner.get_input_limit.return_value = 30_000
    manager = ContextManager(runner, 1)
    template = PromptManager().get_prompt(PromptIdx.CONTEXT_SUMMARY)
    assert template.replace("{target_tokens}", "5000") == manager._system_prompt


def test_context_summary_uses_history_examples_and_requested_token_target(
    dynamic_chooser: DynamicPromptChooser,
) -> None:
    runner = Mock(chat_manager=None)
    runner.get_input_limit.return_value = 20_000
    runner.tokenize.side_effect = str.split
    runner.manual_request.return_value = ("보존된 대화", True, 1, 1, "stop")
    manager = ContextManager(
        runner, 3, dynamic_prompt_chooser=dynamic_chooser, dynamic_top_n=2
    )
    assert (
        manager._compact_text("user: 주당 네 시간만 가능해", run_id=7, target=300)
        == "보존된 대화"
    )
    dynamic_chooser.build_prompt.assert_called_once_with(
        PromptIdx.CONTEXT_SUMMARY, "user: 주당 네 시간만 가능해", 2, run_id=7
    )
    call = runner.manual_request.call_args
    assert (
        "at most 300 tokens" in call.args[1] and "{target_tokens}" not in call.args[1]
    )
    assert call.kwargs["interruptible"] is False and call.kwargs["log_call"] is False
    assert "+dyn:" in call.kwargs["prompt_version"]
    context_id = manager.new_id()
    manager.append(context_id, "원문 대화", run_id=7)
    runner.get_input_limit.return_value = 1
    runner.manual_request.reset_mock()
    with pytest.raises(PipelineError) as caught:
        manager.compact_context(context_id, run_id=7)
    assert caught.value.code == ErrorCode.INPUT_LIMIT_EXCEEDED
    assert manager.get_context(context_id) == "원문 대화"
    runner.manual_request.assert_not_called()
