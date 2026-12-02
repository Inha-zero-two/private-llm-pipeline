"""최종 답변의 스트리밍과 동적 프롬프트 버전 전달 검증."""

from unittest.mock import Mock

from app.data.dynamic_prompt_chooser import DynamicPromptChooser
from app.models.enums import PromptIdx
from app.models.errors import ErrorStage
from app.pipeline.answer_generator import AnswerGenerator


def test_answer_streams_with_dynamic_examples_and_version(
    dynamic_chooser: DynamicPromptChooser,
) -> None:
    runner = Mock()

    def respond(*args: object, **kwargs: object) -> tuple[str, bool, int, int, str]:
        on_token = kwargs["on_token"]
        on_token("지원동기는 ")
        on_token("경험과 연결하세요.")
        return "지원동기는 경험과 연결하세요.", True, 1, 1, "stop"

    runner.manual_request.side_effect = respond
    generator = AnswerGenerator(
        runner, dynamic_prompt_chooser=dynamic_chooser, dynamic_top_n=2
    )
    assert list(generator.generate("지원동기 질문", "구성 방법", 7, 3)) == [
        "지원동기는 ",
        "경험과 연결하세요.",
    ]
    call = runner.manual_request.call_args
    dynamic_chooser.build_prompt.assert_called_once_with(
        PromptIdx.ANSWER, call.args[0], 2, run_id=7
    )
    assert "[메모]\n구성 방법" in call.args[0]
    assert call.kwargs["stage"] == ErrorStage.ANSWER
    assert "+dyn:" in call.kwargs["prompt_version"]
