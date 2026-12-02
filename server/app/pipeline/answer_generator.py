"""설계 3.4: 최종 답변 생성(generate)과 제한 안내(notify_limited)."""

from __future__ import annotations

import re
from collections.abc import Iterator
from queue import Queue
from threading import Thread
from typing import TYPE_CHECKING

from app.config import DEFAULT_DYNAMIC_TOP_N
from app.models.enums import EndReason, PromptIdx
from app.models.errors import ErrorCode, ErrorStage, PipelineError, model_failure

if TYPE_CHECKING:
    from app.data.dynamic_prompt_chooser import DynamicPromptChooser
    from app.data.prompt_manager import PromptManager
    from app.runtime.local_llm_runner import LocalLLMRunner

# 종료 사유별 화면 안내 문구(설계 3.4 EndReason 표). SSE done의 limited 필드 값
LIMITED_MESSAGES: dict[EndReason, str | None] = {
    EndReason.INFO_ENOUGH: None,
    EndReason.CALL_LIMIT: "질문 횟수 한도에 도달해 지금까지 모은 정보로 답했습니다.",
    EndReason.REGEN_LIMIT: (
        "개인정보가 포함되지 않은 질문을 만들지 못해 외부 모델에 묻지 못했습니다."
    ),
    EndReason.BUDGET_LIMIT: "사용 비용 한도에 도달해 지금까지 모은 정보로 답했습니다.",
    EndReason.OFFLINE: (
        "외부 모델에 연결할 수 없어 현재까지 취합한 정보를 바탕으로 "
        "로컬 모델로 답했습니다."
    ),
    EndReason.STOPPED: "중지되었습니다.",
    EndReason.CONSENT_DENIED: (
        "공개 동의가 필요한 정보는 보내지 않고 지금까지 모은 정보로 답했습니다."
    ),
}

OVERSIZED_MEMO_CHARS = 12_000
_REPEAT_REQUEST_RE = re.compile(
    r"\b(?:[5-9]|[1-9]\d+|five|six|seven|eight|nine|ten|twenty|fifty|hundred)\s+times\b",
    re.IGNORECASE,
)
_COMPACT_BUDGET_SUFFIX = (
    "\nCRITICAL OUTPUT BUDGET: Keep the entire final answer strictly under 2,500 words "
    "(~10,000 chars) so it finishes cleanly. Synthesize all key sections/tables concisely "
    "and NEVER repeat long text verbatim multiple times."
)
_STRICT_RECOVERY_SUFFIX = (
    "\nCRITICAL RECOVERY: Your previous draft exceeded the hard token cap. "
    "Write a complete, self-contained answer strictly under 1,800 words covering "
    "all essential points with ZERO verbatim repetition."
)

_FENCE_LINE_RE = re.compile(r"^((?: {0,3}> ?)*)( {0,3})(```+|~~~+)(.*)$")
_FENCE_CLOSE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})[ \t]*$")
_QUOTE_PREFIX_RE = re.compile(r"^(?: {0,3}> ?)*")
_SINGLE_DOLLAR_RE = re.compile(r"(?<!\$)\$(?!\$)([^$\n|]+?)(?<!\$)\$(?!\$)(?!\d)")
_DISPLAY_DOLLAR_RE = re.compile(r"(?s)\$\$(.+?)\$\$")
_DISPLAY_BRACKET_RE = re.compile(r"(?s)\\\[(.+?)\\\]")
_INLINE_PAREN_RE = re.compile(r"\\\((.+?)\\\)")

