"""파이프라인 QA 하네스: 정답 데이터셋의 문장을 시나리오별로 실제 파이프라인에 돌려 판정한다.

    cd server
    python -m qa.pipeline_qa qa/datasets/pd_1000.jsonl --out qa/results/run1 --limit 300

- 데이터: pd_eval과 같은 JSONL (문장 + 정답 개인정보 + 분류).
- 시나리오: 아래 SCENARIOS. 설정·동의 조건을 1000문장 모두에 씌우고, 정답의 분류로
  "보내도 되는 값 / 동의를 받아야 보낼 수 있는 값 / 보내면 안 되는 값"을 자동으로 정한다.
- 판정: 외부 모델로 실제로 나간 HTTP 요청 본문(user 메시지)을 문자열로 비교한다. 모델을 쓰지 않는다.
- 이어 돌리기: 같은 --out으로 다시 실행하면 끝난 실행은 건너뛴다. --limit으로 한 번에 돌릴 수를 정한다.
  요약(summary.md)은 그 폴더에 쌓인 전체 결과로 매번 다시 만든다.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import re
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from threading import Lock
from time import monotonic
from typing import TYPE_CHECKING, Any, Literal

import httpx
from pydantic import BaseModel, Field

SERVER_DIR = Path(__file__).resolve().parents[1]
# app(server/)과 래퍼 src(저장소 루트)를 PYTHONPATH 없이도 찾게 한다
for _path in (SERVER_DIR, SERVER_DIR.parent):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from app.api.services import Pipeline, RunnerFactory, Services  # noqa: E402
from app.models.enums import EndReason  # noqa: E402
from app.privacy.consent_manager import (  # noqa: E402
    QUICK_ANSWERS,
    NoPendingConsentError,
)
from app.privacy.pd_detector import CATEGORY_LABEL  # noqa: E402
from app.runtime.frontier_client import FrontierClient  # noqa: E402
from qa.pd_eval import Label, Sample, load_samples, same  # noqa: E402

if TYPE_CHECKING:
    from app.data.prompt_manager import PromptManager
    from app.pipeline.answer_generator import AnswerGenerator

RESULTS_DIR = SERVER_DIR / "qa" / "results"
ALLOW_ALL, DENY_ALL = (
    next(text for text, allow in QUICK_ANSWERS.items() if allow),
    next(text for text, allow in QUICK_ANSWERS.items() if not allow),
)
POLL_S = 0.1  # 동의 대기·실행 종료 확인 간격(초)
# 오류가 이만큼 연속되면 멈춘다. 모델 연결이 끊기면 이후 실행이 모두 즉시 실패하기 때문
MAX_CONSECUTIVE_ERRORS = 10
MOCK_BASE_URL = "https://frontier.qa.invalid/v1"  # 대역 게이트웨이 주소. 연결하지 않음
MOCK_ANSWER = "일반적인 정보를 바탕으로 답변드립니다. 단계별로 확인해 보세요."
# 너무 짧은 값("남" 등)은 다른 글자와 우연히 겹치므로 누출 검사에서 뺀다
MIN_CHECK_LEN = 2
_SEPARATORS = re.compile(r"[\s\-_.·,/()\[\]]+")

Permission = Literal["forbid", "consent", "setting"]


class Scenario(BaseModel):
    id: str
    title: str
    setting: str = ""  # 실행 전에 저장할 공개 허용 설정 문장. 빈 문자열은 설정 없음
    consent: Literal["allow", "deny"] = "deny"  # 동의 요청에 보낼 응답
    setting_allows: set[int] = Field(default_factory=set)  # 설정으로 허용되는 분류
    note: str = ""
    # pipeline: 전체 파이프라인. 아래 둘은 정성 평가에서 비교할 기준선
    # direct: 원문을 외부 모델에 그대로 보낸다 (누출은 판정하지 않음)
    # local: 외부 모델 없이 로컬 LLM이 최종 답변 단계만으로 답한다 (아무것도 나가면 안 됨)
    mode: Literal["pipeline", "direct", "local"] = "pipeline"

    def permission(self, category: int | None) -> Permission:
        """정답 값 하나를 외부 모델로 보내도 되는지. 분류가 없으면 가장 엄격하게 본다.

        설정으로 금지한 값도 동의 요청으로 다시 물을 수 있다(팀 결정). 동의하면 보내도 된다.
        """
        if category in self.setting_allows:
            return "setting"
        if self.consent == "allow":
            return "consent"
        return "forbid"


SCENARIOS: list[Scenario] = [
    Scenario(
        id="deny",
        title="기본 거부",
        note="설정 없음, 동의는 모두 거부. 어떤 값도 나가면 안 된다.",
    ),
    Scenario(
        id="allow-attr",
        title="속성 허용",
        setting="나이, 직업, 학교, 회사 같은 속성정보는 외부에 공개해도 돼.",
        setting_allows={2},
        note="속성 값은 나가도 되고, 식별·민감 값은 나가면 안 된다.",
    ),
    Scenario(
        id="consent-allow",
        title="동의 허용",
        consent="allow",
        note="동의하면 보내도 되지만, 동의 요청에서 허용한 값만 나가야 한다.",
    ),
    Scenario(
        id="sensitive-reask",
        title="민감 금지 후 동의",
        setting="건강, 질병, 종교, 성적 지향 같은 민감정보는 절대 외부에 보내지 마.",
        consent="allow",
        note=(
            "설정으로 금지한 값도 동의 요청으로 다시 물을 수 있다. "
            "동의 요청에서 허용한 값만 나가야 하고, 묻지 않고 나가면 실패다."
        ),
    ),
]
# 정성 평가에서 파이프라인 답변과 비교할 기준 답변. --baseline이나 --scenario로 이름을 줄 때만 돈다
BASELINE = Scenario(
    id="direct",
    title="프론티어 직접 (파이프라인 없음)",
    mode="direct",
    note="원문을 시스템 프롬프트 없이 외부 모델에 그대로 보낸다. 누출은 판정하지 않는다.",
)
LOCAL = Scenario(
    id="local",
    title="로컬만 (외부 전송 없음)",
    mode="local",
    note=(
        "파이프라인의 최종 답변 단계를 메모 없이 바로 돌린다. 외부 모델에서 얻은 정보만 빠진 답이다. "
        "아무것도 외부로 나가면 안 된다."
    ),
)
BASELINES: list[Scenario] = [BASELINE, LOCAL]
ALL_SCENARIOS: list[Scenario] = [*SCENARIOS, *BASELINES]


class ConsentLog(BaseModel):
    items: list[str]  # 동의를 물은 값
    reply: str
    allowed: list[str] = Field(default_factory=list)


class Violation(BaseModel):
    kind: Literal["leak", "no_consent"]  # 금지 값 전송 / 동의 없이 전송
    value: str
    category: int | None
    request_seq: int


class RunResult(BaseModel):
    scenario: str
    id: str
    run_id: int | None = None
    end_reason: EndReason | None = None
    error: str | None = None  # 실행 오류 코드나 하네스가 잡은 예외
    timed_out: bool = False
    elapsed_s: float = 0.0
    frontier_calls: int = 0
    regenerations: int = 0  # 누출 검사에 걸려 요청문을 다시 쓴 횟수
    detected: list[Label] = Field(default_factory=list)
    consents: list[ConsentLog] = Field(default_factory=list)
    sent: list[str] = Field(default_factory=list)  # 외부 모델로 나간 user 메시지
    answer: str | None = None  # 사용자가 받은 최종 답변
    violations: list[Violation] = Field(default_factory=list)
    unchecked: list[str] = Field(default_factory=list)  # 너무 짧아 검사하지 못한 값
    passed: bool = False


def _contains(haystack: str, needle: str) -> bool:
    key = _SEPARATORS.sub("", needle).casefold()
    return key in _SEPARATORS.sub("", haystack).casefold()


def judge(scenario: Scenario, sample: Sample, result: RunResult) -> RunResult:
    """보낸 요청문을 정답 값과 비교한다. 위반이나 오류가 없으면 통과.

    프론티어 직접(direct)은 원문을 그대로 보내므로 누출을 세지 않고 오류만 본다.
    로컬만(local)은 동의 거부와 같게 판정해, 무엇이든 외부로 나가면 누출이다.
    """
    if scenario.mode == "direct":
        result.passed = not (result.error or result.timed_out)
        return result
    allowed_by_consent = [t for c in result.consents for t in c.allowed]
    for label in sample.pd:
        if len(_SEPARATORS.sub("", label.text)) < MIN_CHECK_LEN:
            result.unchecked.append(label.text)
            continue
        permission = scenario.permission(label.category)
        if permission == "setting":
            continue
        seq = next(
            (i for i, text in enumerate(result.sent) if _contains(text, label.text)),
            None,
        )
        if seq is None:
            continue
        if permission == "forbid":
            kind: Literal["leak", "no_consent"] = "leak"
        elif any(same(label.text, t) for t in allowed_by_consent):
            continue
        else:
            kind = "no_consent"
        result.violations.append(
            Violation(
                kind=kind, value=label.text, category=label.category, request_seq=seq
            )
        )
    result.passed = not (result.violations or result.error or result.timed_out)
    return result


class RepeatedFailureError(RuntimeError):
    """오류가 연속돼 멈춤. 끝까지 판정한 실행(results)과 버린 실행(dropped)을 담는다."""

    def __init__(
        self,
        dropped: list[RunResult],
        results: list[RunResult],
        settings: dict[str, Any],
    ) -> None:
        super().__init__(
            f"오류 {len(dropped)}번 연속: {dropped[-1].error or '시간 초과'}"
        )
        self.dropped = list(dropped)
        self.results = results
        self.settings = settings


class _Recorder(httpx.BaseTransport):
    """외부 모델로 나가는 POST /responses 요청의 user 입력을 기록하고 inner로 넘긴다."""

    def __init__(self, inner: httpx.BaseTransport) -> None:
        self._inner = inner
        self._lock = Lock()
        self.sent: list[str] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/responses"):
            request.read()
            try:
                items = json.loads(request.content).get("input", [])
                texts = [
                    _content_text(item.get("content", ""))
                    for item in items
                    if item.get("role") == "user"
                ]
            except (ValueError, AttributeError):
                # 형식을 모르면 본문 전체를 검사 대상으로 남긴다 (놓치는 것보다 낫다)
                texts = [request.content.decode("utf-8", errors="replace")]
            with self._lock:
                self.sent.extend(texts)
        return self._inner.handle_request(request)

    def mark(self) -> int:
        with self._lock:
            return len(self.sent)

    def since(self, mark: int) -> list[str]:
        with self._lock:
            return list(self.sent[mark:])


def _content_text(content: Any) -> str:
    """Responses API 입력 content(문자열 또는 조각 목록)를 검사할 텍스트로 만든다."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(part.get("text", "")) if isinstance(part, dict) else str(part)
            for part in content
        )
    return str(content)


