"""재개가 성공한 오답을 지우거나 비교 조건을 바꾸지 않는지 검사한다."""

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any, cast

import pytest

from app.data.dynamic_prompt_chooser import (
    DEFAULT_DYNAMIC_PROMPT_FILE,
    DynamicPromptChooser,
)
from app.data.prompt_manager import DEFAULT_PROMPT_FILE, PromptManager
from qa.prompt_ab import (
    DEFAULT_DATASET,
    EvaluationCase,
    Generation,
    SelectionRecorder,
    Settings,
    Trial,
    execute,
    load_cases,
)
from qa.resume_prompt_ab import combine, file_hash, load_plan


def setup_run(
    tmp_path: Path,
) -> tuple[list[EvaluationCase], Settings, list[Trial], Path]:
    cases = load_cases(DEFAULT_DATASET)[:2]
    settings = Settings(seeds=[11, 22])
    source = tmp_path / "source"
    recorder = SelectionRecorder()
    chooser = DynamicPromptChooser(
        PromptManager(),
        chat_manager=cast(Any, recorder),
        embedder=lambda texts: [[1.0, 0.0] for _ in texts],
    )

    def respond(*args: Any) -> Generation:
        return Generation(output="not JSON", finish_reason="stop", model="test-model")

    trials = execute(
        cases, PromptManager(), chooser, recorder, respond, settings, source
    )
    chooser.close()
    (source / "dataset.jsonl").write_text(
        "".join(case.model_dump_json() + "\n" for case in cases), encoding="utf-8"
    )
    for file, snapshot in [
        (DEFAULT_PROMPT_FILE, "base-prompts.json"),
        (DEFAULT_DYNAMIC_PROMPT_FILE, "dynamic-candidates.json"),
    ]:
        (source / snapshot).write_bytes(file.read_bytes())
    metadata = {
        "settings": settings.model_dump(),
        "planned_trials": 8,
        "base_file_sha256": file_hash(DEFAULT_PROMPT_FILE),
        "dynamic_file_sha256": file_hash(DEFAULT_DYNAMIC_PROMPT_FILE),
        "dataset_sha256": file_hash(source / "dataset.jsonl"),
    }
    (source / "summary.json").write_text(json.dumps({"metadata": metadata}))
    return cases, settings, trials, source


def write_trials(source: Path, trials: list[Trial]) -> None:
    (source / "results.jsonl").write_text(
        "".join(t.model_dump_json() + "\n" for t in trials), encoding="utf-8"
    )


def test_resume_retries_both_sides_of_transport_or_missing_pairs_only(
    tmp_path: Path,
) -> None:
    cases, settings, trials, source = setup_run(tmp_path)
    remaining = [
        t
        for t in trials
        if (t.case_id, t.seed, t.variant) != (cases[0].id, 11, "dynamic")
    ]
    failed = next(t for t in remaining if (t.case_id, t.seed) == (cases[1].id, 22))
    failed.generation.error = "PoolTimeout"
    write_trials(source, remaining)
    original = (source / "results.jsonl").read_bytes()
    plan = load_plan(source)
    assert set(plan.pending) == {(cases[0].id, 11), (cases[1].id, 22)}
    assert len(plan.reused) == 4
    assert all(not t.grade.format_ok for t in plan.reused)
    assert (source / "results.jsonl").read_bytes() == original

    recorder = SelectionRecorder()

    def embed(texts: Sequence[str]) -> list[list[float]]:
        return [[1.0, 0.0] for _ in texts]

    chooser = DynamicPromptChooser(
        PromptManager(), embedder=embed, chat_manager=cast(Any, recorder)
    )
    calls = []

    def generate(prompt: str, input_: str, seed: int, settings: Settings) -> Generation:
        calls.append((input_, seed))
        return Generation(
            output="still not JSON", finish_reason="stop", model="test-model"
        )

    by_id = {case.id: case for case in cases}
    attempts = execute(
        cases,
        PromptManager(),
        chooser,
        recorder,
        generate,
        settings,
        tmp_path / "new",
        scheduled_pairs=[(by_id[c], seed) for c, seed in plan.pending],
        expected_system_hashes={
            (t.case_id, t.seed, t.variant): t.system_sha256 for t in remaining
        },
    )
    chooser.close()
    assert len(calls) == 4
    combined = combine(plan, attempts)
    assert len(combined) == len({(t.case_id, t.seed, t.variant) for t in combined}) == 8
    assert all(not t.grade.format_ok for t in combined)
    assert {t.order for t in attempts if t.variant == "fixed"} == {0, 1}


def test_completed_length_failure_is_retained_instead_of_retried(
    tmp_path: Path,
) -> None:
    _, _, trials, source = setup_run(tmp_path)
    trials[0].generation.finish_reason = "length"
    write_trials(source, trials)
    plan = load_plan(source)
    assert not plan.pending and len(plan.reused) == 8


@pytest.mark.parametrize("fault", ["snapshot", "duplicate", "selection_only"])
def test_resume_rejects_changed_or_ambiguous_evidence(
    tmp_path: Path, fault: str
) -> None:
    _, _, trials, source = setup_run(tmp_path)
    if fault == "snapshot":
        with (source / "dynamic-candidates.json").open("a", encoding="utf-8") as file:
            file.write(" ")
    elif fault == "duplicate":
        write_trials(source, trials + [trials[0]])
    else:
        data = json.loads((source / "summary.json").read_text())
        data["metadata"]["settings"]["selection_only"] = True
        (source / "summary.json").write_text(json.dumps(data))
    with pytest.raises(ValueError):
        load_plan(source)


def test_resume_rejects_changed_remote_model(tmp_path: Path) -> None:
    _, _, trials, source = setup_run(tmp_path)
    write_trials(source, trials[:-2])
    plan = load_plan(source)
    attempts = [trial.model_copy(deep=True) for trial in trials[-2:]]
    for trial in attempts:
        trial.generation.model = "different-model"
    with pytest.raises(ValueError, match="모델 이름"):
        combine(plan, attempts)
    # 완결 쌍이 없어도 원래 성공한 한쪽 응답의 모델은 비교 기준으로 남긴다.
    write_trials(source, trials[:1])
    plan = load_plan(source)
    assert not plan.reused
    with pytest.raises(ValueError, match="모델 이름"):
        combine(plan, attempts)
