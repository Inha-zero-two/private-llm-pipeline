"""V5 기본 정책과 동적 예시 사이의 충돌을 방지한다."""

import hashlib
import json
import re
from unittest.mock import Mock

import pytest

from app.data.dynamic_prompt_chooser import DEFAULT_DYNAMIC_PROMPT_FILE
from app.data.prompt_manager import DEFAULT_PROMPT_FILE
from app.pipeline.answer_generator import AnswerGenerator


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


def test_writer_examples_preserve_v5_headers_and_copy_without_redactions() -> None:
    copied = 0
    for candidate in candidates("WRITE"):
        input_, output = example_parts(candidate)
        assert "[Question]\n" in input_
        assert "[Forbidden Personal Data]\n" in input_
        if input_.startswith("[Question]\nExplain async cleanup"):
            copied += 1
            question = input_.split("[Question]\n", 1)[1].split("\n\n[", 1)[0]
            assert output == question
    assert copied
    for candidate in candidates("REWRITE"):
        input_, _ = example_parts(candidate)
        assert "[Previous Request]\n" in input_
        assert "[Personal Data to Fix]\n" in input_


@pytest.mark.parametrize("oversized", [False, True])
def test_answer_versions_survive_v5_streaming_and_length_recovery(
    oversized: bool,
) -> None:
    runner = Mock()
    chooser = Mock()
    chooser.build_prompt.return_value = ("V5 base plus selected examples", "v5+dyn")
    if oversized:
        runner.manual_request.side_effect = [
            ("", False, 1, 1, "length_failed"),
            ("Final answer.", True, 1, 1, "stop"),
        ]
    else:

        def respond(*args: object, **kwargs: object) -> tuple[object, ...]:
            kwargs["on_token"]("Final answer.")
            return "Final answer.", True, 1, 1, "stop"

        runner.manual_request.side_effect = respond
    memo = "x" * 12_001 if oversized else "short memo"
    answer = AnswerGenerator(runner, dynamic_prompt_chooser=chooser)
    assert (
        "".join(answer.generate("Explain cleanup.", memo, run_id=1)) == "Final answer."
    )
    assert runner.manual_request.call_count == (2 if oversized else 1)
    for call in runner.manual_request.call_args_list:
        assert call.args[0].startswith("[Question]\nExplain cleanup.\n\n[Memo]\n")
        assert call.args[1].startswith("V5 base plus selected examples")
        assert call.kwargs["prompt_version"] == "v5+dyn"