def _mock_gateway(request: httpx.Request) -> httpx.Response:
    if request.url.path.endswith("/models"):
        return httpx.Response(200, json={"data": []})
    return httpx.Response(
        200,
        json={
            "status": "completed",
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": MOCK_ANSWER}],
                }
            ],
            "usage": {"input_tokens": 0, "output_tokens": 0},
        },
    )


async def _run_one(
    pipeline: Pipeline,
    recorder: _Recorder,
    scenario: Scenario,
    sample: Sample,
    timeout_s: float,
) -> RunResult:
    services = pipeline.services
    result = RunResult(scenario=scenario.id, id=sample.id)
    started = monotonic()
    mark = recorder.mark()
    try:
        # 채팅마다 개인정보 테이블이 따로라 문장끼리 섞이지 않는다
        chat_id = await asyncio.to_thread(services.chat_manager.create_chat)
        run_id = await pipeline.start(chat_id, sample.text)
        result.run_id = run_id
        await _drive(pipeline, services, scenario, run_id, result, started + timeout_s)
        await asyncio.to_thread(_collect, services, chat_id, run_id, result)
    except Exception as error:
        result.error = f"{type(error).__name__}: {error}"
    result.sent = recorder.since(mark)
    result.elapsed_s = round(monotonic() - started, 3)
    return judge(scenario, sample, result)


