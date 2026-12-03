"""Run the DETECT chooser on labeled retrieval probes without generating an answer."""

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any, cast

from app.config import DEFAULT_DYNAMIC_TOP_N
from app.data.dynamic_prompt_chooser import (
    DEFAULT_DYNAMIC_PROMPT_FILE,
    DynamicPromptChooser,
)
from app.data.prompt_manager import PromptManager
from app.models.enums import PromptIdx


class SelectionLog:
    def __init__(self) -> None:
        self.payload: dict[str, Any] = {}

    def log_event(self, run_id: int, type_: str, payload: dict[str, Any]) -> int:
        self.payload = payload
        return 1


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("probes", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--candidates", type=Path, default=DEFAULT_DYNAMIC_PROMPT_FILE)
    parser.add_argument("--top-n", type=int, default=DEFAULT_DYNAMIC_TOP_N)
    parser.add_argument("--threshold", type=float, default=0.65)
    args = parser.parse_args()
    if args.top_n < 1 or not -1 <= args.threshold <= 1:
        parser.error("top-n must be positive and threshold must be between −1 and 1")

    config = json.loads(args.candidates.read_text(encoding="utf-8"))
    queries = [row["query"] for row in config["candidates"]["DETECT"]]
    probes = json.loads(args.probes.read_text(encoding="utf-8"))
    log = SelectionLog()
    chooser = DynamicPromptChooser(
        PromptManager(),
        dynamic_prompt_file=args.candidates,
        chat_manager=cast(Any, log),
    )
    observations = []
    try:
        if not chooser.warmup():
            raise RuntimeError("Could not precompute candidate embeddings")
        for probe in probes:
            expected = probe["expected_indices"]
            if not expected or any(not 0 <= index < len(queries) for index in expected):
                raise ValueError(f"Invalid expected indices in {probe['id']}")
            log.payload = {}
            # Ask for the whole ranking, then take the same prefix as production.
            chooser.build_prompt(
                PromptIdx.DETECT, probe["input"], len(queries), run_id=1
            )
            selection = log.payload
            if (
                not selection
                or selection["fallback"]
                or len(selection["scores"]) != len(queries)
            ):
                raise RuntimeError(f"Real embedding selection failed for {probe['id']}")
            ranking = [
                {"index": index, "query": queries[index], "cosine": score}
                for index, score in zip(
                    selection["selected_indices"], selection["scores"], strict=True
                )
            ]
            top = ranking[: args.top_n]
            relevant = [item for item in top if item["index"] in expected]
            observations.append(
                {
                    **probe,
                    "selected": top,
                    "ranking": ranking,
                    "relevant_at_1": top[0]["index"] in expected,
                    "relevant_at_n": bool(relevant),
                    "relevant_at_n_above_threshold": any(
                        item["cosine"] >= args.threshold for item in relevant
                    ),
                    "preferred_rank": next(
                        rank
                        for rank, item in enumerate(ranking, 1)
                        if item["index"] == expected[0]
                    ),
                }
            )
    finally:
        chooser.close()

    summary = {
        "cases": len(observations),
        "top_n": args.top_n,
        "threshold": args.threshold,
        "candidate_version": config["version"],
        "candidate_sha256": hashlib.sha256(args.candidates.read_bytes()).hexdigest(),
        "probes_sha256": hashlib.sha256(args.probes.read_bytes()).hexdigest(),
        "relevant_at_1": sum(row["relevant_at_1"] for row in observations),
        "relevant_at_n": sum(row["relevant_at_n"] for row in observations),
        "relevant_at_n_above_threshold": sum(
            row["relevant_at_n_above_threshold"] for row in observations
        ),
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(
        json.dumps(
            {"summary": summary, "probes": observations}, ensure_ascii=False, indent=2
        )
        + "\n",
        encoding="utf-8",
    )
    print(json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    main()
