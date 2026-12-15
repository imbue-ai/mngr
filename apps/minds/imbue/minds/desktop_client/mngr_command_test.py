"""Unit tests for the shared ``mngr`` subprocess runners."""

import json
import shlex
from pathlib import Path

import pytest

from imbue.concurrency_group.concurrency_group import ConcurrencyExceptionGroup
from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.concurrency_group.concurrency_group import ConcurrentShutdownError
from imbue.minds.desktop_client.mngr_command import run_mngr_capturing
from imbue.minds.desktop_client.mngr_command import run_mngr_to_completion
from imbue.minds.errors import MngrCommandError


def test_run_mngr_capturing_wraps_shutdown_launch_failure_as_mngr_command_error() -> None:
    # The group's launch precondition reports shutdown as a ConcurrencyExceptionGroup
    # (not a ConcurrencyGroupError), which must still surface as the domain error.
    with ConcurrencyGroup(name="mngr-command-test") as concurrency_group:
        concurrency_group.shutdown()
        with pytest.raises(MngrCommandError) as exc_info:
            run_mngr_capturing(concurrency_group, ["true"], env={})

    cause = exc_info.value.__cause__
    assert isinstance(cause, ConcurrencyExceptionGroup)
    assert [type(exc) for exc in cause.exceptions] == [ConcurrentShutdownError]


def test_run_mngr_to_completion_reports_the_class_of_the_error_a_jsonl_command_failed_on(tmp_path: Path) -> None:
    """A failed ``--format jsonl`` command's error carries mngr's error record alongside its verdict.

    Progress records and an earlier error record ahead of it do not stand for
    the failure: the record written last does.
    """
    records = [
        {"event": "progress", "step": "connecting"},
        {"event": "error", "message": "an earlier one", "error_class": "SomeOtherError"},
        {
            "event": "error",
            "message": "Failed to connect to host: SSH host key error",
            "error_class": "HostKeyMismatchError",
            "cause_error_classes": ["ConnectError"],
            "details": {"host": "203.0.113.9"},
        },
    ]
    script = tmp_path / "failing_jsonl_mngr"
    echoes = "".join(f"echo {shlex.quote(json.dumps(record))}\n" for record in records)
    script.write_text(f"#!/bin/sh\n{echoes}echo 'Error: Failed to connect to host' >&2\nexit 1\n")
    script.chmod(0o755)

    with ConcurrencyGroup(name="mngr-command-jsonl-error") as concurrency_group:
        with pytest.raises(MngrCommandError) as exc_info:
            run_mngr_to_completion(concurrency_group, [str(script), "start", "agent-x"], env={})

    error = exc_info.value
    assert str(error) == "exited 1: Error: Failed to connect to host"
    assert error.error_class == "HostKeyMismatchError"
    assert error.cause_error_classes == ("ConnectError",)
    assert error.error_details == {"host": "203.0.113.9"}
