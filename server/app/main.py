"""Main (컨트롤러). 설계서 2.4

사용자가 질문 하나를 보내면, 그 질문에 답하기까지의 전 과정을 "실행(run)" 하나라고 부른다.
Main은 실행 하나를 처음부터 끝까지 진행하는 컨트롤러다. 직접 개인정보를 찾거나 답을 만들지 않고,
각 담당 모듈을 정해진 순서대로 부르며 언제 끝낼지만 판단한다.

    1) 준비: 개인정보 검출, 허용 설정 적용, 메모 시작, 필요한 정보 목록 만들기
    2)~6) 왕복(반복): 종료 확인 → 판단 → (동의) → 요청문 작성·누출 검사 → 프론티어 전송
    7) 최종 답변 생성 후 정리

프레임워크 없이 asyncio로 직접 작성한다.
"""

from __future__ import annotations

import asyncio
import functools
import inspect
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from time import monotonic
from typing import TYPE_CHECKING, Any, TypeVar

from app.models.enums import EndReason
from app.models.errors import (
    MESSAGES,
    ErrorCode,
    ErrorInfo,
    ErrorStage,
    PipelineError,
    describe_error,
    log_diagnostic,
)
from app.models.schemas import FrontierQueryInput, RunConfig, RunEvent

if TYPE_CHECKING:
    # 타입 표시용으로만 import한다. 실제 객체는 생성자로 넘겨받는다.
    from app.data.chat_manager import ChatManager
    from app.data.memo_manager import MemoManager
    from app.data.prompt_manager import PromptManager
    from app.models.llm_results import FrontierReply
    from app.models.schemas import PDTable
    from app.pipeline.answer_generator import AnswerGenerator
    from app.pipeline.leak_guard import LeakGuard
    from app.pipeline.planner import Planner
    from app.pipeline.request_writer import RequestWriter
    from app.privacy.consent_manager import ConsentManager
    from app.privacy.pd_detector import PDDetector
    from app.privacy.privacy_settings import PrivacySettings
    from app.runtime.frontier_client import FrontierClient
    from app.runtime.local_llm_runner import LocalLLMRunner

T = TypeVar("T")

# 화면으로 이벤트(SSE)를 보내는 함수. (이벤트 이름, 데이터, 저장된 이벤트 ID)
# 이벤트는 ChatManager에 먼저 저장하고, 같은 ID로 화면에 보낸다. (재접속 시 재전송 기준)
EmitFn = Callable[[str, dict[str, Any], int | None], Awaitable[None]]

# 7) 답변 도중 중지했을 때 저장하는 부분 답변 뒤에 붙이는 표시
STOPPED_MARK = "\n\n(중지됨)"


async def _no_emit(event: str, data: dict[str, Any], event_id: int | None) -> None:
    """Chat API가 연결되기 전의 기본값. 아무것도 보내지 않는다."""


# stage_result에 담는 허용 규칙 필드. 모델용 영문 설명(detect_en)은 화면에 필요 없다.
RULE_FIELDS = {"target", "scope", "action"}


def _item(item: Any) -> dict[str, Any]:
    """stage_result에 담는 개인정보 항목. 공개 동의 이벤트의 items와 같은 이름을 쓴다."""
    return {"pdId": item.pd_id, "text": item.text, "category": item.category}


def _items(items: list[Any]) -> list[dict[str, Any]]:
    return [_item(item) for item in items]


@dataclass
class _RunState:
    """진행 중인 실행 하나의 상태. stop()이 이 정보를 보고 실행을 끊는다."""

    chat_id: int
    task: asyncio.Task[Any]  # run_pipeline()을 돌리고 있는 asyncio 작업
    answer_parts: list[str] = field(default_factory=list)  # 7)에서 나온 토큰들
    stopping: bool = False  # stop()이 이미 불렸는지
    # 이 시점 이후로는 취소하지 않는다 (답변 완료 또는 정리 시작)
    finishing: bool = False
    # 정상 종료가 아닐 때 답변 아래에 보일 제한 안내 (done 이벤트의 limited)
    limited: str | None = None
    stage: ErrorStage = ErrorStage.STORAGE
    external_failures: list[tuple[ErrorInfo, int | None]] = field(default_factory=list)


