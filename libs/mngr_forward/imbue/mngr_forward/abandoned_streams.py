from types import MethodType
from typing import Final

import h2.errors
import h2.exceptions
from hypercorn.protocol.h2 import H2Protocol
from hypercorn.protocol.http_stream import HTTPStream
from hypercorn.typing import ASGIFramework
from hypercorn.typing import ASGIReceiveCallable
from hypercorn.typing import ASGISendCallable
from hypercorn.typing import ASGISendEvent
from hypercorn.typing import Scope
from loguru import logger
from pydantic import Field

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.mutable_model import MutableModel

# The proxy failed to deliver a response it had started, which is a failure on
# the server's side. Chromium reports this and CANCEL alike, as
# net::ERR_HTTP2_PROTOCOL_ERROR.
_ABANDONED_STREAM_ERROR_CODE: Final[h2.errors.ErrorCodes] = h2.errors.ErrorCodes.INTERNAL_ERROR


class _ResponseProgress(MutableModel):
    """The ASGI ``send`` handed to an app, noting whether its response has started and whether it has finished."""

    send: ASGISendCallable = Field(frozen=True, description="The server's own send")
    is_started: bool = Field(default=False, description="Whether the response's start message has been sent")
    is_finished: bool = Field(default=False, description="Whether the response's final body message has been sent")

    async def __call__(self, message: ASGISendEvent) -> None:
        await self.send(message)
        match message["type"]:
            case "http.response.start":
                self.is_started = True
            case "http.response.body":
                if not message.get("more_body", False):
                    self.is_finished = True
            case _:
                pass


class AbandonedHttp2StreamResetter(FrozenModel):
    """ASGI wrapper that resets an HTTP/2 stream whose response the app started and did not finish.

    hypercorn neither ends nor resets such a stream. It stays open, with
    nothing more arriving, until its connection closes, and a connection with
    any other stream in use never does. A reset ends that one stream, so the
    client sees its transfer fail at once while the connection's other streams
    carry on. Over HTTP/1.1 hypercorn already closes the connection on an
    unfinished response, which the client sees as a transfer cut short.
    """

    app: ASGIFramework = Field(description="The ASGI app being served")

    async def __call__(self, scope: Scope, receive: ASGIReceiveCallable, send: ASGISendCallable) -> None:
        if scope["type"] != "http" or scope["http_version"] != "2":
            await self.app(scope, receive, send)
            return
        response_progress = _ResponseProgress(send=send)
        try:
            await self.app(scope, receive, response_progress)
        finally:
            if response_progress.is_started and not response_progress.is_finished:
                await _reset_http2_stream_behind(send)


async def _reset_http2_stream_behind(send: ASGISendCallable) -> None:
    """Reset the HTTP/2 stream that hypercorn's ``send`` writes to, and have hypercorn release what it holds for it.

    The stream's buffer is emptied, as hypercorn's own cleanup empties it, and
    handed to hypercorn's end-of-body path, as a finished response's is: its
    send task then tries to end the stream, finds it reset, and drops the
    buffer. Emptying it first is what makes that happen even when the client's
    flow-control window is closed. Everything up to the hand-off runs without
    yielding, so the send task cannot drop the buffer first. The flush is
    awaited in the app's task, as hypercorn writes the frames of an app's own
    response.
    """
    stream = send.__self__ if isinstance(send, MethodType) else None
    protocol = stream.send.__self__ if isinstance(stream, HTTPStream) and isinstance(stream.send, MethodType) else None
    if not isinstance(stream, HTTPStream) or not isinstance(protocol, H2Protocol):
        logger.warning(
            "Could not reset an HTTP/2 stream whose response was left unfinished: "
            "the server's send is not the hypercorn one this relies on"
        )
        return
    try:
        protocol.connection.reset_stream(stream.stream_id, error_code=_ABANDONED_STREAM_ERROR_CODE)
    except h2.exceptions.ProtocolError as e:
        logger.debug("Left HTTP/2 stream {} as it was, since it is already closed: {}", stream.stream_id, e)
        return
    await protocol.stream_buffers[stream.stream_id].close()
    protocol.priority.unblock(stream.stream_id)
    await protocol.has_data.set()
    await protocol._flush()
    logger.debug("Reset HTTP/2 stream {}, whose response was left unfinished", stream.stream_id)
