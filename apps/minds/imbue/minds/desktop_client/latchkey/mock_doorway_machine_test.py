"""A stand-in for a remote machine whose doorway answers its owner, for code that sends it requests."""

import base64
import json
import re
from collections.abc import Callable
from collections.abc import Mapping
from pathlib import Path
from typing import Final

from pydantic import Field
from pydantic import JsonValue

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.mutable_model import MutableModel
from imbue.mngr.interfaces.data_types import CommandResult
from imbue.mngr_latchkey.remote.doorway_owner import OUTCOME_NO_DOORWAY_MARKER
from imbue.mngr_latchkey.remote.mock_outer_host_test import doorway_owner_answer_stdout

_REQUEST_URL_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"-X (\w+) .*?'?http://doorway/(doorway/v1/[A-Za-z0-9_./-]+)"
)
_REQUEST_BODY_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"<<'MNGR_LATCHKEY_BODY_END'.*?\n(.*?)\nMNGR_LATCHKEY_BODY_END", re.S
)


class DoorwayAnswer(FrozenModel):
    """What the stand-in's doorway answers one path with."""

    status_code: int = Field(description="The status of the answer")
    body: dict[str, JsonValue] = Field(description="The JSON object that is its body")


class ReceivedDoorwayRequest(FrozenModel):
    """One request the stand-in's doorway received."""

    method: str = Field(description="The request's method")
    path: str = Field(description="Its path under the socket's root")
    body: dict[str, JsonValue] | None = Field(description="Its body as the JSON object it is, or None for none")


class DoorwayMachine(MutableModel):
    """An outer host that runs nothing and answers a request to its doorway's owner side by the request's path.

    A path it has no answer for is answered 404, and a machine built with
    ``is_running_a_doorway`` off answers every request as a machine that runs none.
    ``on_request`` is called with each request before it is answered, for a test
    in which something happens while the machine is asked.
    """

    answer_by_path: dict[str, DoorwayAnswer] = Field(description="What each path under the socket's root answers")
    is_running_a_doorway: bool = Field(default=True, description="Whether the machine runs a doorway at all")
    received: list[ReceivedDoorwayRequest] = Field(default_factory=list, description="Every request, in order")
    is_local: bool = Field(default=False, description="Whether this outer host is the local machine")
    on_request: Callable[[ReceivedDoorwayRequest], None] | None = Field(
        default=None, description="Called with each request before it is answered"
    )

    def get_name(self) -> str:
        return "doorway-machine"

    def execute_idempotent_command(
        self,
        command: str,
        user: str | None = None,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        timeout_seconds: float | None = None,
    ) -> CommandResult:
        if not self.is_running_a_doorway:
            return CommandResult(stdout=f"{OUTCOME_NO_DOORWAY_MARKER}\n", stderr="", success=True)
        request = _REQUEST_URL_PATTERN.search(command)
        assert request is not None, "the stand-in only answers requests to a doorway's owner side"
        encoded_body = _REQUEST_BODY_PATTERN.search(command)
        received = ReceivedDoorwayRequest(
            method=request.group(1),
            path=request.group(2),
            body=None if encoded_body is None else json.loads(base64.b64decode(encoded_body.group(1))),
        )
        self.received.append(received)
        if self.on_request is not None:
            self.on_request(received)
        answer = self.answer_by_path.get(request.group(2), DoorwayAnswer(status_code=404, body={"code": "NOT_FOUND"}))
        return CommandResult(
            stdout=doorway_owner_answer_stdout(
                answer.status_code, "application/json", json.dumps(answer.body).encode("utf-8")
            ),
            stderr="",
            success=True,
        )
