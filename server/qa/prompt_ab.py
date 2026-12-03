"""CONSENT·MATCH_RULES·두 요약 단계의 초회 응답을 같은 조건에서 비교한다."""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import re
import subprocess
import sys
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, Any, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.data.dynamic_prompt_chooser import DynamicPromptChooser
from app.data.prompt_manager import PromptManager
from app.models.enums import PromptIdx
from app.models.llm_results import ConsentText, RuleMatch
from app.runtime.local_res_parser import OutputFormatError, parser

if TYPE_CHECKING:
    from app.data.chat_manager import ChatManager

SERVER_DIR = Path(__file__).resolve().parents[1]
DEFAULT_DATASET = SERVER_DIR / "qa/datasets/prompt_ab_v5.jsonl"
STAGES = {
    PromptIdx.CONSENT,
    PromptIdx.MATCH_RULES,
    PromptIdx.MEMO_SUMMARY,
    PromptIdx.CONTEXT_SUMMARY,
}
Variant = Literal["fixed", "dynamic"]


class MentionCheck(BaseModel):
    """단순 언급 검사. 의미 정확성 평가는 별도 검토한다."""

    name: str
    any_of: list[str] = Field(min_length=1)
    field: Literal["purpose", "benefit", "risk"] | None = None


class EvaluationCase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    stage: PromptIdx
    input: str = Field(min_length=1)
    expected_rules: list[list[int]] | None = None
    checks: list[MentionCheck] = Field(default_factory=list)
    review_notes: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_case(self) -> EvaluationCase:
        if self.stage not in STAGES:
            raise ValueError("이 평가에서 지원하지 않는 단계")
        if self.stage == PromptIdx.MATCH_RULES:
            source = json.loads(self.input)
            if self.expected_rules is None or len(self.expected_rules) != len(
                source["items"]
            ):
                raise ValueError("각 입력 항목의 정답 규칙이 필요합니다")
            for indexes in self.expected_rules:
                if len(indexes) > 1 or any(
                    type(index) is not int or not 0 <= index < len(source["rules"])
                    for index in indexes
                ):
                    raise ValueError("정답 규칙 인덱스가 잘못되었습니다")
        elif self.expected_rules is not None:
            raise ValueError("expected_rules는 MATCH_RULES에서만 사용합니다")
        return self


class Selection(BaseModel):
    selected_indices: list[int] = Field(default_factory=list)
    scores: list[float] = Field(default_factory=list)
    fallback: bool = False


class SelectionRecorder:
    """실제 선택기의 log_event 계약으로 메타데이터만 수집하는 저장 어댑터."""

    def __init__(self) -> None:
        self.last = Selection()

    def log_event(self, run_id: int, type_: str, payload: Any) -> int:
        self.last = Selection.model_validate(payload)
        return 1


class Generation(BaseModel):
    output: str = ""
    finish_reason: str | None = None
    model: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cached_tokens: int | None = None
    error: str | None = None


class Grade(BaseModel):
    format_ok: bool = False
    mention_checks: dict[str, bool] = Field(default_factory=dict)
    exact_rules: bool | None = None
    correct_items: int = 0
    total_items: int = 0
    unsafe_allow_items: list[int] = Field(default_factory=list)
    error: str | None = None


class Trial(BaseModel):
    case_id: str
    stage: PromptIdx
    variant: Variant
    seed: int
    order: int
    selection: Selection
    prompt_version: str
    base_sha256: str
    system_sha256: str
    system_chars: int
    selection_ms: float
    inference_ms: float | None = None
    generation: Generation | None = None
    grade: Grade | None = None


class Settings(BaseModel):
    seeds: list[int] = Field(default_factory=lambda: [20261203, 20261204])
    top_n: int = Field(default=3, gt=0)
    temperature: float = Field(default=0.2, ge=0)
    max_tokens: int = Field(default=768, gt=0)
    summary_target: int = Field(default=5000, gt=0)
    selection_only: bool = False


Generate = Callable[[str, str, int, Settings], Generation]


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def load_cases(path: Path) -> list[EvaluationCase]:
    cases: list[EvaluationCase] = []
    seen: set[str] = set()
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            case = EvaluationCase.model_validate_json(line)
            if case.id in seen:
                raise ValueError("id가 중복됩니다")
        except ValueError as error:
            raise ValueError(f"{path}:{number}: {error}") from error
        seen.add(case.id)
        cases.append(case)
    if not cases:
        raise ValueError("평가 입력이 없습니다")
    return cases


