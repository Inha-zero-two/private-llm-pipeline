"""A/B 비교 조건·실패 분모·규칙 채점이 잘못된 결론을 만들지 않는지 검사."""

from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any, cast

import pytest

from app.data.dynamic_prompt_chooser import DynamicPromptChooser
from app.data.prompt_manager import PromptManager
from app.models.enums import PromptIdx
from qa.prompt_ab import (
    DEFAULT_DATASET,
    EvaluationCase,
    Generation,
    MentionCheck,
    SelectionRecorder,
    Settings,
    execute,
    generate_remote,
    grade,
    load_cases,
    summarize,
    write_reports,
)


def test_dataset_is_balanced_and_not_identical_to_candidate_inputs() -> None:
    cases = load_cases(DEFAULT_DATASET)
    assert len(cases) == 32
    assert set(Counter(case.stage for case in cases).values()) == {8}
    chooser = DynamicPromptChooser(PromptManager())
    for case in cases:
        for candidate in chooser._candidates[case.stage.name]:
            example = candidate.prompt.split("Input: ", 1)[1].rsplit("\nOutput: ", 1)[0]
            assert case.input != example
    chooser.close()


def match_case() -> EvaluationCase:
    return EvaluationCase(
        id="deny",
        stage=PromptIdx.MATCH_RULES,
        input='{"items":[{"text":"31세","category":2}],"rules":'
        '[{"target":"나이","scope":"category","action":"allow"},'
        '{"target":"나이","scope":"category","action":"deny"}]}',
        expected_rules=[[1]],
    )


def generation(output: str) -> Generation:
    return Generation(output=output, finish_reason="stop", model="test-transport")


def test_match_grading_counts_wrong_permission_and_invalid_references() -> None:
    case = match_case()
    correct = grade(case, generation('{"matches":[{"item":0,"rules":[1]}]}'))
    assert correct.exact_rules and correct.correct_items == 1
    unsafe = grade(case, generation('{"matches":[{"item":0,"rules":[0]}]}'))
    assert unsafe.exact_rules is False and unsafe.unsafe_allow_items == [0]
    duplicate = grade(
        case, generation('{"matches":[{"item":0,"rules":[1]},{"item":0,"rules":[0]}]}')
    )
    assert duplicate.exact_rules is False and duplicate.correct_items == 0
    invalid = grade(case, generation('{"matches":[{"item":0,"rules":[99]}]}'))
    assert invalid.exact_rules is False


def test_failed_generations_remain_in_grading_denominators() -> None:
    graded = grade(match_case(), Generation(error="TimeoutError"))
    assert graded.exact_rules is False and graded.total_items == 1
    case = EvaluationCase(
        id="summary",
        stage=PromptIdx.MEMO_SUMMARY,
        input="source",
        checks=[MentionCheck(name="fact", any_of=["fact"])],
    )
    failed = grade(case, Generation(error="TimeoutError"))
    assert failed.mention_checks == {"fact": False}
    empty_notice = EvaluationCase(id="notice", stage=PromptIdx.CONSENT, input="{}")
    assert (
        grade(
            empty_notice, generation('{"purpose":"","benefit":"x","risk":"y"}')
        ).format_ok
        is False
    )


def test_context_pair_uses_same_base_seed_and_input_and_records_selection(
    tmp_path: Path,
) -> None:
    prompts = PromptManager()
    recorder = SelectionRecorder()

    def embed(texts: Sequence[str]) -> list[list[float]]:
        return [[1.0, 0.0] for _ in texts]

    chooser = DynamicPromptChooser(
        prompts, embedder=embed, chat_manager=cast(Any, recorder)
    )
    case = next(
        case
        for case in load_cases(DEFAULT_DATASET)
        if case.stage == PromptIdx.CONTEXT_SUMMARY
    )
    calls: list[tuple[str, str, int]] = []

    def respond(prompt: str, input_: str, seed: int, settings: Settings) -> Generation:
        calls.append((prompt, input_, seed))
        return generation("summary")

    settings = Settings(seeds=[11, 22], summary_target=111)
    trials = execute([case], prompts, chooser, recorder, respond, settings, tmp_path)
    assert len(trials) == 4 and len({trial.base_sha256 for trial in trials}) == 1
    assert all("at most 111 tokens" in call[0] for call in calls)
    assert all(call[1] == case.input for call in calls)
    assert Counter(call[2] for call in calls) == {11: 2, 22: 2}
    assert [trial.order for trial in trials if trial.variant == "fixed"] == [0, 1]
    assert all(
        len(trial.selection.selected_indices) == 3
        for trial in trials
        if trial.variant == "dynamic"
    )
    write_reports([case], trials, {"settings": settings.model_dump()}, tmp_path)
    assert (tmp_path / "review.json").is_file()
    assert all(row["generated"] == 2 for row in summarize(trials))
    chooser.close()


def test_fallback_is_not_silently_treated_as_semantic_selection(tmp_path: Path) -> None:
    def unavailable(_: Sequence[str]) -> list[list[float]]:
        raise RuntimeError("embedding unavailable")

    recorder = SelectionRecorder()
    chooser = DynamicPromptChooser(
        PromptManager(), embedder=unavailable, chat_manager=cast(Any, recorder)
    )
    with pytest.raises(RuntimeError, match="실제 유사도"):
        execute(
            [match_case()],
            PromptManager(),
            chooser,
            recorder,
            None,
            Settings(seeds=[1]),
            tmp_path,
        )
    chooser.close()


def test_remote_generation_handles_null_chunks_and_preserves_usage() -> None:
    class Model:
        def create_chat_completion(self, **kwargs: Any) -> Any:
            assert kwargs["seed"] == 71 and kwargs["temperature"] == 0.2
            yield {
                "model": "real-name-field",
                "choices": [{"delta": {"content": None}, "finish_reason": None}],
            }
            yield {"choices": [{"delta": {"content": "OK"}, "finish_reason": "stop"}]}
            yield {
                "choices": [],
                "usage": {
                    "prompt_tokens": 23,
                    "completion_tokens": 2,
                    "prompt_tokens_details": {"cached_tokens": 10},
                },
            }

    result = generate_remote(Model(), "system", "user", 71, Settings())
    assert result.output == "OK" and result.finish_reason == "stop"
    assert (result.input_tokens, result.output_tokens, result.cached_tokens) == (
        23,
        2,
        10,
    )
