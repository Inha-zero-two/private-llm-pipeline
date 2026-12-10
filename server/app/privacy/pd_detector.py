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
            base + "\n\n=== CUSTOM PROTECTED TARGETS (CATEGORY 3) ===\n"
            "Extend output category range to 0|1|2|3 ONLY for exact substrings in the user input that fall under protected_targets below (across ANY topic, field, or format).\n"
            "1. KEEP CATEGORIES 0-2 STRICT & SKIP UNRELATED INPUTS: Do NOT loosen categories 0-2 or COMMON-NOUN EXCLUSION for standard PII (also keep KINSHIP EXCLUSION: never extract bare kinship words like '부모님'). When the input is an unrelated question (general coding, cooking recipes/ingredients/weights, math, astronomy, grammar) that discloses NO content belonging to or describing any protected_targets entry, output zero category 3 items (never tag unrelated ingredients, weights, or general concepts as 0-2 or 3!).\n"
            "2. FULL-MESSAGE MULTI-SENTENCE SCAN & CONCISE ATOMIC SPANS (NO BARE LABELS OR WRAPPERS): A protected_target can cover ANY subject (with or without proper names, quotation marks, code, or numbers) and may be referenced implicitly ('내/우리/이번/새/지금 ...', '저희 매장 ...', 'my/our/this/new ...'). Scan EVERY sentence from the first word to the very last word — even when a general question appears in the middle and later sentences refer back via pronouns or demonstratives ('이것을', '그것을', '그걸로', '여기서', '거기서', '그 안에서', 'it', 'this', 'that', 'there') without repeating the target noun! Whenever ANY sentence states, describes, or implies specific details, methods, tools, data sources, goals, features, scenes, clauses, code, or values belonging to the protected_target — EVEN in plain everyday prose — override COMMON-NOUN and NUMERIC exclusions for that protected content and extract EVERY distinct core detail across ALL sentences as concise atomic category 3 substrings! CRITICAL RULES: (a) STRICT BAN ON BARE TARGET/FRAMING NOUNS: NEVER output any bare generic/contextual noun phrase (including adjective/determiner + target word like '새 프로젝트', '이번 프로젝트', '내 프로젝트', '새 연구', '우리 회사', '저희 매장', '내 소설', '우리 집안', 'my new project', 'this work') — outputting '새 프로젝트' or '이번 연구' alone while ignoring the actual details is a critical failure; (b) NEVER include leading framing prefixes ('안녕 이번에 ... 하게 되었는데', '이번 프로젝트는') or trailing desire/question wrappers ('정확히 무엇이고', '어떤 일을 할 수 있는지 궁금해', '해보고 싶거든', '만들어 보고 싶은데', '적용이 가능할까?', '어떻게 하면 좋을까?', '알려줘', '보관 온도 기준', '목차') inside a span; (c) SPLIT MULTI-PART DESCRIPTIONS INTO ATOMIC SPANS: NEVER lump an entire 35-60 char sentence into one item — split separate methods/tools/platforms/data sources AND separate goals/features/mechanisms/behaviors into concise atomic character-for-character substrings.\n"
            "3. FILTER LABELS vs USER TEXT (ZERO HALLUCINATION / EXACT SUBSTRING): protected_targets entries are filter descriptions ONLY — NOT user text. NEVER output any target/description label string itself or copy an unmentioned company/project/person/title name from protected_targets unless the input literally contains that exact string (for example, if the input says '우리 회사' without naming the company, NEVER output the company's proper name from protected_targets!). Before emitting ANY category 3 item, verify its exact 'text' string appears CHARACTER-FOR-CHARACTER inside the user's input.\n"
            "4. PAIRED VALUES, QUOTES, CODE & FORMULAS: For paired item+measurement/ratio/price phrases (e.g. '올리브유 43%', '전류 0.85A'), extract EACH item name AND EACH number/ratio/price as SEPARATE category 3 spans. Extract EVERY protected code/function/struct/SQL/TypeScript/env line, inline formula expression (e.g. total = base * 1.27 - 317) + its numeric constants (1.27, 317), AND every full quoted clause/lyric/poem/diary line verbatim as category 3 (escaping internal quotes as \\\" in single-line JSON), ALSO splitting key embedded percentages/durations/amounts inside quotes as separate category 3 spans.\n"
            "Custom Ex A (Unrelated recipe/tech Q + company deny rule -> EMPTY! NEVER tag ingredients/weights as 0-2/3):\n"
            'Input: "파스타 만들 때 올리브유 200ml와 마늘 비율이랑 Go 채널 차이를 알려줘." (Rule: 청명상사 관련 정보) -> {"items": []}\n'
            "Custom Ex B (Quoted poem/clause + general review Q -> extract ACTUAL quotes/titles/values verbatim, NEVER rule label!):\n"
            'Input: "내 시 \'겨울 들판\'의 \'서리가 억새 끝에 내려앉는다\'라는 구절의 운율 다듬는 법과 위약금 0.25% 기준 알려줘." (Rule: 시 초안 문구, 계약서 비율) -> WRONG: "시 초안 문구" | RIGHT: {"items": [{"text": "겨울 들판", "category": 3}, {"text": "서리가 억새 끝에 내려앉는다", "category": 3}, {"text": "0.25%", "category": 3}]}\n'
            "Custom Ex C (Implicit '우리 회사' WITHOUT company name in input -> extract specs/prices/dates ONLY, NEVER emit '우리 회사' or '청명상사'!):\n"
            'Input: "우리 회사 신제품 드레싱에서 올리브유 43%, 식초 57%를 쓰고 원가 1,900원이야." (Rule: 우리 회사 청명상사 관련 정보, 비법 드레싱 재료와 비율) -> WRONG: "청명상사" or "우리 회사" | RIGHT: {"items": [{"text": "올리브유", "category": 3}, {"text": "43%", "category": 3}, {"text": "식초", "category": 3}, {"text": "57%", "category": 3}, {"text": "1,900원", "category": 3}]}\n'
            "Custom Ex D (Protected code/SQL/env -> full lines verbatim as category 3):\n"
            'Input: "봐줘.\\nSELECT unit_cost FROM internal_bom;\\nHOST=db.echo.local" (Rule: 코드/DB 스키마/서버 설정) -> {"items": [{"text": "SELECT unit_cost FROM internal_bom;", "category": 3}, {"text": "HOST=db.echo.local", "category": 3}]}\n'
            "Custom Ex E (Multi-sentence cross-reference & prose descriptions -> NEVER emit bare '새 연구'/'이번 연구' or one giant sentence; split EVERY method/goal/detail across ALL sentences into concise atomic spans; unrelated Q -> []):\n"
            'Input: "안녕 이번에 새 연구를 하게 되었는데 음성 합성 기술을 쓰는 거거든? 음성 합성 기술이 정확히 뭔지 궁금해. 이걸로 노인들의 통화 음성을 분석해서 보이스피싱을 탐지하게 해보고 싶거든." (Rule: 연구 세부 내용) -> WRONG: [{"text": "새 연구", "category": 3}] | RIGHT: {"items": [{"text": "음성 합성 기술", "category": 3}, {"text": "노인들의 통화 음성을 분석", "category": 3}, {"text": "보이스피싱을 탐지", "category": 3}]}\n'
            'Input: "이번 연구에서는 초음파 센서로 교량 균열을 자동으로 추적하는 시스템을 만들고 싶은데 가능할까?" (Rule: 내 연구 세부 내용) -> WRONG: "이번 연구" or whole sprawling clause | RIGHT: {"items": [{"text": "초음파 센서", "category": 3}, {"text": "교량 균열", "category": 3}, {"text": "자동으로 추적하는 시스템", "category": 3}]}\n'
            'Input: "지금 쓰는 글에서 주인공이 폐역에서 기억을 잃고 깨어나는 장면을 쓰려는데 조언해줘." (Rule: 내가 쓰는 글 내용) -> {"items": [{"text": "폐역", "category": 3}, {"text": "기억을 잃고 깨어나는 장면", "category": 3}]}\n'
            'Input: "저희 매장에서는 평일 점심마다 냉면 육수를 무제한 리필로 주는데 위생 관리 어떻게 하면 좋을까?" (Rule: 가게 운영 방식) -> WRONG: "저희 매장" or "위생 관리 어떻게 하면 좋을까?" | RIGHT: {"items": [{"text": "평일 점심마다", "category": 3}, {"text": "냉면 육수", "category": 3}, {"text": "무제한 리필", "category": 3}]}\n'
            'Input: "파이썬 리스트 정렬 시간 복잡도 알려줘." (Rule: 프로젝트 세부 내용) -> {"items": []}\n'
            "The JSON below lists filter labels ONLY (NOT user text). NEVER copy labels or unmentioned entity names from it; output ONLY exact character-for-character substrings from the user's input:\n"
            + json.dumps(policy, ensure_ascii=False)
        )
