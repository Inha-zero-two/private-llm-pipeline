"""동의 안내·해석의 현재 항목 선택, 실행 ID, 빠른 응답 경로 검증."""

import asyncio
import json
from unittest.mock import Mock

from app.data.dynamic_prompt_chooser import DynamicPromptChooser
from app.models.consent_results import ConsentDecision, ConsentTarget
from app.models.enums import PromptIdx
from app.models.llm_results import ConsentText
from app.models.schemas import PDItem
from app.privacy.consent_manager import ConsentManager


def test_consent_notice_and_reply_use_separate_dynamic_stages(
    dynamic_chooser: DynamicPromptChooser,
) -> None:
    runner = Mock()
    runner.request.side_effect = [
        (
            ConsentText(purpose="목적", benefit="기대 효과", risk="위험"),
            True,
            1,
            1,
            "stop",
        ),
        ([ConsentDecision(pd_id=108, allow=False)], True, 1, 1, "stop"),
    ]
    manager = ConsentManager(Mock(), runner, dynamic_chooser, dynamic_top_n=2)
    message = manager.build_message(
        7, [108], ["채용 공고"], [PDItem(pd_id=108, text="가온전자", category=2)]
    )
    assert message is not None
    result = asyncio.run(manager._interpret(7, message.items, "회사 이름은 보내지 마"))
    assert result == ({108: False}, False)
    for call, stage in zip(
        runner.request.call_args_list,
        [PromptIdx.CONSENT, PromptIdx.INTERPRET_CONSENT],
        strict=True,
    ):
        assert call.args[0] == 7 and call.args[2] == stage
        assert call.kwargs["use_context"] is False
        assert json.loads(call.args[1])["items"][0]["pdId"] == 108
        assert "+dyn:" in call.kwargs["prompt_version"]
    assert dynamic_chooser.build_prompt.call_args.args[0] == PromptIdx.INTERPRET_CONSENT


def test_quick_consent_still_skips_model_and_embedding(
    dynamic_chooser: DynamicPromptChooser,
) -> None:
    runner = Mock()
    manager = ConsentManager(Mock(), runner, dynamic_chooser)
    item = ConsentTarget(pd_id=108, text="가온전자", category=2, label="속성정보")
    assert asyncio.run(manager._interpret(7, [item], "모두 공개하지 마")) == (
        {108: False},
        False,
    )
    runner.request.assert_not_called()
    dynamic_chooser.build_prompt.assert_not_called()
