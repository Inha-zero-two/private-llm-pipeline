"""V5 기본 정책과 동적 예시 사이의 충돌을 방지한다."""

import hashlib
import json
import re

from app.data.dynamic_prompt_chooser import DEFAULT_DYNAMIC_PROMPT_FILE
from app.data.prompt_manager import DEFAULT_PROMPT_FILE


def candidates(stage: str) -> list[dict[str, object]]:
    return json.loads(DEFAULT_DYNAMIC_PROMPT_FILE.read_text(encoding="utf-8"))[
        "candidates"
    ][stage]


def example_parts(candidate: dict[str, object]) -> tuple[str, str]:
    header, output = "\n".join(candidate["prompt"]).rsplit("\nOutput: ", 1)
    return header.split("Input: ", 1)[1], output


def test_v5_base_prompts_are_preserved_before_dynamic_examples() -> None:
    data = json.loads(DEFAULT_PROMPT_FILE.read_text(encoding="utf-8"))
    # Approved upstream contract: d491fa9232be792038a9fcf37d3e94c7c856b9ff.
    canonical = json.dumps(
        data["prompts"][:14], sort_keys=True, ensure_ascii=False, separators=(",", ":")
    ).encode()
    assert hashlib.sha256(canonical).hexdigest() == (
        "892145fd4931a2bf81a759fc7695327e66ba586235136179379070b039faf340"
    )
    assert data["prompts"][14]["name"] == "CONTEXT_SUMMARY"


def test_needs_examples_never_reintroduce_pre_v5_empty_topics() -> None:
    for candidate in candidates("NEEDS"):
        input_, output = example_parts(candidate)
        topics = json.loads(output)["needs"]
        assert 2 <= len(topics) <= 4
        assert all(isinstance(topic, str) and topic.strip() for topic in topics)
        assert candidate["query"] == input_


def test_judge_examples_follow_round_zero_and_consent_boundaries() -> None:
    round_zero = covered_placeholder = blocked = 0
    for candidate in candidates("JUDGE"):
        input_, output = example_parts(candidate)
        result = json.loads(output)
        memo = input_.split("[Memo]\n", 1)[1].split("\n\n[Personal Data]", 1)[0]
        indexes = [int(n) for n in re.findall(r"(?m)^(\d+)\. ", input_)]
        assert "[Question]\n" in input_ and "[Required Info]\n" in input_
        if "[Answer 1]\n" not in memo:
            round_zero += 1
            assert result == {
                "enough": False,
                "needConsent": False,
                "consentItems": [],
                "needIdx": indexes,
            }
        if result["needConsent"]:
            blocked += 1
            assert "[Answer 1]\n" in memo
            assert not result["enough"] and result["needIdx"]
            for pd_id in result["consentItems"]:
                assert re.search(rf"id={pd_id}, .+allowed=False", input_)
        if "[Sender]" in memo:
            covered_placeholder += 1
            assert result["enough"] and not result["needConsent"]
    assert round_zero >= 3 and covered_placeholder and blocked >= 2