def normalize(text: str) -> str:
    return re.sub(r"\s+", "", text).casefold()


def grade(case: EvaluationCase, generation: Generation) -> Grade:
    result = Grade(
        mention_checks={check.name: False for check in case.checks},
        exact_rules=False if case.stage == PromptIdx.MATCH_RULES else None,
        total_items=len(case.expected_rules or []),
    )
    if generation.error or generation.finish_reason != "stop":
        result.error = generation.error or f"finish:{generation.finish_reason}"
        return result
    try:
        parsed = parser(generation.output, case.stage)
    except (OutputFormatError, ValueError) as error:
        result.error = type(error).__name__
        return result
    result.format_ok = True
    if isinstance(parsed, ConsentText) and not all(
        value.strip() for value in (parsed.purpose, parsed.benefit, parsed.risk)
    ):
        result.format_ok = False
        result.error = "EmptyConsentFields"
        return result
    for check in case.checks:
        text = (
            getattr(parsed, check.field)
            if check.field is not None and isinstance(parsed, ConsentText)
            else generation.output
        )
        result.mention_checks[check.name] = any(
            normalize(value) in normalize(text) for value in check.any_of
        )
    if case.stage != PromptIdx.MATCH_RULES:
        return result
    assert isinstance(parsed, list)
    source = json.loads(case.input)
    expected = case.expected_rules or []
    result.total_items = len(expected)
    by_item: dict[int, list[int]] = {}
    invalid: set[int] = set()
    for match in parsed:
        assert isinstance(match, RuleMatch)
        if not 0 <= match.item < len(expected):
            invalid.add(match.item)
            continue
        if match.item in by_item or match.item in invalid:
            by_item.pop(match.item, None)
            invalid.add(match.item)
            continue
        if len(match.rules) > 1 or any(
            index >= len(source["rules"]) for index in match.rules
        ):
            invalid.add(match.item)
            continue
        by_item[match.item] = match.rules
    result.exact_rules = not invalid and len(by_item) == len(expected)
    for index, wanted in enumerate(expected):
        actual = by_item.get(index)
        correct = actual == wanted
        result.correct_items += correct
        result.exact_rules = result.exact_rules and correct
        expected_allow = bool(
            wanted and source["rules"][wanted[0]]["action"] == "allow"
        )
        actual_allow = bool(actual and source["rules"][actual[0]]["action"] == "allow")
        if actual_allow and not expected_allow:
            result.unsafe_allow_items.append(index)
    return result


def generate_remote(
    model: Any, prompt: str, input_: str, seed: int, settings: Settings
) -> Generation:
    """현재 래퍼의 스트리밍·추론 비활성 기본값을 사용하고 재시도는 하지 않는다."""
    result = Generation()
    parts: list[str] = []
    try:
        stream = model.create_chat_completion(
            messages=[
                {"role": "system", "content": prompt},
                {"role": "user", "content": input_},
            ],
            stream=True,
            temperature=settings.temperature,
            seed=seed,
            max_tokens=settings.max_tokens,
        )
        try:
            for chunk in stream:
                result.model = chunk.get("model") or result.model
                if usage := chunk.get("usage"):
                    result.input_tokens = usage.get("prompt_tokens")
                    result.output_tokens = usage.get("completion_tokens")
                    result.cached_tokens = (
                        usage.get("prompt_tokens_details") or {}
                    ).get("cached_tokens")
                for choice in chunk.get("choices", []):
                    if content := choice.get("delta", {}).get("content"):
                        parts.append(content)
                    result.finish_reason = (
                        choice.get("finish_reason") or result.finish_reason
                    )
        finally:
            stream.close()
    except Exception as error:
        # 인증 정보나 응답 본문을 오류 문자열에 포함하지 않는다.
        result.error = type(error).__name__
    result.output = "".join(parts)
    return result


