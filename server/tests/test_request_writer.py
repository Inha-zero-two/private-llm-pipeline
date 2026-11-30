"""RequestWriter의 입력 크기 한도 테스트. 실제 모델 없이 가짜 Runner 사용."""

from __future__ import annotations

from typing import Any

import pytest

from app.models.enums import PromptIdx
from app.models.errors import ErrorCode, PipelineError
from app.pipeline.request_writer import INPUT_TOKEN_LIMIT, RequestWriter

PD_TABLE = [
    {"pd_id": 1, "text": "컴공과", "category": 2, "allowed": True},
    {"pd_id": 2, "text": "인하대", "category": 2, "allowed": False},
]


class FakePromptManager:
    def __init__(self, prompts: dict[PromptIdx | str, str] | None = None) -> None:
        self._prompts = prompts or {}

    def get_prompt(self, prompt_idx: PromptIdx | str) -> str:
        if prompt_idx in self._prompts:
            return self._prompts[prompt_idx]
        if prompt_idx == "WRITE_FOLLOWUP" and self._prompts:
            raise KeyError(prompt_idx)
        return "system"


class FakeRunner:
    """글자 하나를 토큰 하나로 세는 가짜 Runner."""

    def __init__(
        self,
        runner_limit: int = 10**9,
        prompts: dict[PromptIdx | str, str] | None = None,
    ) -> None:
        self.prompt_manager = FakePromptManager(prompts)
        self.runner_limit = runner_limit
        self.requests: list[tuple[Any, ...]] = []
        self.use_contexts: list[bool] = []
        self.system_prompts: list[str | None] = []
        self.inputs: list[str] = []

    def tokenize(self, text: str) -> list[int]:
        return [0] * len(text)

    def get_input_limit(self, system_prompt: str) -> int:
        return self.runner_limit

    def request(
        self,
        run_id: str,
        input_: str,
        prompt_idx: PromptIdx,
        chat_id: str | None,
        *,
        use_context: bool = False,
        system_prompt: str | None = None,
    ) -> tuple[Any, ...]:
        self.requests.append((run_id, prompt_idx, chat_id))
        self.use_contexts.append(use_context)
        self.system_prompts.append(system_prompt)
        self.inputs.append(input_)
        return "요청문: 대학교 학생입니다.", True, 1, 1, "stop"


def test_write_within_limit_calls_model() -> None:
    runner = FakeRunner()
    writer = RequestWriter(runner)  # type: ignore[arg-type]
    result = writer.write("질문", "", PD_TABLE, ["지원동기"], 1, 1)
    assert result == "대학교 학생입니다."
    assert runner.requests == [(1, PromptIdx.WRITE, 1)]


def test_write_over_limit_skips_model() -> None:
    runner = FakeRunner()
    writer = RequestWriter(runner)  # type: ignore[arg-type]
    memo = "가" * (INPUT_TOKEN_LIMIT + 1)
    with pytest.raises(PipelineError) as caught:
        writer.write("질문", memo, PD_TABLE, ["지원동기"], 1)
    assert caught.value.code == ErrorCode.INPUT_LIMIT_EXCEEDED
    assert runner.requests == []


def test_rewrite_uses_smaller_runner_limit() -> None:
    runner = FakeRunner(runner_limit=50)
    writer = RequestWriter(runner)  # type: ignore[arg-type]
    previous = "인하대 학생입니다. " * 20
    with pytest.raises(PipelineError) as caught:
        writer.rewrite(previous, [2], ["지원동기"], PD_TABLE, 1)
    assert caught.value.code == ErrorCode.INPUT_LIMIT_EXCEEDED
    assert runner.requests == []


def test_write_uses_context_and_rewrite_does_not() -> None:
    runner = FakeRunner()
    writer = RequestWriter(runner)  # type: ignore[arg-type]
    writer.write("질문", "", PD_TABLE, ["지원동기"], 1, 1)
    writer.rewrite("인하대 학생입니다.", [2], ["지원동기"], PD_TABLE, 1, 1)
    assert runner.use_contexts == [True, False]


def test_write_uses_followup_prompt_when_memo_has_answer() -> None:
    runner = FakeRunner(
        prompts={
            PromptIdx.WRITE: "ROUND0_SYSTEM",
            "WRITE_FOLLOWUP": "FOLLOWUP_SYSTEM",
        }
    )
    writer = RequestWriter(runner)  # type: ignore[arg-type]
    empty_round0_memo = (
        "Question: 질문\nNeeds:\n- 지원동기\nAnswers:\nNeed:\n지원동기\nContent:\n\n"
    )
    writer.write("질문", empty_round0_memo, PD_TABLE, ["지원동기"], 1, 1)
    followup_memo = "Answers:\nNeed:\n지원동기\nContent:\n[Answer 1]\n기존 답변"
    writer.write("질문", followup_memo, PD_TABLE, ["추가사항"], 1, 1)

    assert runner.requests == [(1, PromptIdx.WRITE, 1), (1, PromptIdx.WRITE, 1)]
    assert runner.use_contexts == [True, True]
    assert runner.system_prompts == [None, "FOLLOWUP_SYSTEM"]
    assert empty_round0_memo.strip() in runner.inputs[0]
    assert "[Answer 1]" in runner.inputs[1]
