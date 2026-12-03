"""검색 표현의 의미 보존과 모델 입력으로부터의 분리를 검증한다."""

import json
from collections.abc import Sequence

import pytest

from app.data.dynamic_prompt_chooser import DynamicPromptChooser
from app.data.prompt_manager import PromptManager
from app.data.prompt_retrieval import retrieval_text
from app.models.enums import PromptIdx


def test_parse_preferences_searches_natural_reply_without_json_wrapper() -> None:
    text = "앞으로 나이만 공개하고 회사는 공개하지 마"
    source = json.dumps({"text": text}, ensure_ascii=False)
    assert retrieval_text(PromptIdx.PARSE_RULES, source) == text


def test_matching_keeps_item_scope_conflict_and_order_without_machine_keys() -> None:
    source = json.dumps(
        {
            "items": [{"text": "one@scope.example", "category": 0}],
            "rules": [
                {
                    "target": "이메일",
                    "scope": "category",
                    "action": "deny",
                    "detect_en": "Email addresses",
                },
                {"target": "one@scope.example", "scope": "item", "action": "allow"},
            ],
        },
        ensure_ascii=False,
    )
    target = retrieval_text(PromptIdx.MATCH_RULES, source)
    assert "one@scope.example" in target and "식별정보" in target
    assert "규칙 0: 정보 종류 이메일, 공개 금지 (Email addresses)" in target
    assert "규칙 1: 특정 값 one@scope.example, 공개 허용" in target
    assert '"rules"' not in target and '"scope"' not in target


def test_consent_preserves_purpose_and_partial_refusal_without_database_ids() -> None:
    items = [{"pdId": 94137, "text": "가상 회사", "category": 2}]
    notice = json.dumps(
        {"items": items, "need": ["공개 채용 공고 요건"]}, ensure_ascii=False
    )
    target = retrieval_text(PromptIdx.CONSENT, notice)
    assert "가상 회사" in target and "공개 채용 공고 요건" in target
    assert "94137" not in target and "pdId" not in target
    reply = json.dumps(
        {"items": items, "text": "회사 공개는 싫어요"}, ensure_ascii=False
    )
    target = retrieval_text(PromptIdx.INTERPRET_CONSENT, reply)
    assert "회사 공개는 싫어요" in target and "가상 회사" in target
    assert "94137" not in target


@pytest.mark.parametrize("stage", [PromptIdx.NEEDS, PromptIdx.DETECT, PromptIdx.WRITE])
def test_unstructured_inputs_are_not_rewritten_or_summarized(stage: PromptIdx) -> None:
    text = "Do not disclose my birthday: 2000-01-02.\n[질문] 원문"
    assert retrieval_text(stage, text) == text


@pytest.mark.parametrize("source", ["not JSON", "[]", '{"text":null}', '{"items":[]}'])
def test_unsupported_shapes_keep_original_input(source: str) -> None:
    assert retrieval_text(PromptIdx.PARSE_RULES, source) == source


def test_chooser_embeds_meaning_but_composes_complete_demonstrations() -> None:
    calls: list[list[str]] = []

    def embed(texts: Sequence[str]) -> list[list[float]]:
        calls.append(list(texts))
        return [[1.0, 0.0] for _ in texts]

    prompts = PromptManager()
    chooser = DynamicPromptChooser(prompts, embedder=embed)
    source = json.dumps({"text": "앞으로 이메일을 공개하지 마"}, ensure_ascii=False)
    system, _ = chooser.build_prompt(PromptIdx.PARSE_RULES, source, 1)
    assert "앞으로 이메일을 공개하지 마" in [text for batch in calls for text in batch]
    assert source not in [text for batch in calls for text in batch]
    candidate = chooser._candidates["PARSE_RULES"][0]
    assert (
        system == prompts.get_prompt(PromptIdx.PARSE_RULES) + "\n\n" + candidate.prompt
    )
    assert 'Input: {"text":' in system
    chooser.close()
