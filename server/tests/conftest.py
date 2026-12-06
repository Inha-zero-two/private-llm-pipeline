from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _disable_dynamic_prompt_in_unit_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    """단위 테스트에서는 ONNX 임베딩 모델 로딩을 기본 비활성화한다."""
    monkeypatch.setenv("DYNAMIC_PROMPT_ENABLED", "0")
