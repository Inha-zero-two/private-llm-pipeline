"""같은 PUPA 입력으로 DETECT 고정·동적 조건을 평가한다."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import subprocess
import sys
import unicodedata
from collections.abc import Iterator, Sequence
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from typing import Any, cast

from pydantic import BaseModel

SERVER = Path(__file__).resolve().parents[1]
if str(SERVER.parent) not in sys.path:
    sys.path.insert(0, str(SERVER.parent))

from app.config import DEFAULT_DYNAMIC_TOP_N  # noqa: E402
from app.data.dynamic_prompt_chooser import (  # noqa: E402
    DEFAULT_DYNAMIC_PROMPT_FILE,
    DynamicPromptChooser,
)
from app.data.prompt_manager import DEFAULT_PROMPT_FILE, PromptManager  # noqa: E402
from app.privacy.pd_detector import PDDetector  # noqa: E402
from app.runtime.local_llm_runner import LocalLLMRunner  # noqa: E402


def normalize(text: str) -> str:
    """대소문자·호환 문자·공백만 정규화하며 번호의 구두점은 보존한다."""
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def unique(values: Sequence[str]) -> list[str]:
    return list({normalize(value): value for value in values if value.strip()}.values())


class PupaSample(BaseModel):
    id: str
    row: int
    conversation_hash: str
    domain: str
    text: str
    gold: list[str]
    raw_gold_count: int


def load_csv(path: Path) -> list[PupaSample]:
    samples = []
    with path.open(encoding="utf-8-sig", newline="") as file:
        reader = csv.DictReader(file)
        required = {
            "conversation_hash",
            "predicted_category",
            "user_query",
            "pii_units",
        }
        if not required <= set(reader.fieldnames or []):
            raise ValueError("PUPA CSV의 필수 열이 없습니다")
        for row, record in enumerate(reader, 1):
            if None in record or any(record.get(k) is None for k in required):
                raise ValueError(f"CSV 데이터 행 {row}의 열 수가 맞지 않습니다")
            if not record["user_query"].strip():
                raise ValueError(f"CSV 데이터 행 {row}의 입력이 비어 있습니다")
            units = [u.strip() for u in record["pii_units"].split("||") if u.strip()]
            samples.append(
                PupaSample(
                    id=f"pupa-{row:04d}-{record['conversation_hash'][:8]}",
                    row=row,
                    conversation_hash=record["conversation_hash"],
                    domain=record["predicted_category"],
                    text=record["user_query"],
                    gold=unique(units),
                    raw_gold_count=len(units),
                )
            )
    if not samples:
        raise ValueError("평가 입력이 없습니다")
    return samples


def contains_unit(container: str, unit: str) -> bool:
    """한 글자 'a'가 다른 단어 안에 있는 것만으로 포함 정답을 주지 않는다."""
    container, unit = normalize(container), normalize(unit)
    if not unit:
        return False
    return any(
        (
            not unit[0].isalnum()
            or m.start() == 0
            or not container[m.start() - 1].isalnum()
        )
        and (
            not unit[-1].isalnum()
            or m.end() == len(container)
            or not container[m.end()].isalnum()
        )
        for m in re.finditer(re.escape(unit), container)
    )


def score(gold: Sequence[str], detected: Sequence[str]) -> dict[str, Any]:
    expected = {normalize(u) for u in unique(gold)}
    predicted = {normalize(u) for u in unique(detected)}
    exact = expected & predicted
    covered = {u for u in expected if any(contains_unit(p, u) for p in predicted)}
    supporting = {p for p in predicted if any(contains_unit(p, u) for u in expected)}
    return {
        "gold": len(expected),
        "predicted": len(predicted),
        "tp": len(exact),
        "fn": len(expected - predicted),
        "fp": len(predicted - expected),
        "covered_gold": len(covered),
        "supporting_predictions": len(supporting),
        "missed_exact": sorted(expected - predicted),
        "extra_exact": sorted(predicted - expected),
        "missed_coverage": sorted(expected - covered),
    }


class Recorder:
    """ChatManager의 로그 계약만 구현하며 DB에는 저장하지 않는다."""

    def __init__(self) -> None:
        self.selection: dict[str, Any] = {}
        self.calls: list[dict[str, Any]] = []

    def log_event(self, run_id: int, type_: str, payload: dict[str, Any]) -> int:
        if type_ == "dynamic_prompt":
            self.selection = payload
            if payload["fallback"]:
                raise RuntimeError("실제 임베딩 선택 실패: 폴백으로 평가하지 않습니다")
        elif type_ == "llm_call":
            self.calls.append(
                {
                    k: payload.get(k)
                    for k in (
                        "output",
                        "prompt_version",
                        "elapsed_ms",
                        "format_valid",
                        "failure_reason",
                        "attempt",
                    )
                }
            )
        return 1


class ObservedRemote:
    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.models: set[str] = set()

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    def create_chat_completion(self, **kwargs: Any) -> Iterator[dict[str, Any]]:
        with closing(self.inner.create_chat_completion(**kwargs)) as stream:
            for chunk in stream:
                if chunk.get("model"):
                    self.models.add(chunk["model"])
                yield chunk


class EvaluationRunner(LocalLLMRunner):
    """모델 생성에 키 파일·고정 seed만 주입하고 실제 Runner 요청 경로를 사용한다."""

    def __init__(self, key_file: Path, seed: int, **kwargs: Any) -> None:
        self.key_file, self.seed = key_file, seed
        self.last_result: Any = None
        super().__init__(**kwargs)

    def model_load(self) -> bool:
        from src.localLLM_API_proxy.llama_wrapper import Llama

        self._llm = ObservedRemote(
            Llama(
                backend="remote",
                server_token_file=self.key_file,
                timeout=self._timeout,
                n_ctx=32768,
                seed=self.seed,
            )
        )
        self._remote = True
        return True

    def request(self, *args: Any, **kwargs: Any) -> Any:
        if str(kwargs.get("prompt_version", "")).endswith(":fallback"):
            raise RuntimeError("폴백 프롬프트로 생성하지 않습니다")
        self.last_result = super().request(*args, **kwargs)
        return self.last_result


def evaluate(
    sample: PupaSample,
    detector: PDDetector,
    runner: EvaluationRunner,
    recorder: Recorder,
) -> dict[str, Any]:
    recorder.selection, recorder.calls = {}, []
    runner.last_result = None
    start = monotonic()
    found, error = [], None
    try:
        found = detector.detect(sample.row, 0, 0, sample.text)
    except Exception as exc:
        error = type(exc).__name__
    detected = [{"text": item.text, "category": item.category} for item in found]
    usage = runner.last_result
    return {
        "id": sample.id,
        "row": sample.row,
        "conversation_hash": sample.conversation_hash,
        "domain": sample.domain,
        "ok": error is None,
        "error": error,
        "elapsed_s": round(monotonic() - start, 3),
        "input_tokens": usage[2] if usage else None,
        "output_tokens": usage[3] if usage else None,
        "finish_reason": usage[4] if usage else None,
        "gold": sample.gold,
        "detected": detected,
        "nonverbatim_gold": [
            u for u in sample.gold if normalize(u) not in normalize(sample.text)
        ],
        "nonverbatim_detections": [
            u["text"] for u in detected if u["text"] not in sample.text
        ],
        "selection": recorder.selection,
        "attempts": recorder.calls,
        "metrics": score(sample.gold, [u["text"] for u in detected]),
    }


def aggregate(rows: list[dict[str, Any]]) -> dict[str, Any]:
    sums = {
        k: sum(r["metrics"][k] for r in rows)
        for k in (
            "gold",
            "predicted",
            "tp",
            "fn",
            "fp",
            "covered_gold",
            "supporting_predictions",
        )
    }

    def ratio(n: int, d: int) -> float | None:
        return n / d if d else None

    precision, recall = (
        ratio(sums["tp"], sums["predicted"]),
        ratio(sums["tp"], sums["gold"]),
    )
    return {
        "samples": len(rows),
        "succeeded": sum(r["ok"] for r in rows),
        "failed": sum(not r["ok"] for r in rows),
        **sums,
        "precision": precision,
        "recall": recall,
        "f1": 2 * sums["tp"] / (sums["gold"] + sums["predicted"])
        if sums["gold"] + sums["predicted"]
        else None,
        "coverage_recall": ratio(sums["covered_gold"], sums["gold"]),
        "coverage_precision": ratio(sums["supporting_predictions"], sums["predicted"]),
        "nonverbatim_gold": sum(len(r["nonverbatim_gold"]) for r in rows),
        "nonverbatim_detections": sum(len(r["nonverbatim_detections"]) for r in rows),
        "latency_mean_s": sum(r["elapsed_s"] for r in rows) / len(rows)
        if rows
        else None,
    }


def file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def save_report(
    out: Path, metadata: dict[str, Any], rows: list[dict[str, Any]]
) -> None:
    data = {
        "metadata": metadata,
        "overall": aggregate(rows),
        "by_domain": {
            domain: aggregate([r for r in rows if r["domain"] == domain])
            for domain in sorted({r["domain"] for r in rows})
        },
    }
    (out / "summary.json").write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    s = data["overall"]

    def pct(value: float | None) -> str:
        return f"{100 * value:.2f}%" if value is not None else "미정"

    lines = [
        "# PUPA TNB DETECT 기준 성능",
        "",
        f"완료 {len(rows)}/{metadata['planned_samples']} 입력. 동적 예시 후보 {metadata['detect_candidates']}개 중 {metadata['top_n']}개.",
        "",
        "| 지표 | 값 |",
        "| --- | --- |",
        f"| 정답 항목 수 | {s['gold']} |",
        f"| 엄격 일치 정밀도 | {pct(s['precision'])} |",
        f"| 엄격 일치 재현율 | {pct(s['recall'])} |",
        f"| 엄격 일치 F1 | {pct(s['f1'])} |",
        f"| 정답 포함 재현율 (보조) | {pct(s['coverage_recall'])} |",
        f"| 호출 성공 / 실패 | {s['succeeded']} / {s['failed']} |",
        "",
        "동일 행의 중복 정답은 한 번 세며 대소문자·NFKC·공백만 정규화한다. 엄격 일치는 전체 항목 문자열이 같아야 한다. 포함 재현율은 검출 문자열이 정답 단위를 단어 경계에 맞게 모두 포함하는 경우도 센다. 반대 방향의 부분 일치에는 점수를 주지 않는다.",
        "호출 실패는 빈 검출로 처리해 해당 정답을 놓친 것으로 센다. 원문에 없는 정답도 분모에 남긴다. PUPA 라벨은 프로젝트의 개인정보 범위와 다를 수 있다. category 정확도는 채점하지 않는다.",
        "",
    ]
    (out / "summary.md").write_text("\n".join(lines), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("dataset", type=Path)
    args.add_argument("--key-file", required=True, type=Path)
    args.add_argument("--out", required=True, type=Path)
    args.add_argument("--seed", type=int, default=20261203)
    args.add_argument("--dynamic", action="store_true", help="DETECT 동적 예시를 사용")
    args.add_argument("--top-n", type=int, default=DEFAULT_DYNAMIC_TOP_N)
    args.add_argument("--resume", action="store_true")
    args.add_argument(
        "--max-new-samples", type=int, help="이번 프로세스에서 처리할 새 입력 수"
    )
    options = args.parse_args(argv)
    if options.max_new_samples is not None and options.max_new_samples <= 0:
        args.error("--max-new-samples는 양수여야 합니다")
    if options.top_n < 1:
        args.error("--top-n은 양수여야 합니다")
    samples = load_csv(options.dataset)
    out = options.out
    metadata = {
        "created_at": datetime.now(UTC).isoformat(),
        "seed": options.seed,
        "dataset_sha256": file_hash(options.dataset),
        "planned_samples": len(samples),
        "base_sha256": file_hash(DEFAULT_PROMPT_FILE),
        "dynamic_sha256": file_hash(DEFAULT_DYNAMIC_PROMPT_FILE),
        "tool_sha256": file_hash(Path(__file__)),
        "runner_sha256": file_hash(SERVER / "app/runtime/local_llm_runner.py"),
        "detector_sha256": file_hash(SERVER / "app/privacy/pd_detector.py"),
        "wrapper_sha256": file_hash(
            SERVER.parent / "src/localLLM_API_proxy/llama_wrapper.py"
        ),
        "git_commit": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=SERVER, text=True
        ).strip(),
        "top_n": options.top_n if options.dynamic else 0,
        "dynamic_enabled": options.dynamic,
        "temperature": 0.2,
        "max_tokens": 5000,
        "timeout_s": 120,
        "max_attempts": 3,
        "reference_source": "https://huggingface.co/datasets/Columbia-NLP/PUPA",
        "reference_source_commit": "9981b49b6ced0033988a224b6712895ebf119294",
        "matches_reference_csv": file_hash(options.dataset)
        == "237985b507c05f796a5011c80e312c8262b94529d23293988d5abd31fdbbb47a",
        "raw_gold_units": sum(s.raw_gold_count for s in samples),
        "deduplicated_gold_units": sum(len(s.gold) for s in samples),
        "unique_conversation_hashes": len({s.conversation_hash for s in samples}),
        "unique_input_texts": len({s.text for s in samples}),
    }
    pool = json.loads(DEFAULT_DYNAMIC_PROMPT_FILE.read_text(encoding="utf-8"))
    metadata["detect_candidates"] = len(pool["candidates"].get("DETECT", []))
    if options.dynamic and not metadata["detect_candidates"]:
        args.error("--dynamic 실행에는 DETECT 후보가 필요합니다")
    metadata["dynamic_version"] = pool["version"]
    metadata["base_version"] = PromptManager().get_version()
    rows: list[dict[str, Any]] = []
    previous_models: set[str] = set()
    if options.resume:
        previous = json.loads((out / "summary.json").read_text(encoding="utf-8"))[
            "metadata"
        ]
        for key in metadata:
            if (
                key not in {"created_at", "git_commit"}
                and metadata[key] != previous[key]
            ):
                raise ValueError(f"재개 조건이 달라졌습니다: {key}")
        rows = [
            json.loads(line)
            for line in (out / "results.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        if [r["id"] for r in rows] != [s.id for s in samples[: len(rows)]]:
            raise ValueError("재개할 응답의 순서나 ID가 맞지 않습니다")
        metadata["created_at"] = previous["created_at"]
        previous_models = set(previous.get("models", []))
    elif out.exists() and any(out.iterdir()):
        raise ValueError("비어 있는 새 결과 폴더를 지정하세요")
    out.mkdir(parents=True, exist_ok=True)
    metadata["complete"] = len(rows) == len(samples)
    metadata["models"] = sorted(previous_models)
    save_report(out, metadata, rows)
    for source, filename in [
        (options.dataset, "dataset.csv"),
        (DEFAULT_PROMPT_FILE, "base-prompts.json"),
        (DEFAULT_DYNAMIC_PROMPT_FILE, "dynamic-candidates.json"),
    ]:
        if not options.resume:
            (out / filename).write_bytes(source.read_bytes())
    if len(rows) == len(samples):
        print(f"Already complete: {out}")
        return 0
    prompts, recorder = PromptManager(), Recorder()
    chooser = (
        DynamicPromptChooser(prompts, chat_manager=cast(Any, recorder))
        if options.dynamic
        else None
    )
    runner = None
    session_start = len(rows)
    session_created_at = datetime.now(UTC).isoformat()
    try:
        started = monotonic()
        if chooser is not None and not chooser.warmup():
            raise RuntimeError("실제 임베딩 모델을 준비하지 못했습니다")
        metadata["warmup_s"] = round(monotonic() - started, 3)
        runner = EvaluationRunner(
            options.key_file,
            options.seed,
            prompt_manager=prompts,
            chat_manager=cast(Any, recorder),
        )
        detector = (
            PDDetector(runner, chooser, dynamic_top_n=options.top_n)
            if chooser is not None
            else PDDetector(runner)
        )
        with (out / "results.jsonl").open("a", encoding="utf-8") as file:
            for sample in samples[len(rows) :]:
                row = evaluate(sample, detector, runner, recorder)
                if len(previous_models | runner._llm.models) > 1:
                    raise RuntimeError("모델 이름이 변경됐습니다")
                if options.dynamic and (
                    not row["selection"] or row["selection"].get("fallback")
                ):
                    raise RuntimeError(
                        f"{sample.row}행의 실제 임베딩이 실패했습니다. 해당 행부터 재개하세요."
                    )
                rows.append(row)
                file.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
                file.flush()
                metadata["models"] = sorted(previous_models | runner._llm.models)
                metadata["complete"] = len(rows) == len(samples)
                save_report(out, metadata, rows)
                print(
                    f"[{len(rows)}/{len(samples)}] {'OK' if row['ok'] else 'ERR'} row={sample.row} exact={row['metrics']['tp']}/{row['metrics']['gold']} {row['elapsed_s']:.2f}s",
                    flush=True,
                )
                if len(rows) >= 3 and all(not r["ok"] for r in rows[-3:]):
                    print("Stopped after three consecutive failed samples.", flush=True)
                    break
                if (
                    options.max_new_samples is not None
                    and len(rows) - session_start >= options.max_new_samples
                ):
                    break
    finally:
        if runner is not None:
            runner.close()
        if chooser is not None:
            chooser.close()
        with (out / "sessions.jsonl").open("a", encoding="utf-8") as file:
            file.write(
                json.dumps(
                    {
                        "created_at": session_created_at,
                        "start_row": session_start + 1,
                        "last_completed_row": len(rows),
                        "max_new_samples": options.max_new_samples,
                        "warmup_s": metadata.get("warmup_s"),
                        "models": metadata["models"],
                        "complete": len(rows) == len(samples),
                    }
                )
                + "\n"
            )
    print(f"Results: {out}")
    return 0 if len(rows) == len(samples) else 2


if __name__ == "__main__":
    raise SystemExit(main())
