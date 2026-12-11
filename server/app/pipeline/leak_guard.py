"""설계 3.3: 도움 요청문의 비허용 개인정보 누출 검사."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from app.models.enums import PromptIdx
from app.models.errors import ErrorCode, ErrorStage, PipelineError, model_failure
from app.models.llm_results import GuardOutput, GuardResult
from app.privacy.pd_detector import PDItem

if TYPE_CHECKING:
    from app.runtime.local_llm_runner import LocalLLMRunner

_CJK_RE = re.compile(r"[\uAC00-\uD7A3\u3130-\u318F\u4E00-\u9FFF\u3040-\u30FF]")
_HANGUL_2_RE = re.compile(r"^[\uAC00-\uD7A3]{2}$")
_PERSON_PARTICLE_RE = r"(?:에게|한테|씨)(?![\uAC00-\uD7A3])"
_DIGIT_SEPARATOR_ONLY_RE = re.compile(r"^[\d\s\-().+]+$")


def _deterministic_find(
    value: str, request_text: str, category: int | None = None
) -> str | None:
    """결정론적 원문 부분·경계 일치 구간을 찾는다. 오탐 방지를 위해 보수적 기준만 허용."""
    v = value.strip()
    if not v:
        return None
    if _CJK_RE.search(v):
        if len(v) < 2:
            return None
        if len(v) == 2 and _HANGUL_2_RE.match(v):
            if category == 0:
                m = re.search(
                    r"(?<![\uAC00-\uD7A3])" + re.escape(v) + _PERSON_PARTICLE_RE,
                    request_text,
                )
                return request_text[m.start() : m.start() + len(v)] if m else None
            m = re.search(
                r"(?<![\uAC00-\uD7A3])" + re.escape(v),
                request_text,
                re.IGNORECASE,
            )
            return m.group(0) if m else None
        if v.casefold() in request_text.casefold():
            m = re.search(re.escape(v), request_text, re.IGNORECASE)
            return m.group(0) if m else v
        return None
    if len(v) >= 4:
        pre = r"(?<![A-Za-z0-9])" if v[0].isalnum() else ""
        suf = r"(?![A-Za-z0-9])" if v[-1].isalnum() else ""
        m = re.search(pre + re.escape(v) + suf, request_text, re.IGNORECASE)
        if m:
            return m.group(0)
        if _DIGIT_SEPARATOR_ONLY_RE.match(v):
            digits = re.sub(r"\D", "", v)
            if len(digits) >= 7:
                digit_pattern = (
                    r"(?<![A-Za-z0-9])"
                    + r"[\s\-().]*".join(digits)
                    + r"(?![A-Za-z0-9])"
                )
                m_digits = re.search(digit_pattern, request_text)
                if m_digits:
                    return m_digits.group(0)
        return None
    if 2 <= len(v) <= 3 and (
        any(c.isdigit() for c in v) or (v.isalpha() and v.isupper())
    ):
        m = re.search(
            r"(?<![A-Za-z0-9_])" + re.escape(v) + r"(?![A-Za-z0-9_])",
            request_text,
        )
        return m.group(0) if m else None
    return None


def _deterministic_match(
    value: str, request_text: str, category: int | None = None
) -> bool:
    """결정론적 원문 부분·경계 일치 여부 검사. 오탐 방지를 위해 보수적 기준만 허용."""
    return _deterministic_find(value, request_text, category=category) is not None


def _ground_quote(raw_quote: str, request_text: str) -> str | None:
    """GUARD가 check에 적은 인용구가 request_text에 실제로 존재하는지 검증·정규화한다."""
    strip_chars = " \t\r\n\"'`\u2018\u2019\u201c\u201d<>"
    q = raw_quote.strip(strip_chars)
    if len(q) < 2:
        return None

    for cand in (q, q.rstrip(".,;:").strip()):
        if len(cand) >= 2:
            m = re.search(re.escape(cand), request_text, re.IGNORECASE)
            if m:
                return m.group(0)

    raw_parts = re.split(r"\s*(?:\.\.\.|…|/|;|,\s+)\s*", q)
    parts = [p.strip(strip_chars + ".,;:") for p in raw_parts]
    parts = [p for p in parts if len(p) >= 2]
    if len(parts) >= 2:
        spans = [
            m
            for p in parts
            if (m := re.search(re.escape(p), request_text, re.IGNORECASE)) is not None
        ]
        if len(spans) >= 2:
            spans.sort(key=lambda s: (s.start(), s.end()))
            if spans[-1].end() - spans[0].start() <= 60:
                return request_text[spans[0].start() : spans[-1].end()]
            return "; ".join(s.group(0) for s in spans)

    raw_tokens = re.findall(r"[A-Za-z0-9\uAC00-\uD7A3\u4E00-\u9FFF\u3040-\u30FF]+", q)
    tokens = [t for t in raw_tokens if len(t) >= 2 or t.isupper() or t.isdigit()]
    if len(tokens) >= 2:
        for k in range(len(tokens), 1, -1):
            for start in range(len(tokens) - k + 1):
                window = tokens[start : start + k]
                pattern = r"[^\n]{0,12}?".join(re.escape(t) for t in window)
                m = re.search(pattern, request_text, re.IGNORECASE)
                if m and len(m.group(0)) <= sum(len(t) for t in window) + 25:
                    return m.group(0)
    return None


def _extract_check_quotes(
    raw_check: str | list[str] | None, request_text: str
) -> dict[int, str]:
    """GUARD의 check 필드에서 항목 번호별 실제 누출 구절을 뽑아 request_text 근거만 남긴다."""
    if not raw_check or not request_text:
        return {}
    if isinstance(raw_check, list):
        text = " | ".join(item for item in raw_check if isinstance(item, str))
    else:
        text = raw_check
    if not text.strip():
        return {}

    quotes: dict[int, str] = {}
    matches = list(re.finditer(r"(?:^|\||\n)\s*(\d+)\s*:\s*([+-])", text))
    for i, m in enumerate(matches):
        idx_str, sign = m.group(1), m.group(2)
        if sign != "+":
            continue
        next_start = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        body = text[m.end() : next_start].strip()
        grounded = _ground_quote(body, request_text)
        if grounded:
            quotes.setdefault(int(idx_str), grounded)
    return quotes


class LeakGuard:
    """요청문에 허용되지 않은 개인정보가 드러났는지 로컬 모델로 판단하는 클래스.

    통과(passed=True)한 요청문만 Main이 FrontierClient로 보냄.
    """

    def __init__(self, local_llm_runner: LocalLLMRunner | None = None) -> None:
        """로컬 모델 실행기 저장."""
        self._runner = local_llm_runner

    def detect(
        self,
        run_id: int,
        request_text: str,
        pd_table: list[Any],
        chat_id: int | None = None,
    ) -> GuardResult:
        """요청문에 금지 개인정보가 드러났는지 검사.

        검사 대상(비허용 항목)이 없으면 모델 없이 통과.
        코드 기반 원문 일치로 먼저 적발한 항목은 빼고 남은 항목 전체를 한 번에 모델 검사.
        형식 오류·출력 한도·잘못된 번호는 passed=False, hits=[] (설계서 3.3).
        중지·연결·시간 초과·입력 한도·설정 오류는 예외로 전달.
        """
        # 1. 입력값 확인
        if not isinstance(request_text, str) or not request_text.strip():
            raise ValueError("검사할 요청문이 비어 있습니다")
        if not isinstance(pd_table, list):
            raise TypeError("pd_table은 목록이어야 합니다")
        try:
            items = [PDItem.model_validate(item) for item in pd_table]
        except ValueError as exc:
            raise RuntimeError("개인정보 테이블 형식이 맞지 않습니다") from exc

        # 2. 허용되지 않은 항목만 검사 대상.
        target_items = [item for item in items if not item.allowed]
        if not target_items:
            return GuardResult(passed=True, hits=[])

        if self._runner is None:
            raise PipelineError(ErrorCode.CONFIGURATION_ERROR, ErrorStage.GUARD)

        # 3. 결정론적 원문 일치 사전 검사 (이미 맞춘 항목은 LLM 프롬프트에서 제외)
        hit_id_set: set[int] = set()
        quotes_by_id: dict[int, str] = {}
        remaining_items: list[PDItem] = []
        for item in target_items:
            matched_span = _deterministic_find(
                item.text, request_text, category=item.category
            )
            if matched_span is not None:
                if item.pd_id is None:
                    return GuardResult(passed=False, hits=[])
                hit_id_set.add(item.pd_id)
                quotes_by_id.setdefault(item.pd_id, matched_span)
            else:
                remaining_items.append(item)

        # 4. 남은 항목 전체에 0부터 번호 목록 + 요청문으로 모델 1회 호출
        if remaining_items:
            guard_input = self.build_guard_input(request_text, remaining_items)
            raw_guard, ok, *_, reason = self._runner.request(
                run_id, guard_input, PromptIdx.GUARD, chat_id
            )
            if not ok:
                if reason in ("parse_failed", "length_failed"):
                    return GuardResult(passed=False, hits=[])
                raise model_failure(reason, ErrorStage.GUARD)
            if isinstance(raw_guard, GuardOutput):
                hit_idx = raw_guard.hits
                raw_check = raw_guard.check
            elif isinstance(raw_guard, list):
                hit_idx = raw_guard
                raw_check = None
            else:
                return GuardResult(passed=False, hits=[])
            llm_result = self.to_guard_result(
                hit_idx,
                remaining_items,
                raw_check=raw_check,
                request_text=request_text,
            )
            if not llm_result.passed and not llm_result.hits:
                # 모델 형식이 깨지면 앞선 코드 일치 결과만으로 넘기지 않고 실패 처리
                return GuardResult(passed=False, hits=[])
            hit_id_set.update(llm_result.hits)
            for pid, quote in llm_result.quotes.items():
                quotes_by_id.setdefault(pid, quote)

        ordered_hits: list[int] = []
        for item in target_items:
            if (
                item.pd_id is not None
                and item.pd_id in hit_id_set
                and item.pd_id not in ordered_hits
            ):
                ordered_hits.append(item.pd_id)

        if ordered_hits:
            return GuardResult(
                passed=False,
                hits=ordered_hits,
                quotes={
                    pid: quotes_by_id[pid]
                    for pid in ordered_hits
                    if pid in quotes_by_id
                },
            )
        return GuardResult(passed=True, hits=[])

    def build_guard_input(self, request_text: str, target_items: list[PDItem]) -> str:
        """금지 항목에 0부터 번호만 붙여 목록을 만들고 요청문과 합침 ([<kind>] 충돌 제거)."""
        lines = [f"{idx}. {item.text}" for idx, item in enumerate(target_items)]
        return (
            "[Forbidden List]\n"
            + "\n".join(lines)
            + f"\n\n[Request]\n{request_text.strip()}"
        )

    def to_guard_result(
        self,
        hit_idx: list[int],
        target_items: list[PDItem],
        raw_check: str | list[str] | None = None,
        request_text: str = "",
    ) -> GuardResult:
        """모델이 돌려준 번호를 PDId로 바꿈. hits가 비었을 때만 통과.

        설계 3.3: 범위 밖 번호·잘못된 번호·ID 없는 항목이 있으면
        누출 여부를 확신할 수 없으므로 passed=False, hits=[]로 반환한다.
        """
        hits: list[int] = []
        quotes: dict[int, str] = {}
        if any(
            type(idx) is not int or not 0 <= idx < len(target_items) for idx in hit_idx
        ):
            return GuardResult(passed=False, hits=[])
        check_quotes = (
            _extract_check_quotes(raw_check, request_text)
            if raw_check and request_text
            else {}
        )
        flagged = False  # 모델이 무언가 걸렸다고 답했는지
        for idx in hit_idx:
            if isinstance(idx, bool) or not isinstance(idx, int):
                continue
            flagged = True
            if 0 <= idx < len(target_items):
                pd_id = target_items[idx].pd_id
                if pd_id is None:
                    # 걸린 항목을 ID로 가리킬 수 없으면 고칠 수 없으므로 실패
                    return GuardResult(passed=False, hits=[])
                if pd_id not in hits:
                    hits.append(pd_id)
                if idx in check_quotes:
                    quotes.setdefault(pd_id, check_quotes[idx])

        if hits:
            return GuardResult(passed=False, hits=hits, quotes=quotes)
        if flagged:
            # 번호는 돌려줬지만 쓸 수 있는 번호가 없음 → 통과시키지 않음
            return GuardResult(passed=False, hits=[])
        return GuardResult(passed=True, hits=[])