class Main:
    def __init__(
        self,
        *,
        call_limit: int,
        regen_limit: int,
        budget_limit: float,
        local_llm_runner: LocalLLMRunner,
        frontier_client: FrontierClient,
        chat_manager: ChatManager,
        memo_manager: MemoManager,
        prompt_manager: PromptManager,
        pd_detector: PDDetector,
        privacy_settings: PrivacySettings,
        consent_manager: ConsentManager,
        planner: Planner,
        request_writer: RequestWriter,
        leak_guard: LeakGuard,
        answer_generator: AnswerGenerator,
        emit: EmitFn = _no_emit,
    ) -> None:
        """Main이 쓸 상한값과 담당 모듈들을 받아 둔다.

        모듈을 Main 안에서 직접 만들지 않고 밖에서 받는다. 그래서 각 담당자가 만든 클래스를
        그대로 끼울 수 있고, 테스트에서는 대역 모듈을 넣어 Main만 따로 검사할 수 있다.

        상한(call_limit · regen_limit · budget_limit)은 설정 파일에서 읽어 넘긴다.
        최종값은 튜닝 절차 이후에 고정한다.
        """
        self.call_limit = call_limit  # 프론티어 질문 상한
        self.regen_limit = regen_limit  # 요청문 재생성 상한
        self.budget_limit = budget_limit  # 실행 한 번의 API 비용 한도

        self.local_llm_runner = local_llm_runner
        self.frontier_client = frontier_client
        self.chat_manager = chat_manager
        self.memo_manager = memo_manager
        self.prompt_manager = prompt_manager
        self.pd_detector = pd_detector
        self.privacy_settings = privacy_settings
        self.consent_manager = consent_manager
        self.planner = planner
        self.request_writer = request_writer
        self.leak_guard = leak_guard
        self.answer_generator = answer_generator
        self._send_event = emit

        # 진행 중인 실행들. run_id → 상태. stop(run_id)이 여기서 실행을 찾는다.
        self._runs: dict[int, _RunState] = {}

    async def _emit(self, event: str, data: dict[str, Any]) -> None:
        """먼저 저장하고 같은 ID를 전달한다. SSE의 id와 재전송 ID를 일치시킨다."""
        run_id = data.get("run_id")
        event_id = None
        if run_id is not None:
            event_id = await self._call(
                self.chat_manager.log_event, run_id, event, data
            )
            if event == "error":
                # 종료 상태와 최종 error 이벤트는 finish_run에서 함께 확정한다.
                return
        await self._send_event(event, data, event_id)

    async def init(self) -> None:
        """init: 이전 프로세스에서 끊긴 실행 정리, 로컬 LLM 초기화, 프론티어 API 수립(통신 테스트) 후
        PromptManager.loadPrompts()와 PrivacySettings.loadRules()를 호출한다.

        앱 띄우기(웹 서버)와 DB 구동은 Chat API 쪽에서 Main을 만들기 전에 한다.
        """
        await self._call(self.chat_manager.recover_interrupted_runs)
        if not await self._call(self.local_llm_runner.model_load):
            raise PipelineError(ErrorCode.LOCAL_LLM_UNAVAILABLE, ErrorStage.STARTUP)
        # 연결이 안 돼도 앱은 뜬다. 실행마다 2)의 check_end()가 연결을 다시 확인하고,
        # 끊겨 있으면 offline으로 끝내 로컬 모델만으로 답한다.
        await self._call(self.frontier_client.check_connection)
        if not await self._call(self.prompt_manager.load_prompts):
            raise PipelineError(ErrorCode.CONFIGURATION_ERROR, ErrorStage.STARTUP)
        await self._call(self.privacy_settings.load_rules)

    async def run_pipeline(self, chat_id: int, question: str) -> None:
        """검출부터 최종 답변까지 전체 흐름을 실행한다.

        종료 사유(end_reason)를 실행 기록에 남긴다.
        Chat API는 이 함수를 asyncio.create_task()로 따로 돌려야 stop()으로 끊을 수 있다.
        """
        run_id: int | None = None
        pd_table: PDTable | None = None
        end_reason: EndReason | None = None
        answer_message_id: int | None = None
        original: BaseException | None = None
        memo_started = False

        try:
            # 1) 실행 준비
            # 질문 저장과 실행 기록(run) 생성을 한 트랜잭션으로 한다. run_id는 여기서 생긴다.
            starting = asyncio.create_task(
                self._call(
                    self.chat_manager.start_turn,
                    chat_id,
                    question,
                    self.privacy_settings.setting_id,
                    self._run_config(),
                )
            )
            cancelled = False
            while True:
                try:
                    started = await asyncio.shield(starting)
                    user_message_id, run_id = started.user_message_id, started.run_id
                    break
                except asyncio.CancelledError:
                    if starting.cancelled():
                        raise
                    cancelled = True
            if cancelled:
                # 질문 저장 중 취소돼도 두 ID를 확보해 finally에서 종료 기록을 남긴다.
                raise asyncio.CancelledError
            task = asyncio.current_task()
            assert task is not None  # run_pipeline은 항상 asyncio 작업 안에서 돈다
            self._runs[run_id] = _RunState(chat_id=chat_id, task=task)
            await self._emit("run", {"run_id": run_id})  # 화면이 중지 버튼에 쓸 ID
            await self._call(
                self.local_llm_runner.begin_turn_context,
                run_id,
                chat_id,
                user_message_id,
            )

            # 질문 속 개인정보를 찾아 이 채팅의 개인정보 테이블(PDTable)에 더한다.
            await self._step(run_id, "개인정보 검출 중", ErrorStage.DETECT)
            setting = await self._call(self.chat_manager.load_run_setting, run_id)
            found_items = await self._call(
                self.pd_detector.detect,
                run_id,
                chat_id,
                user_message_id,
                question,
                setting,
            )
            await self._call(
                self.chat_manager.set_pd_items, chat_id, user_message_id, found_items
            )
            pd_table = await self._call(self.chat_manager.get_pd_table, chat_id)
            # 모니터에는 채팅 전체 표가 아니라 이번 질문에서 검출한 항목만 보여 준다.
            found_keys = {(item.text, item.category) for item in found_items}
            question_items = [
                item for item in pd_table if (item.text, item.category) in found_keys
            ]
            await self._stage_result(
                run_id, ErrorStage.DETECT, {"items": _items(question_items)}
            )

            # 사용자가 미리 정한 허용/금지 설정을 테이블의 각 항목에 적용한다.
            await self._step(run_id, "허용 설정 적용 중", ErrorStage.MATCH_RULES)
            applied = await self._call(
                self.privacy_settings.apply_to_table, run_id, pd_table, setting
            )
            rules = setting.rules if setting is not None else []
            await self._stage_result(
                run_id,
                ErrorStage.MATCH_RULES,
                {
                    "settingText": setting.text if setting is not None else "",
                    "rules": [rule.model_dump(include=RULE_FIELDS) for rule in rules],
                    "items": [
                        {
                            **_item(item),
                            "allowed": item.allowed,
                            "rule": (applied or {}).get(item.pd_id),
                        }
                        for item in question_items
                    ],
                },
            )

            # 임시 메모를 시작하고, 답하는 데 필요한 정보 목록을 적어 둔다.
            await self._step(run_id, "필요한 정보 정리 중", ErrorStage.NEEDS)
            memo_started = True
            await self._call(self.memo_manager.start, run_id, question)
            needs = await self._call(self.planner.list_needs, question, run_id, chat_id)
            await self._call(self.memo_manager.set_needs, needs)
            await self._stage_result(run_id, ErrorStage.NEEDS, {"needs": list(needs)})

            # 2)~6) 왕복: 끝날 때까지 정보를 모은다
            end_reason = await self._collect(run_id, chat_id, question, pd_table, needs)

            # 7) 최종 답변
            answer_message_id = await self._answer(
                run_id, chat_id, question, end_reason
            )

        except asyncio.CancelledError as error:
            # stop()이 이 작업을 취소하면 여기로 온다. 7)은 새로 시작하지 않는다.
            # 원래 오류가 뭔지 기록해 두고, finally에서 다시 raise한다.
            original = error
            end_reason = EndReason.STOPPED
            state = self._runs.get(run_id) if run_id is not None else None
            if state is not None and state.answer_parts:
                # 7) 도중에 멈췄다면 그때까지 나온 부분 답변을 '중지됨'과 함께 저장한다.
                partial = "".join(state.answer_parts) + STOPPED_MARK
                answer_message_id = await self._call(
                    self.chat_manager.save_message, chat_id, "assistant", partial
                )
            raise

        except Exception as error:
            # 예상하지 못한 오류: 기록해 두고, 아래 finally에서 같은 정리를 한다.
            # 화면에 보낼 최종 error 이벤트는 finish_run이 종료 상태와 함께 확정한다.
            original = error
            end_reason = None
            stage = (
                self._runs[run_id].stage if run_id in self._runs else ErrorStage.STORAGE
            )
            info = describe_error(error, stage)
            logging.getLogger(__name__).exception(
                "Pipeline failed run_id=%s code=%s stage=%s",
                run_id,
                info.code,
                info.stage,
            )
            if run_id is not None:
                try:
                    await self._emit(
                        "error", {"run_id": run_id, **info.model_dump(mode="json")}
                    )
                except Exception:
                    logging.getLogger(__name__).exception(
                        "Failed to record pipeline error run_id=%s", run_id
                    )
            raise

        finally:
            # 정상 종료 · 중지 · 오류 모두 같은 정리 절차를 거친다.
            if run_id is not None:
                state = self._runs.get(run_id)
                if state is not None:
                    state.finishing = True

                # 정리 중에 오류가 생기면 원래 오류가 없을 때만 그 오류를 올린다.
                # (원래 오류가 있으면 그것을 살리고, 정리 오류는 메모로 붙인다)
                cleanup_errors = await self._finish(
                    run_id, pd_table, end_reason, answer_message_id, memo_started
                )
                if cleanup_errors and original is None:
                    # 본 흐름은 성공했는데 정리가 실패한 경우만 정리 오류를 올린다
                    raise cleanup_errors[0]
                for e in cleanup_errors:
                    if original is not None:
                        original.add_note(f"정리 중 오류: {e!r}")

    def check_end(
        self,
        online: bool,
        frontier_calls: int,
        call_limit: int,
        spent_cost: float,
        budget_limit: float,
    ) -> EndReason | None:
        """종료 조건을 확인해 EndReason을, 해당 없으면 None을 반환한다.

        여러 조건이 동시에 참이면 OFFLINE → CALL_LIMIT → BUDGET_LIMIT 순으로 반환한다.
        """
        if not online:
            return EndReason.OFFLINE
        if frontier_calls >= call_limit:
            return EndReason.CALL_LIMIT
        if spent_cost > budget_limit:
            return EndReason.BUDGET_LIMIT
        return None

    async def stop(self, run_id: int) -> None:
        """사용자가 중지 버튼을 누르면(POST stop) 어느 단계에서든 실행을 즉시 끊는다.

        stop()은 진행 중인 일을 멈추게만 하고, 'stopped' 기록과 정리는
        run_pipeline()의 CancelledError 처리와 finally가 맡는다. 정리 코드를 한 곳에만 둬서
        두 번 정리되거나 빠지는 일을 막는다.
        """
        state = self._runs.get(run_id)
        if state is None or state.stopping:
            return  # 이미 끝났거나 중지 중인 실행
        state.stopping = True

        if not state.finishing:  # 이미 끝나는 중이면 모델 중지·동의 취소도 하지 않는다
            # 별도 스레드에서 돌고 있는 로컬 모델 생성을 멈춘다. (stopFlag)
            await self._call(self.local_llm_runner.stop, run_id)
            # 진행 중인 프론티어 전송이 있으면 HTTP 연결을 끊는다.
            await self._call(self.frontier_client.stop, run_id)
            # 사용자 동의를 기다리는 중이었다면 그 대기를 끝낸다.
            await self._call(self.consent_manager.cancel, run_id)

        # await 뒤에 다시 확인. 이 줄과 cancel() 사이엔 await 없음
        if not state.finishing:
            # run_pipeline 작업을 취소하고, 정리가 끝날 때까지 기다린다.
            state.task.cancel()

        await asyncio.gather(state.task, return_exceptions=True)

    def is_running(self, run_id: int) -> bool:
        """아직 정리가 끝나지 않은 실행인지. (Chat API가 중지 요청을 받을 때 확인)"""
        return run_id in self._runs

    def running_ids(self) -> list[int]:
        """정리가 끝나지 않은 실행 ID들. (Chat API가 동시 실행을 막고 종료 시 중지할 때 사용)"""
        return list(self._runs)

    # run_pipeline()을 단계별로 나눈 내부 함수

    async def _collect(
        self,
        run_id: int,
        chat_id: int,
        question: str,
        pd_table: PDTable,
        needs: list[str],
    ) -> EndReason:
        """2)~6) 왕복을 반복하며 정보를 모은다. 끝나야 하는 이유가 생기면 그 사유를 반환한다."""
        frontier_calls = 0  # 이번 실행에서 프론티어에 물어본 횟수
        spent_cost = 0.0  # 이번 실행에서 쓴 API 비용

        while True:
            # 2) 왕복을 시작하기 전에 끝내야 하는지 먼저 확인한다.
            online = await self._call(self.frontier_client.check_connection)
            if not online:
                failure = getattr(self.frontier_client, "connection_failure", None)
                if isinstance(failure, ErrorInfo):
                    self._runs[run_id].external_failures.append((failure, None))
                    await self._call(
                        functools.partial(log_diagnostic, recovered=False),
                        self.chat_manager,
                        run_id,
                        failure,
                    )
            end_reason = self.check_end(
                online, frontier_calls, self.call_limit, spent_cost, self.budget_limit
            )
            if end_reason is not None:
                return end_reason

            # 지금까지 모은 메모로 답할 수 있는지 판단한다.
            await self._step(run_id, "답변 가능 여부 판단 중", ErrorStage.JUDGE)
            memo = await self._call(self.memo_manager.read_all)
            # needs를 넘겨 plan.need가 메모에 등록된 이름으로만 오게 한다 (add_answer 규격)
            plan = await self._call(
                self.planner.judge, question, memo, pd_table, run_id, chat_id, needs
            )
            # 모니터 표시용이므로 판단 결과에 없는 필드는 빈 값으로 둔다.
            by_id = {item.pd_id: item for item in pd_table}
            await self._stage_result(
                run_id,
                ErrorStage.JUDGE,
                {
                    "enough": plan.enough,
                    "need": list(getattr(plan, "need", None) or []),
                    "needConsent": bool(getattr(plan, "need_consent", False)),
                    "consentItems": _items(
                        [
                            by_id[pid]
                            for pid in getattr(plan, "consent_items", None) or []
                            if pid in by_id
                        ]
                    ),
                },
            )

            # 3) 정보가 충분하면 정상 종료.
            if plan.enough:
                return EndReason.INFO_ENOUGH

            # 4) 아직 허용되지 않은 개인정보를 더 보내야 하면 사용자에게 묻는다.
            if plan.need_consent:
                consent_req = await self._call(
                    self.consent_manager.build_message,
                    run_id,
                    plan.consent_items,
                    plan.need,
                    pd_table,
                )
                if consent_req is not None:  # None이면 실제로 물어볼 항목이 없다
                    # 사용자가 응답할 때까지 기다린다. (중지되면 stop()이 이 대기를 끊는다)
                    await self._step(
                        run_id, "공개 동의를 기다리는 중", ErrorStage.CONSENT
                    )
                    consent_result = await self.consent_manager.request(consent_req)
                    await self._call(
                        self.consent_manager.apply,
                        consent_result,
                        consent_req,
                        pd_table,
                    )
                    # 거절된 항목이 있으면 그 정보를 제외하고 다시 판단한다.
                    if not all(d.allow for d in consent_result.decisions):
                        continue

            # 5) 개인정보가 새지 않는 요청문을 만든다.
            request_text = await self._write_safe_request(
                run_id, chat_id, question, memo, pd_table, plan.need
            )
            if request_text is None:
                return EndReason.REGEN_LIMIT

            # 6) 검사를 통과한 요청문만 프론티어로 보낸다.
            await self._step(
                run_id,
                f"외부 모델에 묻는 중 ({frontier_calls + 1}회차)",
                ErrorStage.FRONTIER,
            )
            reply = await self._send_frontier(
                run_id, request_text, pd_table, plan.need, frontier_calls + 1
            )
            if reply is None:
                return EndReason.OFFLINE
            frontier_calls += 1
            # 화면의 '외부 모델 질의 · 응답'에 실제로 보낸 요청문과 받은 답을 보여 준다.
            await self._emit(
                "frontier",
                {"run_id": run_id, "request": request_text, "answer": reply.answer},
            )
            spent_cost += reply.cost
            await self._call(self.memo_manager.add_answer, plan.need, reply.answer)
            # 다시 2)로 돌아가 판단한다.

    async def _send_frontier(
        self,
        run_id: int,
        request_text: str,
        pd_table: PDTable,
        need: list[str],
        round_: int,
    ) -> FrontierReply | None:
        """6) 전송 직전에 질의를 기록하고 보낸 뒤 결과를 기록한다. 연결 불가면 None.

        서버가 전송 도중 꺼지면 질의는 uncertain으로 남는다. 중지·연결 실패·오류는 failed다.
        """
        query_id = await self._call(
            self.chat_manager.save_frontier_query,
            run_id,
            FrontierQueryInput(request=request_text),
            pd_table,
        )
        started = monotonic()
        try:
            await self._emit(
                "frontier_request",
                {
                    "run_id": run_id,
                    "queryId": query_id,
                    "round": round_,
                    "request": request_text,
                },
            )
            # need가 직전 회차와 같거나 부분집합일 때만 이전 프론티어 대화를 이어 보낸다.
            reply = await self._call(
                self.frontier_client.send, run_id, request_text, pd_table, need
            )
        except BaseException as error:
            # 중지(task.cancel)가 겹쳐도 실패 기록은 끝까지 남긴다.
            # chat_manager 호출은 _call이 취소에서 보호하므로 기록 뒤 취소가 이어진다.
            await self._call(
                self.chat_manager.finish_frontier_query,
                run_id,
                query_id,
                FrontierQueryInput(
                    request=request_text,
                    status="failed",
                    elapsed_ms=(monotonic() - started) * 1000,
                ),
            )
            await self._emit(
                "frontier_result",
                {
                    "run_id": run_id,
                    "queryId": query_id,
                    "round": round_,
                    "status": "failed",
                    "answer": None,
                },
            )
            if isinstance(error, asyncio.CancelledError):
                raise
            state = self._runs.get(run_id)
            if state is not None and state.stopping:
                # stop()이 전송을 끊어 생긴 예외(FrontierCancelledError 등).
                # stop()의 task.cancel()보다 먼저 올 수 있으므로 같은 취소로 처리한다.
                raise asyncio.CancelledError from error
            if isinstance(error, ConnectionError):
                info = describe_error(error, ErrorStage.FRONTIER)
                if info.code == ErrorCode.LOCAL_LLM_UNAVAILABLE:
                    info = ErrorInfo(
                        code=ErrorCode.FRONTIER_UNAVAILABLE,
                        stage=ErrorStage.FRONTIER,
                        message=MESSAGES[ErrorCode.FRONTIER_UNAVAILABLE],
                    )
                self._runs[run_id].external_failures.append((info, query_id))
                await self._call(
                    functools.partial(
                        log_diagnostic, recovered=False, error=error, query_id=query_id
                    ),
                    self.chat_manager,
                    run_id,
                    info,
                )
                return None
            raise
        await self._call(
            self.chat_manager.finish_frontier_query,
            run_id,
            query_id,
            FrontierQueryInput(
                request=request_text,
                answer=reply.answer,
                status="ok",
                context_mode=reply.context_mode,
                input_tokens=reply.input_tokens,
                output_tokens=reply.output_tokens,
                cost=reply.cost,
                elapsed_ms=reply.elapsed_ms,
            ),
        )
        await self._emit(
            "frontier_result",
            {
                "run_id": run_id,
                "queryId": query_id,
                "round": round_,
                "status": "ok",
                "answer": reply.answer,
            },
        )
        return reply

    async def _write_safe_request(
        self,
        run_id: int,
        chat_id: int,
        question: str,
        memo: str,
        pd_table: PDTable,
        need: list[str],
    ) -> str | None:
        """5) 요청문을 쓰고, 누출 검사를 통과할 때까지 고친다.

        통과한 요청문을 반환한다. regen_limit번 고쳐도 안 되면 None을 반환한다.
        """
        await self._step(run_id, "도움 요청문 작성 중", ErrorStage.WRITE)
        # 중지 버튼이 로컬 생성을 끊을 수 있도록 실행 ID와 채팅 ID를 함께 넘긴다.
        request_text = await self._call(
            self.request_writer.write, question, memo, pd_table, need, run_id, chat_id
        )
        regen_count = 0  # 이 요청문을 다시 쓴 횟수
        by_id = {item.pd_id: item for item in pd_table}

        while True:
            hits: list[Any] = []  # 누출 검사에 걸린 개인정보 항목 ID
            hit_quotes: dict[int, str] = {}  # 항목 ID별 요청문 내 실제 누출 구절
            # 요청문 초안은 산출물로 남기지 않는다. 실제 보낸 요청문은 외부 질의 기록에 있고,
            # 차단된 초안에는 개인정보가 들어 있을 수 있다.
            # request_text가 None이면 생성 실패. 검사에 걸린 것과 같이 센다.
            if request_text is not None:
                await self._step(run_id, "누출 검사 중", ErrorStage.GUARD)
                guard_result = await self._call(
                    self.leak_guard.detect, run_id, request_text, pd_table
                )
                await self._stage_result(
                    run_id,
                    ErrorStage.GUARD,
                    {
                        "attempt": regen_count + 1,
                        "passed": guard_result.passed,
                        "hits": _items(
                            [by_id[pid] for pid in guard_result.hits if pid in by_id]
                        ),
                    },
                )
                if guard_result.passed:
                    return request_text
                if not guard_result.hits:
                    # 검사 모델이 형식을 끝내 못 맞췄다. 무엇을 고칠지 모르므로
                    # 외부로 보내지 않고 재작성 없이 바로 regen_limit으로 로컬 답변에 넘긴다. (설계서 §2.4 5단계 · §3.3)
                    return None
                hits = guard_result.hits
                hit_quotes = getattr(guard_result, "quotes", None) or {}

            if regen_count >= self.regen_limit:
                return None
            regen_count += 1
            await self._call(self.chat_manager.record_regeneration, run_id)

            if request_text is None:
                request_text = await self._call(
                    self.request_writer.write,
                    question,
                    memo,
                    pd_table,
                    need,
                    run_id,
                    chat_id,
                )
            else:
                request_text = await self._call(
                    self.request_writer.rewrite,
                    request_text,
                    hits,
                    need,
                    pd_table,
                    run_id,
                    chat_id,
                    *((hit_quotes,) if hit_quotes else ()),
                )

    async def _answer(
        self, run_id: int, chat_id: int, question: str, end_reason: EndReason
    ) -> int:
        """7) 모은 정보로 최종 답변을 만들어 화면에 흘려보내고 저장한다. 메시지 ID를 반환한다."""
        state = self._runs[run_id]
        await self._step(run_id, "최종 답변 생성 중", ErrorStage.ANSWER)
        memo = await self._call(self.memo_manager.read_all)
        # 중지 버튼이 답변 생성을 끊을 수 있도록 실행 ID와 채팅 ID를 함께 넘긴다.
        tokens = await self._call(
            self.answer_generator.generate, question, memo, run_id, chat_id
        )

        # 토큰을 하나씩 꺼내 화면에 보낸다. 중지되면 그때까지의 토큰이 answer_parts에 남는다.
        while (token := await self._call(next, tokens, None)) is not None:
            state.answer_parts.append(token)
            await self._emit("token", {"run_id": run_id, "text": token})

        state.finishing = True  # 답변이 다 나왔으니 이후로는 끊지 않는다

        # 정상 종료가 아니면 어떤 이유로 제한된 답인지 답변 아래에 안내한다.
        if end_reason != EndReason.INFO_ENOUGH:
            state.limited = await self._call(
                self.answer_generator.notify_limited, end_reason
            )

        answer = "".join(state.answer_parts)
        answer_id = await self._call(
            self.chat_manager.save_message, chat_id, "assistant", answer
        )
        for info, query_id in state.external_failures:
            await self._call(
                functools.partial(log_diagnostic, recovered=True, query_id=query_id),
                self.chat_manager,
                run_id,
                info,
            )
        return answer_id

    async def _finish(
        self,
        run_id: int,
        pd_table: PDTable | None,
        end_reason: EndReason | None,
        answer_message_id: int | None,
        memo_started: bool = True,
    ) -> list[Exception]:
        """실행 정리. 한 단계가 실패해도 나머지 단계는 모두 시도하고, 생긴 오류를 돌려준다."""
        errors: list[Exception] = []
        state = self._runs.get(run_id)
        limited = state.limited if state is not None else None
        try:
            if pd_table is not None:
                # 이번 실행에서 동의로 허용한 항목을 다시 금지로 되돌린다.
                # 개인정보와 직결되므로 가장 먼저, 무조건 시도한다.
                await self._try(errors, self.consent_manager.release, run_id, pd_table)
            # 최종 메모를 읽는다. 메모를 시작하지 않았거나 실패하면 None으로 기록한다.
            memo_final = None
            if memo_started:
                memo_final = await self._try(errors, self.memo_manager.read_all)
                await self._try(errors, self.memo_manager.clear)
            # 이번 실행의 프론티어 대화를 지워 다음 실행·채팅과 섞이지 않게 한다.
            await self._try(errors, self.frontier_client.clear, run_id)
            await self._try(errors, self.local_llm_runner.end_turn_context, run_id)
            if errors:
                await self._try(
                    errors,
                    self.chat_manager.log_event,
                    run_id,
                    "error",
                    {
                        "code": ErrorCode.CLEANUP_ERROR,
                        "stage": ErrorStage.CLEANUP,
                        "message": MESSAGES[ErrorCode.CLEANUP_ERROR],
                    },
                )
                for error in list(errors):
                    await self._try(
                        errors,
                        functools.partial(log_diagnostic, recovered=False, error=error),
                        self.chat_manager,
                        run_id,
                        describe_error(error, ErrorStage.CLEANUP),
                    )
                end_reason = None
            # 종료 상태와 최종 done·error 이벤트를 함께 저장한다.
            # 오류 코드는 log_event("error")가 이미 남겼다. 제한 안내는 notice로 저장한다.
            terminal = await self._try(
                errors,
                functools.partial(self.chat_manager.finish_run, notice=limited),
                run_id,
                end_reason,
                answer_message_id,
                memo_final,
            )
            if isinstance(terminal, RunEvent) and isinstance(terminal.payload, dict):
                try:
                    # 저장은 finish_run이 수행했으므로 전달 과정에서 다시 기록하지 않는다.
                    await self._send_event(
                        terminal.type, terminal.payload, terminal.event_id
                    )
                except Exception as error:
                    errors.append(error)

        finally:
            # 무슨 일이 있어도 진행 중 실행 목록에서 제거한다.
            self._runs.pop(run_id, None)
        return errors

    async def _try(
        self, errors: list[Exception], func: Callable[..., T], *args: Any
    ) -> T | None:
        """_call과 같지만 예외를 errors에 모으고 None을 돌려준다. (정리 단계 전용)"""
        try:
            return await self._call(func, *args)
        except Exception as error:
            errors.append(error)
            return None

    async def _step(
        self, run_id: int, label: str, stage: ErrorStage = ErrorStage.PIPELINE
    ) -> None:
        """화면의 '현재 동작' 문구를 바꾼다. (API-06 step 이벤트)"""
        self._runs[run_id].stage = stage
        await self._emit("step", {"run_id": run_id, "label": label, "stage": stage})

    async def _stage_result(
        self, run_id: int, stage: ErrorStage, data: dict[str, Any]
    ) -> None:
        """모니터가 단계별 산출물을 보여 주도록 단계 결과를 남긴다. (API-06 stage_result 이벤트)

        로컬 DB와 같은 기기의 화면에만 전달한다. 외부로 보내는 요청에는 쓰지 않는다.
        """
        await self._emit("stage_result", {"run_id": run_id, "stage": stage, **data})

    def _run_config(self) -> RunConfig:
        """start_turn()에 함께 저장할 이번 실행의 설정값."""
        return RunConfig(
            call_limit=self.call_limit,
            regen_limit=self.regen_limit,
            budget_limit=self.budget_limit,
        )

    async def _call(self, func: Callable[..., T], *args: Any) -> T:
        bound = func.func if isinstance(func, functools.partial) else func
        owner = getattr(bound, "__self__", None)
        name = getattr(bound, "__name__", "")
        stages = [
            (self.chat_manager, ErrorStage.STORAGE),
            (self.pd_detector, ErrorStage.DETECT),
            (
                self.planner,
                ErrorStage.NEEDS if name == "list_needs" else ErrorStage.JUDGE,
            ),
            (
                self.request_writer,
                ErrorStage.REWRITE if name == "rewrite" else ErrorStage.WRITE,
            ),
            (self.leak_guard, ErrorStage.GUARD),
            (self.answer_generator, ErrorStage.ANSWER),
            (self.memo_manager, ErrorStage.MEMO),
            (self.privacy_settings, ErrorStage.MATCH_RULES),
            (self.consent_manager, ErrorStage.CONSENT),
            (self.frontier_client, ErrorStage.FRONTIER),
        ]
        try:
            return await self._invoke(func, *args)
        except Exception as error:
            if not hasattr(error, "pipeline_stage"):
                for target, stage in stages:
                    if owner is target:
                        error.pipeline_stage = stage
                        break
            raise

    async def _invoke(self, func: Callable[..., T], *args: Any) -> T:
        """오래 걸리는 동기 함수(로컬 LLM · DB · API 호출)를 별도 스레드에서 실행한다.

        그동안 이벤트 루프가 막히지 않아야 중지(stop) 요청을 바로 받을 수 있다.
        비동기 함수(ConsentManager의 cancel·release 등)는 그대로 기다린다.
        """
        if inspect.iscoroutinefunction(func):
            return await func(*args)
        task = asyncio.create_task(asyncio.to_thread(func, *args))
        bound = func.func if isinstance(func, functools.partial) else func
        owner = getattr(bound, "__self__", None)
        if owner is self.chat_manager or (
            owner is self.local_llm_runner
            and getattr(bound, "__name__", None) == "begin_turn_context"
        ):
            # 시작한 DB 저장·컨텍스트 연결을 먼저 마쳐 종료 정리가 앞서지 않게 한다.
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                await task
                raise
        return await task
