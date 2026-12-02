import asyncio
from typing import Any

import pytest
from hypercorn.typing import ASGIReceiveCallable
from hypercorn.typing import ASGIReceiveEvent
from hypercorn.typing import ASGISendCallable
from hypercorn.typing import ASGISendEvent
from hypercorn.typing import Scope
from pydantic import Field

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.mutable_model import MutableModel
from imbue.mngr_forward.abandoned_streams import AbandonedHttp2StreamResetter
from imbue.mngr_forward.errors import MngrForwardError


class _OneChunkApp(FrozenModel):
    """ASGI app that starts a response, sends one chunk, and finishes it or not."""

    is_finishing: bool = Field(description="Whether the chunk is the response's final body message")

    async def __call__(self, scope: Scope, receive: ASGIReceiveCallable, send: ASGISendCallable) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": [], "trailers": False})
        await send({"type": "http.response.body", "body": b"one chunk", "more_body": not self.is_finishing})


class _RecordingSend(MutableModel):
    """An ASGI send that is not hypercorn's: it records what it is sent."""

    sent_message_types: list[str] = Field(default_factory=list, description="Type of each message sent")

    async def __call__(self, message: ASGISendEvent) -> None:
        self.sent_message_types.append(message["type"])


async def _receive_nothing() -> ASGIReceiveEvent:
    raise MngrForwardError("the app under test reads nothing")


def _http_scope(http_version: str) -> Any:
    return {"type": "http", "http_version": http_version}


@pytest.mark.parametrize(
    "http_version, is_finishing, is_warning_expected",
    [("2", False, True), ("2", True, False), ("1.1", False, False)],
    ids=["unfinished-over-http2", "finished-over-http2", "unfinished-over-http1"],
)
def test_resetter_off_hypercorn_warns_only_about_an_unfinished_http2_response(
    log_warnings: list[str], http_version: str, is_finishing: bool, is_warning_expected: bool
) -> None:
    """Without hypercorn behind ``send`` the resetter cannot reach the stream: it warns, and the response is as the app left it."""
    send = _RecordingSend()
    resetter = AbandonedHttp2StreamResetter(app=_OneChunkApp(is_finishing=is_finishing))

    asyncio.run(resetter(_http_scope(http_version), _receive_nothing, send))

    assert send.sent_message_types == ["http.response.start", "http.response.body"]
    reset_warnings = [warning for warning in log_warnings if "Could not reset an HTTP/2 stream" in warning]
    assert len(reset_warnings) == (1 if is_warning_expected else 0)