_TEX_REPLACEMENTS: tuple[tuple[str, str], ...] = (
    (r"\\times(?![A-Za-z])", "×"),
    (r"\\div(?![A-Za-z])", "÷"),
    (r"\\pm(?![A-Za-z])", "±"),
    (r"\\approx(?![A-Za-z])", "≈"),
    (r"\\neq(?![A-Za-z])|\\ne(?![A-Za-z])", "≠"),
    (r"\\leq(?![A-Za-z])|\\le(?![A-Za-z])", "≤"),
    (r"\\geq(?![A-Za-z])|\\ge(?![A-Za-z])", "≥"),
    (r"\\Rightarrow(?![A-Za-z])|\\implies(?![A-Za-z])", "⇒"),
    (r"\\rightarrow(?![A-Za-z])|\\to(?![A-Za-z])", "→"),
    (r"\\cdot(?![A-Za-z])", "·"),
    (r"\\sum(?![A-Za-z])", "∑"),
    (r"\\prod(?![A-Za-z])", "∏"),
    (r"\\infty(?![A-Za-z])", "∞"),
    (r"\\degree(?![A-Za-z])", "°"),
    (r"\\alpha(?![A-Za-z])", "α"),
    (r"\\beta(?![A-Za-z])", "β"),
    (r"\\gamma(?![A-Za-z])", "γ"),
    (r"\\delta(?![A-Za-z])", "δ"),
    (r"\\epsilon(?![A-Za-z])|\\varepsilon(?![A-Za-z])", "ε"),
    (r"\\theta(?![A-Za-z])", "θ"),
    (r"\\lambda(?![A-Za-z])", "λ"),
    (r"\\mu(?![A-Za-z])", "μ"),
    (r"\\pi(?![A-Za-z])", "π"),
    (r"\\rho(?![A-Za-z])", "ρ"),
    (r"\\sigma(?![A-Za-z])", "σ"),
    (r"\\tau(?![A-Za-z])", "τ"),
    (r"\\phi(?![A-Za-z])|\\varphi(?![A-Za-z])", "φ"),
    (r"\\omega(?![A-Za-z])", "ω"),
    (r"\\Gamma(?![A-Za-z])", "Γ"),
    (r"\\Delta(?![A-Za-z])", "Δ"),
    (r"\\Theta(?![A-Za-z])", "Θ"),
    (r"\\Lambda(?![A-Za-z])", "Λ"),
    (r"\\Sigma(?![A-Za-z])", "Σ"),
    (r"\\Phi(?![A-Za-z])", "Φ"),
    (r"\\Psi(?![A-Za-z])", "Ψ"),
    (r"\\Omega(?![A-Za-z])", "Ω"),
)
_TEX_COMPILED = [(re.compile(pat), repl) for pat, repl in _TEX_REPLACEMENTS]


def _compile_bare_tex_pattern(pat: str) -> re.Pattern[str]:
    alts = [
        r"(?<![A-Za-z0-9_:\\])" + alt.replace("(?![A-Za-z])", "(?![A-Za-z\\\\])")
        for alt in pat.split("|")
    ]
    return re.compile("|".join(alts))


_BARE_TEX_COMPILED = [
    (_compile_bare_tex_pattern(pat), repl) for pat, repl in _TEX_REPLACEMENTS
]
_TEXT_WRAPPER_RE = re.compile(
    r"\\(?:text|mathrm|mathbf|textbf|operatorname|mathit)\{([^{}]*)\}"
)
_FRAC_RE = re.compile(
    r"\\(?:d|t)?frac\{((?:[^{}]|\{[^{}]*\})*)\}\{((?:[^{}]|\{[^{}]*\})*)\}"
)
_SQRT_N_RE = re.compile(r"\\sqrt\[([^\]]+)\]\{([^{}]*)\}")
_SQRT_RE = re.compile(r"\\sqrt\{([^{}]*)\}")
_LEFT_RIGHT_RE = re.compile(r"\\(?:left|right)(?![A-Za-z])")
_ESCAPED_PCT_RE = re.compile(r"\\%")
_TEX_SPACE_RE = re.compile(r"\\[,;:]")
_SUP2_RE = re.compile(r"\^\{2\}|\^2(?![\dA-Za-z])")
_SUP3_RE = re.compile(r"\^\{3\}|\^3(?![\dA-Za-z])")
_SUB_BRACED_RE = re.compile(r"_\{([A-Za-z0-9]{1,4})\}")


def _format_sqrt_n(degree: str, radicand: str) -> str:
    d = degree.strip()
    r = radicand.strip()
    if d == "2":
        return f"√({r})"
    if d == "3":
        return f"∛({r})"
    if d == "4":
        return f"∜({r})"
    return f"root({d}, {r})"