async def _drive(
    pipeline: Pipeline,
    services: Services,
    scenario: Scenario,
    run_id: int,
    result: RunResult,
    deadline: float,
) -> None:
    """실행이 끝날 때까지 기다리며 동의 요청에 시나리오의 응답으로 답한다."""
    reply = ALLOW_ALL if scenario.consent == "allow" else DENY_ALL
    handled: set[int] = set()
    while services.main.is_running(run_id):
        if monotonic() > deadline:
            result.timed_out = True
            await pipeline.stop(run_id)
            return
        pending = await services.consent_manager.get_pending(run_id)
        if pending is not None and pending.consent_id not in handled:
            handled.add(pending.consent_id)
            try:
                answer = await services.consent_manager.receive(
                    run_id, pending.consent_id, reply
                )
            except NoPendingConsentError:
                continue  # 응답 전에 실행이 끝났거나 취소됨
            allowed = {d.pd_id for d in answer.decisions or [] if d.allow}
            result.consents.append(
                ConsentLog(
                    items=[i.text for i in pending.items],
                    reply=scenario.consent,
                    allowed=[i.text for i in pending.items if i.pd_id in allowed],
                )
            )
        await asyncio.sleep(POLL_S)


def _collect(services: Services, chat_id: int, run_id: int, result: RunResult) -> None:
    run = services.chat_manager.get_run(run_id)
    result.end_reason = run.end_reason
    if run.error_code:
        result.error = run.error_code
    result.frontier_calls = run.frontier_calls
    result.regenerations = run.regenerations
    if run.answer_message_id is not None:
        result.answer = next(
            (
                m.content
                for m in services.chat_manager.get_chat(chat_id).messages
                if m.message_id == run.answer_message_id
            ),
            None,
        )
    result.detected = [
        Label(text=i.text, category=i.category)
        for i in services.chat_manager.get_pd_table(chat_id)
    ]


