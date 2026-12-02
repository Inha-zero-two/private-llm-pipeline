"""검출 예시와 현재 보호 규칙을 함께 주입하고 기본 금지를 유지한다."""

from unittest.mock import Mock

import pytest

from app.data.dynamic_prompt_chooser import DynamicPromptChooser
from app.data.prompt_manager import PromptManager
from app.models.enums import PromptIdx
from app.models.llm_results import DetectedItem, Rule
from app.models.schemas import PrivacySetting
from app.privacy.pd_detector import PDDetector


@pytest.mark.parametrize("custom_rules", [False, True])
def test_detect_composes_examples_before_current_protection_rules(
    dynamic_chooser: DynamicPromptChooser, custom_rules: bool
) -> None:
    runner = Mock(prompt_manager=PromptManager())
    runner.request.return_value = (
        [DetectedItem(text="김하늘", category=0)],
        True,
        1,
        1,
        "stop",
    )
    setting = (
        PrivacySetting(
            text="오로라 프로젝트의 내부 측정값을 외부로 보내지 마",
            rules=[Rule(target="오로라 프로젝트", scope="category", action="deny")],
        )
        if custom_rules
        else None
    )
    question = "김하늘의 오로라 프로젝트 측정값은 0.62V야"
    found = PDDetector(runner, dynamic_chooser, dynamic_top_n=2).detect(
        7, 3, 11, question, setting
    )
    assert not found[0].allowed
    dynamic_chooser.build_prompt.assert_called_once_with(
        PromptIdx.DETECT, question, 2, run_id=7
    )
    options = runner.request.call_args.kwargs
    prompt = options["system_prompt"]
    assert prompt.startswith(runner.prompt_manager.get_prompt(PromptIdx.DETECT))
    assert "+dyn:" in options["prompt_version"]
    assert "Example:" in prompt
    if setting is not None:
        assert prompt.index("=== CUSTOM PROTECTED TARGETS") > prompt.rindex("Example:")
        assert "오로라 프로젝트" in prompt
        assert "0|1|2|3" in prompt
    else:
        assert "=== CUSTOM PROTECTED TARGETS" not in prompt
