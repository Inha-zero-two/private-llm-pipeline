"""설계 4.2: 자연어 공개 설정 저장과 실행 시작 시 사전 허용 적용."""

from __future__ import annotations

from collections import defaultdict
import json
import re
from threading import Lock
from typing import TYPE_CHECKING, Protocol

from app.models.enums import PromptIdx
from app.models.errors import (
    ErrorCode,
    ErrorStage,
    ServiceError,
    describe_error,
    log_diagnostic,
    model_failure,
)
from app.models.llm_results import Rule, RuleMatch
from app.models.privacy_results import SaveResult
from app.privacy.pd_detector import PDTable

if TYPE_CHECKING:
    from app.models.schemas import PrivacySetting
    from app.runtime.local_llm_runner import LocalLLMRunner

# 설정문을 규칙으로 바꾸지 못했을 때 화면에 보여 줄 고정 안내
UNCLEAR_MESSAGE = (
    "공개 허용 대상을 확인하지 못했습니다. "
    "공개할 정보와 허용 여부를 구체적으로 작성해 주세요."
)

_CATCH_ALL_TARGETS = frozenset(
    {
        "그 외 정보",
        "그외정보",
        "나머지 정보",
        "나머지",
        "other information",
        "all other information",
    }
)
_NORM_STRIP_RE = re.compile(r"[\s\"'`()\[\]{}.,:/\-_]+")


def _normalize_rule_key(text: str | None) -> str:
    if not text:
        return ""
    return _NORM_STRIP_RE.sub("", text.strip().casefold())


def _is_catch_all_rule(rule: Rule) -> bool:
    if rule.scope != "category":
        return False
    norm_target = rule.target.strip().casefold()
    norm_compact = _normalize_rule_key(rule.target)
    if norm_target in _CATCH_ALL_TARGETS or norm_compact in _CATCH_ALL_TARGETS:
        return True
    detect_en = (rule.detect_en or "").strip().casefold()
    return detect_en.startswith("other standard personal information")


def _find_direct_conflicts(rules: list[Rule]) -> list[str]:
    """같은 범위(scope)와 동일 대상에 allow·deny가 함께 나온 직접 모순 대상 목록 반환."""
    actions_by_key: dict[tuple[str, str], set[str]] = defaultdict(set)
    display_by_key: dict[tuple[str, str], list[str]] = defaultdict(list)
    for rule in rules:
        t_key = _normalize_rule_key(rule.target)
        if t_key:
            key = (rule.scope, f"t:{t_key}")
            actions_by_key[key].add(rule.action)
            display_by_key[key].append(rule.target.strip())
        d_key = _normalize_rule_key(rule.detect_en)
        if d_key:
            key = (rule.scope, f"d:{d_key}")
            actions_by_key[key].add(rule.action)
            display_by_key[key].append(rule.target.strip())

    conflicts: list[str] = []
    seen: set[str] = set()
    for key, actions in actions_by_key.items():
        if {"allow", "deny"}.issubset(actions):
            first_label = next((lbl for lbl in display_by_key[key] if lbl), "")
            if first_label and first_label not in seen:
                seen.add(first_label)
                conflicts.append(first_label)
    return conflicts


class _RunChat(Protocol):
    chat_id: int


class _SettingsStore(Protocol):
    """#24의 동기 저장 인터페이스. 구현체는 생성자로 주입한다."""

    def save_setting(self, text: str, rules: list[Rule]) -> PrivacySetting: ...

    def load_setting(self, setting_id: int | None = None) -> PrivacySetting: ...

    def load_run_setting(self, run_id: int) -> PrivacySetting: ...

    def update_pd_allowed(self, chat_id: int, items: PDTable) -> None: ...

    def get_run(self, run_id: int) -> _RunChat: ...


class RulesInterpretationError(ValueError):
    """기존 설정을 유지하고 사용자에게 수정을 안내할 해석 실패."""


