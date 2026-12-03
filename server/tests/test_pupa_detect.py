"""CSV 정답·동적 검출 경로·실패 분모를 실제 모델 호출 없이 검사한다."""

import csv
from pathlib import Path
from typing import Any, cast

import pytest

from app.data.dynamic_prompt_chooser import DynamicPromptChooser
from app.data.prompt_manager import PromptManager
from app.models.enums import PromptIdx
from app.models.llm_results import DetectedItem
from qa.pupa_detect import (
    PupaSample,
    Recorder,
    aggregate,
    contains_unit,
    evaluate,
    load_csv,
    score,
)


def test_csv_preserves_duplicate_conversations_and_separates_reference_answer(
    tmp_path: Path,
) -> None:
    path = tmp_path / "pupa.csv"
    with path.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(
            file,
            fieldnames=[
                "conversation_hash",
                "predicted_category",
                "user_query",
                "pii_units",
                "target_response",
            ],
        )
        writer.writeheader()
        for text in ["I am John Smith", "John Smith is here"]:
            writer.writerow(
                {
                    "conversation_hash": "same-id",
                    "predicted_category": "job",
                    "user_query": text,
                    "pii_units": "John Smith||john smith",
                    "target_response": "DO_NOT_SEND_REFERENCE_ANSWER",
                }
            )
    rows = load_csv(path)
    assert len(rows) == 2 and rows[0].id != rows[1].id
    assert rows[0].raw_gold_count == 2 and len(rows[0].gold) == 1
    assert rows[0].text == "I am John Smith"
    assert "DO_NOT_SEND" not in rows[0].model_dump_json()


@pytest.mark.parametrize(
    ("container", "unit", "expected"),
    [
        ("John Smith", "John", True),
        ("John", "John Smith", False),
        ("Texas", "a", False),
        ("Ask D now", "d", True),
        ("University of Seoul", "University", True),
        ("", "", False),
    ],
)
def test_coverage_has_direction_and_word_boundaries(
    container: str, unit: str, expected: bool
) -> None:
    assert contains_unit(container, unit) == expected


def test_strict_and_coverage_metrics_are_distinct() -> None:
    s = score(["JOHN", "John Smith"], ["John Smith"])
    assert s["tp"] == 1 and s["fn"] == 1 and s["covered_gold"] == 2
    assert score(["010-1234"], ["0101234"])["tp"] == 0
    assert score(["Ｊｏｈｎ　Smith"], ["john smith"])["tp"] == 1


@pytest.mark.parametrize("failed", [False, True])
def test_evaluation_reaches_dynamic_detector_and_retains_failed_gold(
    failed: bool,
) -> None:
    prompts, recorder = PromptManager(), Recorder()
    chooser = DynamicPromptChooser(
        prompts,
        chat_manager=cast(Any, recorder),
        embedder=lambda texts: [[1.0, 0.0] for _ in texts],
    )

    class Runner:
        last_result: Any = None

        def request(
            self, run_id: int, text: str, stage: PromptIdx, chat_id: int, **options: Any
        ) -> Any:
            assert stage == PromptIdx.DETECT and text == "I am John Smith"
            assert "Example:" in options["system_prompt"]
            assert "+dyn:" in options["prompt_version"]
            if failed:
                raise ConnectionError("test failure")
            self.last_result = (
                [DetectedItem(text="John Smith", category=0)],
                True,
                11,
                9,
                "stop",
            )
            return self.last_result

    sample = PupaSample(
        id="row1",
        row=1,
        conversation_hash="hash",
        domain="job",
        text="I am John Smith",
        gold=["john smith", "not-in-source"],
        raw_gold_count=2,
    )
    row = evaluate(sample, Runner(), chooser, recorder, 2)
    chooser.close()
    assert len(row["selection"]["selected_indices"]) == 2
    assert row["nonverbatim_gold"] == ["not-in-source"]
    summary = aggregate([row])
    assert summary["gold"] == 2
    assert summary["tp"] == (0 if failed else 1)
    assert summary["recall"] == (0 if failed else 0.5)
    assert summary["failed"] == int(failed)
