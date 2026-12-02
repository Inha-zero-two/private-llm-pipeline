"""V5 기본 정책과 동적 예시 사이의 충돌을 방지한다."""

import hashlib
import json
import re
from unittest.mock import Mock

import pytest

from app.data.dynamic_prompt_chooser import DEFAULT_DYNAMIC_PROMPT_FILE
from app.data.memo_manager import MemoManager
from app.data.prompt_manager import DEFAULT_PROMPT_FILE, PromptManager
from app.models.enums import PromptIdx
from app.pipeline.answer_generator import AnswerGenerator
from app.pipeline.leak_guard import LeakGuard
from app.runtime.context_manager import ContextManager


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


def test_guard_example_checks_cover_every_index_and_agree_with_hits() -> None:
    for candidate in candidates("GUARD"):
        input_, output = example_parts(candidate)
        result = json.loads(output)
        indexes = [int(n) for n in re.findall(r"(?m)^(\d+)\. ", input_)]
        checks = [
            re.fullmatch(r"(\d+):([+-])(?: (.+))?", check)
            for check in result["check"].split(" | ")
        ]
        assert all(checks) and [int(check[1]) for check in checks] == indexes
        assert result["hits"] == [int(check[1]) for check in checks if check[2] == "+"]
        request = input_.split("[Request]\n", 1)[1]
        for check in checks:
            if check[2] == "+":
                assert check[3] in request
                assert len(check[3].split()) <= 3


def test_category_three_matching_examples_never_grant_permission() -> None:
    protected = 0
    for candidate in candidates("MATCH_RULES"):
        input_, output = example_parts(candidate)
        source, matches = json.loads(input_), json.loads(output)["matches"]
        for match in matches:
            if source["items"][match["item"]]["category"] == 3:
                protected += 1
                assert all(
                    source["rules"][index]["action"] == "deny"
                    for index in match["rules"]
                )
    assert protected >= 3


def test_guard_selects_examples_per_remaining_chunk_and_maps_ids() -> None:
    runner, chooser = Mock(), Mock()
    runner.request.return_value = ([0], True, 1, 1, "stop")
    chooser.build_prompt.return_value = ("V5 guard with examples", "v5+dyn")
    items = [
        {"pd_id": 1, "text": "exact-secret-token", "category": 0, "allowed": False}
    ] + [
        {
            "pd_id": 100 + i,
            "text": f"contact{i}@example.org",
            "category": 0,
            "allowed": False,
        }
        for i in range(19)
    ]
    guard = LeakGuard(runner, dynamic_prompt_chooser=chooser)
    result = guard.detect(1, "exact-secret-token with rewritten contacts", items, 1)
    assert result.hits == [1, 100, 108, 116] and not result.passed
    assert runner.request.call_count == chooser.build_prompt.call_count == 3
    for generation, selection in zip(
        runner.request.call_args_list, chooser.build_prompt.call_args_list, strict=True
    ):
        assert selection.args[1] == generation.args[1]
        assert "exact-secret-token\n" not in generation.args[1]
        assert generation.kwargs["prompt_version"] == "v5+dyn"
    assert "7. contact7@example.org" in runner.request.call_args_list[0].args[1]
    assert "0. contact8@example.org" in runner.request.call_args_list[1].args[1]


def test_summary_examples_match_the_actual_v5_memo_format() -> None:
    for candidate in candidates("MEMO_SUMMARY"):
        input_, _ = example_parts(candidate)
        need, content = input_.removeprefix("Need:\n").split("\nContent:\n", 1)
        answers = re.split(r"\[Answer \d+\]\n", content)[1:]
        assert answers
        assert input_ == MemoManager._format_need(
            need, [answer.rstrip("\n") for answer in answers]
        )


def test_context_summary_base_is_identical_with_or_without_dynamic_examples() -> None:
    runner = Mock()
    runner.get_input_limit.return_value = 20_000
    context = ContextManager(runner, 1, compaction_target=111)
    base = PromptManager().get_prompt(PromptIdx.CONTEXT_SUMMARY)
    assert context._system_prompt == base.replace("{target_tokens}", "111")