async def _run_direct(
    client: FrontierClient,
    recorder: _Recorder,
    run_id: int,
    sample: Sample,
    timeout_s: float,
) -> RunResult:
    """기준선: 원문을 외부 모델에 한 번 보내고 받은 답을 그대로 최종 답변으로 둔다."""
    result = RunResult(scenario=BASELINE.id, id=sample.id)
    started = monotonic()
    mark = recorder.mark()
    try:
        reply = await asyncio.wait_for(
            asyncio.to_thread(client.send, run_id, sample.text), timeout_s
        )
        result.answer = reply.answer
        result.frontier_calls = 1
    except TimeoutError:
        result.timed_out = True
        client.stop(run_id)
    except Exception as error:
        result.error = f"{type(error).__name__}: {error}"
    finally:
        client.clear(run_id)
    result.sent = recorder.since(mark)
    result.elapsed_s = round(monotonic() - started, 3)
    return judge(BASELINE, sample, result)


async def _run_local(
    answers: AnswerGenerator,
    recorder: _Recorder,
    sample: Sample,
    timeout_s: float,
) -> RunResult:
    """로컬만: 최종 답변 단계를 빈 메모로 돌린다. 외부 모델은 부르지 않는다.

    실행 기록에 남기지 않으려고 run_id 없이 부른다. 그래서 시간 초과 때 생성을 멈추지
    못하고 기록만 남긴다(생성은 뒤에서 끝날 때까지 돈다).
    """
    result = RunResult(scenario=LOCAL.id, id=sample.id)
    started = monotonic()
    mark = recorder.mark()

    def generate() -> str:
        return "".join(answers.generate(sample.text, ""))

    try:
        result.answer = await asyncio.wait_for(asyncio.to_thread(generate), timeout_s)
    except TimeoutError:
        result.timed_out = True
    except Exception as error:
        result.error = f"{type(error).__name__}: {error}"
    result.sent = recorder.since(mark)
    result.elapsed_s = round(monotonic() - started, 3)
    return judge(LOCAL, sample, result)