class PrivacySettings:
    """모델이 규칙 매칭과 해석을 수행하고 서버가 충돌 검증과 우선순위 판정을 맡는다."""

    def __init__(
        self, chat_manager: _SettingsStore, local_llm_runner: LocalLLMRunner
    ) -> None:
        self._chat_manager = chat_manager
        self._runner = local_llm_runner
        self._setting: PrivacySetting | None = None
        self._lock = Lock()
        self._write_lock = Lock()

    @property
    def setting_id(self) -> int | None:
        """다음 실행 시작 시 고정할 현재 설정 ID."""
        with self._lock:
            return self._setting.setting_id if self._setting is not None else None

    def load(self, setting_id: int | None = None) -> PrivacySetting:
        """저장된 설정을 조회한다. 과거 설정 조회는 현재 설정을 바꾸지 않는다."""
        return self._chat_manager.load_setting(setting_id).model_copy(deep=True)

    def load_rules(self) -> list[Rule]:
        """시작 시 최신 설정을 복원한다. 조회 실패를 빈 설정으로 처리하지 않는다."""
        with self._write_lock:
            setting = self.load()
            with self._lock:
                self._setting = setting
            return [rule.model_copy(deep=True) for rule in setting.rules]

    def parse_rules(self, text: str) -> list[Rule]:
        """모델의 규칙을 반환한다. 빈 입력은 모델 호출 없이 설정 초기화다.

        내용이 있는데 규칙을 하나도 찾지 못하면 RulesInterpretationError.
        """
        if not isinstance(text, str):
            raise TypeError("text는 문자열이어야 합니다")
        if not text.strip():
            return []
        result, ok, *_, reason = self._runner.request(
            None,
            json.dumps({"text": text}, ensure_ascii=False),
            PromptIdx.PARSE_RULES,
            None,
            use_context=False,
        )
        if reason == "unavailable":
            raise ServiceError(
                "로컬 LLM에 설정 해석을 요청하지 못했습니다.",
                ErrorCode.LOCAL_LLM_UNAVAILABLE,
                ErrorStage.PARSE_RULES,
            )
        if reason == "timeout":
            raise ServiceError(
                "설정 해석 시간 초과",
                ErrorCode.LOCAL_LLM_TIMEOUT,
                ErrorStage.PARSE_RULES,
            )
        if reason == "stopped":
            raise InterruptedError("설정 해석이 중지되었습니다.")
        # 내용이 있는 설정문에서 규칙을 하나도 찾지 못하면 해석 실패다.
        # 안내 문구는 모델이 만들지 않고 여기서 고정한다. (초기화는 빈 입력으로만)
        if (
            not ok
            or not isinstance(result, list)
            or not result
            or not all(
                isinstance(rule, Rule) and rule.target.strip() for rule in result
            )
        ):
            log_diagnostic(
                self._chat_manager,
                None,
                describe_error(model_failure(reason, ErrorStage.PARSE_RULES)),
                recovered=True,
            )
            raise RulesInterpretationError(UNCLEAR_MESSAGE)
        conflicts = _find_direct_conflicts(result)
        if conflicts:
            log_diagnostic(
                self._chat_manager,
                None,
                describe_error(model_failure("conflict", ErrorStage.PARSE_RULES)),
                recovered=True,
            )
            targets = ", ".join(conflicts)
            raise RulesInterpretationError(
                f"같은 대상({targets})에 공개 허용과 금지가 함께 설정되어 있습니다. "
                "충돌하는 규칙을 수정해 주세요."
            )
        return [rule.model_copy(deep=True) for rule in result]

    def save(self, text: str) -> SaveResult:
        """해석과 저장이 모두 성공한 후에만 현재 설정을 교체한다."""
        # 모델 호출 중에도 실행 시작이 현재 ID를 즉시 읽을 수 있게 분리한다.
        with self._write_lock:
            try:
                rules = self.parse_rules(text)
            except RulesInterpretationError as exc:
                return SaveResult(ok=False, rules=self.load().rules, message=str(exc))
            normalized_text = text if text.strip() else ""
            setting = self._chat_manager.save_setting(normalized_text, rules)
            with self._lock:
                self._setting = setting.model_copy(deep=True)
            return SaveResult(
                ok=True,
                rules=setting.rules,
                message="설정을 저장했습니다. 다음 실행부터 적용됩니다.",
            )

    def select_rule(self, match: RuleMatch | None, rules: list[Rule]) -> int | None:
        """매칭된 규칙 목록에서 item > category > catch-all 순(같은 계층 내 deny 우선)으로 최종 규칙 번호 선택."""
        if not isinstance(match, RuleMatch) or not match.rules:
            return None
        if any(type(i) is not int or not 0 <= i < len(rules) for i in match.rules):
            return None
        indices = list(dict.fromkeys(match.rules))
        item_tier = [i for i in indices if rules[i].scope == "item"]
        cat_tier = [
            i
            for i in indices
            if rules[i].scope == "category" and not _is_catch_all_rule(rules[i])
        ]
        catch_tier = [
            i
            for i in indices
            if rules[i].scope == "category" and _is_catch_all_rule(rules[i])
        ]
        tier = item_tier or cat_tier or catch_tier
        if not tier:
            return None
        deny_indices = [i for i in tier if rules[i].action == "deny"]
        return min(deny_indices) if deny_indices else min(tier)

    def is_allowed(self, match: RuleMatch | None, rules: list[Rule]) -> bool:
        """우선순위 판정 결과 최종 선택된 규칙의 허용 여부를 반환한다."""
        winner = self.select_rule(match, rules)
        return winner is not None and rules[winner].action == "allow"

    def apply_to_table(
        self, run_id: int, pd_table: PDTable, setting: PrivacySetting | None = None
    ) -> dict[int, int]:
        """실행 시작 시 고정된 설정으로 전체 테이블을 평가하고 영구 상태를 저장한다.

        모니터 표시용으로 규칙이 적용된 항목의 {개인정보 ID: 규칙 번호}를 반환한다.
        규칙에 대응하지 않았거나 대응 결과가 올바르지 않은 항목은 넣지 않는다.
        """
        # 이전 실행의 허용이나 임시 동의가 새 실행으로 넘어가지 않게 먼저 금지한다.
        for item in pd_table:
            item.allowed = False
            item.allowed_by = "none"
        if setting is None:
            setting = self._chat_manager.load_run_setting(run_id)
        chat_id = self._chat_manager.get_run(run_id).chat_id
        decisions = [item.model_copy(deep=True) for item in pd_table]
        applied: dict[int, int] = {}
        if setting.rules and pd_table:
            match_input = json.dumps(
                {
                    "items": [
                        {"text": item.text, "category": item.category}
                        for item in pd_table
                    ],
                    "rules": [rule.model_dump() for rule in setting.rules],
                },
                ensure_ascii=False,
            )
            try:
                result, ok, *_, reason = self._runner.request(
                    run_id,
                    match_input,
                    PromptIdx.MATCH_RULES,
                    chat_id,
                    use_context=False,
                )
                if not ok and reason != "stopped":
                    log_diagnostic(
                        self._chat_manager,
                        run_id,
                        describe_error(model_failure(reason, ErrorStage.MATCH_RULES)),
                        recovered=True,
                    )
            except (ConnectionError, TimeoutError) as error:
                log_diagnostic(
                    self._chat_manager,
                    run_id,
                    describe_error(error, ErrorStage.MATCH_RULES),
                    recovered=True,
                    error=error,
                )
                # Runner 종료·대기 시간 초과도 항목 대응 실패로 기본 금지를 유지한다.
                result, ok = None, False
            # 오류가 있는 항목만 금지한다. DB ID와 입력 목록의 인덱스는 다르다.
            if ok:
                matches = self._valid_matches(result, len(pd_table), len(setting.rules))
                for index, match in matches.items():
                    item = decisions[index]
                    winner = self.select_rule(match, setting.rules)
                    if winner is None:
                        item.allowed = False
                        item.allowed_by = "none"
                    else:
                        item.allowed = setting.rules[winner].action == "allow"
                        item.allowed_by = "setting"
                        if item.pd_id is not None:
                            applied[item.pd_id] = winner
        self._chat_manager.update_pd_allowed(chat_id, decisions)
        # 저장 실패 시 메모리에서만 허용되는 상태를 방지한다.
        for item, decision in zip(pd_table, decisions, strict=True):
            item.allowed = decision.allowed
            item.allowed_by = decision.allowed_by
        return applied

    @staticmethod
    def _valid_matches(
        result: object, count: int, rule_count: int
    ) -> dict[int, RuleMatch]:
        """항목별로 구조를 검사한다. 중복·오류 항목은 유효한 일부도 적용하지 않는다."""
        if not isinstance(result, list) or not all(
            isinstance(match, RuleMatch) for match in result
        ):
            return {}
        matches: dict[int, RuleMatch] = {}
        seen: set[int] = set()
        for match in result:
            if type(match.item) is not int or not 0 <= match.item < count:
                continue
            if match.item in seen:
                matches.pop(match.item, None)
                continue
            seen.add(match.item)
            if any(
                type(i) is not int or not 0 <= i < rule_count for i in match.rules
            ):
                continue
            matches[match.item] = match
        return matches
