"""A consumed SSE response must finish releasing its connection before returning."""

import asyncio
from threading import Event, Thread
from typing import Any

import httpx
import pytest

import llama_wrapper as wrapper


@pytest.mark.parametrize("exhaust", [False, True])
def test_sse_close_waits_for_connection_release_already_in_progress(
    exhaust: bool,
) -> None:
    closing, release, released, finished = Event(), Event(), Event(), Event()
    errors: list[BaseException] = []

    class DeferredClose(httpx.AsyncByteStream):
        async def __aiter__(self) -> Any:
            yield b'data: {"choices":[{"delta":{"content":"OK"}}]}\n\ndata: [DONE]\n\n'

        async def aclose(self) -> None:
            closing.set()
            while not release.is_set():
                await asyncio.sleep(0.001)
            released.set()

    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=DeferredClose(), request=request)

    client = wrapper.Llama(
        backend="remote",
        server_token="test-key",
        transport=httpx.MockTransport(handle),
    )
    stream = client.create_chat_completion([], stream=True)

    def finish() -> None:
        try:
            if exhaust:
                list(stream)
            else:
                stream.close()
        except BaseException as error:
            errors.append(error)
        finally:
            finished.set()

    worker = Thread(target=finish, daemon=True)
    try:
        assert next(stream)["choices"][0]["delta"]["content"] == "OK"
        assert closing.wait(2)
        worker.start()
        # Returning here would free a request slot while its connection is leaked.
        assert not finished.wait(0.05)
    finally:
        release.set()
        if worker.ident is not None:
            worker.join(2)
        stream.close()
        client.close()
    assert finished.is_set() and not errors
    assert released.is_set()