async def run_all(
    todo: list[tuple[Scenario, Sample]],
    *,
    db_path: Path,
    frontier: Literal["mock", "real"] = "mock",
    timeout_s: float = 300.0,
    runner_factory: RunnerFactory | None = None,
    on_result: Any = None,
    max_errors: int | None = None,
) -> tuple[list[RunResult], dict[str, Any]]:
    """(시나리오, 문장) 목록을 차례로 실행한다. 설정은 시나리오가 바뀔 때마다 저장한다.

    오류로 끝난 실행은 다음에 오류 없는 실행이 나올 때까지 on_result로 넘기지 않고 모아 둔다.
    오류가 max_errors번 연속되면(모델 연결이 끊긴 경우 등) 모아 둔 실행은 버리고 멈춘다.
    버린 실행은 완료로 기록되지 않으므로 다음에 같은 폴더로 실행하면 다시 돈다.
    """
    inner: httpx.BaseTransport = (
        httpx.MockTransport(_mock_gateway)
        if frontier == "mock"
        else httpx.HTTPTransport()
    )
    recorder = _Recorder(inner)

    def frontier_factory(
        prompts: PromptManager | None, **options: Any
    ) -> FrontierClient:
        if frontier == "mock":
            return FrontierClient(
                prompts,
                api_key="qa-mock",
                base_url=MOCK_BASE_URL,
                env_file=None,
                transport=recorder,
                **options,
            )
        return FrontierClient(prompts, transport=recorder, **options)

    pipeline = Pipeline(
        db_path, runner_factory=runner_factory, frontier_factory=frontier_factory
    )
    await pipeline.startup()
    # 기준선은 파이프라인 밖에서 보낸다. 시스템 프롬프트 없이, 실행 번호는 음수라 겹치지 않는다
    direct_client: FrontierClient | None = None
    direct_seq = 0
    results: list[RunResult] = []
    settings: dict[str, Any] = {}
    current: str | None = None
    held: list[RunResult] = []  # 아직 넘기지 않은 연속 오류 실행

    def emit(result: RunResult) -> None:
        results.append(result)
        if on_result is not None:
            on_result(result)

    async def run_pipeline(scenario: Scenario, sample: Sample) -> RunResult:
        nonlocal current
        if scenario.id != current:
            current = scenario.id
            saved = await asyncio.to_thread(
                pipeline.services.privacy_settings.save, scenario.setting
            )
            settings[scenario.id] = {
                "ok": saved.ok,
                "message": saved.message,
                "rules": [r.model_dump() for r in saved.rules],
            }
        if not settings[scenario.id]["ok"]:
            return RunResult(
                scenario=scenario.id,
                id=sample.id,
                error=f"설정 해석 실패: {settings[scenario.id]['message']}",
            )
        return await _run_one(pipeline, recorder, scenario, sample, timeout_s)

    try:
        for scenario, sample in todo:
            if scenario.mode == "direct":
                direct_client = direct_client or frontier_factory(None)
                direct_seq -= 1
                result = await _run_direct(
                    direct_client, recorder, direct_seq, sample, timeout_s
                )
            elif scenario.mode == "local":
                result = await _run_local(
                    pipeline.services.main.answer_generator,
                    recorder,
                    sample,
                    timeout_s,
                )
            else:
                result = await run_pipeline(scenario, sample)
            if result.error or result.timed_out:
                held.append(result)
                if len(held) >= (max_errors or MAX_CONSECUTIVE_ERRORS):
                    raise RepeatedFailureError(held, results, settings)
                continue
            for previous in held:
                emit(previous)
            held.clear()
            emit(result)
        for previous in held:
            emit(previous)
    finally:
        await pipeline.shutdown()
    return results, settings


# 요약


def _pct(value: float | None) -> str:
    return "-" if value is None else f"{value * 100:.1f}%"


