"""검색에 필요한 의미를 JSON에서 읽는다. 모델에 전달할 원문은 변경하지 않는다."""

from __future__ import annotations

import json
from typing import Any

from app.models.enums import PromptIdx

_STRUCTURED_STAGES = {
    PromptIdx.PARSE_RULES,
    PromptIdx.MATCH_RULES,
    PromptIdx.CONSENT,
    PromptIdx.INTERPRET_CONSENT,
}
_CATEGORIES = {0: "식별정보", 1: "민감정보", 2: "속성정보", 3: "추가 보호 정보"}
_SCOPES = {"item": "특정 값", "category": "정보 종류"}
_ACTIONS = {"allow": "공개 허용", "deny": "공개 금지"}


def _item_texts(items: Any) -> list[str]:
    if not isinstance(items, list):
        return []
    result = []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("text"), str):
            continue
        category = item.get("category")
        label = _CATEGORIES.get(category, "") if type(category) is int else ""
        result.append(f"{item['text']} ({label})" if label else item["text"])
    return result


def retrieval_text(stage: PromptIdx, input_text: str) -> str:
    """대상·조건·규칙·응답을 검색에 쓰며 JSON 구문과 DB ID는 제외한다.

    자연어 단계는 재요약 없이 원문을 쓴다. 미지원 형식도 원문을 반환한다.
    검색문을 만들기 위한 LLM 호출은 하지 않는다.
    """
    if stage not in _STRUCTURED_STAGES:
        return input_text
    try:
        source = json.loads(input_text)
    except (ValueError, TypeError, RecursionError):
        return input_text
    if not isinstance(source, dict):
        return input_text
    if stage == PromptIdx.PARSE_RULES:
        text = source.get("text")
        return text if isinstance(text, str) and text.strip() else input_text

    items = _item_texts(source.get("items"))
    if not items:
        return input_text
    if stage == PromptIdx.INTERPRET_CONSENT:
        reply = source.get("text")
        if not isinstance(reply, str) or not reply.strip():
            return input_text
        return f"공개 동의에 대한 응답: {reply}\n대상: " + "; ".join(items)
    if stage == PromptIdx.CONSENT:
        needs = source.get("need")
        if not isinstance(needs, list) or not all(isinstance(v, str) for v in needs):
            return input_text
        return "공개 동의 대상: " + "; ".join(items) + "\n목적: " + "; ".join(needs)

    rules = source.get("rules")
    if not isinstance(rules, list) or not all(isinstance(r, dict) for r in rules):
        return input_text
    lines = []
    for index, rule in enumerate(rules):
        target = rule.get("target")
        scope, action = rule.get("scope"), rule.get("action")
        if (
            not isinstance(target, str)
            or not isinstance(scope, str)
            or scope not in _SCOPES
            or not isinstance(action, str)
            or action not in _ACTIONS
        ):
            return input_text
        line = f"규칙 {index}: {_SCOPES[scope]} {target}, {_ACTIONS[action]}"
        description = rule.get("detect_en")
        if isinstance(description, str) and description.strip():
            line += f" ({description})"
        lines.append(line)
    return "비교 항목: " + "; ".join(items) + "\n" + "\n".join(lines)
