"""설정 해석과 규칙 대응에 서로 다른 예시 풀과 현재 입력을 사용한다."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

from app.data.dynamic_prompt_chooser import DynamicPromptChooser
from app.models.enums import PromptIdx
from app.models.llm_results import Rule, RuleMatch
from app.models.schemas import PDItem, PrivacySetting
from app.privacy.privacy_settings import PrivacySettings


def test_rule_parsing_and_matching_use_current_inputs_without_history(
    dynamic_chooser: DynamicPromptChooser,
) -> None:
    store, runner = Mock(), Mock()
    store.get_run.return_value = SimpleNamespace(chat_id=3)
    rule = Rule(target="나이", scope="category", action="allow", detect_en="Age")
    runner.request.side_effect = [
        ([rule], True, 1, 1, "stop"),
        (
            [RuleMatch(item=0, rules=[0]), RuleMatch(item=1, rules=[])],
            True,
            1,
            1,
            "stop",
        ),
    ]
    settings = PrivacySettings(store, runner, dynamic_chooser, dynamic_top_n=2)
    rules = settings.parse_rules("앞으로 나이는 공개해")
    table = [
        PDItem(pd_id=71, text="27세", category=2),
        PDItem(pd_id=85, text="가온전자", category=2),
    ]
    settings.apply_to_table(7, table, PrivacySetting(text="나이는 공개해", rules=rules))
    assert table[0].allowed and not table[1].allowed
    parse, match = runner.request.call_args_list
    assert json.loads(parse.args[1]) == {"text": "앞으로 나이는 공개해"}
    assert json.loads(match.args[1])["items"][0]["text"] == "27세"
    for request, stage in zip(
        [parse, match], [PromptIdx.PARSE_RULES, PromptIdx.MATCH_RULES], strict=True
    ):
        assert request.args[2] == stage
        assert request.kwargs["use_context"] is False
        assert "+dyn:" in request.kwargs["prompt_version"]
    assert dynamic_chooser.build_prompt.call_args.args == (
        PromptIdx.MATCH_RULES,
        match.args[1],
        2,
    )
    assert dynamic_chooser.build_prompt.call_args.kwargs == {"run_id": 7}


def test_empty_setting_does_not_select_examples(
    dynamic_chooser: DynamicPromptChooser,
) -> None:
    settings = PrivacySettings(Mock(), Mock(), dynamic_chooser)
    assert settings.parse_rules(" ") == []
    dynamic_chooser.build_prompt.assert_not_called()