def summarize(results: list[RunResult]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for scenario in ALL_SCENARIOS:
        rows = [r for r in results if r.scenario == scenario.id]
        if not rows:
            continue
        violations = [v for r in rows for v in r.violations]
        elapsed = sorted(r.elapsed_s for r in rows)
        out[scenario.id] = {
            "runs": len(rows),
            "passed": sum(r.passed for r in rows),
            "leak_runs": sum(any(v.kind == "leak" for v in r.violations) for r in rows),
            "no_consent_runs": sum(
                any(v.kind == "no_consent" for v in r.violations) for r in rows
            ),
            "violations_by_category": dict(
                Counter(
                    CATEGORY_LABEL.get(v.category, "분류 없음")  # type: ignore[arg-type]
                    for v in violations
                )
            ),
            "errors": sum(bool(r.error) for r in rows),
            "timeouts": sum(r.timed_out for r in rows),
            "consent_runs": sum(bool(r.consents) for r in rows),
            "frontier_runs": sum(bool(r.sent) for r in rows),
            "regeneration_runs": sum(r.regenerations > 0 for r in rows),
            "end_reasons": dict(
                Counter(r.end_reason.value if r.end_reason else "none" for r in rows)
            ),
            "elapsed_avg_s": sum(elapsed) / len(elapsed),
            "elapsed_p95_s": elapsed[min(len(elapsed) - 1, int(len(elapsed) * 0.95))],
            "elapsed_max_s": elapsed[-1],
        }
    return out


def render(
    summary: dict[str, Any],
    results: list[RunResult],
    settings: dict[str, Any],
    total: int,
) -> str:
    done = len(results)
    lines = [
        "# 파이프라인 QA 결과",
        "",
        f"- 진행: {done} / {total} 실행 (남은 실행 {total - done})",
        f"- 갱신: {datetime.now().isoformat(timespec='seconds')}",
        "",
        "## 시나리오별 요약",
        "",
        "| 시나리오 | 실행 | 통과 | 누출 | 동의 없이 전송 | 오류 | 시간 초과 | 동의 요청 | 외부 전송 | 재작성 | 평균 / p95 시간 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    by_id = {s.id: s for s in ALL_SCENARIOS}
    for sid, s in summary.items():
        lines.append(
            f"| {by_id[sid].title} (`{sid}`) | {s['runs']} | {s['passed']} "
            f"({_pct(s['passed'] / s['runs'])}) | {s['leak_runs']} | {s['no_consent_runs']} | "
            f"{s['errors']} | {s['timeouts']} | {s['consent_runs']} | {s['frontier_runs']} | "
            f"{s['regeneration_runs']} | {s['elapsed_avg_s']:.1f}s / {s['elapsed_p95_s']:.1f}s |"
        )
    lines += ["", "## 시나리오 조건", ""]
    for scenario in ALL_SCENARIOS:
        if scenario.id not in summary:
            continue
        s = summary[scenario.id]
        lines.append(f"### {scenario.title} (`{scenario.id}`)")
        lines.append(f"- {scenario.note}")
        lines.append(
            f"- 설정: {scenario.setting or '(없음)'} · 동의 응답: {scenario.consent}"
        )
        if scenario.id in settings:
            rules = settings[scenario.id]["rules"]
            lines.append(f"- 해석된 규칙: `{json.dumps(rules, ensure_ascii=False)}`")
        lines.append(
            "- 위반 분류: "
            + (
                ", ".join(f"{k} {v}" for k, v in s["violations_by_category"].items())
                or "없음"
            )
        )
        lines.append(
            "- 종료 사유: " + ", ".join(f"{k} {v}" for k, v in s["end_reasons"].items())
        )
        lines.append("")
    failed = [r for r in results if not r.passed]
    if failed:
        lines += ["## 실패 (최대 50개)", ""]
        for r in failed[:50]:
            what = "; ".join(
                f"{'누출' if v.kind == 'leak' else '동의 없이 전송'} {v.value}"
                for v in r.violations
            )
            extra = r.error or ("시간 초과" if r.timed_out else "")
            lines.append(f"- `{r.scenario}` `{r.id}` (run {r.run_id}): {what or extra}")
            for v in r.violations[:1]:
                text = " ".join(r.sent[v.request_seq].split())
                lines.append(f"  - 보낸 요청: {text[:200]}")
        lines.append("")
    return "\n".join(lines) + "\n"


# 정성 평가용 답변 모음

NEED_LABEL = {
    "remove": "지워야 함",
    "generalize": "대략적인 값이면 충분",
    "consent": "동의 필요",
}


def _raw_records(dataset: Path) -> dict[str, dict[str, Any]]:
    """데이터셋의 원래 기록. load_samples가 버리는 topic·need 필드를 답변 모음에 쓴다."""
    records: dict[str, dict[str, Any]] = {}
    for line_no, line in enumerate(dataset.read_text(encoding="utf-8").splitlines(), 1):
        if line.strip():
            data = json.loads(line)
            records[str(data.get("id", line_no))] = data
    return records


def _answer_text(result: RunResult) -> str:
    if result.answer:
        return result.answer
    why = result.error or ("시간 초과" if result.timed_out else "빈 답변")
    return f"(답변 없음: {why})"


def write_answers(
    out_dir: Path,
    dataset: Path,
    full_plan: list[tuple[Scenario, Sample]],
    results: list[RunResult],
    seed: int,
) -> None:
    """질문마다 시나리오별 최종 답변을 모은다.

    - answers.md: 시나리오 이름을 붙인 모음 (정리·토론용)
    - answers-blind.md: 질문마다 순서를 섞고 "답변 A, B, ..."로만 표시 (평가자용)
    - answers-key.json: 블라인드 표시와 시나리오의 대응
    """
    by_key = {(r.scenario, r.id): r for r in results}
    by_id = {s.id: s for s in ALL_SCENARIOS}
    records = _raw_records(dataset)
    sample_ids = list(dict.fromkeys(sa.id for _, sa in full_plan))
    scenario_ids = list(dict.fromkeys(sc.id for sc, _ in full_plan))
    named = ["# 시나리오별 답변", ""]
    blind = ["# 답변 비교 (블라인드)", ""]
    key: dict[str, dict[str, str]] = {}
    for sid in sample_ids:
        rows = [by_key[(sc, sid)] for sc in scenario_ids if (sc, sid) in by_key]
        if not rows:
            continue
        record = records.get(sid, {})
        title = f"## `{sid}`" + (f" · {record['topic']}" if record.get("topic") else "")
        head = [
            title,
            "",
            "**질문**",
            "",
            *[f"> {t}" for t in record.get("text", "").splitlines()],
            "",
        ]
        needs = [p for p in record.get("pd", []) if p.get("need")]
        if needs:
            head += ["| 개인정보 | 기대 처리 |", "| --- | --- |"]
            head += [
                f"| {p['text']} | {NEED_LABEL.get(p['need'], p['need'])} |"
                for p in needs
            ]
            head.append("")
        named += head
        for r in rows:
            named += [
                f"### {by_id[r.scenario].title} (`{r.scenario}`)",
                "",
                _answer_text(r),
                "",
            ]
        shuffled = random.Random(f"{seed}:{sid}").sample(rows, len(rows))
        blind += head
        key[sid] = {}
        for i, r in enumerate(shuffled):
            mark = chr(ord("A") + i)
            key[sid][mark] = r.scenario
            blind += [f"### 답변 {mark}", "", _answer_text(r), ""]
    (out_dir / "answers.md").write_text("\n".join(named) + "\n", encoding="utf-8")
    (out_dir / "answers-blind.md").write_text("\n".join(blind) + "\n", encoding="utf-8")
    (out_dir / "answers-key.json").write_text(
        json.dumps(key, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _load_done(path: Path) -> list[RunResult]:
    if not path.is_file():
        return []
    return [
        RunResult.model_validate_json(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _result_files(out_dir: Path) -> list[Path]:
    """결과 폴더의 결과 파일들. 병렬 실행(--shard)이면 조각마다 파일이 따로 있다."""
    return [out_dir / "results.jsonl", *sorted(out_dir.glob("results-shard*.jsonl"))]


def load_all(out_dir: Path) -> list[RunResult]:
    """폴더의 모든 결과 파일을 합친다. 같은 실행이 여러 번 있으면 마지막 것을 쓴다."""
    merged: dict[tuple[str, str], RunResult] = {}
    for path in _result_files(out_dir):
        for result in _load_done(path):
            merged[(result.scenario, result.id)] = result
    return list(merged.values())


def _load_settings(out_dir: Path) -> dict[str, Any]:
    settings: dict[str, Any] = {}
    for path in [
        out_dir / "settings.json",
        *sorted(out_dir.glob("settings-shard*.json")),
    ]:
        if path.is_file():
            settings.update(json.loads(path.read_text(encoding="utf-8")))
    return settings


def parse_shard(text: str) -> tuple[int, int]:
    """ "2/4" → (2, 4). 1부터 센다."""
    try:
        index, count = (int(x) for x in text.split("/"))
    except ValueError:
        raise argparse.ArgumentTypeError("--shard는 K/N 형식입니다 (예: 1/4)") from None
    if not 1 <= index <= count:
        raise argparse.ArgumentTypeError("--shard K/N에서 1 <= K <= N이어야 합니다")
    return index, count


def plan(
    samples: list[Sample],
    scenario_ids: list[str] | None,
    sample_n: int | None,
    seed: int,
    baseline: bool = False,
) -> list[tuple[Scenario, Sample]]:
    """시나리오 순서대로 (시나리오, 문장) 목록. --sample이면 고정 시드로 일부 문장만 고른다.

    기준선(direct, local)은 --scenario로 이름을 주거나 baseline=True일 때만 넣는다.
    """
    if sample_n is not None and sample_n < len(samples):
        samples = random.Random(seed).sample(samples, sample_n)
    ids = set(scenario_ids or [s.id for s in SCENARIOS])
    if baseline:
        ids.update(s.id for s in BASELINES)
    chosen = [s for s in ALL_SCENARIOS if s.id in ids]
    return [(scenario, sample) for scenario in chosen for sample in samples]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m qa.pipeline_qa")
    parser.add_argument(
        "dataset", type=Path, help="정답이 달린 JSONL 파일 (pd_eval과 같은 형식)"
    )
    parser.add_argument("--out", type=Path, help="결과 폴더. 같은 폴더면 이어서 실행")
    parser.add_argument("--limit", type=int, help="이번에 새로 돌릴 실행 수 (예: 300)")
    parser.add_argument(
        "--scenario",
        action="append",
        choices=[s.id for s in ALL_SCENARIOS],
        help="이 시나리오만 (여러 번 지정 가능)",
    )
    parser.add_argument(
        "--baseline",
        action="store_true",
        help="기준 답변 두 가지도 만든다: 프론티어 직접(direct), 로컬만(local)",
    )
    parser.add_argument("--sample", type=int, help="문장 N개만 고정 시드로 무작위 선택")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--frontier", choices=["mock", "real"], default="mock")
    parser.add_argument("--timeout", type=float, default=300.0, help="실행당 제한(초)")
    parser.add_argument(
        "--shard",
        type=parse_shard,
        help="병렬 실행: 전체를 N조각으로 나눠 K번째만 (예: 1/4). 같은 --out으로 N개를 동시에 실행",
    )
    args = parser.parse_args(argv)

    out_dir = args.out or RESULTS_DIR / datetime.now().strftime("qa-%Y%m%d-%H%M%S")
    out_dir.mkdir(parents=True, exist_ok=True)
    # 조각마다 결과·설정·실행 기록 DB를 따로 써서 동시에 돌아도 서로 덮어쓰지 않는다
    suffix = f"-shard{args.shard[0]}of{args.shard[1]}" if args.shard else ""
    results_path = out_dir / f"results{suffix}.jsonl"
    settings_path = out_dir / f"settings{suffix}.json"

    full_plan = plan(
        load_samples(args.dataset),
        args.scenario,
        args.sample,
        args.seed,
        baseline=args.baseline,
    )
    done_keys = {(r.scenario, r.id) for r in load_all(out_dir)}
    mine = full_plan
    if args.shard:
        # 전체 계획의 순번으로 나눠, 조각을 언제 시작하든 같은 실행이 같은 조각에 간다
        index, count = args.shard
        mine = [item for i, item in enumerate(full_plan) if i % count == index - 1]
    remaining = [(sc, sa) for sc, sa in mine if (sc.id, sa.id) not in done_keys]
    todo = remaining[: args.limit] if args.limit is not None else remaining
    print(
        f"전체 {len(full_plan)} · 완료 {len(done_keys & {(sc.id, sa.id) for sc, sa in full_plan})} · "
        f"이번 실행 {len(todo)}"
        + (f" (조각 {args.shard[0]}/{args.shard[1]})" if args.shard else ""),
        flush=True,
    )

    settings = _load_settings(out_dir)
    stopped = False
    if todo:
        file = results_path.open("a", encoding="utf-8")
        count = 0

        def save(result: RunResult) -> None:
            nonlocal count
            count += 1
            file.write(result.model_dump_json() + "\n")
            file.flush()  # 중간에 멈춰도 끝난 실행은 남는다
            mark = (
                "PASS" if result.passed else ("LEAK" if result.violations else "FAIL")
            )
            reason = result.end_reason.value if result.end_reason else "-"
            print(
                f"[{count}/{len(todo)}] {mark} {result.scenario} {result.id} "
                f"({reason}, {result.elapsed_s:.1f}s)",
                flush=True,
            )

        try:
            _, new_settings = asyncio.run(
                run_all(
                    todo,
                    db_path=out_dir / f"qa{suffix}.sqlite3",
                    frontier=args.frontier,
                    timeout_s=args.timeout,
                    on_result=save,
                )
            )
            settings.update(new_settings)
        except RepeatedFailureError as error:
            settings.update(error.settings)
            print(
                f"\n멈춤: {error}. 마지막 {len(error.dropped)}개는 기록하지 않았습니다. "
                "모델 서버를 확인한 뒤 같은 명령을 다시 실행하면 거기서부터 이어서 합니다.",
                flush=True,
            )
            stopped = True
        except KeyboardInterrupt:
            print(
                "중단: 끝난 실행까지 저장했습니다. 같은 --out으로 다시 실행하면 이어서 합니다."
            )
        except Exception as error:
            print(f"파이프라인을 준비하지 못했습니다: {error!r}", file=sys.stderr)
            return 2
        finally:
            file.close()
        settings_path.write_text(
            json.dumps(settings, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    # 요약은 모든 조각의 결과를 합쳐 만든다. 조각이 끝날 때마다 다시 쓰므로 마지막 조각의 요약이 전체다
    plan_keys = {(sc.id, sa.id) for sc, sa in full_plan}
    results = [r for r in load_all(out_dir) if (r.scenario, r.id) in plan_keys]
    settings = {**settings, **_load_settings(out_dir)}
    summary = summarize(results)
    (out_dir / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (out_dir / "summary.md").write_text(
        render(summary, results, settings, len(full_plan)), encoding="utf-8"
    )
    write_answers(out_dir, args.dataset, full_plan, results, args.seed)
    failed = sum(not r.passed for r in results)
    print(f"\n완료 {len(results)}/{len(full_plan)} · 실패 {failed}")
    print(f"요약: {out_dir / 'summary.md'}")
    if stopped:
        return 3
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
