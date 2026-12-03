"""외부 프롬프트 선택과 전송에 검사된 요청문만 사용한다."""

import json

import httpx

from app.data.dynamic_prompt_chooser import DynamicPromptChooser
from app.data.prompt_manager import PromptManager
from app.models.enums import PromptIdx
from app.models.schemas import PDItem
from app.runtime.frontier_client import FrontierClient


def test_frontier_selects_from_sanitized_request_without_private_table_values(
    dynamic_chooser: DynamicPromptChooser,
) -> None:
    payloads: list[dict] = []

    def respond(request: httpx.Request) -> httpx.Response:
        payloads.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "전문가 답변"}],
                    }
                ],
                "usage": {"input_tokens": 10, "output_tokens": 5},
            },
        )

    client = FrontierClient(
        PromptManager(),
        dynamic_prompt_chooser=dynamic_chooser,
        dynamic_top_n=2,
        api_key="sk-test",
        env_file=None,
        web_search=False,
        transport=httpx.MockTransport(respond),
    )
    request = "대학생의 포트폴리오 구성법을 설명해 주세요."
    private = "LOCAL_ONLY_PRIVATE_NAME_923"
    reply = client.send(
        7, request, [PDItem(pd_id=91, text=private, category=0)], ["구성법"]
    )
    assert reply.answer == "전문가 답변"
    dynamic_chooser.build_prompt.assert_called_once_with(
        PromptIdx.FRONTIER, request, 2, run_id=7
    )
    assert payloads[0]["instructions"].startswith(
        PromptManager().get_prompt(PromptIdx.FRONTIER) + "\n\n"
    )
    assert private not in json.dumps(payloads, ensure_ascii=False)
    assert payloads[0]["input"][-1]["content"] == request
    # 컨텍스트 결정은 기존 need 비교를 유지하며 모델·임베딩 호출을 추가하지 않는다.
    dynamic_chooser.build_prompt.reset_mock()
    assert client.decide_context(7, ["구성법"]) == "keep"
    dynamic_chooser.build_prompt.assert_not_called()
