"""전체 후보 데이터의 입출력 계약, 단계 격리, 선택 실패 폴백 검증."""

import json
import re
from collections.abc import Sequence
from unittest.mock import Mock

import pytest

from app.api.services import _default_prompt_chooser
from app.data.dynamic_prompt_chooser import (
    DEFAULT_DYNAMIC_PROMPT_FILE,
    DynamicPromptChooser,
)
from app.data.prompt_manager import PromptManager
from app.models.enums import PromptIdx
from app.runtime.local_res_parser import OUTPUT_FORMAT, parser

DATA = json.loads(DEFAULT_DYNAMIC_PROMPT_FILE.read_text(encoding="utf-8"))
EXAMPLES = [
    pytest.param(PromptIdx(stage), candidate, id=f"{stage}-{index + 1:02}")
    for stage, candidates in DATA["candidates"].items()
    for index, candidate in enumerate(candidates)
]


def test_all_prompt_stages_have_distinct_example_pools() -> None:
    assert set(DATA["candidates"]) == {stage.name for stage in PromptIdx}
    for candidates in DATA["candidates"].values():
        assert len(candidates) >= 4
        assert len({row["query"] for row in candidates}) == len(candidates)
        assert all(row["query"].strip() for row in candidates)
    assert len(DATA["candidates"]["NEEDS"]) == 29
    assert "여기에 시스템 프롬프트 입력" not in PromptManager().get_prompt(
        PromptIdx.MEMO_SUMMARY
    )


@pytest.mark.parametrize(("stage", "candidate"), EXAMPLES)
def test_every_example_matches_actual_output_and_reference_contracts(
    stage: PromptIdx, candidate: dict[str, object]
) -> None:
    prompt = "\n".join(candidate["prompt"])
    header, output = prompt.rsplit("\nOutput: ", 1)
    input_ = header.split("Input: ", 1)[1]
    assert output.strip()
    if stage in OUTPUT_FORMAT:
        parser(output, stage)
    if stage in {PromptIdx.FRONTIER, PromptIdx.CONTEXT_SUMMARY}:
        return
    if stage == PromptIdx.DETECT:
        for item in json.loads(output)["items"]:
            assert item["text"] in input_
            assert item["category"] in {0, 1, 2}
    elif stage == PromptIdx.JUDGE:
        result = json.loads(output)
        needs = {int(index) for index in re.findall(r"(?m)^(\d+)\. ", input_)}
        pd_ids = {int(index) for index in re.findall(r"id=(\d+)", input_)}
        assert set(result["needIdx"]) <= needs
        assert set(result["consentItems"]) <= pd_ids
        if result["enough"]:
            assert not result["needIdx"] and not result["consentItems"]
    elif stage == PromptIdx.GUARD:
        indexes = {int(index) for index in re.findall(r"(?m)^(\d+)\. ", input_)}
        assert set(json.loads(output)["hits"]) <= indexes
    elif stage == PromptIdx.MATCH_RULES:
        source = json.loads(input_)
        matches = json.loads(output)["matches"]
        assert [match["item"] for match in matches] == list(range(len(source["items"])))
        for match in matches:
            assert len(match["rules"]) <= 1
            assert all(0 <= index < len(source["rules"]) for index in match["rules"])
    elif stage == PromptIdx.INTERPRET_CONSENT:
        source = json.loads(input_)
        decisions = json.loads(output)["decisions"]
        pd_ids = [decision["pdId"] for decision in decisions]
        assert len(pd_ids) == len(set(pd_ids))
        assert set(pd_ids) <= {item["pdId"] for item in source["items"]}
    elif stage == PromptIdx.CONSENT:
        result = json.loads(output)
        assert all(value.strip() for value in result.values())
        risk = result["risk"]
        assert ("이번 실행" in risk and "거부" in risk) or (
            "this run" in risk and "refuse" in risk
        )
    elif stage in {PromptIdx.WRITE, PromptIdx.REWRITE}:
        label = (
            "[Forbidden Personal Data]"
            if stage == PromptIdx.WRITE
            else "[Personal Data to Fix]"
        )
        forbidden = input_.split(label, 1)[1].split("\n\n[", 1)[0]
        for value in re.findall(r"(?m)^- (.+) \(.+\)$", forbidden):
            assert value not in output


@pytest.mark.parametrize("stage", list(PromptIdx))
def test_each_stage_selects_its_most_similar_example(stage: PromptIdx) -> None:
    candidates = DATA["candidates"][stage.name]
    last = candidates[-1]

    def embed(texts: Sequence[str]) -> list[list[float]]:
        return [
            [0.0, 1.0] if text in {last["query"], "target"} else [1.0, 0.0]
            for text in texts
        ]

    prompts = PromptManager()
    chooser = DynamicPromptChooser(prompts, embedder=embed)
    composed, version = chooser.build_prompt(stage, "target", 1)
    assert composed == prompts.get_prompt(stage) + "\n\n" + "\n".join(last["prompt"])
    assert version == f"{prompts.get_version()}+dyn:{DATA['version']}"
    chooser.close()


@pytest.mark.parametrize("stage", list(PromptIdx))
def test_each_stage_falls_back_when_embedding_is_unavailable(stage: PromptIdx) -> None:
    def unavailable(_: Sequence[str]) -> list[list[float]]:
        raise ConnectionError("test embedding is unavailable")

    prompts = PromptManager()
    chooser = DynamicPromptChooser(prompts, embedder=unavailable)
    composed, version = chooser.build_prompt(stage, "현재 단계의 입력", 2)
    examples = ["\n".join(row["prompt"]) for row in DATA["candidates"][stage.name][:2]]
    assert composed == prompts.get_prompt(stage) + "\n\n" + "\n\n".join(examples)
    assert version.endswith(":fallback")
    chooser.close()


def test_global_disable_does_not_initialize_embeddings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DYNAMIC_PROMPT_ENABLED", "false")
    constructor = Mock()
    monkeypatch.setattr(
        "app.data.dynamic_prompt_chooser.DynamicPromptChooser", constructor
    )
    assert _default_prompt_chooser(PromptManager(), Mock()) is None
    constructor.assert_not_called()
