"""DynamicPromptChooser 단위·연동 및 실제 동적 프롬프트 스키마 테스트."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from app import config
from app.data import dynamic_prompt_chooser as dpc_module
from app.data.dynamic_prompt_chooser import DynamicPromptChooser
from app.data.prompt_manager import PromptManager
from app.models.enums import PromptIdx
from app.models.llm_results import Rule
from app.models.schemas import PrivacySetting
from app.privacy.pd_detector import PDDetector


def _write_json(path: Path, data: Any) -> Path:
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def _make_embedder(
    mapping: dict[str, list[float]], calls: list[list[str]] | None = None
) -> Any:
    def embed(texts: Sequence[str]) -> list[list[float]]:
        batch = list(texts)
        if calls is not None:
            calls.append(batch)
        return [mapping.get(text, [0.0, 0.0, 1.0]) for text in batch]

    return embed


def test_select_similar_ranking_and_edge_cases(tmp_path: Path) -> None:
    dyn_file = _write_json(tmp_path / "dyn.json", {"version": "0.1", "candidates": {}})
    embedder = _make_embedder(
        {
            "타겟": [1.0, 0.0, 0.0],
            "후보A": [0.2, 0.9, 0.0],
            "후보B": [0.95, 0.1, 0.0],
            "후보C": [0.7, 0.5, 0.0],
            "영벡터": [0.0, 0.0, 0.0],
        }
    )
    chooser = DynamicPromptChooser(
        PromptManager(), dynamic_prompt_file=dyn_file, embedder=embedder
    )

    assert chooser.select_similar("타겟", ["후보A", "후보B", "후보C"], 2) == [
        "후보B",
        "후보C",
    ]
    assert chooser.select_similar("타겟", ["후보A", "후보B"], 5) == ["후보B", "후보A"]
    assert chooser.select_similar("타겟", ["후보A", "후보B"], 0) == []
    assert chooser.select_similar("타겟", [], 2) == []
    assert chooser.select_similar("   ", ["후보A"], 2) == []
    assert chooser.select_similar("타겟", ["영벡터", "후보B"], 2) == [
        "후보B",
        "영벡터",
    ]

    with pytest.raises(TypeError):
        chooser.select_similar(123, ["후보A"], 1)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        chooser.select_similar("타겟", ["후보A"], True)


def test_build_prompt_min_score_gating_and_fallback(tmp_path: Path) -> None:
    dyn_file = _write_json(
        tmp_path / "dyn.json",
        {
            "version": "test-v1",
            "candidates": {
                "DETECT": [
                    {"query": "q_high", "prompt": "CARD_HIGH"},
                    {"query": "q_low", "prompt": "CARD_LOW"},
                ]
            },
        },
    )
    embedder = _make_embedder(
        {
            "target_hit": [1.0, 0.0],
            "target_miss": [0.0, 1.0],
            "q_high": [0.9, 0.1],
            "q_low": [0.1, 0.1],
        }
    )
    pm = PromptManager()
    base_prompt = pm.get_prompt(PromptIdx.DETECT)
    base_version = pm.get_version()

    chooser = DynamicPromptChooser(pm, dynamic_prompt_file=dyn_file, embedder=embedder)

    # 임계값(0.65) 이상이면 상위 카드 1개 결합
    prompt_hit, ver_hit = chooser.build_prompt(
        PromptIdx.DETECT, "target_hit", 1, min_score=0.65
    )
    assert prompt_hit.startswith(base_prompt)
    assert "CARD_HIGH" in prompt_hit
    assert "CARD_LOW" not in prompt_hit
    assert ver_hit == f"{base_version}+dyn:test-v1"

    # 임계값(0.95) 미만이면 카드 미결합, 기본 프롬프트·버전 그대로 반환
    prompt_skip, ver_skip = chooser.build_prompt(
        PromptIdx.DETECT, "target_miss", 1, min_score=0.95
    )
    assert prompt_skip == base_prompt
    assert ver_skip == base_version

    # 임베더 오류 시 min_score 지정이면 빈 선택(기본 프롬프트 + fallback 버전)
    def broken_embed(_texts: Sequence[str]) -> list[list[float]]:
        raise RuntimeError("embed failed")

    broken_chooser = DynamicPromptChooser(
        pm, dynamic_prompt_file=dyn_file, embedder=broken_embed
    )
    prompt_fb, ver_fb = broken_chooser.build_prompt(
        PromptIdx.DETECT, "target_hit", 1, min_score=0.65
    )
    assert prompt_fb == base_prompt
    assert ver_fb == f"{base_version}+dyn:test-v1:fallback"

    # close() 이후 호출은 RuntimeError
    chooser.close()
    with pytest.raises(RuntimeError):
        chooser.build_prompt(PromptIdx.DETECT, "target_hit", 1)


def test_pd_detector_combines_dynamic_prompt_and_deny_rules(tmp_path: Path) -> None:
    dyn_file = _write_json(
        tmp_path / "dyn.json",
        {
            "version": "detect-v1",
            "candidates": {
                "DETECT": [{"query": "email", "prompt": "DYNAMIC_DETECT_CARD"}]
            },
        },
    )
    embedder = _make_embedder({"Send email to Alice": [1.0, 0.0], "email": [1.0, 0.0]})
    pm = PromptManager()
    chooser = DynamicPromptChooser(pm, dynamic_prompt_file=dyn_file, embedder=embedder)

    runner = Mock()
    runner.prompt_manager = pm
    runner.request.return_value = (
        [{"text": "Alice", "category": 0}],
        True,
        "ok",
        None,
    )
    detector = PDDetector(
        runner,
        chooser,
        dynamic_top_n=1,
        dynamic_min_score=0.65,
    )
    setting = PrivacySetting(
        text="프로젝트 코드명은 숨겨줘",
        rules=[Rule(action="deny", scope="item", target="프로젝트 코드명")],
    )

    items = detector.detect(1, 10, 20, "Send email to Alice", setting=setting)

    assert len(items) == 1
    assert items[0].text == "Alice"
    _, kwargs = runner.request.call_args
    assert "DYNAMIC_DETECT_CARD" in kwargs["system_prompt"]
    assert "프로젝트 코드명" in kwargs["system_prompt"]
    assert "+dyn:detect-v1" in kwargs["prompt_version"]


def test_dynamic_prompt_config_getters(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "DYNAMIC_PROMPT_ENABLED",
        "DYNAMIC_PROMPT_TOP_N",
        "DETECT_DYNAMIC_PROMPT_TOP_N",
        "DETECT_DYNAMIC_PROMPT_MIN_SCORE",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(config, "read_env_file", lambda _path: {})

    assert config.dynamic_prompt_enabled() is True
    assert config.dynamic_prompt_top_n() == config.DEFAULT_DYNAMIC_TOP_N
    assert config.detect_dynamic_prompt_top_n() == config.DEFAULT_DETECT_DYNAMIC_TOP_N
    assert (
        config.detect_dynamic_prompt_min_score()
        == config.DEFAULT_DETECT_DYNAMIC_MIN_SCORE
    )

    monkeypatch.setenv("DYNAMIC_PROMPT_ENABLED", "0")
    assert config.dynamic_prompt_enabled() is False

    monkeypatch.setenv("DETECT_DYNAMIC_PROMPT_TOP_N", "2")
    assert config.detect_dynamic_prompt_top_n() == 2

    monkeypatch.setenv("DETECT_DYNAMIC_PROMPT_MIN_SCORE", "0.7")
    assert config.detect_dynamic_prompt_min_score() == pytest.approx(0.7)

    monkeypatch.setenv("DETECT_DYNAMIC_PROMPT_MIN_SCORE", "1.5")
    with pytest.raises(ValueError):
        config.detect_dynamic_prompt_min_score()

    for bad in ("nan", "inf", "-inf"):
        monkeypatch.setenv("DETECT_DYNAMIC_PROMPT_MIN_SCORE", bad)
        with pytest.raises(ValueError):
            config.detect_dynamic_prompt_min_score()


def test_model_load_failure_respects_retry_cooldown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dyn_file = _write_json(
        tmp_path / "dyn.json",
        {
            "version": "cooldown-v1",
            "candidates": {"DETECT": [{"query": "email", "prompt": "CARD"}]},
        },
    )
    attempts = 0

    def fail_init() -> Any:
        nonlocal attempts
        attempts += 1
        raise RuntimeError("network offline")

    monkeypatch.setattr(dpc_module, "_OnnxEmbeddingGemma2", fail_init)
    chooser = DynamicPromptChooser(PromptManager(), dynamic_prompt_file=dyn_file)

    assert chooser.warmup() is False
    assert attempts == 1

    # 쿨다운 내 후속 요청은 모델 초기화를 재시도하지 않고 즉시 폴백한다
    _, ver = chooser.build_prompt(PromptIdx.DETECT, "Send email", 1, min_score=0.65)
    assert ver.endswith(":fallback")
    assert attempts == 1


def test_pd_detector_aborts_if_stopped_during_embedding(tmp_path: Path) -> None:
    dyn_file = _write_json(
        tmp_path / "dyn.json",
        {
            "version": "stop-v1",
            "candidates": {"DETECT": [{"query": "email", "prompt": "CARD"}]},
        },
    )
    stopped_runs: set[int] = set()
    runner = Mock()
    runner.prompt_manager = PromptManager()
    runner.is_stopped.side_effect = lambda run_id: run_id in stopped_runs

    def embed_and_stop(texts: Sequence[str]) -> list[list[float]]:
        stopped_runs.add(77)
        return [[1.0, 0.0] for _ in texts]

    chooser = DynamicPromptChooser(
        runner.prompt_manager, dynamic_prompt_file=dyn_file, embedder=embed_and_stop
    )
    detector = PDDetector(runner, chooser, dynamic_top_n=1, dynamic_min_score=0.65)

    with pytest.raises(asyncio.CancelledError):
        detector.detect(77, 10, 20, "Send email to Alice")

    runner.request.assert_not_called()


def test_real_dynamic_prompts_json_schema() -> None:
    pm = PromptManager()
    chooser = DynamicPromptChooser(pm, embedder=_make_embedder({}))
    assert chooser.load_candidates() is True
    detect_cards = chooser._candidates.get("DETECT", [])
    needs_cards = chooser._candidates.get("NEEDS", [])
    assert len(detect_cards) == 8
    assert len(needs_cards) > 0
    assert all(card.query.strip() and card.prompt.strip() for card in detect_cards)
