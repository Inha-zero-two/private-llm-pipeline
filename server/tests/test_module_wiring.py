"""실제 백엔드 모듈 연결 검사. 모델 전송과 미구현 모듈만 테스트 대역 사용."""

import asyncio
import json
from collections import deque
from collections.abc import Iterator
from typing import Any
from unittest.mock import Mock, call

import pytest

from app.data.prompt_manager import PromptManager
from app.main import Main
from app.models.enums import EndReason, PromptIdx
from app.models.llm_results import DetectedItem, JudgeResult, Rule
from app.models.schemas import PrivacySetting, StartedRun
from app.pipeline.planner import Plan, Planner
from app.privacy.pd_detector import PDDetector, PDItem
from app.runtime.local_llm_runner import LocalLLMRunner
from app.runtime.local_res_parser import OutputFormatError, parser


class ScriptedLlama:
    """실제 Runner의 스트림 수신·파싱을 통과시키는 모델 전송 대역."""

    def __init__(self) -> None:
        self.outputs: deque[str] = deque(["OK"])
        self.messages: list[list[dict[str, str]]] = []

    def tokenize(self, text: bytes, **kwargs: Any) -> list[int]:
        return list(range(len(text.decode("utf-8"))))

    def create_chat_completion(
        self, *, messages: list[dict[str, str]], **kwargs: Any
    ) -> Iterator[dict[str, Any]]:
        self.messages.append(messages)
        yield {
            "choices": [
                {"delta": {"content": self.outputs.popleft()}, "finish_reason": "stop"}
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        }

    def close(self) -> None:
        pass


@pytest.fixture
def connected(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[LocalLLMRunner, ScriptedLlama]]:
    model = ScriptedLlama()
    monkeypatch.setattr(
        "src.localLLM_API_proxy.llama_wrapper.Llama", Mock(return_value=model)
    )
    with LocalLLMRunner(prompt_manager=PromptManager()) as runner:
        yield runner, model


def test_detector_and_planner_use_prompts_and_parser(
    connected: tuple[LocalLLMRunner, ScriptedLlama], monkeypatch: pytest.MonkeyPatch
) -> None:
    """검출·분류·판단이 공용 프롬프트와 파서를 사용하고 실행 ID와 버전을 기록한다."""
    runner, model = connected
    log_call = Mock()
    monkeypatch.setattr(runner, "_log_call", log_call)
    model.outputs.extend(
        [
            '{"items": [{"text": "김민수", "category": 0}]}',
            '{"needs": ["지원동기 구성"]}',
            '{"enough": false, "needConsent": true, '
            '"consentItems": [1, 2, 3, 999, 1], "needIdx": [0]}',
        ]
    )
    question = "김민수의 지원동기를 작성해 줘"
    detector, planner = PDDetector(runner), Planner(runner)
    items = detector.detect(1, 1, 1, question)
    assert items == [PDItem(text="김민수", category=0)]
    assert planner.list_needs(question, 1, 1) == ["지원동기 구성"]
    table = [
        items[0].model_copy(update={"pd_id": 1}),
        PDItem(pd_id=2, text="허용 항목", category=2, allowed=True),
        PDItem(pd_id=3, text="거부 항목", category=2, allowed_by="denied"),
    ]
    needs = planner.list_needs(question, 1, 1, needs=["지원동기 구성"])
    plan = planner.judge(question, "Answers:", table, 1, 1, needs)
    assert type(plan) is Plan
    assert not plan.enough and plan.need_consent
    assert plan.consent_items == [1]
    assert plan.need == ["지원동기 구성"]
    prompts = runner.prompt_manager
    assert prompts is not None
    stages = [PromptIdx.DETECT, PromptIdx.NEEDS, PromptIdx.JUDGE]
    assert [messages[0]["content"] for messages in model.messages[1:]] == [
        prompts.get_prompt(stage) for stage in stages
    ]
    assert "[Memo]\nAnswers:" in model.messages[-1][1]["content"]
    assert "id=1" in model.messages[-1][1]["content"]
    assert [entry.args[0] for entry in log_call.call_args_list] == [1] * 3
    assert [entry.kwargs["prompt_version"] for entry in log_call.call_args_list] == [
        prompts.get_version()
    ] * 3


def test_legacy_rule_uses_original_preference_and_keeps_standard_category(
    connected: tuple[LocalLLMRunner, ScriptedLlama],
) -> None:
    runner, model = connected
    setting = PrivacySetting(
        text="삼성 공정 정보를 보호해 줘",
        rules=[Rule(target="회사", action="deny", scope="item")],
    )
    question = "삼성전자 공정 전압은 0.62V야"
    model.outputs.append(
        '{"items":[{"text":"삼성전자","category":3},'
        '{"text":"삼성전자","category":2},{"text":"0.62V","category":3}]}'
    )
    found = PDDetector(runner).detect(1, 1, 1, question, setting)
    assert [(item.text, item.category) for item in found] == [
        ("삼성전자", 2),
        ("0.62V", 3),
    ]
    assert setting.text in model.messages[-1][0]["content"]
    assert model.messages[-1][1]["content"] == question
    model.outputs.append('{"items":[{"text":"설정에만 있는 원문","category":3}]}')
    with pytest.raises(RuntimeError):
        PDDetector(runner).detect(2, 1, 2, question, setting)


def test_unnamed_prose_deny_rule_prompt_and_exact_substring_check(
    connected: tuple[LocalLLMRunner, ScriptedLlama],
) -> None:
    """고유명사가 없는 보호 규칙에서도 산문형 내용 구절을 검출하고 환각은 거부한다."""
    runner, model = connected
    detect_en = (
        "Any specific content, descriptions, statements, plans, facts, or values "
        "describing the user's ongoing project (including unnamed my/our/this project references)"
    )
    setting = PrivacySetting(
        text="내가 하고 있는 프로젝트의 세부 내용에 대해서도 공개하면 안됨.",
        rules=[
            Rule(
                target="프로젝트 세부 내용",
                scope="category",
                action="deny",
                detect_en=detect_en,
            )
        ],
    )
    question = (
        "이번 새 프로젝트는 음성 합성 기술을 쓰는 거거든? "
        "이걸로 노인들의 통화 음성을 분석해보고 싶어."
    )
    atomic_spans = ["음성 합성 기술", "노인들의 통화 음성을 분석"]
    model.outputs.append(
        json.dumps(
            {"items": [{"text": span, "category": 3} for span in atomic_spans]},
            ensure_ascii=False,
        )
    )

    found = PDDetector(runner).detect(1, 1, 1, question, setting)
    assert [(item.text, item.category) for item in found] == [
        (span, 3) for span in atomic_spans
    ]

    system_prompt = model.messages[-1][0]["content"]
    assert '"protected_targets"' in system_prompt
    assert detect_en in system_prompt
    assert "새 프로젝트" in system_prompt
    assert "FULL-MESSAGE MULTI-SENTENCE SCAN" in system_prompt
    assert "NO concrete entity, quote, code line, or value" not in system_prompt

    model.outputs.append('{"items":[{"text":"프로젝트 세부 내용","category":3}]}')
    with pytest.raises(RuntimeError):
        PDDetector(runner).detect(2, 1, 2, question, setting)


def test_parser_uses_judge_result_and_requires_all_model_output_fields() -> None:
    """완전한 별칭·필드명 입력은 허용하고 필수 필드 누락과 잘못된 자료형은 거부한다."""
    result = parser(
        '{"enough": false, "needConsent": false, "consentItems": [], "needIdx": [1]}',
        PromptIdx.JUDGE,
    )
    assert type(result) is JudgeResult
    assert result.need_idx == [1]
    assert Plan(enough=True).need == []  # Planner 직접 사용 시 기본값 유지
    complete = result.model_dump()
    assert parser(json.dumps(complete), PromptIdx.JUDGE) == result
    for field in JudgeResult.model_fields:
        incomplete = {key: value for key, value in complete.items() if key != field}
        with pytest.raises(OutputFormatError):
            parser(json.dumps(incomplete), PromptIdx.JUDGE)
    with pytest.raises(OutputFormatError):
        parser(
            '{"enough": "true", "needConsent": false, "consentItems": [], "needIdx": []}',
            PromptIdx.JUDGE,
        )
    with pytest.raises(OutputFormatError):  # 번호는 0 이상의 정수
        parser(
            '{"enough": false, "needConsent": false, "consentItems": [], "needIdx": [-1]}',
            PromptIdx.JUDGE,
        )


def test_parser_recovers_trailing_period_and_missing_outer_brace() -> None:
    """닫는 중괄호 뒤 마침표(}.)나 마지막 '}' 누락만 복구하고 앞선 설명문은 계속 거부한다."""
    assert parser(
        '{"items": [{"text": "윤서아", "category": 0}]}.',
        PromptIdx.DETECT,
    ) == [DetectedItem(text="윤서아", category=0)]
    assert parser(
        '{"items": [{"text": "윤서아", "category": 0}]',
        PromptIdx.DETECT,
    ) == [DetectedItem(text="윤서아", category=0)]
    with pytest.raises(OutputFormatError):
        parser('설명: {"items": []}', PromptIdx.DETECT)


@pytest.mark.parametrize("stage", ["detect", "needs", "judge"])
def test_invalid_model_output_propagates_after_runner_retries(
    connected: tuple[LocalLLMRunner, ScriptedLlama], stage: str
) -> None:
    """각 단계의 잘못된 모델 출력은 Runner가 세 번 시도한 뒤 호출자에게 실패로 전달한다."""
    runner, model = connected
    model.outputs.extend(["invalid json"] * 3)
    with pytest.raises(RuntimeError):
        if stage == "detect":
            PDDetector(runner).detect(1, 1, 1, "질문")
        elif stage == "needs":
            Planner(runner).list_needs("질문", 1, 1)
        else:
            Planner(runner).judge("질문", "메모", [], 1, 1)
    assert len(model.messages) == 4  # 연결 확인 한 번 + 실제 작업 세 번


def test_explicit_prompt_and_results_remain_supported(
    connected: tuple[LocalLLMRunner, ScriptedLlama], monkeypatch: pytest.MonkeyPatch
) -> None:
    """직접 지정한 프롬프트·버전과 검출·분류·판단 결과를 그대로 사용할 수 있다."""
    runner, model = connected
    log_call = Mock()
    monkeypatch.setattr(runner, "_log_call", log_call)
    model.outputs.append('{"needs": ["직접 요청"]}')
    result = runner.request(
        1,
        "질문",
        PromptIdx.NEEDS,
        1,
        system_prompt="직접 지정",
        prompt_version="custom",
    )
    assert result[:2] == (["직접 요청"], True)
    assert model.messages[-1][0]["content"] == "직접 지정"
    assert log_call.call_args.kwargs["prompt_version"] == "custom"
    assert PDDetector(runner).detect(1, 1, 1, "질문", found_items=[]) == []
    planner = Planner(runner)
    assert planner.list_needs("질문", needs=["기존 결과"]) == ["기존 결과"]
    assert planner.judge("질문", "", [], raw_plan={"enough": True}).enough
    assert len(model.messages) == 2


def test_managed_prompts_work_with_context_isolation(
    connected: tuple[LocalLLMRunner, ScriptedLlama],
) -> None:
    """공용 프롬프트를 사용하면서 같은 실행의 대화는 이어 받고 다른 실행은 분리한다."""
    runner, model = connected
    model.outputs.extend(['{"needs": ["항목"]}'] * 3)
    for run_id, question in [
        (1, "첫 질문"),
        (1, "다음 질문"),
        (2, "새 질문"),
    ]:
        result = runner.request(run_id, question, PromptIdx.NEEDS, 1, use_context=True)
        assert result[1]
    assert "첫 질문" in model.messages[2][1]["content"]
    assert "다음 질문" in model.messages[2][1]["content"]
    assert model.messages[3][1]["content"] == "새 질문"


def test_main_calls_connected_modules(
    connected: tuple[LocalLLMRunner, ScriptedLlama], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Main이 실제 검출·분류·판단 모듈에 실행 ID를 전달하고 최종 답변을 저장한다."""
    runner, model = connected
    log_call = Mock()
    monkeypatch.setattr(runner, "_log_call", log_call)
    model.outputs.extend(
        [
            '{"items": []}',
            '{"needs": ["설명"]}',
            '{"enough": true, "needConsent": false, "consentItems": [], "needIdx": []}',
        ]
    )
    # dev에 없는 모듈만 대역으로 두어 Main → 실제 검출·분류·판단 경로 검사
    chat = Mock()
    chat.save_message.return_value = 2
    chat.start_turn.return_value = StartedRun(user_message_id=1, run_id=1)
    chat.get_pd_table.return_value = []
    chat.load_run_setting.return_value = PrivacySetting()
    memo, frontier, answer = Mock(), Mock(), Mock()
    memo.read_all.return_value = "Answers: 설명"
    frontier.check_connection.return_value = True
    answer.generate.return_value = iter(["답변"])
    main = Main(
        call_limit=1,
        regen_limit=1,
        budget_limit=1.0,
        local_llm_runner=runner,
        prompt_manager=runner.prompt_manager,
        pd_detector=PDDetector(runner),
        planner=Planner(runner),
        chat_manager=chat,
        memo_manager=memo,
        frontier_client=frontier,
        privacy_settings=Mock(setting_id=1),
        consent_manager=Mock(),
        request_writer=Mock(),
        leak_guard=Mock(),
        answer_generator=answer,
    )
    asyncio.run(main.run_pipeline(1, "질문"))
    assert [entry.args[0] for entry in log_call.call_args_list] == [1] * 3
    memo.set_needs.assert_called_once_with(["설명"])
    chat.finish_run.assert_called_once_with(
        1, EndReason.INFO_ENOUGH, 2, "Answers: 설명", notice=None
    )
    assert chat.save_message.call_args_list[-1] == call(1, "assistant", "답변")
    frontier.send.assert_not_called()


def test_task_context_and_regeneration_keep_run_chat_and_task_isolation(
    connected: tuple[LocalLLMRunner, ScriptedLlama],
) -> None:
    runner, model = connected
    model.outputs.extend(['{"needs": ["first"]}'] * 4 + ["regenerated"])
    assert runner.request(
        1, "private task history", PromptIdx.NEEDS, 10, use_context=True
    )[1]
    for run, task, chat in [
        (2, PromptIdx.NEEDS, 10),
        (1, PromptIdx.WRITE, 10),
        (1, PromptIdx.NEEDS, 11),
    ]:
        assert runner.request(run, "isolated input", task, chat, use_context=True)[1]
        assert "private task history" not in model.messages[-1][1]["content"]
    context = runner.get_context_manager(1).get_id(10, PromptIdx.NEEDS)
    assert runner.regen(
        "regenerate", "system", run_id=1, use_context=True, context_id=context
    )[1]
    assert "private task history" in model.messages[-1][1]["content"]
    assert "isolated input" not in model.messages[-1][1]["content"]
    runner.end_turn_context(1)
    assert 1 not in runner.context_managers
