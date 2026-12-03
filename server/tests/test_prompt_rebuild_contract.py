"""PR #75 검색 계약과 실제 모델 입출력의 정합성을 보호한다."""

import hashlib
import json

import pytest

from app.data.dynamic_prompt_chooser import DEFAULT_DYNAMIC_PROMPT_FILE
from app.data.prompt_manager import DEFAULT_PROMPT_FILE
from app.models.enums import PromptIdx
from app.runtime.local_res_parser import OUTPUT_FORMAT, parser

DATA = json.loads(DEFAULT_DYNAMIC_PROMPT_FILE.read_text(encoding="utf-8"))
EXAMPLES = [
    pytest.param(PromptIdx(stage), candidate, id=f"{stage}-{index}")
    for stage, pool in DATA["candidates"].items()
    for index, candidate in enumerate(pool)
]


def fingerprint(value: object) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def test_pr75_needs_and_existing_base_prompts_are_preserved() -> None:
    # a536145: original NEEDS query+prompt, and base entries excluding its memo placeholder.
    assert fingerprint(DATA["candidates"]["NEEDS"]) == (
        "8c7b664d39ca3961d0f6a0280e35b1e658a2f1c9ab835b595c3c474da105cde2"
    )
    base = json.loads(DEFAULT_PROMPT_FILE.read_text(encoding="utf-8"))
    unchanged = [
        p
        for p in base["prompts"]
        if p["name"] not in {"MEMO_SUMMARY", "CONTEXT_SUMMARY"}
    ]
    assert fingerprint(unchanged) == (
        "9c17caaa74d8897811e8d48c8f24ac943a00dd9b9490268fa05d62e4d154cf6a"
    )


def test_only_real_model_stages_have_dynamic_candidates() -> None:
    assert "DECIDE_CONTEXT" not in DATA["candidates"]
    assert set(DATA["candidates"]) == {stage.name for stage in PromptIdx} - {
        "DECIDE_CONTEXT"
    }
    for pool in DATA["candidates"].values():
        assert len({c["query"] for c in pool}) == len(pool)


@pytest.mark.parametrize(("stage", "candidate"), EXAMPLES)
def test_curated_search_descriptors_and_complete_examples_have_separate_roles(
    stage: PromptIdx, candidate: dict[str, object]
) -> None:
    query = candidate["query"]
    prompt = "\n".join(candidate["prompt"])
    header, output = prompt.rsplit("\nOutput: ", 1)
    source = header.split("Input: ", 1)[1]
    # Dataset curation requirement, not a restriction imposed on the chooser API.
    assert isinstance(query, str) and query.strip() and query != source
    with pytest.raises(json.JSONDecodeError):
        json.loads(query)
    if stage in OUTPUT_FORMAT:
        parser(output, stage)
    else:
        assert output.strip()
    if stage == PromptIdx.DETECT:
        assert all(item["text"] in source for item in json.loads(output)["items"])
    if stage in {PromptIdx.MATCH_RULES, PromptIdx.INTERPRET_CONSENT}:
        request = json.loads(source)
        answer = json.loads(output)
        if stage == PromptIdx.MATCH_RULES:
            assert len(answer["matches"]) == len(request["items"])
            assert {m["item"] for m in answer["matches"]} == set(
                range(len(request["items"]))
            )
            for match in answer["matches"]:
                assert len(match["rules"]) <= 1
                assert all(0 <= i < len(request["rules"]) for i in match["rules"])
        else:
            assert {d["pdId"] for d in answer["decisions"]} <= {
                i["pdId"] for i in request["items"]
            }
