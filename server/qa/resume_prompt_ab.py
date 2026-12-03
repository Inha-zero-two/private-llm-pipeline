"""실패·미실행 비교 쌍만 같은 조건으로 재개하고 원래 시도 기록은 보존한다."""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, Any, cast

from pydantic import BaseModel

from app.data.dynamic_prompt_chooser import (
    DEFAULT_DYNAMIC_PROMPT_FILE,
    DynamicPromptChooser,
)
from app.data.prompt_manager import DEFAULT_PROMPT_FILE, PromptManager
from qa import prompt_ab
from qa.prompt_ab import (
    SERVER_DIR,
    EvaluationCase,
    Generation,
    SelectionRecorder,
    Settings,
    Trial,
    digest,
    execute,
    generate_remote,
    load_cases,
    write_reports,
)

if TYPE_CHECKING:
    from app.data.chat_manager import ChatManager


class ResumePlan(BaseModel):
    metadata: dict[str, Any]
    settings: Settings
    cases: list[EvaluationCase]
    previous: list[Trial]
    reused: list[Trial]
    pending: list[tuple[str, int]]


def file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_plan(source: Path) -> ResumePlan:
    metadata = json.loads((source / "summary.json").read_text(encoding="utf-8"))[
        "metadata"
    ]
    settings = Settings.model_validate(metadata["settings"])
    if settings.selection_only:
        raise ValueError("선택 전용 실행은 생성 평가로 재개하지 않습니다")
    if not settings.seeds or len(set(settings.seeds)) != len(settings.seeds):
        raise ValueError("원래 seed 목록이 비어 있거나 중복됩니다")
    for name, snapshot, current in [
        ("base_file_sha256", "base-prompts.json", DEFAULT_PROMPT_FILE),
        ("dynamic_file_sha256", "dynamic-candidates.json", DEFAULT_DYNAMIC_PROMPT_FILE),
        ("dataset_sha256", "dataset.jsonl", source / "dataset.jsonl"),
    ]:
        if file_hash(source / snapshot) != metadata[name]:
            raise ValueError(f"원래 실행의 {snapshot} 해시가 다릅니다")
        if file_hash(current) != metadata[name]:
            raise ValueError(
                "기본 지시문·후보가 변경되어 같은 평가로 재개할 수 없습니다"
            )
    cases = load_cases(source / "dataset.jsonl")
    by_id = {case.id: case for case in cases}
    if metadata["planned_trials"] != len(cases) * len(settings.seeds) * 2:
        raise ValueError("원래 실행의 계획 수가 데이터·seed와 다릅니다")
    previous = [
        Trial.model_validate_json(line)
        for line in (source / "results.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    by_key: dict[tuple[str, int, str], Trial] = {}
    prompts = PromptManager()
    candidates = json.loads(DEFAULT_DYNAMIC_PROMPT_FILE.read_text(encoding="utf-8"))[
        "candidates"
    ]
    for trial in previous:
        key = trial.case_id, trial.seed, trial.variant
        if key in by_key or trial.case_id not in by_id:
            raise ValueError("중복되거나 알 수 없는 원래 평가 기록입니다")
        if (
            trial.seed not in settings.seeds
            or trial.stage != by_id[trial.case_id].stage
        ):
            raise ValueError("원래 기록의 단계·seed가 계획과 다릅니다")
        base = prompts.get_prompt(trial.stage)
        system = base
        if trial.variant == "dynamic":
            indexes = trial.selection.selected_indices
            if trial.selection.fallback or len(indexes) != min(
                settings.top_n, len(candidates[trial.stage.name])
            ):
                raise ValueError("원래 실행에 실제 선택이 아닌 기록이 있습니다")
            if len(set(indexes)) != len(indexes) or any(
                not 0 <= index < len(candidates[trial.stage.name]) for index in indexes
            ):
                raise ValueError("원래 후보 인덱스가 잘못되었습니다")
            selected = [
                candidates[trial.stage.name][index]["prompt"] for index in indexes
            ]
            system += "\n\n" + "\n\n".join(
                "\n".join(value) if isinstance(value, list) else value
                for value in selected
            )
        base = base.replace("{target_tokens}", str(settings.summary_target))
        system = system.replace("{target_tokens}", str(settings.summary_target))
        if digest(base) != trial.base_sha256 or digest(system) != trial.system_sha256:
            raise ValueError("원래 기록의 프롬프트 해시가 내용과 다릅니다")
        by_key[key] = trial
    pending = []
    reusable = set()
    for seed in settings.seeds:
        for case in cases:
            pair = [
                by_key.get((case.id, seed, variant)) for variant in ("fixed", "dynamic")
            ]
            # 형식·정책 오답이나 length 종료는 재시도해 지우지 않는다.
            if all(
                trial is not None
                and trial.generation is not None
                and trial.generation.error is None
                for trial in pair
            ):
                reusable.add((case.id, seed))
            else:
                pending.append((case.id, seed))
    return ResumePlan(
        metadata=metadata,
        settings=settings,
        cases=cases,
        previous=previous,
        reused=[t for t in previous if (t.case_id, t.seed) in reusable],
        pending=pending,
    )


def combine(plan: ResumePlan, attempts: list[Trial]) -> list[Trial]:
    expected = {
        (case_id, seed, v)
        for case_id, seed in plan.pending
        for v in ("fixed", "dynamic")
    }
    keys = [(t.case_id, t.seed, t.variant) for t in attempts]
    if len(set(keys)) != len(keys) or not set(keys) <= expected:
        raise ValueError("재개 결과에 중복 또는 예정하지 않은 요청이 있습니다")
    models = {
        t.generation.model
        for t in plan.previous + attempts
        if t.generation is not None and t.generation.model
    }
    if len(models) > 1:
        raise ValueError("원격 모델 이름이 달라 두 실행을 같은 결과로 합치지 않습니다")
    return plan.reused + attempts


def main(argv: list[str] | None = None) -> int:
    arguments = argparse.ArgumentParser(description=__doc__)
    arguments.add_argument("--from", dest="source", required=True, type=Path)
    arguments.add_argument("--out", required=True, type=Path)
    arguments.add_argument("--key-file", type=Path)
    arguments.add_argument("--timeout", type=float, default=60.0)
    args = arguments.parse_args(argv)
    plan = load_plan(args.source)
    if not plan.pending:
        print("No missing or transport-failed pairs to resume.")
        return 0
    if args.out.exists() and any(args.out.iterdir()):
        raise ValueError("원래 기록을 보존하도록 비어 있는 새 출력 폴더를 지정하세요")
    if args.out.resolve() == args.source.resolve():
        raise ValueError("원래 실행 폴더에는 덮어쓸 수 없습니다")
    print(
        f"Reusing {len(plan.reused)} records; retrying {len(plan.pending)} complete A/B pairs.",
        flush=True,
    )
    recorder = SelectionRecorder()
    chooser = DynamicPromptChooser(
        PromptManager(), chat_manager=cast("ChatManager", recorder)
    )
    model: Any = None
    try:
        started = monotonic()
        if not chooser.warmup(stages=plan.metadata.get("embedding_warmup_stages")):
            raise RuntimeError("실제 임베딩 모델을 준비하지 못했습니다")
        warmup_ms = round((monotonic() - started) * 1000, 3)
        if str(SERVER_DIR.parent) not in sys.path:
            sys.path.insert(0, str(SERVER_DIR.parent))
        from src.localLLM_API_proxy.llama_wrapper import Llama

        model = Llama(
            backend="remote",
            server_token_file=args.key_file,
            timeout=args.timeout,
            n_ctx=32768,
        )

        def generate(
            prompt: str, input_: str, seed: int, settings: Settings
        ) -> Generation:
            return generate_remote(model, prompt, input_, seed, settings)

        args.out.mkdir(parents=True, exist_ok=True)
        for filename in [
            "dataset.jsonl",
            "base-prompts.json",
            "dynamic-candidates.json",
        ]:
            (args.out / filename).write_bytes((args.source / filename).read_bytes())
        by_id = {case.id: case for case in plan.cases}
        attempts = execute(
            plan.cases,
            PromptManager(),
            chooser,
            recorder,
            generate,
            plan.settings,
            args.out,
            scheduled_pairs=[(by_id[case_id], seed) for case_id, seed in plan.pending],
            expected_system_hashes={
                (t.case_id, t.seed, t.variant): t.system_sha256 for t in plan.previous
            },
        )
        (args.out / "results.jsonl").rename(args.out / "new-attempts.jsonl")
        previous_attempts = args.source / "attempts.jsonl"
        if not previous_attempts.exists():
            previous_attempts = args.source / "results.jsonl"
        history = previous_attempts.read_text(encoding="utf-8").rstrip("\n")
        (args.out / "attempts.jsonl").write_text(
            history + "\n" + "".join(t.model_dump_json() + "\n" for t in attempts),
            encoding="utf-8",
        )
        (args.out / "source-results.jsonl").write_bytes(
            (args.source / "results.jsonl").read_bytes()
        )
        combined = combine(plan, attempts)
        (args.out / "results.jsonl").write_text(
            "".join(t.model_dump_json() + "\n" for t in combined), encoding="utf-8"
        )
        metadata = {
            **plan.metadata,
            "created_at": datetime.now(UTC).isoformat(),
            "source_created_at": plan.metadata["created_at"],
            "transport_timeout_s": args.timeout,
            "source_git_commit": plan.metadata["git_commit"],
            "git_commit": subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=SERVER_DIR, text=True
            ).strip(),
            "resume_source": args.source.name,
            "source_results_sha256": file_hash(args.source / "results.jsonl"),
            "source_runner_sha256": plan.metadata["runner_sha256"],
            "runner_sha256": file_hash(Path(prompt_ab.__file__)),
            "resume_runner_sha256": file_hash(Path(__file__)),
            "wrapper_sha256": file_hash(
                SERVER_DIR.parent / "src/localLLM_API_proxy/llama_wrapper.py"
            ),
            "embedding_warmup_ms": warmup_ms,
            "reused_trials": len(plan.reused),
            "resumed_pairs": len(plan.pending),
            "new_attempts": len(attempts),
            "completed_trials": len(combined),
            "model": sorted(
                {
                    t.generation.model
                    for t in combined
                    if t.generation is not None and t.generation.model
                }
            ),
            "complete": len(combined) == plan.metadata["planned_trials"],
            "attempts_total": len(history.splitlines()) + len(attempts),
            "transport_errors_total": sum(
                bool((json.loads(line).get("generation") or {}).get("error"))
                for line in (args.out / "attempts.jsonl")
                .read_text(encoding="utf-8")
                .splitlines()
            ),
            "resume_policy": "Retry both conditions only for missing or generation-error pairs; retain completed quality and length failures. Original attempts are preserved separately.",
        }
        write_reports(plan.cases, combined, metadata, args.out)
        print(f"Results: {args.out}", flush=True)
        return (
            0
            if metadata["complete"]
            and all(t.generation and not t.generation.error for t in combined)
            else 1
        )
    finally:
        chooser.close()
        if model is not None:
            model.close()


if __name__ == "__main__":
    raise SystemExit(main())
