"""Tests for AnswerGenerator math sanitization, currency/code safety, and length-budget recovery."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from app.data.prompt_manager import PromptManager
from app.models.errors import ErrorCode, PipelineError
from app.pipeline.answer_generator import AnswerGenerator, _LineMathSanitizer, sanitize_math_text
from app.runtime.local_llm_runner import LocalLLMRunner


def test_sanitize_math_text_converts_latex_and_preserves_currency_and_code() -> None:
    sample = (
        "Summary: $3\\times 4 = 12$, ratio $\\frac{a + b}{c}$, TNF-$\\alpha$, $\\sqrt{16} = 4$, "
        "inline \\(v_0 \\pm 0.1\\).\n"
        "$$\nE = mc^2 \\approx 9 \\cdot 10^{16}\n$$\n"
        "Currency: $540,000** | **$120,000 and costs $100 to $200 or $100/mo and $200/yr.\n"
        "Inline code: `$PATH \\times \\frac{1}{2}` stay untouched.\n"
        "```bash\n"
        "echo $HOME $1 \\times \\div\n"
        "```\n"
    )
    out = sanitize_math_text(sample)
    assert "3×4 = 12" in out or "3× 4 = 12" in out
    assert "(a + b) / c" in out
    assert "TNF-α" in out
    assert "√(16) = 4" in out
    assert "v_0 ± 0.1" in out
    assert "E = mc² ≈ 9 · 10^{16}" in out or "9 · 10" in out
    assert "$$" not in out
    assert "\\times" not in out.split("Inline code:")[0]
    assert "$540,000** | **$120,000" in out
    assert "$100 to $200" in out
    assert "$100/mo and $200/yr" in out
    assert "`$PATH \\times \\frac{1}{2}`" in out
    assert "echo $HOME $1 \\times \\div" in out


def test_sanitize_math_text_handles_digit_equations_sum_prod_and_nested_frac() -> None:
    sample = (
        "월 실질 주거비: $0 + 41,666.67 + 145,833.33 = 187,500$원\n"
        "불편분산 s² = \\frac{\\sum (x_i - \\bar{x})²}{n - 1} = 10\n"
        "곱: \\prod_{i=1}^{n} x_i, 중첩 분수: $\\frac{\\frac{a}{b}}{c + d}$\n"
        "Currency still safe: $100 to $200 and $540,000** | **$120,000.\n"
    )
    out = sanitize_math_text(sample)
    assert "0 + 41,666.67 + 145,833.33 = 187,500원" in out
    assert "$0 + 41,666.67" not in out
    assert "(∑ (x_i - \\bar{x})²) / (n - 1) = 10" in out
    assert "\\frac" not in out
    assert "\\sum" not in out
    assert "∏" in out
    assert "(a / b) / (c + d)" in out
    assert "$100 to $200" in out
    assert "$540,000** | **$120,000" in out


def test_streaming_sanitizer_handles_split_commands_across_tokens() -> None:
    san = _LineMathSanitizer()
    chunks = ["Val: $", "x \\ti", "mes y", " + \\fr", "ac{1}{2}$\nDone."]
    emitted = "".join(san.feed(c) for c in chunks) + san.flush()
    assert "$" not in emitted
    assert "×" in emitted
    assert "1 / 2" in emitted
    assert emitted.endswith("Done.")


def test_oversized_or_repetitive_request_recovers_without_duplicate_stream() -> None:
    runner = Mock()
    runner.prompt_manager = PromptManager()
    runner.manual_request.side_effect = [
        ("", False, 1000, 5000, "length_failed"),
        ("Compact $\\alpha \\times \\beta$ summary.", True, 1000, 300, "stop"),
    ]
    gen = AnswerGenerator(runner)
    out = "".join(gen.generate("Please write this article 10 times.", "short memo"))
    assert out == "Compact α × β summary."
    assert runner.manual_request.call_count == 2
    assert runner.manual_request.call_args_list[0].kwargs["on_token"] is None
    assert runner.manual_request.call_args_list[1].kwargs["on_token"] is None


def test_oversized_recovery_double_length_fail_raises_limit_error() -> None:
    runner = Mock()
    runner.prompt_manager = PromptManager()
    runner.manual_request.side_effect = [
        ("", False, 100, 5000, "length_failed"),
        ("", False, 100, 5000, "length_failed"),
    ]
    gen = AnswerGenerator(runner)
    with pytest.raises(PipelineError) as caught:
        "".join(gen.generate("Summarize", "x" * 13_000))
    assert caught.value.code == ErrorCode.MODEL_OUTPUT_LIMIT


def test_manual_request_streaming_does_not_repeat_on_length(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    class LengthModel:
        def tokenize(self, text: bytes, **kwargs: object) -> list[int]:
            return list(range(len(text)))

        def create_chat_completion(self, *, messages: list[dict[str, str]], **kwargs: object):
            nonlocal calls
            if messages[0]["content"] == "Answer briefly.":
                yield {"choices": [{"delta": {"content": "OK"}, "finish_reason": "stop"}]}
                return
            calls += 1
            yield {"choices": [{"delta": {"content": "chunk"}, "finish_reason": "length"}]}

        def close(self) -> None:
            pass

    monkeypatch.setattr(
        "src.localLLM_API_proxy.llama_wrapper.Llama", Mock(return_value=LengthModel())
    )
    streamed: list[str] = []
    with LocalLLMRunner(prompt_manager=PromptManager()) as runner:
        res = runner.manual_request("q", "sys", on_token=streamed.append)
    assert res[1] is False and res[-1] == "length_failed"
    assert calls == 1
    assert streamed == ["chunk"]