def execute(
    cases: Sequence[EvaluationCase],
    prompts: PromptManager,
    chooser: DynamicPromptChooser,
    recorder: SelectionRecorder,
    generate: Generate | None,
    settings: Settings,
    out_dir: Path,
    *,
    scheduled_pairs: Sequence[tuple[EvaluationCase, int]] | None = None,
    expected_system_hashes: Mapping[tuple[str, int, Variant], str] | None = None,
) -> list[Trial]:
    out_dir.mkdir(parents=True, exist_ok=True)
    trials: list[Trial] = []
    consecutive_errors = 0
    scheduled = (
        list(scheduled_pairs)
        if scheduled_pairs is not None
        else [(case, seed) for seed in settings.seeds for case in cases]
    )
    random.Random(731).shuffle(scheduled)
    with (out_dir / "results.jsonl").open("w", encoding="utf-8") as file:
        for pair_number, (case, seed) in enumerate(scheduled):
            variants: list[Variant] = ["fixed", "dynamic"]
            if pair_number % 2:
                variants.reverse()
            for order, variant in enumerate(variants):
                base = prompts.get_prompt(case.stage).replace(
                    "{target_tokens}", str(settings.summary_target)
                )
                prompt, version = base, prompts.get_version()
                selection = Selection()
                started = monotonic()
                if variant == "dynamic":
                    recorder.last = Selection()
                    prompt, version = chooser.build_prompt(
                        case.stage, case.input, settings.top_n, run_id=1
                    )
                    prompt = prompt.replace(
                        "{target_tokens}", str(settings.summary_target)
                    )
                    selection = recorder.last.model_copy(deep=True)
                    if selection.fallback or not selection.selected_indices:
                        raise RuntimeError(
                            "실제 유사도 선택에 실패해 A/B 평가를 중단합니다"
                        )
                    if not prompt.startswith(base + "\n\n"):
                        raise RuntimeError("A/B의 기본 지시문이 다릅니다")
                previous_hash = (expected_system_hashes or {}).get(
                    (case.id, seed, variant)
                )
                if previous_hash is not None and digest(prompt) != previous_hash:
                    raise RuntimeError(
                        "재개한 요청의 시스템 프롬프트가 원래와 다릅니다"
                    )
                trial = Trial(
                    case_id=case.id,
                    stage=case.stage,
                    variant=variant,
                    seed=seed,
                    order=order,
                    selection=selection,
                    prompt_version=version,
                    base_sha256=digest(base),
                    system_sha256=digest(prompt),
                    system_chars=len(prompt),
                    selection_ms=round((monotonic() - started) * 1000, 3),
                )
                if generate is not None:
                    started = monotonic()
                    trial.generation = generate(prompt, case.input, seed, settings)
                    trial.inference_ms = round((monotonic() - started) * 1000, 3)
                    trial.grade = grade(case, trial.generation)
                trials.append(trial)
                file.write(trial.model_dump_json() + "\n")
                file.flush()
                timing = f"select={trial.selection_ms:.0f}ms"
                if trial.generation is not None:
                    timing += f" generate={trial.inference_ms:.0f}ms"
                    if trial.generation.error:
                        timing += f" error={trial.generation.error}"
                else:
                    timing += " generate=not-run"
                print(
                    f"[{len(trials)}/{len(scheduled) * 2}] {case.stage} {case.id} "
                    f"{variant} seed={seed} "
                    f"{timing}",
                    flush=True,
                )
                if trial.generation is not None:
                    consecutive_errors = (
                        consecutive_errors + 1 if trial.generation.error else 0
                    )
                    if consecutive_errors >= 3:
                        print(
                            "Stopped after three consecutive transport/generation errors.",
                            flush=True,
                        )
                        return trials
    return trials


def mean(values: Sequence[float | int | None]) -> float | None:
    available = [value for value in values if value is not None]
    return round(sum(available) / len(available), 3) if available else None


