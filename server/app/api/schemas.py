"""API 요청·응답 형식. 코드에서는 snake_case, JSON에서는 명세서의 camelCase로 주고받는다."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict
from pydantic.alias_generators import to_camel


class ApiModel(BaseModel):
    """필드 이름을 JSON에서 camelCase(chatId 등)로 바꾸는 공통 부모."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


# 공통 자료형


class PDItem(ApiModel):
    """동의 요청에 들어가는 항목. category는 0 식별 · 1 민감 · 2 속성 · 3 기타."""

    pd_id: int
    label: str
    text: str
    category: Literal[0, 1, 2, 3]


class Decision(ApiModel):
    pd_id: int
    allow: bool


class Rule(ApiModel):
    target: str
    scope: Literal["item", "category"]
    action: Literal["allow", "deny"]


class ErrorBody(ApiModel):
    code: str
    message: str


# API-01 · 02 · 03


class ChatCreated(ApiModel):
    chat_id: int


class ChatSummary(ApiModel):
    chat_id: int
    title: str


class MessageOut(ApiModel):
    message_id: int
    role: Literal["user", "assistant"]
    content: str
    created_at: str


class RunSummary(ApiModel):
    run_id: int
    user_message_id: int
    status: Literal["running", "finished"]
    notice: str | None


class ChatDetail(ApiModel):
    chat_id: int
    title: str
    messages: list[MessageOut]
    runs: list[RunSummary]


# API-05 · 08


class SendBody(ApiModel):
    text: str


class RunStarted(ApiModel):
    run_id: int


class ConsentBody(ApiModel):
    consent_id: int
    text: str


class ConsentReply(ApiModel):
    ok: bool
    decisions: list[Decision] | None = None
    message: str


# API-09 · 10


class PrivacySetting(ApiModel):
    setting_id: int | None
    text: str
    rules: list[Rule]
    updated_at: str | None


class SettingBody(ApiModel):
    text: str


class SettingSaved(ApiModel):
    ok: bool
    rules: list[Rule]
    message: str


# API-11


class FrontierQueryOut(ApiModel):
    query_id: int
    round: int
    request: str
    answer: str | None
    status: Literal["ok", "failed", "uncertain"]
    created_at: str


class ConsentOut(ApiModel):
    consent_id: int
    items: list[PDItem]
    purpose: str
    benefit: str
    risk: str
    result: Literal["answered", "cancelled"] | None
    response_text: str | None
    decisions: list[Decision]
    created_at: str
    responded_at: str | None


class PrivacyStats(ApiModel):
    detected: int
    released_by_consent: int
    released_by_setting: int
    kept_local: int


class ConsentCategoryStats(ApiModel):
    category: int
    label: str
    allowed: int
    total: int


class ConsentStats(ApiModel):
    requests: int
    answered: int
    cancelled: int
    avg_response_ms: float | None
    categories: list[ConsentCategoryStats]


class OutcomeStats(ApiModel):
    reason: str
    count: int


class StageStats(ApiModel):
    stage: str
    avg_ms: float | None
    runs: int


class ReasonStats(ApiModel):
    reason: str
    count: int


class QualityStats(ApiModel):
    rating_up: int
    rating_down: int
    down_reasons: list[ReasonStats]


class RunStats(ApiModel):
    """API-12 실행 기록 통계. 모든 채팅의 실행을 합친다.

    진행 중인 실행은 시간·외부 질의 수·종료 사유·단계 시간에서 뺀다.
    """

    chats: int
    runs: int
    running: int
    avg_run_ms: float | None
    frontier_queries: int
    frontier_ok: int
    spent_cost: float
    regenerations: int
    privacy: PrivacyStats
    consent: ConsentStats
    outcomes: list[OutcomeStats]
    stages: list[StageStats]
    quality: QualityStats


class RatingBody(ApiModel):
    score: Literal[-1, 1]
    reason: Literal["inaccurate", "incomplete", "irrelevant", "other"] | None = None


class RatingOut(ApiModel):
    score: Literal[-1, 1]
    reason: str | None
    updated_at: str


class RunDetail(ApiModel):
    run_id: int
    chat_id: int
    user_message_id: int
    answer_message_id: int | None
    status: Literal["running", "finished"]
    end_reason: str | None
    notice: str | None
    error_code: str | None
    error_stage: str | None = None
    started_at: str
    ended_at: str | None
    frontier_queries: list[FrontierQueryOut]
    consents: list[ConsentOut]
    rating: RatingOut | None = None
