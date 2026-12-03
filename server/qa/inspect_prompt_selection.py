"""실제 임베딩으로 검색 표현과 선택 예시만 기록한다. 생성 모델은 호출하지 않는다."""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any, cast

from app.config import EMBEDDING_GEMMA2_REPO
from app.data.dynamic_prompt_chooser import (
    DEFAULT_DYNAMIC_PROMPT_FILE,
    DynamicPromptChooser,
)
from app.data.prompt_manager import DEFAULT_PROMPT_FILE, PromptManager
from app.data.prompt_retrieval import retrieval_text
from app.models.enums import PromptIdx

SERVER_DIR = Path(__file__).resolve().parents[1]


class Recorder:
    last: dict[str, Any]

    def __init__(self) -> None:
        self.last = {}

    def log_event(self, run_id: int, type_: str, payload: Any) -> int:
        self.last = payload
        return 1


def main() -> None:
    arguments = argparse.ArgumentParser(description=__doc__)
    arguments.add_argument("--dataset", type=Path, required=True)
    arguments.add_argument("--out", type=Path, required=True)
    args = arguments.parse_args()
    cases = [
        json.loads(line)
        for line in args.dataset.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    recorder = Recorder()
    chooser = DynamicPromptChooser(PromptManager(), chat_manager=cast(Any, recorder))
    results = []
    try:
        if not chooser.warmup():
            raise RuntimeError("실제 임베딩 모델을 준비하지 못했습니다")
        for case in cases:
            stage = PromptIdx(case["stage"])
            source = case["input"]
            system, version = chooser.build_prompt(stage, source, 3, run_id=1)
            selection = recorder.last
            if not selection or selection.get("fallback"):
                raise RuntimeError("실제 검색 실패를 폴백 성공으로 표시하지 않습니다")
            indices = selection["selected_indices"]
            expected = case["expected_candidate"]
            results.append(
                {
                    **case,
                    "search_target": retrieval_text(stage, source),
                    "selected_indices": indices,
                    "selected_queries": [
                        chooser._candidates[stage.name][i].query for i in indices
                    ],
                    "scores": selection["scores"],
                    "expected_in_top3": expected in indices,
                    "fallback": selection["fallback"],
                    "prompt_version": version,
                    "system_sha256": hashlib.sha256(system.encode()).hexdigest(),
                }
            )
        metadata = {
            "reference": "a536145bb21e31fa5f81f5e17ad9fa444946e93e",
            "git_commit": subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=SERVER_DIR, text=True
            ).strip(),
            "embedding_model": EMBEDDING_GEMMA2_REPO,
            "cases": len(cases),
            "expected_in_top3": sum(row["expected_in_top3"] for row in results),
            "generation_calls": 0,
            "files": {
                str(p.relative_to(SERVER_DIR)): hashlib.sha256(
                    p.read_bytes()
                ).hexdigest()
                for p in [
                    DEFAULT_DYNAMIC_PROMPT_FILE,
                    DEFAULT_PROMPT_FILE,
                    Path(__file__),
                    SERVER_DIR / "app/data/prompt_retrieval.py",
                    args.dataset.resolve(),
                ]
            },
            "note": "Hand-written retrieval smoke checks; not generation accuracy or independent validation.",
        }
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(
            json.dumps(
                {"metadata": metadata, "results": results}, ensure_ascii=False, indent=2
            )
            + "\n",
            encoding="utf-8",
            newline="\n",
        )
        print(json.dumps(metadata, ensure_ascii=False, indent=2))
    finally:
        chooser.close()


if __name__ == "__main__":
    main()
