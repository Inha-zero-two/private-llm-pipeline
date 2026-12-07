"""설계 5.1: Llama 모델에 응답 요청, 생성 중지 및 재생성."""

from __future__ import annotations

import logging
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from queue import Empty, Queue
from threading import Condition, Event, Lock, Thread, get_ident
from time import monotonic
from typing import TYPE_CHECKING, Any

from ..models.context import ContextBinding, ContextInput, ContextUse
from ..models.enums import PromptIdx
from ..models.errors import (
    ErrorCode,
    ErrorStage,
    PipelineError,
    describe_error,
    model_failure,
)
from ..models.llm_results import ParsedRequestResult, RequestResult
from .local_res_parser import OutputFormatError, parser

if TYPE_CHECKING:
    from ..data.chat_manager import ChatManager
    from ..data.prompt_manager import PromptManager
    from .context_manager import ContextManager

# 최초 요청을 포함한 최대 생성 시도 횟수
MAX_ATTEMPTS = 3
CONTEXT_CACHE_SIZE = 8
# 모델의 전체 입력·출력 토큰 한도
N_CTX = 32768
# 연결 확인·일반 요청·요약 요청의 공통 출력 상한
MAX_OUTPUT_TOKENS = 5000
# 채팅 형식, 역할 구분 및 시작·종료 토큰의 여유분
PROMPT_MARGIN = 1024


class RunnerUnavailableError(ConnectionError):
    """Runner 종료 또는 요청 대기 시간 초과. 내부 구현 오류와 구분한다."""


class ModelResponseError(PipelineError):
    """모델 스트림이 비어 있거나 완료 정보 없이 종료됨."""

    def __init__(self, detail: str) -> None:
        super().__init__(ErrorCode.MODEL_RESPONSE_INVALID, ErrorStage.PIPELINE, detail)