def _clean_tex_commands(expr: str) -> str:
    """수식 표현 내부/주변의 잔여 LaTeX 명령어를 깔끔한 유니코드로 변환."""
    out = expr
    out = _LEFT_RIGHT_RE.sub("", out)
    out = _ESCAPED_PCT_RE.sub("%", out)
    out = _TEX_SPACE_RE.sub(" ", out)
    for pat, repl in _TEX_COMPILED:
        out = pat.sub(repl, out)
    for _ in range(3):
        updated = _TEXT_WRAPPER_RE.sub(r"\1", out)
        updated = _FRAC_RE.sub(lambda m: _format_frac(m.group(1), m.group(2)), updated)
        updated = _SQRT_N_RE.sub(
            lambda m: _format_sqrt_n(m.group(1), m.group(2)), updated
        )
        updated = _SQRT_RE.sub(r"√(\1)", updated)
        if updated == out:
            break
        out = updated
    out = _SUP2_RE.sub("²", out)
    out = _SUP3_RE.sub("³", out)
    out = _SUB_BRACED_RE.sub(r"_\1", out)
    return out


def _clean_bare_tex_commands(text: str) -> str:
    """구분자 밖 평문에서 명시적 LaTeX 매크로와 경로가 아닌 명령어만 정리."""
    out = text
    for _ in range(3):
        updated = _FRAC_RE.sub(lambda m: _clean_tex_commands(m.group(0)), out)
        updated = _SQRT_N_RE.sub(lambda m: _clean_tex_commands(m.group(0)), updated)
        updated = _SQRT_RE.sub(lambda m: _clean_tex_commands(m.group(0)), updated)
        if updated == out:
            break
        out = updated
    for pat, repl in _BARE_TEX_COMPILED:
        out = pat.sub(repl, out)
    return out


def _is_wrapped_in_single_parens(part: str) -> bool:
    if not (part.startswith("(") and part.endswith(")")):
        return False
    depth = 0
    last_idx = len(part) - 1
    for idx, ch in enumerate(part):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0 and idx < last_idx:
                return False
    return depth == 0


def _needs_frac_parens(part: str) -> bool:
    if _is_wrapped_in_single_parens(part):
        return False
    if any(tok in part for tok in ("\\frac", "\\dfrac", "\\tfrac")):
        return True
    depth = 0
    for ch in part:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif depth == 0 and (ch.isspace() or ch in "+-×÷·*/="):
            return True
    return False


def _format_frac(num: str, den: str) -> str:
    n = num.strip()
    d = den.strip()
    for pat, repl in _TEX_COMPILED:
        n = pat.sub(repl, n)
        d = pat.sub(repl, d)
    if _needs_frac_parens(n):
        n = f"({n})"
    if _needs_frac_parens(d):
        d = f"({d})"
    return f"{n} / {d}"


def _is_math_dollar_inner(inner: str) -> bool:
    """통화 표기($100 to $200, $540,000)는 보존하고 실제 LaTeX 수식만 판별."""
    if not inner or inner != inner.strip():
        return False
    if inner.endswith(("+", "-", ",", "±", "×", "÷", "*", "/")):
        return False
    if "\\" in inner:
        return True
    first = inner[0]
    if first.isdigit():
        if "=" in inner:
            return True
        if re.match(r"^\d[\d,.]*(?:/[A-Za-z]+)?\s+[A-Za-z]", inner):
            return False
        return any(
            op in inner
            for op in (
                "=",
                "+",
                "-",
                "*",
                "/",
                "^",
                "_",
                "×",
                "÷",
                "±",
                "≈",
                "≤",
                "≥",
                "≠",
            )
        )
    return True


