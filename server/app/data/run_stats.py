"""저장된 실행 기록 전체의 통계. (API-12, 실행 모니터 하단 통계)

ChatManager의 읽기 트랜잭션 안에서 호출한다. 기록을 바꾸지 않는다.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any

from app.privacy.pd_detector import CATEGORY_LABEL

# 화면 전개도와 같은 단계. 그림에 없는 오류 단계는 가까운 단계로 모은다.
STAGES = (
    "DETECT",
    "MATCH_RULES",
    "NEEDS",
    "JUDGE",
    "CONSENT",
    "WRITE",
    "GUARD",
    "FRONTIER",
    "ANSWER",
)
_ALIASES = {"REWRITE": "WRITE", "INTERPRET_CONSENT": "CONSENT"}
# stage가 저장되기 전 과거 기록은 main.py가 보낸 단계 문구로 찾는다.
_LABELS = (
    ("개인정보 검출", "DETECT"),
    ("허용 설정", "MATCH_RULES"),
    ("필요한 정보", "NEEDS"),
    ("답변 가능 여부", "JUDGE"),
    ("공개 동의", "CONSENT"),
    ("요청문 작성", "WRITE"),
    ("누출 검사", "GUARD"),
    ("외부 모델에 묻는", "FRONTIER"),
    ("최종 답변", "ANSWER"),
)


def _stage(payload: Any) -> str | None:
    if not isinstance(payload, dict):
        return None
    stage = payload.get("stage")
    if isinstance(stage, str):
        if stage in STAGES:
            return stage
        if stage in _ALIASES:
            return _ALIASES[stage]
    label = payload.get("label")
    if isinstance(label, str):
        for text, found in _LABELS:
            if text in label:
                return found
    return None


def _ms(start: str | None, end: str | None) -> float | None:
    try:
        delta = datetime.fromisoformat(end or "") - datetime.fromisoformat(start or "")
    except ValueError:
        return None
    return max(0.0, delta.total_seconds() * 1000)


def _avg(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _stage_times(db: sqlite3.Connection) -> list[dict[str, Any]]:
    """종료된 실행마다 단계별로 머문 시간을 더한 뒤, 그 단계를 거친 실행끼리 평균한다."""
    per_stage: dict[str, list[float]] = {stage: [] for stage in STAGES}
    rows = db.execute(
        """
        SELECT e.runId, e.type, e.payload, e.createdAt
        FROM run_events e JOIN runs r ON r.runId = e.runId
        WHERE r.status = 'finished'
          AND e.type IN ('step', 'done', 'error', 'run_error')
        ORDER BY e.runId, e.eventId
        """
    )
    run_id: int | None = None
    totals: dict[str, float] = {}
    current: str | None = None
    entered: str | None = None
    closed = False

    def flush() -> None:
        for stage, ms in totals.items():
            per_stage[stage].append(ms)

    for row in rows:
        if row["runId"] != run_id:
            flush()
            run_id, totals, current, entered, closed = (
                row["runId"],
                {},
                None,
                None,
                False,
            )
        if closed:
            continue
        if row["type"] != "step":
            # 종료·오류 시각까지를 마지막 단계에 머문 시간으로 본다.
            if current:
                ms = _ms(entered, row["createdAt"])
                if ms is not None:
                    totals[current] = totals.get(current, 0.0) + ms
            closed = True
            continue
        stage = _stage(json.loads(row["payload"]))
        if stage is None or stage == current:
            continue
        if current:
            ms = _ms(entered, row["createdAt"])
            if ms is not None:
                totals[current] = totals.get(current, 0.0) + ms
        current, entered = stage, row["createdAt"]
    flush()
    return [
        {"stage": stage, "avgMs": _avg(values), "runs": len(values)}
        for stage, values in per_stage.items()
    ]


def collect_stats(db: sqlite3.Connection) -> dict[str, Any]:
    finished = db.execute(
        "SELECT startedAt, endedAt FROM runs WHERE status = 'finished'"
    ).fetchall()
    durations = [
        ms for r in finished if (ms := _ms(r["startedAt"], r["endedAt"])) is not None
    ]
    totals = db.execute(
        """
        SELECT COUNT(*) AS runs,
               COUNT(DISTINCT chatId) AS chats,
               SUM(status = 'running') AS running,
               COALESCE(SUM(spentCost), 0) AS cost,
               COALESCE(SUM(regenerations), 0) AS regenerations
        FROM runs
        """
    ).fetchone()
    queries = db.execute(
        """
        SELECT COUNT(*) AS total, COALESCE(SUM(q.status = 'ok'), 0) AS ok
        FROM frontier_queries q JOIN runs r ON r.runId = q.runId
        WHERE r.status = 'finished'
        """
    ).fetchone()

    # 개인정보: 한 번이라도 외부 질의에 공개가 허용된 항목과 끝까지 로컬에만 둔 항목
    privacy = db.execute(
        """
        WITH released AS (
            SELECT pdId,
                   MAX(allowedBy = 'consent') AS byConsent
            FROM query_items WHERE allowed = 1 GROUP BY pdId
        )
        SELECT (SELECT COUNT(*) FROM pd_items) AS detected,
               COALESCE(SUM(byConsent = 1), 0) AS consent,
               COALESCE(SUM(byConsent = 0), 0) AS setting
        FROM released
        """
    ).fetchone()
    detected = privacy["detected"]
    released = privacy["consent"] + privacy["setting"]

    # 동의: 응답한 결정을 요청 당시 항목의 분류별로 센다.
    categories: dict[int, dict[str, Any]] = {}
    responses: list[float] = []
    consent_counts = {"requests": 0, "answered": 0, "cancelled": 0}
    for row in db.execute(
        "SELECT items, decisions, result, createdAt, respondedAt FROM consent_requests"
    ):
        consent_counts["requests"] += 1
        if row["result"] in ("answered", "cancelled"):
            consent_counts[row["result"]] += 1
        if row["result"] == "answered":
            ms = _ms(row["createdAt"], row["respondedAt"])
            if ms is not None:
                responses.append(ms)
        items = {i.get("pdId"): i for i in json.loads(row["items"] or "[]")}
        for decision in json.loads(row["decisions"] or "[]"):
            item = items.get(decision.get("pdId"))
            if not item:
                continue
            category = item.get("category", 3)
            entry = categories.setdefault(
                category,
                {
                    "category": category,
                    "label": CATEGORY_LABEL.get(category, CATEGORY_LABEL[3]),
                },
            )
            entry["total"] = entry.get("total", 0) + 1
            entry["allowed"] = entry.get("allowed", 0) + bool(decision.get("allow"))

    outcomes = [
        {"reason": row["reason"], "count": row["count"]}
        for row in db.execute(
            """
            SELECT CASE WHEN errorCode IS NOT NULL THEN 'error'
                        ELSE COALESCE(endReason, 'unknown') END AS reason,
                   COUNT(*) AS count
            FROM runs WHERE status = 'finished'
            GROUP BY reason ORDER BY count DESC, reason
            """
        )
    ]

    ratings = db.execute(
        """
        SELECT COALESCE(SUM(score = 1), 0) AS up, COALESCE(SUM(score = -1), 0) AS down
        FROM answer_ratings
        """
    ).fetchone()
    reasons = [
        {"reason": row["reason"], "count": row["count"]}
        for row in db.execute(
            """
            SELECT COALESCE(reason, 'unspecified') AS reason, COUNT(*) AS count
            FROM answer_ratings WHERE score = -1
            GROUP BY 1 ORDER BY count DESC, reason
            """
        )
    ]

    return {
        "chats": totals["chats"],
        "runs": totals["runs"],
        "running": totals["running"] or 0,
        "avg_run_ms": _avg(durations),
        "frontier_queries": queries["total"],
        "frontier_ok": queries["ok"],
        "spent_cost": totals["cost"],
        "regenerations": totals["regenerations"],
        "privacy": {
            "detected": detected,
            "released_by_consent": privacy["consent"],
            "released_by_setting": privacy["setting"],
            "kept_local": max(0, detected - released),
        },
        "consent": {
            **consent_counts,
            "avg_response_ms": _avg(responses),
            "categories": [
                {"allowed": 0, "total": 0, **entry}
                for _, entry in sorted(categories.items())
            ],
        },
        "outcomes": outcomes,
        "stages": _stage_times(db),
        "quality": {
            "rating_up": ratings["up"],
            "rating_down": ratings["down"],
            "down_reasons": reasons,
        },
    }
