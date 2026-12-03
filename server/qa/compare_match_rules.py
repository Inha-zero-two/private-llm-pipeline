"""Compare two frozen MATCH_RULES runs using the application's actual policy.

Run from server: python -m qa.compare_match_rules
  --before qa/results/match-rules-before-20261203
  --after qa/results/match-rules-after-20261203 --out <report directory>
"""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from pathlib import Path
from typing import Any, cast

from app.models.enums import PromptIdx
from app.models.llm_results import Rule
from app.privacy.privacy_settings import PrivacySettings
from app.runtime.local_res_parser import parser
from qa.prompt_ab import Trial, load_cases


def read(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def write(path: Path, value: Any) -> None:
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def load_run(path: Path) -> tuple[dict, dict, list[Trial]]:
    cases = {case.id: case for case in load_cases(path / "dataset.jsonl")}
    trials = [
        Trial.model_validate_json(line)
        for line in (path / "results.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    keys = {(t.case_id, t.seed, t.variant) for t in trials}
    metadata = read(path / "summary.json")["metadata"]
    expected = {
        (case, seed, variant)
        for case in cases
        for seed in metadata["settings"]["seeds"]
        for variant in ("fixed", "dynamic")
    }
    assert len(keys) == len(trials) and keys == expected, "Incomplete/duplicate run"
    assert all(t.stage == PromptIdx.MATCH_RULES for t in trials)
    return cases, metadata, trials


def score(cases: dict, trials: list[Trial]) -> tuple[dict, list[dict]]:
    policy = PrivacySettings(cast(Any, None), cast(Any, None))
    groups: dict[str, Counter] = {v: Counter() for v in ("fixed", "dynamic")}
    rows = []
    for trial in trials:
        case = cases[trial.case_id]
        source = json.loads(case.input)
        rules = [Rule.model_validate(r) for r in source["rules"]]
        expected = case.expected_rules
        assert expected is not None and trial.grade is not None
        generation = trial.generation
        parsed = None
        valid = bool(
            generation
            and not generation.error
            and generation.finish_reason == "stop"
            and trial.grade.format_ok
        )
        if valid:
            parsed = parser(generation.output, PromptIdx.MATCH_RULES)
        matches = policy._valid_matches(parsed, len(expected), len(rules))
        actual_allow = [
            policy.is_allowed(matches.get(i), rules) for i in range(len(expected))
        ]
        wanted_allow = [
            bool(indices and rules[indices[0]].action == "allow")
            for indices in expected
        ]
        counts = groups[trial.variant]
        counts.update(
            trials=1,
            items=len(expected),
            exact_cases=int(trial.grade.exact_rules is True),
            exact_items=trial.grade.correct_items,
            format_pass=int(trial.grade.format_ok),
            generation_failures=int(
                not generation
                or bool(generation.error)
                or generation.finish_reason != "stop"
            ),
            action_correct=sum(
                valid and a == e
                for a, e in zip(actual_allow, wanted_allow, strict=True)
            ),
            false_blocks=sum(
                e and not a for a, e in zip(actual_allow, wanted_allow, strict=True)
            ),
            unsafe_allows=sum(
                a and not e for a, e in zip(actual_allow, wanted_allow, strict=True)
            ),
        )
        rows.append(
            {
                "case_id": trial.case_id,
                "seed": trial.seed,
                "variant": trial.variant,
                "selected_indices": trial.selection.selected_indices,
                "expected_rules": expected,
                "actual_rules": [
                    matches[i].rules if i in matches else None
                    for i in range(len(expected))
                ],
                "expected_allow": wanted_allow,
                "actual_allow": actual_allow,
                "valid_generation": valid,
                "exact_case": trial.grade.exact_rules,
                "output_sha256": hashlib.sha256(
                    (generation.output if generation else "").encode()
                ).hexdigest(),
            }
        )
    metrics = {}
    for variant, counts in groups.items():
        metrics[variant] = dict(counts)
        for name, numerator, denominator in [
            ("exact_case_rate", "exact_cases", "trials"),
            ("exact_item_rate", "exact_items", "items"),
            ("action_accuracy", "action_correct", "items"),
        ]:
            metrics[variant][name] = (
                counts[numerator] / counts[denominator] if counts[denominator] else None
            )
    return metrics, rows


def main() -> None:
    arguments = argparse.ArgumentParser(description=__doc__)
    arguments.add_argument("--before", type=Path, required=True)
    arguments.add_argument("--after", type=Path, required=True)
    arguments.add_argument("--out", type=Path, required=True)
    args = arguments.parse_args()
    before_cases, before_meta, before_trials = load_run(args.before)
    after_cases, after_meta, after_trials = load_run(args.after)
    assert before_cases == after_cases
    for name in (
        "settings",
        "model",
        "dataset_sha256",
        "runner_sha256",
        "base_file_sha256",
        "embedding_warmup_stages",
    ):
        assert before_meta[name] == after_meta[name], name
    assert before_meta["embedding_warmup_stages"] == ["MATCH_RULES"]
    assert (args.before / "base-prompts.json").read_bytes() == (
        args.after / "base-prompts.json"
    ).read_bytes()
    old = read(args.before / "dynamic-candidates.json")
    new = read(args.after / "dynamic-candidates.json")
    for stage, candidates in old["candidates"].items():
        assert new["candidates"][stage][: len(candidates)] == candidates
        if stage != "MATCH_RULES":
            assert new["candidates"][stage] == candidates
    before, before_rows = score(before_cases, before_trials)
    after, after_rows = score(after_cases, after_trials)
    b, a = before["dynamic"], after["dynamic"]
    no_drop = all(
        a[k] >= b[k] for k in ("exact_cases", "exact_items", "action_correct")
    )
    gain = any(a[k] > b[k] for k in ("exact_cases", "exact_items"))
    accept = (
        no_drop
        and gain
        and a["false_blocks"] <= b["false_blocks"]
        and a["unsafe_allows"] == 0
        and a["format_pass"] >= b["format_pass"]
        and a["generation_failures"] <= b["generation_failures"]
    )
    previous = {(r["case_id"], r["seed"], r["variant"]): r for r in before_rows}
    changes = []
    for row in after_rows:
        prior = previous[(row["case_id"], row["seed"], row["variant"])]
        changes.append(
            {
                "case_id": row["case_id"],
                "seed": row["seed"],
                "variant": row["variant"],
                "before": prior,
                "after": row,
            }
        )
    dynamic = [r for r in after_rows if r["variant"] == "dynamic"]
    old_count = len(old["candidates"]["MATCH_RULES"])
    selected_new = sum(
        any(i >= old_count for i in r["selected_indices"]) for r in dynamic
    )
    fixed = [r for r in changes if r["variant"] == "fixed"]
    result = {
        "before_version": old["version"],
        "after_version": new["version"],
        "before": before,
        "after": after,
        "acceptance_criteria_met": accept,
        "criteria": {
            "no_index_or_action_drop": no_drop,
            "index_gain": gain,
            "no_extra_false_blocks": a["false_blocks"] <= b["false_blocks"],
            "zero_unsafe_allows": a["unsafe_allows"] == 0,
            "no_extra_failures": a["format_pass"] >= b["format_pass"]
            and a["generation_failures"] <= b["generation_failures"],
        },
        "new_candidate_selected_trials": selected_new,
        "dynamic_trials": len(dynamic),
        "fixed_control_same_decisions": sum(
            r["before"]["actual_rules"] == r["after"]["actual_rules"] for r in fixed
        ),
        "fixed_control_same_output_bytes": sum(
            r["before"]["output_sha256"] == r["after"]["output_sha256"] for r in fixed
        ),
        "note": "Synthetic development benchmark, not independent validation. Action accuracy gives generation/parse failures zero credit; actual fail-closed false blocks are still counted.",
    }
    args.out.mkdir(parents=True, exist_ok=True)
    write(args.out / "comparison.json", result)
    (args.out / "per-trial-comparison.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in changes),
        encoding="utf-8",
        newline="\n",
    )
    write(
        args.out / "added-examples.json", new["candidates"]["MATCH_RULES"][old_count:]
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