def _sanitize_non_code_segment(segment: str) -> str:
    """백틱 인라인 코드가 아닌 평문 조각의 LaTeX 구분자와 명령어를 제거."""
    out = _DISPLAY_DOLLAR_RE.sub(
        lambda m: _clean_tex_commands(m.group(1).strip()), segment
    )
    out = _DISPLAY_BRACKET_RE.sub(
        lambda m: _clean_tex_commands(m.group(1).strip()), out
    )
    out = _INLINE_PAREN_RE.sub(lambda m: _clean_tex_commands(m.group(1).strip()), out)
    out = _SINGLE_DOLLAR_RE.sub(
        lambda m: (
            _clean_tex_commands(m.group(1))
            if _is_math_dollar_inner(m.group(1))
            else m.group(0)
        ),
        out,
    )
    return _clean_bare_tex_commands(out)


def _split_inline_code(line: str) -> list[tuple[bool, str]]:
    """백틱 길이 짝을 맞춰 인라인 코드 구간을 선형 시간 O(N)으로 분리."""
    parts: list[tuple[bool, str]] = []
    n = len(line)
    i = 0
    plain_start = 0
    while i < n:
        if line[i] != "`":
            i += 1
            continue
        tick_len = 1
        while i + tick_len < n and line[i + tick_len] == "`":
            tick_len += 1
        j = i + tick_len
        close_idx = -1
        while j < n:
            if line[j] == "`":
                run = 1
                while j + run < n and line[j + run] == "`":
                    run += 1
                if run == tick_len:
                    close_idx = j + run
                    break
                j += run
            else:
                j += 1
        if close_idx == -1:
            i += tick_len
            continue
        if i > plain_start:
            parts.append((False, line[plain_start:i]))
        parts.append((True, line[i:close_idx]))
        plain_start = close_idx
        i = close_idx
    if plain_start < n:
        parts.append((False, line[plain_start:]))
    return parts


def sanitize_math_text(text: str) -> str:
    """코드 블록과 통화 금액은 보존하고 잔여 LaTeX 수식을 깔끔한 유니코드로 정규화."""
    if not text or ("$" not in text and "\\" not in text):
        return text
    san = _LineMathSanitizer()
    out: list[str] = []
    for line in text.splitlines(keepends=True):
        cleaned = san.feed_line(line)
        if cleaned:
            out.append(cleaned)
    tail = san.flush()
    if tail:
        out.append(tail)
    return "".join(out)


class _LineMathSanitizer:
    """스트리밍 토큰을 줄 단위로 모아 코드 블록·블록 수식을 보존하며 후처리."""

    def __init__(self) -> None:
        self._buf = ""
        self._fence_char: str | None = None
        self._fence_len = 0
        self._fence_quote_depth = 0
        self._display_buf: list[str] | None = None
        self._display_close: str | None = None

    def reset(self) -> None:
        self._buf = ""
        self._fence_char = None
        self._fence_len = 0
        self._fence_quote_depth = 0
        self._display_buf = None
        self._display_close = None

    def feed(self, token: str) -> str:
        if not token:
            return ""
        self._buf += token
        out: list[str] = []
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            processed = self.feed_line(line + "\n")
            if processed:
                out.append(processed)
        return "".join(out)

    def feed_line(self, line: str) -> str:
        body = line[:-1] if line.endswith("\n") else line
        if self._fence_char is not None:
            quote_match = _QUOTE_PREFIX_RE.match(body)
            current_depth = quote_match.group(0).count(">") if quote_match else 0
            if current_depth < self._fence_quote_depth:
                self._fence_char = None
                self._fence_len = 0
                self._fence_quote_depth = 0
            else:
                remainder = re.sub(
                    r"^(?: {0,3}> ?){" + str(self._fence_quote_depth) + r"}",
                    "",
                    body,
                    count=1,
                )
                close_match = _FENCE_CLOSE_RE.match(remainder)
                if close_match:
                    close_marker = close_match.group(1)
                    if (
                        close_marker[0] == self._fence_char
                        and len(close_marker) >= self._fence_len
                    ):
                        self._fence_char = None
                        self._fence_len = 0
                        self._fence_quote_depth = 0
                return line
        if self._display_buf is not None:
            self._display_buf.append(line)
            if (self._display_close and self._display_close in body) or len(
                self._display_buf
            ) >= 40:
                joined = "".join(self._display_buf)
                self._display_buf = None
                self._display_close = None
                return _sanitize_non_code_segment(joined)
            return ""
        fence_match = _FENCE_LINE_RE.match(body)
        if fence_match:
            marker = fence_match.group(3)
            rest = fence_match.group(4)
            if not (marker[0] == "`" and "`" in rest):
                self._fence_char = marker[0]
                self._fence_len = len(marker)
                self._fence_quote_depth = fence_match.group(1).count(">")
                return line

        non_code = "".join(
            seg for is_code, seg in _split_inline_code(body) if not is_code
        )
        if non_code.count("$$") % 2 == 1:
            self._display_buf = [line]
            self._display_close = "$$"
            return ""
        if r"\[" in non_code and r"\]" not in non_code.split(r"\[", 1)[1]:
            self._display_buf = [line]
            self._display_close = r"\]"
            return ""

        return self._sanitize_plain_line(line)

    def flush(self) -> str:
        out: list[str] = []
        if self._buf:
            rem = self._buf
            self._buf = ""
            processed = self.feed_line(rem)
            if processed:
                out.append(processed)
        if self._display_buf is not None:
            joined = "".join(self._display_buf)
            self._display_buf = None
            self._display_close = None
            out.append(_sanitize_non_code_segment(joined))
        return "".join(out)

    @staticmethod
    def _sanitize_plain_line(line: str) -> str:
        if "$" not in line and "\\" not in line:
            return line
        nl = "\n" if line.endswith("\n") else ""
        core = line[:-1] if nl else line
        pieces = [
            seg if is_code else _sanitize_non_code_segment(seg)
            for is_code, seg in _split_inline_code(core)
        ]
        return "".join(pieces) + nl


