"""모델 다운로드 없이 실제 동적 프롬프트 조립을 검증하는 공용 선택기."""

from collections.abc import Iterator, Sequence
from unittest.mock import Mock

import pytest

from app.data.dynamic_prompt_chooser import DynamicPromptChooser
from app.data.prompt_manager import PromptManager


@pytest.fixture
def dynamic_chooser(monkeypatch: pytest.MonkeyPatch) -> Iterator[DynamicPromptChooser]:
    def embed(texts: Sequence[str]) -> list[list[float]]:
        return [[1.0, 0.0] for _ in texts]

    chooser = DynamicPromptChooser(PromptManager(), embedder=embed)
    monkeypatch.setattr(chooser, "build_prompt", Mock(wraps=chooser.build_prompt))
    yield chooser
    chooser.close()
