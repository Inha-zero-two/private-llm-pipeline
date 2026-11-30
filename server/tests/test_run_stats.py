"""API-12 통계 집계(run_stats) 경계 사례."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

from app.data.chat_manager import ChatManager

CONFIG = json.dumps({"callLimit": 3, "regenLimit": 3, "budgetLimit": 1})


def at(second: int) -> str:
    return f"2026-11-30T00:00:{second:02d}+00:00"


def seed(path: Path) -> None:
    ChatManager(path).close()
    with closing(sqlite3.connect(path)) as db:
        db.execute("INSERT INTO chats VALUES (1, '채팅', '', '')")
        db.execute("INSERT INTO messages VALUES (1, 1, 'user', '질문', '')")
        db.execute("INSERT INTO messages VALUES (2, 1, 'user', '다음 질문', '')")
        # 실행 1: 판단 중 서버가 꺼져 재시작 때 중단 처리됐다.
        # 이 경로는 내부 run_error 없이 공개 error 종료 기록만 남긴다.
        db.execute(
            "INSERT INTO runs(runId, chatId, userMessageId, config, status, errorCode,"
            " errorStage, startedAt, endedAt) VALUES (1, 1, 1, ?, 'finished',"
            " 'RUN_INTERRUPTED', 'STARTUP', ?, ?)",
            (CONFIG, at(0), at(5)),
        )
        events = [
            ("step", {"label": "개인정보 검출 중", "stage": "DETECT"}, at(0)),
            ("step", {"label": "답변 가능 여부 판단 중", "stage": "JUDGE"}, at(1)),
            ("error", {"code": "RUN_INTERRUPTED"}, at(4)),
        ]
        for i, (type_, payload, created) in enumerate(events, start=1):
            db.execute(
                "INSERT INTO run_events VALUES (?, 1, ?, ?, ?)",
                (i, type_, json.dumps(payload), created),
            )
        # 동의 요청: 항목 이름이 달라도 같은 분류로 묶는다
        items = [
            {"pdId": 1, "label": "나이", "text": "27살", "category": 2},
            {"pdId": 2, "label": "속성정보", "text": "인하대", "category": 2},
        ]
        decisions = [{"pdId": 1, "allow": True}, {"pdId": 2, "allow": False}]
        db.execute(
            "INSERT INTO consent_requests(runId, items, purpose, benefit, risk, result,"
            " decisions, createdAt, respondedAt) VALUES (1, ?, '', '', '', 'answered',"
            " ?, ?, ?)",
            (json.dumps(items), json.dumps(decisions), at(1), at(3)),
        )
        # 실행 2: 아직 진행 중. 외부 질의 수에 넣지 않는다.
        db.execute(
            "INSERT INTO runs(runId, chatId, userMessageId, config, status, startedAt)"
            " VALUES (2, 1, 2, ?, 'running', ?)",
            (CONFIG, at(10)),
        )
        db.execute(
            "INSERT INTO frontier_queries(runId, round, request, status, createdAt)"
            " VALUES (2, 1, '요청', 'ok', ?)",
            (at(11),),
        )
        db.commit()


def test_stats_close_interrupted_stage_and_use_finished_runs_only(
    tmp_path: Path,
) -> None:
    path = tmp_path / "stats.sqlite3"
    seed(path)
    with ChatManager(path) as store:
        stats = store.get_stats()
    stages = {s["stage"]: s for s in stats["stages"]}
    # 중단 기록 시각(4초)까지를 판단 단계에 머문 시간으로 센다
    assert (stages["DETECT"]["avgMs"], stages["DETECT"]["runs"]) == (1000, 1)
    assert (stages["JUDGE"]["avgMs"], stages["JUDGE"]["runs"]) == (3000, 1)
    assert stages["ANSWER"] == {"stage": "ANSWER", "avgMs": None, "runs": 0}
    assert stats["outcomes"] == [{"reason": "error", "count": 1}]
    # 진행 중인 실행의 질의는 종료 실행 평균의 분자에 넣지 않는다
    assert (stats["frontier_queries"], stats["frontier_ok"]) == (0, 0)
    assert (stats["runs"], stats["running"]) == (2, 1)
    assert stats["consent"]["categories"] == [
        {"category": 2, "label": "속성정보", "allowed": 1, "total": 2}
    ]
    assert stats["consent"]["avg_response_ms"] == 2000