class LocalLLMRunner:
    def __init__(
        self,
        *,
        model_path: str = "models/gemma.gguf",
        timeout: float = 120.0,
        prompt_manager: PromptManager | None = None,
        chat_manager: ChatManager | None = None,
    ) -> None:
        """공유 모델과 채팅·실행별 대화 관리 객체 초기화.

        model_path: 모델 파일 경로. timeout: 한 번의 응답을 기다리는 최대 시간(초).
        prompt_manager: Main과 공유할 프롬프트 관리자. 직접 프롬프트를 전달하면 생략 가능.
        chat_manager: 실행별 호출 로그를 저장할 ChatManager. 생략하면 로그를 저장하지 않음.
        초기화 시 짧은 요청으로 실제 응답 확인. 모델 준비나 응답 확인 실패 시 예외 전달.
        """
        if timeout <= 0:
            raise PipelineError(
                ErrorCode.CONFIGURATION_ERROR,
                ErrorStage.STARTUP,
                "timeout must be positive",
            )
        self._model_path = model_path
        self._timeout = timeout
        self.prompt_manager = prompt_manager
        self.chat_manager = chat_manager
        self._busy = Lock()  # 모델 사용 중 중복 접근 방지용 잠금
        self._state_lock = Lock()  # 종료 상태와 중지 신호 변경용 잠금
        self._request_condition = Condition(self._state_lock)
        self._pending_requests: deque[tuple[int | str | None, Event]] = deque()
        self._request_thread: int | None = None
        self._context_lock = Lock()  # 대화 객체와 실행별 조회 경계의 접근 잠금
        self._stop_event: Event | None = None  # 진행 중인 요청의 중지 신호
        self._active_run_id: int | str | None = None  # 진행 중인 요청의 실행 ID
        self._stopped_runs: dict[int | str, None] = {}  # 요청 등록 전 중지된 실행 ID
        self._closed = False
        self._llm: Any = None
        # 내부 작업은 실행별 임시 공간, 사용자 대화는 채팅별 DB 복원 캐시.
        self.context_managers: dict[int, ContextManager] = {}
        self._chat_contexts: dict[int, ContextManager] = {}
        self._chat_bindings: dict[int, ContextBinding] = {}
        self.model_load()

    @contextmanager
    def _request_scope(
        self, run_id: int | str | None, *, interruptible: bool = True
    ) -> Iterator[Event]:
        """요청의 실행 ID와 중지 신호 등록 후 요청 종료 시 정리.

        파싱·재생성·대화 저장까지 같은 실행으로 관리.
        요청은 도착 순서로 timeout초까지 대기하며 대기 중에도 stop으로 취소 가능.
        같은 스레드·실행의 대화 압축만 기존 중지 신호를 공유하고 완료까지 처리.
        """
        with self._request_condition:
            if self._closed:
                raise RunnerUnavailableError("Runner is closed")
            owns_request = False
            if self._request_thread == get_ident():
                if interruptible or self._active_run_id != run_id:
                    raise RuntimeError("Only context compaction may nest a request")
                stop_signal = self._stop_event
                assert stop_signal is not None
            else:
                stop_signal = Event()
                if (
                    interruptible
                    and run_id is not None
                    and run_id in self._stopped_runs
                ):
                    stop_signal.set()
                else:
                    ticket = (run_id, stop_signal)
                    self._pending_requests.append(ticket)
                    self._request_condition.notify_all()
                    deadline = monotonic() + self._timeout
                    try:
                        while True:
                            if self._closed:
                                raise RunnerUnavailableError("Runner is closed")
                            if stop_signal.is_set():
                                break
                            if (
                                self._stop_event is None
                                and self._pending_requests[0] is ticket
                                and not self._busy.locked()
                            ):
                                self._stop_event = stop_signal
                                self._active_run_id = run_id
                                self._request_thread = get_ident()
                                owns_request = True
                                break
                            remaining = deadline - monotonic()
                            if remaining <= 0:
                                raise TimeoutError("Model request queue timed out")
                            # 이전 수신 정리는 별도 스레드에서 끝날 수 있으므로 주기적으로 확인.
                            self._request_condition.wait(timeout=min(0.05, remaining))
                    finally:
                        self._pending_requests.remove(ticket)
                        self._request_condition.notify_all()
        try:
            yield stop_signal
        finally:
            if owns_request:
                with self._request_condition:
                    self._stop_event = None
                    self._active_run_id = None
                    self._request_thread = None
                    self._request_condition.notify_all()

    def get_context_manager(self, run_id: int) -> ContextManager:
        """내부 작업의 임시 컨텍스트. 실행·채팅·작업별로 격리한다."""
        from .context_manager import ContextManager

        with self._context_lock:
            if run_id not in self.context_managers:
                self.context_managers[run_id] = ContextManager(self, run_id)
            return self.context_managers[run_id]

    def get_chat_context_manager(self, chat_id: int) -> ContextManager:
        """질문·최종 답변의 DB 복원 가능한 채팅별 LRU 캐시."""
        from .context_manager import ContextManager

        with self._context_lock:
            if chat_id not in self._chat_contexts:
                if len(self._chat_contexts) >= CONTEXT_CACHE_SIZE:
                    self._chat_contexts.pop(next(iter(self._chat_contexts)))
                self._chat_contexts[chat_id] = ContextManager(self, chat_id)
            manager = self._chat_contexts.pop(chat_id)
            self._chat_contexts[chat_id] = manager
            return manager

    def begin_turn_context(
        self, run_id: int, chat_id: int, user_message_id: int
    ) -> None:
        if self.chat_manager is None:
            return
        boundary = self.chat_manager.context_boundary(chat_id, user_message_id)
        with self._context_lock:
            self._chat_bindings[run_id] = ContextBinding(
                chat_id=chat_id, through_seq=boundary
            )

    def end_turn_context(self, run_id: int) -> None:
        with self._context_lock:
            self._chat_bindings.pop(run_id, None)
            self.context_managers.pop(run_id, None)

    def forget_chat(self, chat_id: int) -> None:
        with self._context_lock:
            self._chat_contexts.pop(chat_id, None)

    def _chat_input(
        self,
        run_id: int | str | None,
        input_: str,
        system_prompt: str,
        max_tokens: int,
        *,
        chat_id: int | str | None = None,
    ) -> ContextInput:
        with self._context_lock:
            binding = self._chat_bindings.get(run_id)
        if binding is None:
            return ContextInput(text=input_)
        if chat_id is not None and chat_id != binding.chat_id:
            raise PipelineError(
                ErrorCode.STATE_CONSISTENCY_ERROR, ErrorStage.COMPACTION
            )
        return self.get_chat_context_manager(binding.chat_id).prepare_input(
            input_, system_prompt, binding.through_seq, run_id, max_tokens=max_tokens
        )

    def model_load(self) -> bool:
        """모델을 준비하고 짧은 응답으로 연결 확인 후 True 반환.

        이미 준비된 모델은 재사용. 새 모델도 출력 상한 5,000토큰으로 짧은 응답 확인.
        응답 확인 실패 시 자원 정리 후 원래 예외 전달.
        """
        if self._closed:
            raise RuntimeError("Runner is closed")
        if self._llm is not None:
            return True
        # llama-cpp-python 직접 사용 시 `from llama_cpp import Llama`로 변경
        # 인증키 검색, 서버 주소 및 원격 요청 설정은 기존 래퍼에서 처리
        from src.localLLM_API_proxy.llama_wrapper import Llama

        self._llm = Llama(
            model_path=self._model_path,
            n_ctx=N_CTX,
            n_gpu_layers=-1,
        )
        try:
            result = self.manual_request("Reply OK only.", "Answer briefly.")
            if not result[1] or not result[0].strip():
                raise ConnectionError(f"Model response check failed: {result[4]}")
        except BaseException:
            # 초기화 실패 시 연결 정리 후 원래 예외 전달
            self.close()
            raise
        return True

    def manual_request(
        self,
        input_: str,
        system_prompt: str,
        *,
        run_id: int | None = None,
        max_tokens: int = MAX_OUTPUT_TOKENS,
        log_call: bool = True,
        on_token: Callable[[str], None] | None = None,
        interruptible: bool = True,
        stage: ErrorStage = ErrorStage.PIPELINE,
        max_attempts: int = MAX_ATTEMPTS,
        has_emitted: Callable[[], bool] | None = None,
        on_retry: Callable[[], None] | None = None,
    ) -> RequestResult:
        """직접 지정한 입력과 시스템 프롬프트로 응답 요청 후 답변 반환.

        반환값: (답변, 성공 여부, 입력 토큰 수, 출력 토큰 수, 종료 사유).
        사용량을 받지 못한 경우 토큰 수는 None. 이전 대화 추가와 결과 파싱은 생략.
        run_id: 실행 ID. stop(run_id)로 중지할 요청은 같은 ID 전달 필요.
        log_call: 일반 요청 로그 함수 호출 여부. interruptible: stop으로 중지 가능 여부.
        대화 압축 시 두 설정 모두 False로 지정해 일반 로그를 생략하고 압축 완료까지 수신.
        출력 상한(length)으로 끝나면 같은 입력으로 최대 max_attempts회 요청 후 length_failed 반환.
        """
        if max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        with self._request_scope(run_id, interruptible=interruptible) as stop_signal:
            if stop_signal.is_set() and (
                interruptible or self._stop_event is not stop_signal
            ):
                return "", False, 0, 0, "stopped"
            chat_input = (
                self._chat_input(run_id, input_, system_prompt, max_tokens)
                if stage == ErrorStage.ANSWER
                else ContextInput(text=input_)
            )
            if interruptible and stop_signal.is_set():
                return "", False, 0, 0, "stopped"
            input_tokens: int | None = 0
            output_tokens: int | None = 0
            last_output = ""
            for attempt in range(1, max_attempts + 1):
                output: list[str] = []
                attempt_failure: str | None = None
                started = monotonic()
                try:
                    result = self._generate(
                        chat_input.text,
                        system_prompt,
                        stop_signal=stop_signal,
                        output=output,
                        max_tokens=max_tokens,
                        on_token=on_token,
                        interruptible=interruptible,
                    )
                    if not result[1]:
                        attempt_failure = result[4]
                except Exception as error:
                    info = describe_error(error, stage)
                    logging.getLogger(__name__).warning(
                        "Manual model attempt failed run_id=%s code=%s stage=%s attempt=%s",
                        run_id,
                        info.code,
                        info.stage,
                        attempt,
                        exc_info=(type(error), error, error.__traceback__),
                    )
                    attempt_failure = (
                        "timeout"
                        if isinstance(error, TimeoutError)
                        else "parse_failed"
                        if isinstance(error, ModelResponseError)
                        else "unavailable"
                        if isinstance(error, ConnectionError)
                        else None
                    )
                    raise
                finally:
                    if log_call:
                        self._log_call(
                            run_id,
                            input_,
                            "".join(output),
                            prompt_idx=None,
                            prompt_version=None,
                            elapsed_ms=(monotonic() - started) * 1000,
                            format_valid=None,
                            failure_reason=attempt_failure,
                            attempt=attempt,
                            stage=stage,
                            context_reference=chat_input.reference,
                        )
                input_tokens = (
                    input_tokens + result[2]
                    if input_tokens is not None and result[2] is not None
                    else None
                )
                output_tokens = (
                    output_tokens + result[3]
                    if output_tokens is not None and result[3] is not None
                    else None
                )
                last_output = result[0] or last_output
                if interruptible and stop_signal.is_set():
                    return last_output, False, input_tokens, output_tokens, "stopped"
                if result[4] != "length":
                    return result[0], result[1], input_tokens, output_tokens, result[4]
                already_emitted = (
                    has_emitted() if has_emitted is not None else bool(result[0])
                )
                if on_token is not None and already_emitted:
                    # 이미 스트림으로 토큰을 보낸 경우 재시도로 중복 본문이 이어 붙는 것을 방지
                    return "", False, input_tokens, output_tokens, "length_failed"
                if attempt < max_attempts and on_retry is not None:
                    on_retry()
            return "", False, input_tokens, output_tokens, "length_failed"

    def _generate(
        self,
        input_: str,
        system_prompt: str,
        *,
        stop_signal: Event,
        output: list[str],
        max_tokens: int,
        on_token: Callable[[str], None] | None = None,
        interruptible: bool = True,
        generation_errors: list[Exception] | None = None,
    ) -> RequestResult:
        """별도 스레드에서 생성 중인 답변을 받아 본문, 사용량 및 종료 사유 반환.

        output: 수신한 답변 조각 목록. on_token: 답변 일부를 받을 때 실행할 함수.
        중지 시 지금까지 받은 답변과 stopped 반환. 수신 오류 발생 시 예외 전달.
        interruptible=False일 때 중지 신호는 무시하지만 응답 대기 시간 제한은 유지.
        generation_errors: 모델 요청·수신 오류 목록. 화면 출력 함수의 오류와 구분용.
        결과 파싱, 이전 대화 저장 및 로그 기록은 이 함수를 호출한 함수에서 처리.
        """
        if generation_errors is None:
            generation_errors = []
        if not 0 < max_tokens <= MAX_OUTPUT_TOKENS:
            raise ValueError("max_tokens must be between 1 and 5000")
        deadline = monotonic() + self._timeout
        while not self._busy.acquire(timeout=0.05):
            with self._state_lock:
                if self._closed:
                    raise RunnerUnavailableError("Runner is closed")
            if interruptible and stop_signal.is_set():
                return "", False, 0, 0, "stopped"
            if monotonic() >= deadline:
                raise TimeoutError("Model cleanup wait timed out")
        with self._state_lock:
            if self._closed:
                self._busy.release()
                raise RunnerUnavailableError("Runner is closed")
            if interruptible and stop_signal.is_set():
                self._busy.release()
                return "", False, 0, 0, "stopped"
        try:
            # 시스템 프롬프트·입력·채팅 형식·최대 출력을 모두 포함한 예산 확인
            prompt_tokens = sum(
                len(
                    self._llm.tokenize(
                        text.encode("utf-8"), add_bos=False, special=True
                    )
                )
                for text in (system_prompt, input_)
            )
        except BaseException as exc:
            self._busy.release()
            if isinstance(exc, Exception):
                generation_errors.append(exc)
            raise
        if prompt_tokens + PROMPT_MARGIN + max_tokens > N_CTX:
            self._busy.release()
            return "", False, 0, 0, "context_full"
        # 수신 스레드 종료 신호. 요청 전체의 중지 신호와 구분
        cancel = Event()
        # 수신한 응답, 발생한 예외 또는 수신 완료 표시(None)를 전달할 큐
        events: Queue[dict[str, Any] | Exception | None] = Queue()

        def receive() -> None:
            """모델 응답과 수신 중 발생한 예외를 큐로 전달.

            별도 스레드에서 응답을 받아 요청 함수가 중지 신호를 확인할 수 있도록 분리.
            수신 종료 후 모델 잠금을 해제하고 None으로 수신 완료 전달.
            """
            try:
                if interruptible and stop_signal.is_set():
                    return
                stream = self._llm.create_chat_completion(
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": input_},
                    ],
                    stream=True,
                    max_tokens=max_tokens,
                )
                with closing(stream):
                    for chunk in stream:
                        if cancel.is_set() or (interruptible and stop_signal.is_set()):
                            break
                        events.put(chunk)
            except Exception as exc:
                # 큐를 통해 수신 스레드의 예외를 요청 함수로 전달
                events.put(exc)
            finally:
                self._busy.release()
                events.put(None)

        deadline = monotonic() + self._timeout
        worker = Thread(target=receive, daemon=True)
        try:
            worker.start()
        except RuntimeError:
            self._busy.release()
            raise
        text = output
        input_tokens = output_tokens = None
        finish_reason = None
        try:
            while True:
                if interruptible and stop_signal.is_set():
                    return "".join(text), False, input_tokens, output_tokens, "stopped"
                if monotonic() >= deadline:
                    error = TimeoutError("Local LLM request exceeded its time limit")
                    generation_errors.append(error)
                    raise error
                try:
                    event = events.get(timeout=0.05)
                except Empty:
                    continue
                # 응답 대기 중 중지 신호가 설정됐을 수 있으므로 다시 확인
                if interruptible and stop_signal.is_set():
                    return "".join(text), False, input_tokens, output_tokens, "stopped"
                if isinstance(event, Exception):
                    generation_errors.append(event)
                    raise event
                if event is None:
                    answer = "".join(text)
                    if finish_reason is None:
                        if not answer.strip():
                            error = ModelResponseError("Local LLM returned no response")
                        else:
                            error = ModelResponseError(
                                "Local LLM stream ended without a finish reason"
                            )
                        generation_errors.append(error)
                        raise error
                    success = finish_reason == "stop"
                    return answer, success, input_tokens, output_tokens, finish_reason
                # 답변 없이 사용량만 포함한 마지막 응답도 처리
                usage = event.get("usage") or {}
                input_tokens = usage.get("prompt_tokens", input_tokens)
                output_tokens = usage.get("completion_tokens", output_tokens)
                choices = event.get("choices") or []
                if choices:
                    piece = choices[0].get("delta", {}).get("content") or ""
                    if piece:
                        text.append(piece)
                        if on_token is not None:
                            # 한 번에 받은 문자열은 여러 토큰을 포함할 수 있음
                            on_token(piece)
                    finish_reason = choices[0].get("finish_reason") or finish_reason
        finally:
            cancel.set()

    def request(
        self,
        run_id: int | str | None,
        input_: str,
        prompt_idx: PromptIdx | str,
        chat_id: int | str | None,
        *,
        use_context: bool = False,
        system_prompt: str | None = None,
        prompt_version: str | None = None,
        max_tokens: int = MAX_OUTPUT_TOKENS,
        on_token: Callable[[str], None] | None = None,
    ) -> ParsedRequestResult:
        """작업별 응답 요청, 결과 파싱 및 최종 대화 저장.

        run_id: 실행 ID. prompt_idx: 작업 종류. chat_id: 채팅 ID.
        use_context=True인 경우 해당 실행, 채팅 및 작업에 저장된 이전 대화를 함께 사용.
        출력 형식 오류, 연결·수신 오류, 타임아웃 또는 생성 실패 시 같은 입력으로 최대 3회 요청.
        중지 요청은 재시도 없이 반환. 타임아웃 뒤에는 이전 수신 정리 후 다음 요청 진행.
        성공 시 (파싱 결과, True, 총 입력 토큰 수, 총 출력 토큰 수, 종료 사유) 반환.
        3회 모두 실패하면 마지막 실패에 따라 length_failed, parse_failed, unavailable 반환.
        입력 설정이나 화면 출력 함수의 오류는 즉시 전달.
        프롬프트 미로드(RuntimeError)·미등록 키(KeyError)는 모델 재시도 없이 즉시 전달.
        """
        prompt_idx = PromptIdx(prompt_idx)
        # 직접 전달한 프롬프트가 없으면 공유 관리자로 본문과 버전을 각각 조회
        if system_prompt is None:
            if self.prompt_manager is None:
                raise NotImplementedError(
                    "PromptManager is not connected; pass prompt_manager or system_prompt"
                )
            system_prompt = self.prompt_manager.get_prompt(prompt_idx)
            if prompt_version is None:
                prompt_version = self.prompt_manager.get_version()
        with self._request_scope(run_id) as stop_signal:
            if stop_signal.is_set():
                return None, False, 0, 0, "stopped"
            context_id = None
            manager = None
            model_input = input_
            if use_context:
                if chat_id is None:
                    raise ValueError("컨텍스트를 사용하는 작업에는 chat_id가 필요함")
                input_limit = self.get_input_limit(system_prompt, max_tokens=max_tokens)
                if len(self.tokenize(input_)) > input_limit:
                    return None, False, 0, 0, "context_full"
                manager = self.get_context_manager(run_id)
                context_id = manager.get_id(chat_id, prompt_idx)
                context = manager.get_context(context_id)
                if context:
                    model_input = (
                        f"Previous context:\n{context}\n\nCurrent input:\n{input_}"
                    )
                    # 새 입력과 출력 공간까지 포함해 넘칠 경우 모델 요청 전에 기존 대화 압축
                    if len(self.tokenize(model_input)) > input_limit:
                        compacted = manager.compact_context(context_id, run_id=run_id)
                        if stop_signal.is_set():
                            return "", False, 0, 0, "stopped"
                        if not compacted:
                            return None, False, 0, 0, "length_failed"
                        context = manager.get_context(context_id)
                        model_input = (
                            f"Previous context:\n{context}\n\nCurrent input:\n{input_}"
                        )
            chat_input = (
                self._chat_input(
                    run_id, model_input, system_prompt, max_tokens, chat_id=chat_id
                )
                if prompt_idx in {PromptIdx.NEEDS, PromptIdx.JUDGE, PromptIdx.WRITE}
                else ContextInput(text=model_input)
            )
            model_input = chat_input.text
            if stop_signal.is_set():
                return None, False, 0, 0, "stopped"
            # 재생성에도 같은 입력 사용. 최종 응답까지 이전 대화 내용은 유지
            input_tokens: int | None = 0
            output_tokens: int | None = 0
            last_output = ""
            failure_reason = "parse_failed"
            for attempt in range(1, MAX_ATTEMPTS + 1):
                if stop_signal.is_set():
                    return last_output, False, input_tokens, output_tokens, "stopped"
                output: list[str] = []
                generation_errors: list[Exception] = []  # 모델 요청·수신 중 발생한 오류
                format_valid = None
                attempt_failure: str | None = None
                started = monotonic()
                try:
                    try:
                        result = self._generate(
                            model_input,
                            system_prompt,
                            output=output,
                            max_tokens=max_tokens,
                            on_token=on_token,
                            stop_signal=stop_signal,
                            generation_errors=generation_errors,
                        )
                    except Exception:
                        # 모델 요청·수신 실패만 재시도. 입력 설정이나 화면 출력 함수의 오류는 전달
                        if not generation_errors:
                            raise
                        input_tokens = output_tokens = None
                        cause = generation_errors[-1]
                        logging.getLogger(__name__).warning(
                            "Local model attempt failed run_id=%s task=%s attempt=%s",
                            run_id,
                            prompt_idx,
                            attempt,
                            exc_info=(type(cause), cause, cause.__traceback__),
                        )
                        failure_reason = (
                            "timeout"
                            if isinstance(cause, TimeoutError)
                            else "parse_failed"
                            if isinstance(cause, ModelResponseError)
                            else "unavailable"
                        )
                        attempt_failure = failure_reason
                        last_output = "".join(output) or last_output
                        if stop_signal.is_set():
                            return last_output, False, None, None, "stopped"
                        continue
                    # 재생성을 포함한 총 사용량. 사용량을 받지 못한 요청이 있으면 None
                    input_tokens = (
                        input_tokens + result[2]
                        if input_tokens is not None and result[2] is not None
                        else None
                    )
                    output_tokens = (
                        output_tokens + result[3]
                        if output_tokens is not None and result[3] is not None
                        else None
                    )
                    if result[4] == "stopped" or stop_signal.is_set():
                        # 중지 시 지금까지 받은 답변 반환. 파싱·재생성·이전 대화 추가는 생략
                        return (
                            result[0] or last_output,
                            False,
                            input_tokens,
                            output_tokens,
                            "stopped" if stop_signal.is_set() else result[4],
                        )
                    if not result[1]:
                        attempt_failure = result[4]
                        last_output = result[0]
                        if result[4] == "context_full":
                            return (
                                None,
                                False,
                                input_tokens,
                                output_tokens,
                                "context_full",
                            )
                        failure_reason = (
                            "length_failed" if result[4] == "length" else "parse_failed"
                        )
                        continue
                    # 출력 형식 오류만 재시도. 파서 내부 코드의 오류는 호출자에게 전달
                    try:
                        parsed = parser(result[0], prompt_idx)
                    except OutputFormatError as error:
                        logging.getLogger(__name__).warning(
                            "Model parse failed run_id=%s task=%s attempt=%s",
                            run_id,
                            prompt_idx,
                            attempt,
                            exc_info=(type(error), error, error.__traceback__),
                        )
                        format_valid = False
                        failure_reason = "parse_failed"
                        attempt_failure = failure_reason
                        last_output = result[0]
                        if stop_signal.is_set():
                            return (
                                result[0],
                                False,
                                input_tokens,
                                output_tokens,
                                "stopped",
                            )
                        continue
                    format_valid = True
                finally:
                    # 요청마다 새 입력, 모델이 생성한 답변 및 형식 검사 결과로 로그 함수 호출
                    self._log_call(
                        run_id,
                        input_,
                        "".join(output),
                        prompt_idx=prompt_idx,
                        prompt_version=prompt_version,
                        elapsed_ms=(monotonic() - started) * 1000,
                        format_valid=format_valid,
                        failure_reason=attempt_failure,
                        attempt=attempt,
                        context_reference=chat_input.reference,
                    )
                if stop_signal.is_set():
                    return result[0], False, input_tokens, output_tokens, "stopped"
                if manager is not None and context_id is not None:
                    # 입력과 형식 검사를 통과한 최종 답변만 이전 대화에 한 번 추가
                    appended = manager.append(
                        context_id,
                        f"\nUser: {input_}\nAssistant: {result[0]}\n",
                        run_id=run_id,
                    )
                    if not appended and not stop_signal.is_set():
                        return (
                            None,
                            False,
                            input_tokens,
                            output_tokens,
                            "compaction_failed",
                        )
                # 대화 압축 중 중지 신호를 받으면 요약 저장을 마친 뒤 요청 중지
                if stop_signal.is_set():
                    return result[0], False, input_tokens, output_tokens, "stopped"
                return parsed, True, input_tokens, output_tokens, result[4]
            if stop_signal.is_set():
                return last_output, False, input_tokens, output_tokens, "stopped"
            return None, False, input_tokens, output_tokens, failure_reason

    def regen(
        self,
        input_: str,
        system_prompt: str,
        *,
        run_id: int | None = None,
        use_context: bool = False,
        context_id: int | None = None,
        max_tokens: int = MAX_OUTPUT_TOKENS,
        on_token: Callable[[str], None] | None = None,
    ) -> RequestResult:
        """같은 입력과 시스템 프롬프트로 답변 재생성.

        반환값은 manual_request와 같은 순서의 튜플.
        use_context=True인 경우 run_id의 context_id에 저장된 이전 대화를 입력 앞에 추가.
        이전 출력이나 수정 지시는 추가하지 않고 결과 파싱과 이전 대화 저장도 생략.
        로그에는 이번 입력과 새로 생성한 답변만 전달.
        length 종료만 최대 3회 재시도. 나머지 요청 오류는 예외 전달.
        """
        model_input = input_
        if use_context:
            if context_id is None:
                raise ValueError("컨텍스트를 사용하는 재생성에는 context_id가 필요함")
            if run_id is None:
                raise ValueError("컨텍스트를 사용하는 재생성에는 run_id가 필요함")
            context = self.get_context_manager(run_id).get_context(context_id)
            if context:
                model_input = (
                    f"Previous context:\n{context}\n\nCurrent input:\n{input_}"
                )
        with self._request_scope(run_id) as stop_signal:
            if stop_signal.is_set():
                return "", False, 0, 0, "stopped"
            input_tokens: int | None = 0
            output_tokens: int | None = 0
            last_output = ""
            for _ in range(MAX_ATTEMPTS):
                output: list[str] = []
                started = monotonic()
                try:
                    result = self._generate(
                        model_input,
                        system_prompt,
                        stop_signal=stop_signal,
                        output=output,
                        max_tokens=max_tokens,
                        on_token=on_token,
                    )
                finally:
                    self._log_call(
                        run_id,
                        input_,
                        "".join(output),
                        prompt_idx=None,
                        prompt_version=None,
                        elapsed_ms=(monotonic() - started) * 1000,
                        format_valid=None,
                    )
                input_tokens = (
                    input_tokens + result[2]
                    if input_tokens is not None and result[2] is not None
                    else None
                )
                output_tokens = (
                    output_tokens + result[3]
                    if output_tokens is not None and result[3] is not None
                    else None
                )
                last_output = result[0] or last_output
                if stop_signal.is_set():
                    return last_output, False, input_tokens, output_tokens, "stopped"
                if result[4] != "length":
                    return result[0], result[1], input_tokens, output_tokens, result[4]
                if on_token is not None and result[0]:
                    # 이미 스트림으로 토큰을 보낸 경우 재시도로 중복 본문이 이어 붙는 것을 방지
                    return "", False, input_tokens, output_tokens, "length_failed"
            return "", False, input_tokens, output_tokens, "length_failed"

    def _log_call(
        self,
        run_id: int | None,
        new_input: str,
        output: str,
        *,
        prompt_idx: PromptIdx | None,
        prompt_version: str | None,
        elapsed_ms: float,
        format_valid: bool | None,
        failure_reason: str | None = None,
        attempt: int | None = None,
        stage: ErrorStage = ErrorStage.PIPELINE,
        context_reference: ContextUse | None = None,
    ) -> None:
        """요청 정보와 새 입력·답변의 로그 저장.

        저장 대상: 실행 ID, 작업 종류, 프롬프트 버전, 소요 시간, 형식 검사 결과, 입력 및 답변.
        저장소를 주입하고 실행 ID가 있는 호출만 기록한다.
        """
        if self.chat_manager is not None and run_id is not None:
            from ..data.chat_manager import StorageError

            try:
                self.chat_manager.log_event(
                    run_id,
                    "llm_call",
                    {
                        "prompt_idx": prompt_idx,
                        "prompt_version": prompt_version,
                        "elapsed_ms": elapsed_ms,
                        "format_valid": format_valid,
                        "input": new_input,
                        "output": output,
                        "context": context_reference.model_dump(mode="json")
                        if context_reference
                        else None,
                        "failure_reason": failure_reason,
                        "attempt": attempt,
                        "error": describe_error(
                            model_failure(
                                failure_reason,
                                ErrorStage(prompt_idx)
                                if prompt_idx in ErrorStage._value2member_map_
                                else stage,
                            )
                        ).model_dump(mode="json")
                        if failure_reason and failure_reason != "stopped"
                        else None,
                    },
                )
            except StorageError as error:
                # 취소된 작업 스레드가 뒤늦게 끝나도 최종 이벤트 뒤에 로그를 추가하지 않는다.
                if error.code != "RUN_FINISHED":
                    raise
        # format_valid: 형식 검사 결과. manual_request와 regen은 검사하지 않으므로 None
        # 저장 제외 항목: 이전 대화 전체, 시스템 프롬프트, 인증키

    def get_input_limit(
        self, system_prompt: str, *, max_tokens: int = MAX_OUTPUT_TOKENS
    ) -> int:
        """시스템 프롬프트, 채팅 형식 및 출력 공간을 제외한 최대 입력 토큰 수 반환.

        채팅 형식 여유분은 1,024토큰. 입력과 출력의 합계는 N_CTX 안에서 계산.
        """
        if not 0 < max_tokens <= MAX_OUTPUT_TOKENS:
            raise ValueError("max_tokens must be between 1 and 5000")
        return N_CTX - max_tokens - PROMPT_MARGIN - len(self.tokenize(system_prompt))

    def tokenize(self, text: str) -> list[int]:
        """응답 생성에 사용하는 모델로 문자열을 토큰 ID 목록으로 변환.

        ContextManager에서 반환된 목록의 길이로 저장된 대화의 토큰 수 계산.
        응답 수신 중이라면 모델 접근 잠금을 얻을 때까지 대기한 뒤 토큰화.
        """
        with self._busy:
            if self._closed:
                raise RuntimeError("Runner is closed")
            return self._llm.tokenize(text.encode("utf-8"), add_bos=False, special=True)

    def is_stopped(self, run_id: int | str) -> bool:
        """해당 실행 ID에 중지 신호가 기록되어 있는지 확인."""
        with self._request_condition:
            return run_id in self._stopped_runs

    def stop(self, run_id: int | str) -> None:
        """실행 ID가 일치하는 진행·대기 요청에 중지 신호 전달 후 즉시 반환.

        다른 스레드에서 호출 가능. 생성 함수에서 신호 확인 후 받은 답변까지 반환.
        진행 중인 요청이 없더라도 실행 ID를 기록해 이후 새 요청 진입을 막는다.
        대화 압축 중에는 압축 완료 후 중지 처리. 원격 서버의 생성 작업 취소는 별도 기능.
        """
        with self._request_condition:
            self._stopped_runs[run_id] = None
            while len(self._stopped_runs) > 512:
                self._stopped_runs.pop(next(iter(self._stopped_runs)))
            if self._active_run_id == run_id and self._stop_event is not None:
                self._stop_event.set()
            for pending_run_id, stop_signal in self._pending_requests:
                if pending_run_id == run_id:
                    stop_signal.set()
            self._request_condition.notify_all()

    def close(self) -> None:
        """Runner 사용을 종료하고 진행 중인 수신이 끝나면 모델 자원 해제.

        중지 신호 전달 후 모델 접근 잠금을 얻을 때까지 대기.
        프로그램 종료 시 호출. 종료 후 같은 객체로 새 요청 불가.
        """
        with self._request_condition:
            self._closed = True
            if self._stop_event is not None:
                self._stop_event.set()
            self._request_condition.notify_all()
        # 진행 중인 생성·토큰화가 끝난 후 모델 메모리 해제
        # stop은 즉시 반환. close는 진행 중인 작업이 끝날 때까지 대기
        with self._busy:
            if self._llm is not None:
                self._llm.close()
        with self._context_lock:
            self.context_managers.clear()
            self._chat_contexts.clear()
            self._chat_bindings.clear()

    def __enter__(self) -> LocalLLMRunner:
        """with 문에서 사용할 현재 객체 반환. 모델 준비는 생성자에서 처리."""
        return self

    def __exit__(self, *_: object) -> None:
        """with 블록 종료 시 close 호출. 블록에서 발생한 예외는 호출자에게 전달."""
        self.close()
