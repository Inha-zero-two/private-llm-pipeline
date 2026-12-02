"""작성·재작성 단계별 선택과 결합된 프롬프트의 실제 입력 예산 검증."""

from unittest.mock import Mock

import pytest

from app.data.dynamic_prompt_chooser import DynamicPromptChooser
from app.data.prompt_manager import PromptManager
from app.models.enums import PromptIdx
from app.models.errors import ErrorCode, PipelineError
from app.pipeline.request_writer import RequestWriter


@pytest.mark.parametrize("stage", [PromptIdx.WRITE, PromptIdx.REWRITE])
def test_writer_uses_stage_input_and_composed_prompt_budget(
    dynamic_chooser: DynamicPromptChooser, stage: PromptIdx
) -> None:
    runner = Mock(prompt_manager=PromptManager())
    runner.tokenize.side_effect = str.split
    runner.get_input_limit.return_value = 20_000
    runner.request.return_value = (
        "요청문: 일반적인 구성법을 알려 주세요.",
        True,
        1,
        1,
        "stop",
    )
    writer = RequestWriter(runner, dynamic_chooser, dynamic_top_n=2)
    table = [{"pd_id": 31, "text": "인하대학교", "category": 2, "allowed": False}]
    if stage == PromptIdx.WRITE:
        result = writer.write("인하대학교 소개", "메모", table, ["구성법"], 7, 3)
    else:
        result = writer.rewrite("인하대학교 소개", [31], ["구성법"], table, 7, 3)
    assert result == "일반적인 구성법을 알려 주세요."
    request = runner.request.call_args
    selection = dynamic_chooser.build_prompt.call_args
    assert selection.args == (stage, request.args[1], 2)
    assert selection.kwargs == {"run_id": 7}
    prompt = request.kwargs["system_prompt"]
    assert prompt.startswith(runner.prompt_manager.get_prompt(stage) + "\n\n")
    runner.get_input_limit.assert_called_with(prompt)
    assert "+dyn:" in request.kwargs["prompt_version"]


def test_dynamic_examples_that_exhaust_budget_skip_generation(
    dynamic_chooser: DynamicPromptChooser,
) -> None:
    runner = Mock(prompt_manager=PromptManager())
    runner.tokenize.side_effect = lambda text: list(text)
    base = runner.prompt_manager.get_prompt(PromptIdx.WRITE)
    runner.get_input_limit.side_effect = lambda prompt: 10_000 if prompt == base else 1
    writer = RequestWriter(runner, dynamic_chooser)
    with pytest.raises(PipelineError) as caught:
        writer.write("일반 질문", "", [], ["필요 정보"], 7)
    assert caught.value.code == ErrorCode.INPUT_LIMIT_EXCEEDED
    runner.request.assert_not_called()