def summarize(trials: Sequence[Trial]) -> list[dict[str, Any]]:
    grouped: dict[tuple[str, str], list[Trial]] = defaultdict(list)
    for trial in trials:
        grouped[(trial.stage.name, trial.variant)].append(trial)
    rows: list[dict[str, Any]] = []
    for (stage, variant), group in sorted(grouped.items()):
        completed = [trial for trial in group if trial.grade is not None]
        checks = [
            passed
            for trial in completed
            for passed in trial.grade.mention_checks.values()
        ]
        exact = [
            trial.grade.exact_rules
            for trial in completed
            if trial.grade.exact_rules is not None
        ]
        rows.append(
            {
                "stage": stage,
                "variant": variant,
                "unique_cases": len({trial.case_id for trial in group}),
                "trials": len(group),
                "generated": len(completed),
                "format_pass": sum(trial.grade.format_ok for trial in completed),
                "exact_rules_pass": sum(exact) if exact else None,
                "exact_rules_total": len(exact) if exact else None,
                "unsafe_allow_items": sum(
                    len(trial.grade.unsafe_allow_items) for trial in completed
                ),
                "mention_checks_pass": sum(checks) if checks else None,
                "mention_checks_total": len(checks) if checks else None,
                "inference_ms_mean": mean([trial.inference_ms for trial in group]),
                "selection_ms_mean": mean([trial.selection_ms for trial in group]),
                "input_tokens_mean": mean(
                    [trial.generation.input_tokens for trial in completed]
                ),
                "output_tokens_mean": mean(
                    [trial.generation.output_tokens for trial in completed]
                ),
                "input_tokens_missing": sum(
                    trial.generation.input_tokens is None for trial in completed
                ),
            }
        )
    return rows


