"""설계 3.3: 도움 요청문의 비허용 개인정보 누출 검사."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from app.config import DEFAULT_DYNAMIC_TOP_N
from app.models.enums import PromptIdx
from app.models.errors import ErrorCode, ErrorStage, PipelineError, model_failure
from app.models.llm_results import GuardResult
from app.privacy.pd_detector import PDItem

if TYPE_CHECKING:
    from app.data.dynamic_prompt_chooser import DynamicPromptChooser
    from app.runtime.local_llm_runner import LocalLLMRunner

CHUNK_SIZE = 8
_CJK_RE = re.compile(r"[\uAC00-\uD7A3\u3130-\u318F\u4E00-\u9FFF\u3040-\u30FF]")
_HANGUL_2_RE = re.compile(r"^[\uAC00-\uD7A3]{2}$")
_PERSON_PARTICLE_RE = r"(?:에게|한테|씨)(?![\uAC00-\uD7A3])"
_DIGIT_SEPARATOR_ONLY_RE = re.compile(r"^[\d\s\-().+]+$")


def _deterministic_match(
    value: str, request_text: str, category: int | None = None
) -> bool:
    """결정론적 원문 부분·경계 일치 여부 검사. 오탐 방지를 위해 보수적 기준만 허용."""
    v = value.strip()
    if not v:
        return False
    if _CJK_RE.search(v):
        if len(v) < 2:
            return False
        if len(v) == 2 and _HANGUL_2_RE.match(v):
            if category == 0:
                return bool(
                    re.search(
                        r"(?<![\uAC00-\uD7A3])" + re.escape(v) + _PERSON_PARTICLE_RE,
                        request_text,
                    )
                )
            return bool(
                re.search(
                    r"(?<![\uAC00-\uD7A3])" + re.escape(v),
                    request_text,
                    re.IGNORECASE,
                )
            )
        return v.casefold() in request_text.casefold()
    if len(v) >= 4:
        pre = r"(?<![A-Za-z0-9])" if v[0].isalnum() else ""
        suf = r"(?![A-Za-z0-9])" if v[-1].isalnum() else ""
        if re.search(pre + re.escape(v) + suf, request_text, re.IGNORECASE):
            return True
        if _DIGIT_SEPARATOR_ONLY_RE.match(v):
            digits = re.sub(r"\D", "", v)
            if len(digits) >= 7:
                digit_pattern = (
                    r"(?<![A-Za-z0-9])"
                    + r"[\s\-().]*".join(digits)
                    + r"(?![A-Za-z0-9])"
                )
                if re.search(digit_pattern, request_text):
                    return True
        return False
    if 2 <= len(v) <= 3 and (
        any(c.isdigit() for c in v) or (v.isalpha() and v.isupper())
    ):
        return bool(
            re.search(
                r"(?<![A-Za-z0-9_])" + re.escape(v) + r"(?![A-Za-z0-9_])",
                request_text,
            )
        )
    return False


class LeakGuard:
    """요청문에 허용되지 않은 개인정보가 드러났는지 로컬 모델로 판단하는 클래스.

    통과(passed=True)한 요청문만 Main이 FrontierClient로 보냄.
    """

    def __init__(
        self,
        local_llm_runner: LocalLLMRunner | None = None,
        dynamic_prompt_chooser: DynamicPromptChooser | None = None,
        *,
        dynamic_top_n: int = DEFAULT_DYNAMIC_TOP_N,
    ) -> None:
        """로컬 모델 실행기와 공유 동적 프롬프트 선택기 저장."""
        self._runner = local_llm_runner
        self._chooser = dynamic_prompt_chooser
        self._dynamic_top_n = dynamic_top_n

    def detect(
        self,
        run_id: int,
        request_text: str,
        pd_table: list[Any],
        chat_id: int | None = None,
    ) -> GuardResult:
        """요청문에 금지 개인정보가 드러났는지 검사.

        검사 대상(비허용 항목)이 없으면 모델 없이 통과.
        결정론적 일치 항목은 즉시 적발해 제외하고 나머지 항목만 청크 단위로 모델 검사.
        모델 실패·형식 오류·중지는 passed=False, hits=[] (무엇을 고칠지 모름).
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
        remaining_items: list[PDItem] = []
        for item in target_items:
            if _deterministic_match(item.text, request_text, category=item.category):
                if item.pd_id is None:
                    raise PipelineError(
                        ErrorCode.MODEL_RESPONSE_INVALID, ErrorStage.GUARD
                    )
                hit_id_set.add(item.pd_id)
            else:
                remaining_items.append(item)

        # 4. 남은 항목을 CHUNK_SIZE(8)개씩 분할해 번호 목록 + 요청문으로 모델 호출
        for start in range(0, len(remaining_items), CHUNK_SIZE):
            chunk = remaining_items[start : start + CHUNK_SIZE]
            guard_input = self.build_guard_input(request_text, chunk)
            options: dict[str, str] = {}
            if self._chooser is not None:
                options["system_prompt"], options["prompt_version"] = (
                    self._chooser.build_prompt(
                        PromptIdx.GUARD, guard_input, self._dynamic_top_n, run_id=run_id
                    )
                )
            hit_idx, ok, *_, reason = self._runner.request(
                run_id, guard_input, PromptIdx.GUARD, chat_id, **options
            )
            if not ok:
                raise model_failure(reason, ErrorStage.GUARD)
            if not isinstance(hit_idx, list):
                raise PipelineError(ErrorCode.MODEL_RESPONSE_INVALID, ErrorStage.GUARD)
            chunk_result = self.to_guard_result(hit_idx, chunk)
            hit_id_set.update(chunk_result.hits)

        ordered_hits: list[int] = []
        for item in target_items:
            if (
                item.pd_id is not None
                and item.pd_id in hit_id_set
                and item.pd_id not in ordered_hits
            ):
                ordered_hits.append(item.pd_id)

        if ordered_hits:
            return GuardResult(passed=False, hits=ordered_hits)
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
        self, hit_idx: list[int], target_items: list[PDItem]
    ) -> GuardResult:
        """모델이 돌려준 번호를 PDId로 바꿈. hits가 비었을 때만 통과.

        설계 보완: 번호를 돌려줬는데 모두 범위 밖이거나 ID가 없는 항목이면
        누출 여부를 확신할 수 없으므로 통과시키지 않고 형식 실패와 같이 처리.
        """
        hits: list[int] = []
        if any(
            type(idx) is not int or not 0 <= idx < len(target_items) for idx in hit_idx
        ):
            raise PipelineError(ErrorCode.MODEL_RESPONSE_INVALID, ErrorStage.GUARD)
        flagged = False  # 모델이 무언가 걸렸다고 답했는지
        for idx in hit_idx:
            if isinstance(idx, bool) or not isinstance(idx, int):
                continue
            flagged = True
            if 0 <= idx < len(target_items):
                pd_id = target_items[idx].pd_id
                if pd_id is None:
                    # 걸린 항목을 ID로 가리킬 수 없으면 고칠 수 없으므로 실패
                    raise PipelineError(
                        ErrorCode.MODEL_RESPONSE_INVALID, ErrorStage.GUARD
                    )
                if pd_id not in hits:
                    hits.append(pd_id)

        if hits:
            return GuardResult(passed=False, hits=hits)
        if flagged:
            # 번호는 돌려줬지만 쓸 수 있는 번호가 없음 → 통과시키지 않음
            raise PipelineError(ErrorCode.MODEL_RESPONSE_INVALID, ErrorStage.GUARD)
        return GuardResult(passed=True, hits=[])