def _is_oversized_or_repetitive(question: str, memo: str) -> bool:
    return len(memo) > OVERSIZED_MEMO_CHARS or bool(_REPEAT_REQUEST_RE.search(question))


class AnswerGenerationError(RuntimeError):
    """로컬 모델이 최종 답변을 만들지 못함. Main은 SSE error와 종료 정리로 처리."""


class AnswerGenerator:
    """질문 원문과 메모를 로컬 모델로 종합해 최종 답변을 토큰 단위로 내보내는 클래스."""

    def __init__(
        self,
        local_llm_runner: LocalLLMRunner | None = None,
        prompt_manager: PromptManager | None = None,
        dynamic_prompt_chooser: DynamicPromptChooser | None = None,
        *,
        dynamic_top_n: int = DEFAULT_DYNAMIC_TOP_N,
    ) -> None:
        """로컬 모델 실행기와 프롬프트 관리자 저장.

        prompt_manager를 생략하면 Runner에 연결된 관리자 사용.
        """
        self._runner = local_llm_runner
        self._prompts = prompt_manager
        self._chooser = dynamic_prompt_chooser
        self._dynamic_top_n = dynamic_top_n

    def generate(
        self,
        question: str,
        memo: str,
        run_id: int | None = None,
        chat_id: int | None = None,
    ) -> Iterator[str]:
        """최종 답변을 생성하며 받은 토큰을 순서대로 내보내는 반복자 반환.

        생성은 별도 스레드에서 바로 시작. 호출자는 next()로 토큰을 하나씩 꺼냄.
        중지(stop(run_id))되면 그때까지의 토큰만 내보내고 조용히 끝남.
        생성 실패는 반복 도중 원인별 PipelineError 또는 원래 요청 예외로 전달.
        이전 사용자 대화는 Runner가 run_id에 고정한 채팅 경계로 자동 주입한다.
        """
        # 1. 입력값 확인과 모델 입력 구성. 질문 원문은 로컬에서만 쓰므로 그대로 사용
        if not isinstance(question, str) or not question.strip():
            raise ValueError("질문이 비어 있습니다")
        if not isinstance(memo, str):
            raise TypeError("memo는 문자열이어야 합니다")
        if self._runner is None:
            raise PipelineError(ErrorCode.CONFIGURATION_ERROR, ErrorStage.ANSWER)
        answer_input = (
            f"[Question]\n{question.strip()}\n\n[Memo]\n{memo.strip() or 'None'}"
        )
        high_risk_length = _is_oversized_or_repetitive(question, memo)
        options: dict[str, str] = {}
        if self._chooser is not None:
            system_prompt, options["prompt_version"] = self._chooser.build_prompt(
                PromptIdx.ANSWER, answer_input, self._dynamic_top_n, run_id=run_id
            )
        else:
            system_prompt = self._system_prompt()

        # 2. 작업 스레드가 받은 토큰을 큐에 넣고, 끝나면 None과 실패 정보를 넣음
        tokens: Queue[str | None] = Queue()
        failure: list[BaseException] = []
        runner = self._runner

        def work() -> None:
            san = _LineMathSanitizer()
            emitted = False

            def emit_sanitized(raw_chunk: str) -> None:
                nonlocal emitted
                cleaned = san.feed(raw_chunk)
                if cleaned:
                    emitted = True
                    tokens.put(cleaned)

            def has_emitted_output() -> bool:
                return emitted

            def on_tok(chunk: str) -> None:
                emit_sanitized(chunk)

            try:
                if high_risk_length:
                    budget_prompt = system_prompt + _COMPACT_BUDGET_SUFFIX
                    text, ok, _, _, reason = runner.manual_request(
                        answer_input,
                        budget_prompt,
                        run_id=run_id,
                        on_token=None,
                        stage=ErrorStage.ANSWER,
                        max_attempts=1,
                        **options,
                    )
                    if reason == "stopped":
                        return
                    if not ok and reason == "length_failed":
                        recovery_prompt = system_prompt + _STRICT_RECOVERY_SUFFIX
                        text, ok, _, _, reason = runner.manual_request(
                            answer_input,
                            recovery_prompt,
                            run_id=run_id,
                            on_token=None,
                            stage=ErrorStage.ANSWER,
                            max_attempts=1,
                            **options,
                        )
                        if reason == "stopped":
                            return
                    if not ok or not text.strip():
                        failure.append(model_failure(reason, ErrorStage.ANSWER))
                        return
                    sanitized = sanitize_math_text(text)
                    if sanitized:
                        tokens.put(sanitized)
                    return

                text, ok, _, _, reason = runner.manual_request(
                    answer_input,
                    system_prompt,
                    run_id=run_id,
                    on_token=on_tok,
                    stage=ErrorStage.ANSWER,
                    has_emitted=has_emitted_output,
                    on_retry=san.reset,
                    **options,
                )
                if reason == "stopped":
                    return  # 중지는 Main이 처리. 부분 답변은 이미 내보낸 토큰으로 보존
                if not ok or not text.strip():
                    failure.append(model_failure(reason, ErrorStage.ANSWER))
            except BaseException as exc:  # 스레드 밖의 호출자에게 그대로 전달
                failure.append(exc)
            finally:
                try:
                    if not high_risk_length:
                        tail = san.flush()
                        if tail:
                            tokens.put(tail)
                finally:
                    tokens.put(None)

        Thread(target=work, daemon=True).start()
        return self._stream(tokens, failure)

    @staticmethod
    def _stream(
        tokens: Queue[str | None], failure: list[BaseException]
    ) -> Iterator[str]:
        """큐의 토큰을 순서대로 내보내고, 끝난 뒤 실패가 있으면 예외 발생."""
        while (token := tokens.get()) is not None:
            if token:
                yield token
        if failure:
            raise failure[0]

    def notify_limited(self, end_reason: EndReason | str) -> str | None:
        """종료 사유별 제한 안내 문구 반환. 정상 종료(info_enough)는 None.

        Main은 이 문구를 SSE done 이벤트의 limited 필드로 화면에 전달.
        """
        return LIMITED_MESSAGES[EndReason(end_reason)]

    def _system_prompt(self) -> str:
        """ANSWER 시스템 프롬프트 조회."""
        prompts = self._prompts or getattr(self._runner, "prompt_manager", None)
        if prompts is None:
            raise PipelineError(ErrorCode.CONFIGURATION_ERROR, ErrorStage.ANSWER)
        return prompts.get_prompt(PromptIdx.ANSWER)