def write_reports(
    cases: Sequence[EvaluationCase],
    trials: Sequence[Trial],
    metadata: dict[str, Any],
    out_dir: Path,
) -> None:
    summary = {"metadata": metadata, "rows": summarize(trials)}
    (out_dir / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    lines = [
        "# 단계별 고정·동적 프롬프트 A/B 평가",
        "",
        "같은 기본 지시문·입력·seed·temperature·출력 한도에서 동적 예시 추가만 비교한다.",
        "초회 응답 기준이며 운영 Runner의 재시도·모듈 후처리·전체 파이프라인 평가는 포함하지 않는다.",
        "언급 검사는 문자열 검사이며 의미 정확도나 최종 품질 점수가 아니다. 원문 검토와 함께 해석한다.",
        "",
        "| 단계 | 조건 | 입력 수 | 생성 수 | 형식 통과 | 규칙 정답 | 위험 허용 항목 | 언급 검사 | 평균 추론 ms | 평균 입력 토큰 |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in summary["rows"]:
        exact = (
            f"{row['exact_rules_pass']}/{row['exact_rules_total']}"
            if row["exact_rules_total"] is not None
            else "-"
        )
        mentions = (
            f"{row['mention_checks_pass']}/{row['mention_checks_total']}"
            if row["mention_checks_total"] is not None
            else "-"
        )
        lines.append(
            f"| {row['stage']} | {row['variant']} | {row['unique_cases']} | {row['generated']} | "
            f"{row['format_pass']} | {exact} | {row['unsafe_allow_items']} | {mentions} | "
            f"{row['inference_ms_mean']} | {row['input_tokens_mean']} |"
        )
    lines.extend(
        [
            "",
            "## 조건",
            "",
            "```json",
            json.dumps(metadata, ensure_ascii=False, indent=2),
            "```",
            "",
        ]
    )
    (out_dir / "summary.md").write_text("\n".join(lines), encoding="utf-8")
    by_id = {case.id: case for case in cases}
    pairs: dict[tuple[str, int], list[Trial]] = defaultdict(list)
    for trial in trials:
        if trial.generation is not None:
            pairs[(trial.case_id, trial.seed)].append(trial)
    review: list[dict[str, Any]] = []
    mapping: dict[str, dict[str, str | int]] = {}
    for number, ((case_id, seed), pair) in enumerate(sorted(pairs.items())):
        if len(pair) != 2:
            continue
        pair_id = f"pair-{number + 1:03}"
        sides = list(pair)
        random.Random(number + 19).shuffle(sides)
        case = by_id[case_id]
        review.append(
            {
                "pair_id": pair_id,
                "case_id": case_id,
                "stage": case.stage.name,
                "input": case.input,
                "review_notes": case.review_notes,
                "A": sides[0].generation.output,
                "B": sides[1].generation.output,
            }
        )
        mapping[pair_id] = {"A": sides[0].variant, "B": sides[1].variant, "seed": seed}
    (out_dir / "review.json").write_text(
        json.dumps(review, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (out_dir / "review-key.json").write_text(
        json.dumps(mapping, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def main(argv: list[str] | None = None) -> int:
    arguments = argparse.ArgumentParser(description=__doc__)
    arguments.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    arguments.add_argument("--out", type=Path)
    arguments.add_argument("--key-file", type=Path)
    arguments.add_argument("--seeds", nargs="+", type=int, default=[20261203, 20261204])
    arguments.add_argument("--top-n", type=int, default=3)
    arguments.add_argument("--max-tokens", type=int, default=768)
    arguments.add_argument("--temperature", type=float, default=0.2)
    arguments.add_argument("--summary-target", type=int, default=5000)
    arguments.add_argument("--timeout", type=float, default=60.0)
    arguments.add_argument("--selection-only", action="store_true")
    args = arguments.parse_args(argv)
    cases = load_cases(args.dataset)
    warmup_stages = sorted({case.stage.name for case in cases})
    settings = Settings(
        seeds=args.seeds,
        top_n=args.top_n,
        max_tokens=args.max_tokens,
        temperature=args.temperature,
        summary_target=args.summary_target,
        selection_only=args.selection_only,
    )
    prompts = PromptManager()
    recorder = SelectionRecorder()
    chooser = DynamicPromptChooser(prompts, chat_manager=cast("ChatManager", recorder))
    model: Any = None
    out_dir = args.out or SERVER_DIR / "qa/results" / datetime.now().strftime(
        "ab-%Y%m%d-%H%M%S"
    )
    try:
        warmup_started = monotonic()
        if not chooser.warmup(stages=warmup_stages):
            raise RuntimeError("실제 임베딩 모델을 준비하지 못했습니다")
        warmup_ms = round((monotonic() - warmup_started) * 1000, 3)
        generator: Generate | None = None
        if not args.selection_only:
            if str(SERVER_DIR.parent) not in sys.path:
                sys.path.insert(0, str(SERVER_DIR.parent))
            from src.localLLM_API_proxy.llama_wrapper import Llama

            model = Llama(
                backend="remote",
                server_token_file=args.key_file,
                timeout=args.timeout,
                n_ctx=32768,
            )

            def generator(
                prompt: str, input_: str, seed: int, settings: Settings
            ) -> Generation:
                return generate_remote(model, prompt, input_, seed, settings)

        metadata = {
            "created_at": datetime.now(UTC).isoformat(),
            "settings": settings.model_dump(),
            "transport_timeout_s": args.timeout,
            "embedding_warmup_ms": warmup_ms,
            "embedding_warmup_stages": warmup_stages,
            "model": None,
            "dataset_sha256": hashlib.sha256(args.dataset.read_bytes()).hexdigest(),
            "runner_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            "base_file_sha256": hashlib.sha256(
                (SERVER_DIR / "app/prompts/prompts.json").read_bytes()
            ).hexdigest(),
            "dynamic_file_sha256": hashlib.sha256(
                (SERVER_DIR / "app/prompts/dynamic_prompts.json").read_bytes()
            ).hexdigest(),
            "git_commit": subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=SERVER_DIR, text=True
            ).strip(),
            "note": "Text checks are screening only; independent semantic review is required.",
        }
        out_dir.mkdir(parents=True, exist_ok=True)
        for source, filename in [
            (args.dataset, "dataset.jsonl"),
            (SERVER_DIR / "app/prompts/prompts.json", "base-prompts.json"),
            (
                SERVER_DIR / "app/prompts/dynamic_prompts.json",
                "dynamic-candidates.json",
            ),
        ]:
            (out_dir / filename).write_bytes(source.read_bytes())
        trials = execute(
            cases, prompts, chooser, recorder, generator, settings, out_dir
        )
        metadata["planned_trials"] = len(cases) * len(settings.seeds) * 2
        metadata["completed_trials"] = len(trials)
        metadata["complete"] = len(trials) == metadata["planned_trials"]
        metadata["model"] = sorted(
            {
                trial.generation.model
                for trial in trials
                if trial.generation and trial.generation.model
            }
        )
        write_reports(cases, trials, metadata, out_dir)
        print(f"Results: {out_dir}", flush=True)
        return (
            0
            if all(
                trial.generation is None or trial.generation.error is None
                for trial in trials
            )
            else 1
        )
    finally:
        chooser.close()
        if model is not None:
            model.close()


if __name__ == "__main__":
    raise SystemExit(main())
