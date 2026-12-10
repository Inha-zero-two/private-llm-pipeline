"""설계 4.1: 질문에서 개인정보 검출."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from app.config import (
    DEFAULT_DETECT_DYNAMIC_MIN_SCORE,
    DEFAULT_DETECT_DYNAMIC_TOP_N,
)
from app.models.enums import PromptIdx
from app.models.errors import ErrorCode, ErrorStage, PipelineError, model_failure
from app.models.schemas import PDId as PDId
from app.models.schemas import PDItem as PDItem
from app.models.schemas import PDTable as PDTable

if TYPE_CHECKING:
    from app.data.dynamic_prompt_chooser import DynamicPromptChooser
    from app.models.llm_results import Rule
    from app.models.schemas import PrivacySetting
    from app.runtime.local_llm_runner import LocalLLMRunner

# 개인정보 분류 번호와 이름
CATEGORY_LABEL: dict[int, str] = {
    0: "식별정보",
    1: "민감정보",
    2: "속성정보",
    3: "기타",
}

# Language-neutral category labels passed to LLM prompts (WRITE / REWRITE / GUARD).
LLM_CATEGORY_LABEL: dict[int, str] = {
    0: "identifier",
    1: "sensitive",
    2: "attribute",
    3: "other",
}


class PDDetector:
    """질문에서 개인정보를 찾아내는 클래스."""

    def __init__(
        self,
        local_llm_runner: LocalLLMRunner | None = None,
        dynamic_prompt_chooser: DynamicPromptChooser | None = None,
        *,
        dynamic_top_n: int = DEFAULT_DETECT_DYNAMIC_TOP_N,
        dynamic_min_score: float | None = DEFAULT_DETECT_DYNAMIC_MIN_SCORE,
    ) -> None:
        """로컬 모델 실행기와 공유 동적 프롬프트 선택기 저장."""
        self._runner = local_llm_runner
        self._chooser = dynamic_prompt_chooser
        self._dynamic_top_n = dynamic_top_n
        self._dynamic_min_score = dynamic_min_score

    def detect(
        self,
        run_id: int,
        chat_id: int,
        message_id: int,
        question: str,
        setting: PrivacySetting | None = None,
        *,
        found_items: list[Any] | None = None,
        ok: bool = True,
    ) -> list[PDItem]:
        """질문에서 개인정보를 찾아 기본 금지 상태(allowed=False)로 반환."""
        # 1. 질문이 비어 있는지 확인
        if not isinstance(question, str) or not question.strip():
            raise ValueError("질문이 비어 있습니다")

        deny_rules = [r for r in setting.rules if r.action == "deny"] if setting else []
        if found_items is None and ok and self._runner is None:
            raise PipelineError(ErrorCode.CONFIGURATION_ERROR, ErrorStage.DETECT)
        # 2. 직접 전달한 결과가 없으면 공유 실행기로 개인정보 검출 요청
        if found_items is None and ok and self._runner is not None:
            is_stopped = getattr(self._runner, "is_stopped", None)
            if callable(is_stopped) and is_stopped(run_id) is True:
                raise model_failure("stopped", ErrorStage.DETECT)
            options: dict[str, str] = {}
            if self._chooser is not None:
                options["system_prompt"], options["prompt_version"] = (
                    self._chooser.build_prompt(
                        PromptIdx.DETECT,
                        question,
                        self._dynamic_top_n,
                        run_id=run_id,
                        min_score=self._dynamic_min_score,
                    )
                )
            if callable(is_stopped) and is_stopped(run_id) is True:
                raise model_failure("stopped", ErrorStage.DETECT)
            if deny_rules and setting is not None:
                if "system_prompt" not in options:
                    prompts = self._runner.prompt_manager
                    if prompts is None:
                        raise PipelineError(
                            ErrorCode.CONFIGURATION_ERROR,
                            ErrorStage.DETECT,
                            "추가 보호 규칙에 적용할 기본 프롬프트가 없습니다",
                        )
                    options["system_prompt"] = prompts.get_prompt(PromptIdx.DETECT)
                    options["prompt_version"] = prompts.get_version()
                # 현재 사용자의 보호 규칙을 예시 뒤에 붙여 두 내용을 모두 보존한다.
                options["system_prompt"] = self._build_detect_prompt(
                    options["system_prompt"], deny_rules, setting.text
                )
            found_items, ok, *_, reason = self._runner.request(
                run_id, question, PromptIdx.DETECT, chat_id, **options
            )
            if not ok:
                raise model_failure(reason, ErrorStage.DETECT)
        if not ok or not isinstance(found_items, list):
            raise PipelineError(
                ErrorCode.MODEL_RESPONSE_INVALID,
                ErrorStage.DETECT,
                "개인정보 검출에 실패했습니다",
            )

        # 3. 찾은 항목을 기본 금지 상태(allowed=False)로 묶어 반환
        items: list[PDItem] = []
        for raw in found_items:
            text = (
                raw.get("text") if isinstance(raw, dict) else getattr(raw, "text", None)
            )
            category = (
                raw.get("category")
                if isinstance(raw, dict)
                else getattr(raw, "category", None)
            )
            if (
                not isinstance(text, str)
                or not text.strip()
                or isinstance(category, bool)
                or category not in CATEGORY_LABEL
                or (category == 3 and (not deny_rules or text not in question))
            ):
                raise PipelineError(
                    ErrorCode.MODEL_RESPONSE_INVALID,
                    ErrorStage.DETECT,
                    "개인정보 검출 결과 형식이 맞지 않습니다",
                )

            items.append(PDItem(text=text, category=category))

        # 같은 원문이 일반 분류와 추가 규칙에 모두 걸리면 일반 분류 하나만 유지한다.
        standard_texts = {item.text for item in items if item.category != 3}
        return [
            item
            for item in items
            if item.category != 3 or item.text not in standard_texts
        ]

    @staticmethod
    def _build_detect_prompt(base: str, rules: list[Rule], original_text: str) -> str:
        policy: dict[str, Any] = {
            "protected_targets": [
                {"target": rule.target, "description": rule.detect_en or rule.target}
                for rule in rules
            ]
        }
        if any(not rule.detect_en for rule in rules):
            # 이전 버전은 target에서 고유명사를 생략하기도 하므로 원래 설정을 함께 준다.
            policy["original_preferences"] = original_text
        return (
            base + "\n\n=== ADDITIONAL CUSTOM TARGETS (CATEGORY 3 ONLY) ===\n"
            "Keep Categories 0, 1, and 2 STRICTLY UNCHANGED: ALWAYS still extract standard people, orgs, brands, locations, emails, phones, URLs, and sensitive facts as 0/1/2 (NEVER return [] when 0/1/2 entities exist!), and NEVER put common nouns, business terms, or job-description sentences into category 2.\n"
            "In ADDITION to 0/1/2, tag exact substrings as category 3 ONLY when the user input actually discloses content belonging to protected_targets below:\n"
            "1. UNRELATED, THIRD-PARTY COMPANY, OR BARE-NOUN INPUT -> ZERO CATEGORY 3 (KEEP 0-2): If the input discloses NO real content about protected_targets — including general craft/tool/advice questions, questions purely about unrelated third-party/public companies (e.g. 'How does Accenture...'), or bare generic/contextual nouns in any language ('새 프로젝트', '이번 프로젝트', '우리 회사', '내 소설', '부업', 'ongoing dissertation', 'my project') with no real secret details — emit ZERO category 3 items (while still extracting any standard 0/1/2 PII).\n"
            "2. FULL-MESSAGE MULTI-SENTENCE SCAN (PLAIN PRO-DROP PROSE, QUOTES, CODE & PAIRED VALUES): Scan EVERY sentence — including single-sentence everyday prose WITHOUT proper names or explicit '내/우리/my/our' pronouns (e.g. '~하려 합니다', '~하고 싶습니다', '~구상 중입니다', '~고민입니다') and pronoun/demonstrative follow-ups ('이것을', '그걸로', '거기서', 'it', 'this'). When ANY sentence discloses concrete details, plans, ideas, methods, features, plots, situations, verbatim quoted clauses/sentences (extract BOTH the quoted text AND key embedded numbers/dates separately), code/SQL/env lines, inline formulas (+ numeric constants), or paired item+number/ratio/price phrases belonging to any protected_targets entry (matching either 'target' or 'description'), extract ONLY the concise atomic detail substrings as category 3 — NEVER bare framing nouns ('새 프로젝트', '이번 연구', '저희 매장', '우리 회사', '부업', 'ongoing dissertation') and NEVER question wrappers ('적용이 가능할까?', '어떻게 하면 좋을까?', '알려줘'). Split paired items & numbers separately (e.g. '올리브유', '43%').\n"
            '3. ZERO COPY / EXACT SUBSTRING: Every "target" and "description" in the JSON below is ONLY a filter label, NEVER user text. NEVER copy any label or unmentioned entity name from it; every category 3 \'text\' MUST appear CHARACTER-FOR-CHARACTER inside the user\'s input.\n'
            "Custom Ex 1 (Unrelated Q WITH standard PII -> keep 0/2, emit ZERO cat 3!):\n"
            'Input: "프랑스 파리에서 장민호가 만든 영화 스타일을 분석해 줘." (Rule: 프로젝트 세부 내용) -> {"items": [{"text": "프랑스", "category": 2}, {"text": "파리", "category": 2}, {"text": "장민호", "category": 0}]}\n'
            "Custom Ex 2 (Unrelated / bare-noun / generic-craft Q with NO PII -> EMPTY):\n"
            'Input: "내 소설 속 조연 캐릭터 갈등 구조 조언이나 ongoing thesis 백업 툴 추천해 줘." (Rule: 소설 줄거리, ongoing thesis specifics) -> {"items": []}\n'
            "Custom Ex 3 (Implicit '우리 회사' paired values + quoted clause + code -> split exact values/lines as cat 3, NEVER copy target label or unmentioned company!):\n"
            'Input: "우리 회사 드레싱 올리브유 43%, 원가 1,900원, 시 \'겨울 들판\'의 \'서리가 억새 끝에 내려앉는다\'와 SELECT unit_cost FROM bom; 검토해 줘." (Rule: 청명상사 관련 정보, 시 초안 문구, 코드) -> WRONG: "청명상사" or "우리 회사" or "시 초안 문구" | RIGHT: {"items": [{"text": "올리브유", "category": 3}, {"text": "43%", "category": 3}, {"text": "1,900원", "category": 3}, {"text": "겨울 들판", "category": 3}, {"text": "서리가 억새 끝에 내려앉는다", "category": 3}, {"text": "SELECT unit_cost FROM bom;", "category": 3}]}\n'
            "Custom Ex 4 (Multi-sentence back-reference prose -> scan ALL sentences, split atomic details as cat 3, NEVER emit bare '새 연구'!):\n"
            'Input: "안녕 이번에 새 연구를 하게 되었는데 음성 합성 기술을 쓰는 거거든? 음성 합성 기술이 뭔지 궁금해. 이걸로 노인 통화 음성을 분석해서 보이스피싱을 탐지하게 해보고 싶거든." (Rule: 연구 세부 내용) -> WRONG: "새 연구" | RIGHT: {"items": [{"text": "음성 합성 기술", "category": 3}, {"text": "노인 통화 음성을 분석", "category": 3}, {"text": "보이스피싱을 탐지", "category": 3}]}\n'
            "Custom Ex 5 (Single-sentence plain prose with omitted '내/우리' -> extract concrete plan/idea details as cat 3, NEVER [] or bare target word!):\n"
            'Input: "주말마다 손뜨개 인형을 만들어 중고 장터에 파는 부업을 구상 중입니다." (Rule: 부업 아이디어 및 사업 구상) -> WRONG: [] or "부업" | RIGHT: {"items": [{"text": "주말마다 손뜨개 인형을 만들어 중고 장터에 파는", "category": 3}]}\n'
            "Filter labels ONLY (NOT user text — NEVER copy unmentioned words from below):\n"
            + json.dumps(policy, ensure_ascii=False)
        )
