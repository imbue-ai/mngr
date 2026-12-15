import ast
import inspect
import io
import os
import re
import subprocess
import threading
import time
from collections.abc import Callable
from collections.abc import Coroutine
from collections.abc import Generator
from concurrent.futures import Future
from datetime import datetime
from pathlib import Path
from types import FunctionType
from typing import Any
from typing import Final
from typing import Mapping
from typing import Sequence
from uuid import uuid4

import modal
import modal.exception
import pytest
from grpclib import Status
from grpclib.exceptions import ProtocolError
from grpclib.exceptions import StreamTerminatedError
from modal._grpc_client import _STATUS_TO_EXCEPTION
from modal._utils.async_utils import asyncify
from modal._utils.async_utils import synchronizer
from modal._utils.grpc_utils import RETRYABLE_GRPC_STATUS_CODES
from modal.config import config
from modal.stream_type import StreamType as ModalStreamType
from modal.types import FileEntry as ModalFileEntry
from modal.types import FileEntryType as ModalFileEntryType
from modal.volume import _Volume
from modal.volume import _raise_on_block_response_error
from modal_proto import api_pb2
from pydantic import BaseModel
from pydantic import SecretStr
from tenacity import RetryCallState
from tenacity import Retrying

from imbue.mngr.utils.testing import capture_loguru
from imbue.modal_proxy.data_types import FileEntry
from imbue.modal_proxy.data_types import FileEntryType
from imbue.modal_proxy.data_types import StreamType
from imbue.modal_proxy.direct import DirectApp
from imbue.modal_proxy.direct import DirectExecProcess
from imbue.modal_proxy.direct import DirectFunction
from imbue.modal_proxy.direct import DirectImage
from imbue.modal_proxy.direct import DirectModalInterface
from imbue.modal_proxy.direct import DirectSandbox
from imbue.modal_proxy.direct import DirectSecret
from imbue.modal_proxy.direct import DirectVolume
from imbue.modal_proxy.direct import _MAX_RETRY_JITTER_SECONDS
from imbue.modal_proxy.direct import _TRANSIENT_RETRY
from imbue.modal_proxy.direct import _TRANSIENT_RETRY_BUDGET_SECONDS
from imbue.modal_proxy.direct import _TRANSIENT_STOP
from imbue.modal_proxy.direct import _is_transient_modal_error
from imbue.modal_proxy.direct import _to_file_entry_type
from imbue.modal_proxy.direct import _to_modal_stream_type
from imbue.modal_proxy.direct import _transient_wait
from imbue.modal_proxy.direct import _translate_modal_cli_not_found
from imbue.modal_proxy.direct import _translate_modal_error
from imbue.modal_proxy.direct import _unwrap_app
from imbue.modal_proxy.direct import _unwrap_image
from imbue.modal_proxy.direct import _unwrap_secret
from imbue.modal_proxy.direct import _unwrap_volume
from imbue.modal_proxy.direct import _upload_stall_seconds
from imbue.modal_proxy.direct import build_modal_cli_env
from imbue.modal_proxy.errors import ModalProxyAppLockedError
from imbue.modal_proxy.errors import ModalProxyAuthError
from imbue.modal_proxy.errors import ModalProxyBlockStorageError
from imbue.modal_proxy.errors import ModalProxyCallTimeoutError
from imbue.modal_proxy.errors import ModalProxyConnectionError
from imbue.modal_proxy.errors import ModalProxyDeployFunctionNotFoundError
from imbue.modal_proxy.errors import ModalProxyDeployRetryableError
from imbue.modal_proxy.errors import ModalProxyDeployTimeoutError
from imbue.modal_proxy.errors import ModalProxyDeployedAppLimitError
from imbue.modal_proxy.errors import ModalProxyError
from imbue.modal_proxy.errors import ModalProxyImageBuildError
from imbue.modal_proxy.errors import ModalProxyImageBuilderLostError
from imbue.modal_proxy.errors import ModalProxyInternalError
from imbue.modal_proxy.errors import ModalProxyInvalidError
from imbue.modal_proxy.errors import ModalProxyNotFoundError
from imbue.modal_proxy.errors import ModalProxyRateLimitError
from imbue.modal_proxy.errors import ModalProxyRemoteError
from imbue.modal_proxy.errors import ModalProxySandboxGoneError
from imbue.modal_proxy.errors import ModalProxyServiceError
from imbue.modal_proxy.errors import ModalProxyTransientError
from imbue.modal_proxy.errors import ModalProxyTypeError
from imbue.modal_proxy.errors import find_deploy_missing_function_id
from imbue.modal_proxy.errors import is_app_locked_error
from imbue.modal_proxy.errors import is_block_storage_server_error
from imbue.modal_proxy.errors import is_deployed_app_limit_error
from imbue.modal_proxy.errors import is_image_builder_lost_error
from imbue.modal_proxy.errors import is_sandbox_gone_error
from imbue.modal_proxy.interface import AppInterface
from imbue.modal_proxy.interface import ImageInterface
from imbue.modal_proxy.interface import SecretInterface
from imbue.modal_proxy.interface import VolumeInterface

# Verbatim from Modal, the 500's Cloudflare error page cut down to the lines that identify it.
_BLOCK_STORAGE_500_MESSAGE: Final[str] = (
    "Request failed with status 500 Internal Server Error: <!DOCTYPE html>\n"
    "<head>\n"
    "<title>Worker threw exception | clobber.modal-storage.com | Cloudflare</title>\n"
    '<span class="cf-error-code">1101</span>\n'
)
_BLOCK_STORAGE_404_MESSAGE: Final[str] = "Request failed with status 404 Not Found: block not found"
_FAKE_VOLUME_OBJECT_ID: Final[str] = "vo-3c8e41f0d9a27b65"


# These are deliberately local concrete stubs used only by
# `test_unwrap_rejects_non_direct` to supply a non-`Direct*` instance of each
# interface. They are intentionally minimal (every method raises) because the
# rejection happens before any method is called. If a second test file ever
# needs interface stand-ins, hoist these into a shared `mock_*_test.py` next to
# the interface definitions per the style guide.


class _FakeApp(AppInterface):
    """Non-Direct AppInterface for testing unwrap rejection."""

    def get_app_id(self) -> str:
        return "fake"

    def get_name(self) -> str:
        return "fake"

    def run(self, *, environment_name: str) -> Generator["AppInterface", None, None]:
        raise NotImplementedError


class _FakeImage(ImageInterface):
    """Non-Direct ImageInterface for testing unwrap rejection."""

    def get_object_id(self) -> str:
        return "fake"

    def apt_install(self, *packages: str) -> "ImageInterface":
        raise NotImplementedError

    def dockerfile_commands(
        self,
        commands: Sequence[str],
        *,
        context_dir: Path | None = None,
        secrets: Sequence[SecretInterface] = (),
        build_args: Mapping[str, str] = {},
    ) -> "ImageInterface":
        raise NotImplementedError

    def build(self, app: "AppInterface") -> None:
        raise NotImplementedError

    def fetch_build_logs(self) -> str:
        raise NotImplementedError


class _FakeVolume(VolumeInterface):
    """Non-Direct VolumeInterface for testing unwrap rejection."""

    def get_name(self) -> str | None:
        return None

    def get_created_at(self) -> datetime | None:
        raise NotImplementedError

    def get_object_id(self) -> str:
        raise NotImplementedError

    def listdir(self, path: str) -> list[FileEntry]:
        raise NotImplementedError

    def read_file(self, path: str) -> bytes:
        raise NotImplementedError

    def remove_file(self, path: str, *, recursive: bool = False) -> None:
        raise NotImplementedError

    def write_files(self, file_contents_by_path: Mapping[str, bytes]) -> None:
        raise NotImplementedError

    def reload(self) -> None:
        raise NotImplementedError

    def commit(self) -> None:
        raise NotImplementedError


class _FakeSecret(SecretInterface):
    """Non-Direct SecretInterface for testing unwrap rejection."""


@pytest.mark.parametrize(
    ("ours", "modals"),
    [
        (StreamType.PIPE, ModalStreamType.PIPE),
        (StreamType.DEVNULL, ModalStreamType.DEVNULL),
    ],
)
def test_to_modal_stream_type(ours: StreamType, modals: ModalStreamType) -> None:
    assert _to_modal_stream_type(ours) == modals


def test_to_modal_stream_type_rejects_unsupported_value() -> None:
    # A value outside the StreamType enum hits the `case _` default arm, which
    # must raise rather than silently returning None / mapping to a real member.
    unsupported_value: Any = "not-a-stream-type"
    with pytest.raises(ModalProxyError, match="Unsupported StreamType"):
        _to_modal_stream_type(unsupported_value)


@pytest.mark.parametrize(
    ("modal_type", "expected"),
    [
        (ModalFileEntryType.FILE, FileEntryType.FILE),
        (ModalFileEntryType.DIRECTORY, FileEntryType.DIRECTORY),
    ],
)
def test_to_file_entry_type(modal_type: ModalFileEntryType, expected: FileEntryType) -> None:
    assert _to_file_entry_type(modal_type) == expected


def test_to_file_entry_type_rejects_unsupported_value() -> None:
    # A value outside the Modal FileEntryType enum (e.g. SYMLINK/FIFO members
    # that we don't map) hits the `case _` default arm and must raise.
    unsupported_value: Any = object()
    with pytest.raises(ModalProxyError, match="Unsupported Modal FileEntryType"):
        _to_file_entry_type(unsupported_value)


@pytest.mark.parametrize(
    ("unwrap_fn", "fake_cls"),
    [
        (_unwrap_image, _FakeImage),
        (_unwrap_app, _FakeApp),
        (_unwrap_volume, _FakeVolume),
        (_unwrap_secret, _FakeSecret),
    ],
    ids=["image", "app", "volume", "secret"],
)
def test_unwrap_rejects_non_direct(unwrap_fn: Callable[[Any], Any], fake_cls: Any) -> None:
    with pytest.raises(ModalProxyTypeError):
        unwrap_fn(fake_cls.model_construct())


def test_unwrap_image_returns_underlying_modal_image() -> None:
    # Build a genuinely-validated DirectImage around a real modal.Image (these
    # construct offline without credentials) so the test exercises real pydantic
    # field validation, not just attribute selection on a model_construct shell.
    image = modal.Image.debian_slim()
    assert _unwrap_image(DirectImage(image=image)) is image


def test_unwrap_app_returns_underlying_modal_app() -> None:
    app = modal.App(f"test-app-{uuid4().hex}")
    assert _unwrap_app(DirectApp(app=app)) is app


def test_unwrap_volume_returns_underlying_modal_volume() -> None:
    volume = modal.Volume.from_name(f"test-vol-{uuid4().hex}", create_if_missing=False)
    assert _unwrap_volume(DirectVolume(volume=volume)) is volume


def test_unwrap_secret_returns_underlying_modal_secret() -> None:
    secret = modal.Secret.from_dict({"token": uuid4().hex})
    assert _unwrap_secret(DirectSecret(secret=secret)) is secret


def _make_file_not_found(filename: str) -> FileNotFoundError:
    e = FileNotFoundError(2, "No such file or directory")
    e.filename = filename
    return e


def test_translate_modal_cli_not_found_raises_for_modal() -> None:
    with pytest.raises(ModalProxyError, match="modal.*CLI command was not found"):
        _translate_modal_cli_not_found(_make_file_not_found("modal"))


def test_translate_modal_cli_not_found_reraises_for_other() -> None:
    with pytest.raises(FileNotFoundError):
        _translate_modal_cli_not_found(_make_file_not_found("other_binary"))


@pytest.mark.parametrize(
    ("modal_exc", "expected_type"),
    [
        pytest.param(modal.exception.AuthError("auth"), ModalProxyAuthError, id="auth"),
        pytest.param(modal.exception.NotFoundError("missing"), ModalProxyNotFoundError, id="not_found"),
        pytest.param(modal.exception.InvalidError("invalid"), ModalProxyInvalidError, id="invalid"),
        pytest.param(modal.exception.InternalError("internal"), ModalProxyInternalError, id="internal"),
        pytest.param(
            modal.exception.ResourceExhaustedError("rate"),
            ModalProxyRateLimitError,
            id="resource_exhausted",
        ),
        pytest.param(modal.exception.RemoteError("remote"), ModalProxyRemoteError, id="remote"),
        # ImageBuildError subclasses RemoteError, so it only gets its own type if
        # its branch is checked first. Callers rely on the distinction to know
        # they can ask Modal for the failed layer's build output.
        pytest.param(
            modal.exception.ImageBuildError("build failed", "im-123"),
            ModalProxyImageBuildError,
            id="image_build",
        ),
        # The control plane could not be reached at all -- what a dropped network
        # or a Modal outage looks like. This must get its own type rather than
        # falling through to the generic branch: consumers decide "Modal is
        # temporarily unavailable" (skippable) from "Modal answered with a real
        # failure" (fatal) on exactly this distinction.
        pytest.param(
            modal.exception.ConnectionError("Could not connect to the Modal server."),
            ModalProxyConnectionError,
            id="connection",
        ),
        pytest.param(
            modal.exception.NotFoundError(
                "Modal Sandbox with container ID ta-01M4A0RGC9WY1BPH7DJHYHPAVV not found. "
                "This means this Sandbox has already shut down. (Error code: XVXGVQN4)"
            ),
            ModalProxySandboxGoneError,
            id="sandbox_gone_not_found",
        ),
        pytest.param(
            modal.exception.InvalidError("Modal Sandbox is shutting down."),
            ModalProxySandboxGoneError,
            id="sandbox_gone_shutting_down",
        ),
        # Modal failing the request rather than answering it stays retryable,
        # whatever wording it carries.
        pytest.param(
            modal.exception.ServiceError("Modal Sandbox is shutting down."),
            ModalProxyServiceError,
            id="sandbox_gone_wording_under_a_transient_status",
        ),
        # Both arrive under the same Modal class, so the status in the message is what routes them.
        pytest.param(
            modal.exception.ExecutionError(_BLOCK_STORAGE_500_MESSAGE),
            ModalProxyBlockStorageError,
            id="block_storage_server_error",
        ),
        pytest.param(
            modal.exception.ExecutionError(_BLOCK_STORAGE_404_MESSAGE),
            ModalProxyError,
            id="block_storage_not_found",
        ),
        # A bare modal.exception.Error that matches none of the specific branches
        # must fall through to the generic ModalProxyError.
        pytest.param(modal.exception.Error("generic"), ModalProxyError, id="fallback_generic"),
    ],
)
def test_translate_modal_error_maps_each_branch_to_its_proxy_type(
    modal_exc: modal.exception.Error, expected_type: type[ModalProxyError]
) -> None:
    result = _translate_modal_error(modal_exc)
    # Use exact type, not isinstance: every ModalProxy* error subclasses
    # ModalProxyError, so isinstance would not catch a branch that mapped to the
    # wrong (more general or sibling) type.
    assert type(result) is expected_type
    # The original message must be preserved through the translation.
    assert str(result) == str(modal_exc)


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        # Every transient subclass qualifies by the base alone, so the predicate
        # needs no per-class branch and cannot fall behind a new subclass.
        pytest.param(ModalProxyInternalError("server error"), True, id="internal_error"),
        pytest.param(ModalProxyServiceError("deadline exceeded"), True, id="service_error"),
        pytest.param(ModalProxyRateLimitError("rate limit"), True, id="rate_limit"),
        pytest.param(ModalProxyBlockStorageError(_BLOCK_STORAGE_500_MESSAGE), True, id="block_storage_error"),
        pytest.param(
            ModalProxyCallTimeoutError("Modal made no progress on listdir('/hosts/') for 20s"), True, id="call_timeout"
        ),
        # grpclib raises these below the SDK, so they are not modal.exception.Error
        # and reach the predicate untranslated.
        pytest.param(StreamTerminatedError("stream dropped"), True, id="stream_terminated"),
        pytest.param(ProtocolError("protocol error"), True, id="protocol_error"),
        # A missing environment is a verdict, not a blip.
        pytest.param(
            ModalProxyNotFoundError("Environment 'mngr-abc123' not found"),
            False,
            id="environment_not_found",
        ),
        pytest.param(
            ModalProxyNotFoundError("File '/hosts/foo.json' not found"),
            False,
            id="path_not_found",
        ),
        pytest.param(ModalProxyAuthError("bad token"), False, id="auth_error"),
        # The raw SDK exception never reaches the predicate: translation happens
        # beneath the retry, so seeing one would mean the boundary moved.
        pytest.param(modal.exception.InternalError("server error"), False, id="untranslated_modal_error"),
    ],
)
def test_is_transient_modal_error(exc: BaseException, expected: bool) -> None:
    assert _is_transient_modal_error(exc) is expected


@pytest.mark.parametrize("status", sorted(RETRYABLE_GRPC_STATUS_CODES, key=lambda s: s.name))
def test_every_status_modal_retries_is_transient_on_our_side_too(status: Status) -> None:
    """Modal's retryable statuses must arrive as ModalProxyTransientError, and be retried.

    Modal decides which gRPC statuses are transient (``RETRYABLE_GRPC_STATUS_CODES``)
    and which exception each status becomes (``_STATUS_TO_EXCEPTION``); both are read
    here rather than restated, so this fails if Modal adds a status or moves one.
    Four of the five once arrived as the generic ModalProxyError, which every caller
    reads as a verdict from Modal rather than a failure of Modal.
    """
    modal_exc = _STATUS_TO_EXCEPTION[status]("transient failure")
    # Modal's table promises only the grpclib wrapper type, so this is both the
    # narrowing the call below needs and the premise it rests on: a status that
    # stopped arriving as a modal.exception.Error would bypass the translation
    # boundary entirely.
    assert isinstance(modal_exc, modal.exception.Error)
    translated = _translate_modal_error(modal_exc)
    assert isinstance(translated, ModalProxyTransientError)
    assert _is_transient_modal_error(translated) is True


def test_a_modal_failure_that_is_not_transient_is_not_treated_as_one() -> None:
    """The transient base must not swallow the errors Modal answered definitively with."""
    assert not isinstance(_translate_modal_error(modal.exception.AuthError("bad token")), ModalProxyTransientError)


def _make_retry_state(exception: BaseException | None, attempt_number: int) -> RetryCallState:
    retry_state = RetryCallState(retry_object=Retrying(), fn=None, args=(), kwargs={})
    retry_state.attempt_number = attempt_number
    if exception is not None:
        retry_state.set_exception((type(exception), exception, None))
    return retry_state


@pytest.mark.parametrize(
    ("exception", "attempt_number", "expected_curve_wait"),
    [
        # Rate limits get the long curve (5/10/20/30s): the limit is shared
        # across every concurrent client, so a burst can outlast the ordinary
        # curve's ~15s of total backoff.
        pytest.param(ModalProxyRateLimitError("rate limit"), 1, 5.0, id="rate_limit_first"),
        pytest.param(ModalProxyRateLimitError("rate limit"), 4, 30.0, id="rate_limit_capped"),
        # Ordinary transient errors keep the original fast curve (1/2/4/8s) so
        # genuine failures still surface quickly.
        pytest.param(ModalProxyInternalError("server error"), 1, 1.0, id="transient_first"),
        pytest.param(ModalProxyServiceError("deadline exceeded"), 4, 8.0, id="transient_fourth"),
        # No recorded outcome falls back to the ordinary curve.
        pytest.param(None, 1, 1.0, id="no_outcome"),
    ],
)
def test_transient_wait_gives_rate_limits_longer_backoff(
    exception: BaseException | None, attempt_number: int, expected_curve_wait: float
) -> None:
    retry_state = _make_retry_state(exception, attempt_number)
    waits = [_transient_wait(retry_state) for _ in range(20)]

    assert all(expected_curve_wait <= wait <= expected_curve_wait + _MAX_RETRY_JITTER_SECONDS for wait in waits)
    assert len(set(waits)) > 1, "concurrent readers must not march back in lockstep"


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        pytest.param(
            "The selected app is locked - probably due to a concurrent modification",
            True,
            id="real_modal_message",
        ),
        pytest.param("ERROR: the SELECTED APP IS LOCKED right now", True, id="case_insensitive"),
        pytest.param("Failed to deploy snapshot.py: some other error", False, id="unrelated_error"),
        pytest.param("", False, id="empty"),
    ],
)
def test_is_app_locked_error(message: str, expected: bool) -> None:
    assert is_app_locked_error(message) is expected


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        pytest.param(
            "│ Function fu-0wJhxLordRfmEgRpT0QJ4r not found                                 │",
            "fu-0wJhxLordRfmEgRpT0QJ4r",
            id="real_modal_message",
        ),
        pytest.param("error: FUNCTION FU-abc123 NOT FOUND", "FU-abc123", id="case_insensitive"),
        pytest.param("Lookup failed for Function 'snapshot_and_shutdown' not found", None, id="name_not_id"),
        pytest.param("Failed to deploy snapshot.py: some other error", None, id="unrelated_error"),
        pytest.param("", None, id="empty"),
    ],
)
def test_find_deploy_missing_function_id(message: str, expected: str | None) -> None:
    assert find_deploy_missing_function_id(message) == expected


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        pytest.param(
            "╭─ Error ───╮\n"
            "│ Image build for im-OzMGSSVv2KSkeN0c2SUsJB failed with the exception: │\n"
            "│ Worker disappeared, image build failed.                              │\n"
            "╰───╯",
            True,
            id="real_modal_message_inside_its_error_box",
        ),
        pytest.param("WORKER DISAPPEARED, IMAGE BUILD FAILED.", True, id="case_insensitive"),
        # A broken Dockerfile is a verdict on what was asked, not a lost builder.
        pytest.param(
            "Error: Image build for im-abc123 failed with the exception:\n"
            "The command '/bin/sh -c apt-get install nope' returned a non-zero code: 100",
            False,
            id="genuine_build_failure",
        ),
        pytest.param("Failed to deploy snapshot.py: some other error", False, id="unrelated_error"),
        pytest.param("", False, id="empty"),
    ],
)
def test_is_image_builder_lost_error(message: str, expected: bool) -> None:
    assert is_image_builder_lost_error(message) is expected


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        pytest.param(
            "Modal Sandbox with container ID ta-01M4A0RGC9WY1BPH7DJHYHPAVV not found. "
            "This means this Sandbox has already shut down. (Error code: XVXGVQN4)",
            True,
            id="real_modal_not_found_message",
        ),
        pytest.param("Modal Sandbox is shutting down.", True, id="real_modal_shutting_down_message"),
        pytest.param("MODAL SANDBOX IS SHUTTING DOWN.", True, id="case_insensitive"),
        # A sandbox that never existed is a different answer from one that has ended.
        pytest.param("Sandbox 'sb-nope' not found", False, id="sandbox_id_not_found"),
        pytest.param("Volume 'mngr-vol-abc' not found", False, id="unrelated_not_found"),
        pytest.param("", False, id="empty"),
    ],
)
def test_is_sandbox_gone_error(message: str, expected: bool) -> None:
    assert is_sandbox_gone_error(message) is expected


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        pytest.param(_BLOCK_STORAGE_500_MESSAGE, True, id="real_modal_500_message"),
        pytest.param("Request failed with status 502 Bad Gateway: <html>", True, id="bad_gateway"),
        pytest.param("Request failed with status 504 Gateway Timeout: <html>", True, id="gateway_timeout"),
        pytest.param(_BLOCK_STORAGE_404_MESSAGE, False, id="real_modal_404_message"),
        pytest.param("Request failed with status 403 Forbidden: <html>", False, id="forbidden"),
        # The programming errors ExecutionError also covers carry no status at all.
        pytest.param("Class is not hydrated - this is probably a bug in the Modal client", False, id="unrelated"),
        pytest.param("", False, id="empty"),
    ],
)
def test_is_block_storage_server_error(message: str, expected: bool) -> None:
    assert is_block_storage_server_error(message) is expected


# The real Modal message; deploy must classify this as retryable.
_LOCKED_APP_MESSAGE = "Error: The selected app is locked - probably due to a concurrent modification"

# Modal's own wording for a build whose worker went away; deploy must classify
# it as retryable too.
_IMAGE_BUILDER_LOST_MESSAGE = "Worker disappeared, image build failed."


def _write_fake_modal(bin_dir: Path, counter_file: Path, *, fail_times: int, error_message: str) -> None:
    """Install a fake ``modal`` executable on PATH that fails the first ``fail_times`` invocations.

    Each call increments ``counter_file``; while the count is within
    ``fail_times`` it prints ``error_message`` to stderr and exits 1, otherwise
    it exits 0. This lets deploy retry tests run hermetically without Modal
    credentials or network access.
    """
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / "modal"
    script.write_text(
        "#!/usr/bin/env bash\n"
        f'counter="{counter_file}"\n'
        'n=$(cat "$counter" 2>/dev/null || echo 0)\n'
        "n=$((n + 1))\n"
        'echo "$n" > "$counter"\n'
        f'if [ "$n" -le {fail_times} ]; then\n'
        f'  echo "{error_message}" >&2\n'
        "  exit 1\n"
        "fi\n"
        "exit 0\n"
    )
    script.chmod(0o755)


def _write_hanging_fake_modal(bin_dir: Path) -> None:
    """Install a fake ``modal`` executable on PATH that does not return in time.

    A deploy that outruns its attempt is the one failure whose elapsed real
    time *is* the condition, so the fake has to hang rather than report. It
    execs the sleep so that the process ``subprocess`` kills on the timeout is
    the sleep itself, rather than a shell whose child outlives the test.
    """
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / "modal"
    script.write_text("#!/usr/bin/env bash\nexec sleep 60\n")
    script.chmod(0o755)


def test_deploy_reports_a_locked_app_as_contention_after_one_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whether to retry contention belongs to the caller, so this layer only classifies it."""
    bin_dir = tmp_path / "bin"
    counter = tmp_path / "count"
    _write_fake_modal(bin_dir, counter, fail_times=1, error_message=_LOCKED_APP_MESSAGE)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    with pytest.raises(ModalProxyAppLockedError):
        DirectModalInterface().deploy(tmp_path / "snapshot.py", app_name="my-app")

    assert counter.read_text().strip() == "1", "deploy makes one attempt and leaves retrying to its caller"


def test_deploy_reports_a_missing_function_as_retryable_naming_its_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Telling a concurrent deploy's leftover from an id every attempt names is the caller's job, so it needs the id."""
    bin_dir = tmp_path / "bin"
    counter = tmp_path / "count"
    _write_fake_modal(
        bin_dir, counter, fail_times=1, error_message="Error: Function fu-7O62Sp60LIHTdROU1VJl6q not found"
    )
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    with pytest.raises(ModalProxyDeployFunctionNotFoundError) as exc_info:
        DirectModalInterface().deploy(tmp_path / "snapshot.py", app_name="my-app")

    assert exc_info.value.function_id == "fu-7O62Sp60LIHTdROU1VJl6q"
    assert isinstance(exc_info.value, ModalProxyDeployRetryableError)
    assert counter.read_text().strip() == "1"


def test_deploy_reports_a_lost_image_builder_as_retryable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A build whose worker went away never reached a verdict, so another attempt gets a fresh one."""
    bin_dir = tmp_path / "bin"
    counter = tmp_path / "count"
    _write_fake_modal(bin_dir, counter, fail_times=1, error_message=_IMAGE_BUILDER_LOST_MESSAGE)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    with pytest.raises(ModalProxyImageBuilderLostError):
        DirectModalInterface().deploy(tmp_path / "snapshot.py", app_name="my-app")

    assert counter.read_text().strip() == "1"


def test_deploy_reports_a_hung_deploy_as_retryable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A deploy cut off for outrunning its attempt is classified here, not leaked as a subprocess error.

    Callers of this boundary are promised they only ever see
    ``ModalProxy*``, so a ``subprocess.TimeoutExpired`` in front of them is
    both a broken promise and a failure no retry predicate can name.
    """
    bin_dir = tmp_path / "bin"
    _write_hanging_fake_modal(bin_dir)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    interface = DirectModalInterface(deploy_attempt_timeout_seconds=0.5)

    with pytest.raises(ModalProxyDeployTimeoutError) as exc_info:
        interface.deploy(tmp_path / "snapshot.py", app_name="my-app")

    assert isinstance(exc_info.value.__cause__, subprocess.TimeoutExpired), (
        "the subprocess failure belongs in the chain, not in front of the caller"
    )


def test_deploy_reports_any_other_failure_as_a_plain_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A failure that is not contention must not be classified as retryable."""
    bin_dir = tmp_path / "bin"
    counter = tmp_path / "count"
    _write_fake_modal(bin_dir, counter, fail_times=10, error_message="Error: image build failed")
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    with pytest.raises(ModalProxyError) as exc_info:
        DirectModalInterface().deploy(tmp_path / "snapshot.py", app_name="my-app")

    assert not isinstance(exc_info.value, ModalProxyDeployRetryableError)
    assert counter.read_text().strip() == "1"


class _FakeFunction:
    """A stand-in modal.Function whose get_web_url raises a fixed number of times.

    Used to drive DirectFunction.get_web_url through its retry path without a
    real Modal connection.
    """

    def __init__(self, error: Exception, *, fail_times: int, web_url: str | None = "https://example.com") -> None:
        self._error = error
        self._fail_times = fail_times
        self._web_url = web_url
        self.call_count = 0

    def get_web_url(self) -> str | None:
        self.call_count += 1
        if self.call_count <= self._fail_times:
            raise self._error
        return self._web_url


def test_get_web_url_retries_on_not_found_then_succeeds() -> None:
    fake = _FakeFunction(modal.exception.NotFoundError("Lookup failed for Function 'foo'"), fail_times=1)
    function = DirectFunction.model_construct(function=fake)

    assert function.get_web_url() == "https://example.com"
    assert fake.call_count == 2, "expected one failed lookup followed by a successful retry"


def test_get_web_url_does_not_retry_on_other_error() -> None:
    fake = _FakeFunction(modal.exception.InvalidError("bad request"), fail_times=10)
    function = DirectFunction.model_construct(function=fake)

    with pytest.raises(ModalProxyInvalidError):
        function.get_web_url()

    assert fake.call_count == 1, "non-NotFound failures must not be retried"


def test_direct_modal_interface_enables_sandbox_v2(monkeypatch: pytest.MonkeyPatch) -> None:
    """Constructing the real Modal boundary opts every Sandbox operation into the V2 Sandbox backend."""
    monkeypatch.delenv("MODAL_SANDBOX_V2", raising=False)

    DirectModalInterface()

    assert os.environ["MODAL_SANDBOX_V2"] == "1"
    assert config.get("sandbox_v2") is True


def test_direct_modal_interface_respects_explicit_sandbox_v2_opt_out(monkeypatch: pytest.MonkeyPatch) -> None:
    """An explicit MODAL_SANDBOX_V2=0 survives construction, so V2 can still be turned off."""
    monkeypatch.setenv("MODAL_SANDBOX_V2", "0")

    DirectModalInterface()

    assert os.environ["MODAL_SANDBOX_V2"] == "0"
    assert config.get("sandbox_v2") is False


class _FakeModalVolume:
    """Stand-in for modal.Volume, called the way the boundary calls it: with ``_future=True``.

    Every call hands back a ``concurrent.futures.Future``, one per attempt. The first
    ``stalled_attempt_count`` attempts never finish, the way a request Modal accepts and
    never answers does. The next ``failed_attempt_count`` attempts fail with ``error``. The
    rest answer at once. ``_future`` has no default, so a call made without it fails.
    """

    def __init__(
        self,
        *,
        contents: bytes = b"",
        entries: Sequence[ModalFileEntry] = (),
        stalled_attempt_count: int = 0,
        error: modal.exception.Error | None = None,
        failed_attempt_count: int = 0,
    ) -> None:
        self._contents = contents
        self._entries = list(entries)
        self._stalled_attempt_count = stalled_attempt_count
        self._error = error
        self._failed_attempt_count = failed_attempt_count
        self.object_id: str | None = None
        self.attempts: list[Future[Any]] = []

    def _attempt(self, answer: Callable[[], Any]) -> Future[Any]:
        attempt: Future[Any] = Future()
        attempt_index = len(self.attempts)
        self.attempts.append(attempt)
        if attempt_index < self._stalled_attempt_count:
            return attempt
        if attempt_index < self._stalled_attempt_count + self._failed_attempt_count:
            assert self._error is not None
            attempt.set_exception(self._error)
            return attempt
        attempt.set_result(answer())
        return attempt

    def _hydrated(self) -> "_FakeModalVolume":
        self.object_id = _FAKE_VOLUME_OBJECT_ID
        return self

    def hydrate(self, *, _future: bool) -> Future[Any]:
        return self._attempt(self._hydrated)

    def listdir(self, path: str, *, _future: bool, recursive: bool = False) -> Future[Any]:
        return self._attempt(lambda: self._entries)

    def read_file_into_fileobj(
        self, path: str, fileobj: io.BytesIO, *, _future: bool, progress_cb: Callable[..., None]
    ) -> Future[Any]:
        return self._attempt(lambda: fileobj.write(self._contents))

    def remove_file(self, path: str, *, _future: bool, recursive: bool = False) -> Future[Any]:
        return self._attempt(lambda: None)


class _FakeModalSandbox:
    """Minimal stand-in for modal.Sandbox.

    Raises ``error`` until ``fail_times`` calls have been made (forever when it
    is None), which drives the boundary's retry path without a Modal connection.
    """

    def __init__(
        self,
        poll_result: int | None = None,
        error: modal.exception.Error | None = None,
        fail_times: int | None = None,
        tags: Mapping[str, str] = {},
    ) -> None:
        self._poll_result = poll_result
        self._error = error
        self._fail_times = fail_times
        self._tags = dict(tags)
        self.call_count = 0

    def _fail_while_due(self) -> None:
        self.call_count += 1
        if self._error is not None and (self._fail_times is None or self.call_count <= self._fail_times):
            raise self._error

    def poll(self) -> int | None:
        self._fail_while_due()
        return self._poll_result

    def get_tags(self) -> dict[str, str]:
        self._fail_while_due()
        return self._tags


# Verbatim from Modal.
_VANISHED_SANDBOX_MESSAGE: Final[str] = (
    "Modal Sandbox with container ID ta-01M4A0SXM3EV955NX4NP1YXA7V not found. "
    "This means this Sandbox has already shut down. (Error code: OLK03GN0)"
)


class _FakeModalContainerProcess:
    """Stand-in for modal's ContainerProcess whose calls fail the way a vanished sandbox's do."""

    def __init__(self, error: modal.exception.Error) -> None:
        self._error = error

    @property
    def stdout(self) -> "_FakeModalStdoutStream":
        return _FakeModalStdoutStream(self._error)

    def wait(self) -> int:
        raise self._error


class _FakeModalStdoutStream:
    """Stand-in for a ContainerProcess's stdout stream whose read fails the way a vanished sandbox's does."""

    def __init__(self, error: modal.exception.Error) -> None:
        self._error = error

    def read(self) -> str:
        raise self._error


def test_exec_process_wait_reports_a_sandbox_modal_ended_mid_command_in_our_vocabulary() -> None:
    """Collecting a command's exit code goes over the wire, so it must translate what Modal answers.

    Modal can end the task between starting a command and reporting its exit, in
    which case the exit never arrives and the wait fails instead. An untranslated
    modal.exception here reaches callers that only catch ModalProxy* errors.
    """
    process = DirectExecProcess.model_construct(
        process=_FakeModalContainerProcess(modal.exception.NotFoundError(_VANISHED_SANDBOX_MESSAGE))
    )

    with pytest.raises(ModalProxySandboxGoneError):
        process.wait()


def test_exec_output_read_reports_a_sandbox_modal_ended_mid_command_in_our_vocabulary() -> None:
    """Reading a command's output streams from the sandbox's task, so it fails once Modal ends that task."""
    process = DirectExecProcess.model_construct(
        process=_FakeModalContainerProcess(modal.exception.NotFoundError(_VANISHED_SANDBOX_MESSAGE))
    )

    with pytest.raises(ModalProxySandboxGoneError):
        process.get_stdout().read()


def test_direct_sandbox_poll_returns_none_while_running() -> None:
    sandbox = DirectSandbox.model_construct(sandbox=_FakeModalSandbox(poll_result=None))
    assert sandbox.poll() is None


def test_direct_sandbox_poll_returns_exit_code_when_finished() -> None:
    sandbox = DirectSandbox.model_construct(sandbox=_FakeModalSandbox(poll_result=137))
    assert sandbox.poll() == 137


def test_direct_sandbox_poll_translates_modal_errors() -> None:
    sandbox = DirectSandbox.model_construct(sandbox=_FakeModalSandbox(error=modal.exception.NotFoundError("gone")))
    with pytest.raises(ModalProxyNotFoundError):
        sandbox.poll()


def test_get_tags_rides_out_a_transient_modal_failure() -> None:
    """A tag read is made on every discovery; one transient status must not fail the whole command."""
    fake = _FakeModalSandbox(error=modal.exception.InternalError("PU7M8MBO"), fail_times=1, tags={"host_id": "h-1"})
    sandbox = DirectSandbox.model_construct(sandbox=fake)

    assert sandbox.get_tags() == {"host_id": "h-1"}
    assert fake.call_count == 2, "expected one transient failure followed by a successful retry"


def test_get_tags_does_not_retry_a_semantic_modal_failure() -> None:
    """Modal answering "no" is a verdict, not a blip: surface it on the first attempt."""
    fake = _FakeModalSandbox(error=modal.exception.InvalidError("bad sandbox"))
    sandbox = DirectSandbox.model_construct(sandbox=fake)

    with pytest.raises(ModalProxyInvalidError):
        sandbox.get_tags()

    assert fake.call_count == 1, "a semantic failure must not be retried"


def test_get_tags_does_not_retry_a_missing_environment() -> None:
    """An environment that does not exist stays missing; waiting out the budget only delays the verdict."""
    fake = _FakeModalSandbox(error=modal.exception.NotFoundError("Environment 'mngr-abc123' not found"))
    sandbox = DirectSandbox.model_construct(sandbox=fake)

    with pytest.raises(ModalProxyNotFoundError):
        sandbox.get_tags()

    assert fake.call_count == 1, "a missing environment must not be retried"


def test_read_file_rides_out_a_block_storage_server_error() -> None:
    """A host-record read must survive one 5xx from the storage behind the volume.

    Modal fetches a volume's blocks over HTTP and reports a failed status as an
    ExecutionError -- the class it otherwise uses for programming errors -- so without
    the wording check this arrives as a plain ModalProxyError and fails on its first blip.
    """
    fake = _FakeModalVolume(
        contents=b'{"host_id": "host-1"}',
        error=modal.exception.ExecutionError(_BLOCK_STORAGE_500_MESSAGE),
        failed_attempt_count=1,
    )
    volume = DirectVolume.model_construct(volume=fake)

    assert volume.read_file("/hosts/host-1.json") == b'{"host_id": "host-1"}'
    assert len(fake.attempts) == 2, "expected one failed read followed by a successful retry"


def test_modal_still_reports_a_failed_block_request_in_the_words_we_read_as_transient() -> None:
    """Modal still raises ExecutionError carrying the status when block storage fails.

    A standing bet on an upstream string, and the only place it can be settled: a 5xx from
    Cloudflare cannot be provoked, so no test can reach this condition for real. Reading the
    raise site is what keeps a reword from silently turning the retry off again.
    """
    raise_site_source = inspect.getsource(_raise_on_block_response_error)

    assert 'ExecutionError(f"Request failed with status {response.status}' in raise_site_source, (
        "Modal no longer reports a failed block-storage request in the words "
        "is_block_storage_server_error recognizes, so a volume read or write will fail on its "
        "first 5xx again. Update _BLOCK_STORAGE_SERVER_ERROR_RE in modal_proxy/errors.py to "
        f"match what Modal now raises:\n{raise_site_source}"
    )


_SHORT_ATTEMPT_STALL_SECONDS: Final[float] = 0.05


@pytest.mark.parametrize(
    ("call_volume", "expected_answer"),
    [
        pytest.param(lambda volume: volume.get_object_id(), _FAKE_VOLUME_OBJECT_ID, id="get_object_id"),
        pytest.param(
            lambda volume: volume.listdir("/hosts/"),
            [FileEntry(path="hosts/host-1.json", type=FileEntryType.FILE, mtime=1700000000.0, size=21)],
            id="listdir",
        ),
        pytest.param(lambda volume: volume.read_file("/hosts/host-1.json"), b'{"host_id": "host-1"}', id="read_file"),
        pytest.param(lambda volume: volume.remove_file("/hosts/host-1.json"), None, id="remove_file"),
    ],
)
def test_a_volume_call_modal_never_answers_is_cancelled_and_reissued(
    call_volume: Callable[[DirectVolume], object], expected_answer: object
) -> None:
    """A request Modal accepts and never answers must not hold the caller until an outer budget fires.

    The stalled attempt has to be cancelled, not just abandoned: left running, it could still
    complete after the call that replaced it (MIND-290).
    """
    fake = _FakeModalVolume(
        contents=b'{"host_id": "host-1"}',
        entries=(ModalFileEntry(path="hosts/host-1.json", type=ModalFileEntryType.FILE, mtime=1700000000, size=21),),
        stalled_attempt_count=1,
    )
    volume = DirectVolume.model_construct(volume=fake, attempt_stall_seconds=_SHORT_ATTEMPT_STALL_SECONDS)

    assert call_volume(volume) == expected_answer
    assert [attempt.cancelled() for attempt in fake.attempts] == [True, False]


class _SteadilyStreamingModalVolume:
    """Stand-in for modal.Volume whose read reports progress without pause for ``transfer_seconds``.

    That is a transfer that outlasts any one stall window but never goes silent: a large file
    on a slow link.
    """

    def __init__(self, *, contents: bytes, transfer_seconds: float) -> None:
        self._contents = contents
        self._transfer_seconds = transfer_seconds
        self.attempts: list[Future[int]] = []

    def read_file_into_fileobj(
        self, path: str, fileobj: io.BytesIO, *, _future: bool, progress_cb: Callable[..., None]
    ) -> Future[int]:
        attempt: Future[int] = Future()
        self.attempts.append(attempt)
        threading.Thread(target=self._stream, args=(attempt, fileobj, progress_cb), daemon=True).start()
        return attempt

    def _stream(self, attempt: Future[int], fileobj: io.BytesIO, progress_cb: Callable[..., None]) -> None:
        finished_at = time.monotonic() + self._transfer_seconds
        while time.monotonic() < finished_at and not attempt.cancelled():
            progress_cb(advance=1)
        if attempt.set_running_or_notify_cancel():
            attempt.set_result(fileobj.write(self._contents))


def test_read_file_lets_a_transfer_outlast_the_stall_window_while_bytes_keep_arriving() -> None:
    """The deadline bounds silence, not duration, so a long download is not cut off and re-started."""
    fake = _SteadilyStreamingModalVolume(
        contents=b"outputs archive", transfer_seconds=4 * _SHORT_ATTEMPT_STALL_SECONDS
    )
    volume = DirectVolume.model_construct(volume=fake, attempt_stall_seconds=_SHORT_ATTEMPT_STALL_SECONDS)

    assert volume.read_file("/archives/outputs.tar.gz") == b"outputs archive"
    assert [attempt.cancelled() for attempt in fake.attempts] == [False]


class _FakeUploadBatch:
    """Stand-in for the batch ``batch_upload`` yields: ``put_file`` only records what to upload."""

    def __init__(self) -> None:
        self.contents_by_path: dict[str, bytes] = {}

    def put_file(self, local_file: io.BytesIO, remote_path: str) -> None:
        self.contents_by_path[remote_path] = local_file.getvalue()


class _FakeUpload:
    """Stand-in for the context manager ``batch_upload`` returns, which uploads in its exit.

    The blocking ``__exit__`` runs ``finish`` in the caller's thread, as Modal's does. ``__aexit__``
    hands back a coroutine that runs it on Modal's event loop instead. The coroutine is built with
    Modal's own ``asyncify``, so the test needs no async code of its own.
    """

    def __init__(self, finish: Callable[[_FakeUploadBatch], None]) -> None:
        self._finish = finish
        self._batch = _FakeUploadBatch()
        self.exit_coroutine: Coroutine[Any, Any, None] | None = None

    def __enter__(self) -> _FakeUploadBatch:
        return self._batch

    def __exit__(self, *exc_info: object) -> None:
        self._finish(self._batch)

    def __aexit__(self, *exc_info: object) -> Coroutine[Any, Any, None]:
        self.exit_coroutine = asyncify(self._finish)(self._batch)
        return self.exit_coroutine


class _FakeUploadingModalVolume:
    """Stand-in for modal.Volume whose first ``stalled_upload_count`` uploads never finish.

    A stalled upload blocks until the context exits, so on the way out it releases any stalled
    upload still holding a thread.
    """

    def __init__(self, *, stalled_upload_count: int) -> None:
        self._stalled_upload_count = stalled_upload_count
        self._is_stalled_upload_released = threading.Event()
        self.uploads: list[_FakeUpload] = []
        self.committed_contents_by_path: dict[str, bytes] = {}

    def __enter__(self) -> "_FakeUploadingModalVolume":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._is_stalled_upload_released.set()

    def hydrate(self, *, _future: bool) -> Future[Any]:
        hydrated: Future[Any] = Future()
        hydrated.set_result(self)
        return hydrated

    def batch_upload(self, *, force: bool) -> _FakeUpload:
        is_stalled = len(self.uploads) < self._stalled_upload_count
        upload = _FakeUpload(self._stall if is_stalled else self._commit)
        self.uploads.append(upload)
        return upload

    def _stall(self, batch: _FakeUploadBatch) -> None:
        self._is_stalled_upload_released.wait()

    def _commit(self, batch: _FakeUploadBatch) -> None:
        self.committed_contents_by_path.update(batch.contents_by_path)


def test_write_files_cancels_an_upload_modal_never_answers_and_reissues_it() -> None:
    """A stalled upload must be stopped before it is re-issued, not left to commit stale contents later.

    The coroutine of the stalled upload has to be closed while the work it was waiting on is still
    blocked: an abandoned attempt would still be suspended there.
    """
    with _FakeUploadingModalVolume(stalled_upload_count=1) as fake:
        volume = DirectVolume.model_construct(volume=fake, attempt_stall_seconds=_SHORT_ATTEMPT_STALL_SECONDS)

        volume.write_files({"/hosts/host-1.json": b'{"host_id": "host-1"}'})

        assert fake.committed_contents_by_path == {"/hosts/host-1.json": b'{"host_id": "host-1"}'}
        assert len(fake.uploads) == 2
        stalled_exit = fake.uploads[0].exit_coroutine
        assert stalled_exit is not None
        assert inspect.getcoroutinestate(stalled_exit) == inspect.CORO_CLOSED


class _StubWhoseFirstCommitNeverAnswers:
    """Stand-in for Modal's gRPC stub: the first ``VolumePutFiles2`` never answers, later ones commit.

    The unanswered call blocks a thread until the context exits.
    """

    def __init__(self) -> None:
        self._is_unanswered_call_released = threading.Event()
        self.requests: list[api_pb2.VolumePutFiles2Request] = []
        self.VolumePutFiles2 = asyncify(self._put_files)

    def __enter__(self) -> "_StubWhoseFirstCommitNeverAnswers":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._is_unanswered_call_released.set()

    def _put_files(self, request: api_pb2.VolumePutFiles2Request, retry: object) -> api_pb2.VolumePutFiles2Response:
        self.requests.append(request)
        if len(self.requests) == 1:
            self._is_unanswered_call_released.wait()
        return api_pb2.VolumePutFiles2Response()


class _StandInModalClient:
    """Stand-in for Modal's client, carrying only what a hydrated volume's upload reads from it."""

    _snapshotted: bool = False

    def __init__(self, stub: _StubWhoseFirstCommitNeverAnswers) -> None:
        self._stub = stub


def _hydrated_v2_modal_volume(client: _StandInModalClient) -> modal.Volume:
    """A modal.Volume that runs Modal's own batch upload against ``client``."""
    metadata = api_pb2.VolumeMetadata(version=api_pb2.VolumeFsVersion.VOLUME_FS_VERSION_V2)
    hydrated = _Volume._new_hydrated(_FAKE_VOLUME_OBJECT_ID, client, metadata)  # ty: ignore[invalid-argument-type]
    return synchronizer._translate_out(hydrated)


def test_a_cancelled_write_names_the_step_of_modals_upload_it_was_waiting_in() -> None:
    """A stalled upload must say which step it was stuck in: Modal's commit, its block storage, or hashing.

    Modal's real upload runs here, through both of its nested context managers, against a commit that
    never answers.
    """
    with _StubWhoseFirstCommitNeverAnswers() as stub, capture_loguru() as log_output:
        modal_volume = _hydrated_v2_modal_volume(_StandInModalClient(stub))
        volume = DirectVolume.model_construct(volume=modal_volume, attempt_stall_seconds=_SHORT_ATTEMPT_STALL_SECONDS)

        volume.write_files({"/hosts/host-1.json": b'{"host_id": "host-1"}'})

    assert len(stub.requests) == 2
    assert re.search(
        r"cancelled the attempt while it waited in .*"
        r"batch_upload \(modal/volume\.py:\d+\) > "
        r"_VolumeUploadContextManager2\.__aexit__ \(modal/volume\.py:\d+\) > "
        r"_VolumeUploadContextManager2\._put_file_specs \(modal/volume\.py:\d+\)",
        log_output.getvalue(),
    ), log_output.getvalue()


def test_an_upload_gets_time_for_its_size_on_top_of_the_stall_window() -> None:
    """Modal reports no progress for an upload, so its deadline has to cover the whole transfer."""
    assert _upload_stall_seconds(20.0, byte_count=4096) == pytest.approx(20.0, abs=0.1)
    assert _upload_stall_seconds(20.0, byte_count=100 * 1024 * 1024) == pytest.approx(420.0)


def test_transient_retry_gives_up_on_elapsed_time_not_attempt_count() -> None:
    """However many attempts fit in the budget, what ends the retry is spending its seconds."""

    def is_stopped_after(elapsed_seconds: float, attempt_number: int) -> bool:
        retry_state = _make_retry_state(modal.exception.InternalError("PU7M8MBO"), attempt_number)
        retry_state.start_time = retry_state.start_time - elapsed_seconds
        return _TRANSIENT_STOP(retry_state)

    assert is_stopped_after(_TRANSIENT_RETRY_BUDGET_SECONDS - 1.0, attempt_number=99) is False
    assert is_stopped_after(_TRANSIENT_RETRY_BUDGET_SECONDS + 1.0, attempt_number=2) is True


# Every Modal call this boundary makes, and whether a transient failure makes
# us re-issue it. Retrying is safe exactly when issuing the call twice is
# indistinguishable from issuing it once, which is a property of the operation,
# so every call has to answer for itself.
_IS_RETRIED_BY_BOUNDARY_CALL: Final[Mapping[FunctionType, bool]] = {
    # Reads, made on every discovery.
    DirectModalInterface.app_lookup: True,
    DirectModalInterface.sandbox_list: True,
    DirectModalInterface.sandbox_from_id: True,
    DirectModalInterface.volume_list: True,
    DirectModalInterface.is_function_deployed: True,
    DirectSandbox.get_tags: True,
    DirectSandbox.poll: True,
    DirectSandbox.tunnels: True,
    DirectVolume.get_object_id: True,
    DirectVolume.listdir: True,
    DirectVolume.read_file: True,
    # Writes that land the same result however many times they run.
    DirectVolume.remove_file: True,
    DirectVolume.write_files: True,
    # Mutations: Modal may have applied one of these before failing to say so.
    DirectModalInterface.sandbox_create: False,
    DirectModalInterface.volume_delete: False,
    DirectModalInterface.environment_create: False,
    DirectSandbox.exec: False,
    DirectSandbox.set_tags: False,
    DirectSandbox.snapshot_filesystem: False,
    DirectSandbox.terminate: False,
    DirectImage.build: False,
    DirectApp.run: False,
    # Local construction or SDK-lazy handles -- no control-plane call to retry.
    DirectModalInterface.app_create: False,
    DirectModalInterface.image_debian_slim: False,
    DirectModalInterface.image_from_registry: False,
    DirectModalInterface.image_from_id: False,
    DirectModalInterface.volume_from_name: False,
    DirectModalInterface.secret_from_dict: False,
    DirectModalInterface.function_from_name: False,
    DirectModalInterface.enable_output_capture: False,
    DirectSandbox.get_object_id: False,
    DirectVolume.get_name: False,
    DirectVolume.get_created_at: False,
    DirectVolume.reload: False,
    DirectVolume.commit: False,
    DirectImage.get_object_id: False,
    DirectImage.apt_install: False,
    DirectImage.dockerfile_commands: False,
    DirectApp.get_app_id: False,
    DirectApp.get_name: False,
    # Retried, but for a failure of their own rather than a transient one.
    DirectFunction.get_web_url: False,
    DirectImage.fetch_build_logs: False,
    # Classifies its own failures and leaves retrying to its caller.
    DirectModalInterface.deploy: False,
    # A CLI read, which fails as a plain error and never as one of the SDK's transient types.
    DirectModalInterface.app_list_json: False,
}

_BOUNDARY_CLASSES: Final[Sequence[type]] = (
    DirectModalInterface,
    DirectApp,
    DirectImage,
    DirectSandbox,
    DirectVolume,
    DirectFunction,
)


def _public_methods(cls: type) -> set[FunctionType]:
    """The Modal calls a boundary class defines, excluding pydantic's own model hooks."""
    return {
        member
        for name, member in vars(cls).items()
        if not name.startswith("_") and isinstance(member, FunctionType) and name not in dir(BaseModel)
    }


@pytest.mark.parametrize(
    ("boundary_call", "is_retried"),
    [
        pytest.param(boundary_call, is_retried, id=boundary_call.__qualname__)
        for boundary_call, is_retried in _IS_RETRIED_BY_BOUNDARY_CALL.items()
    ],
)
def test_boundary_call_retries_transient_failures_iff_it_is_safe_to_reissue(
    boundary_call: FunctionType, is_retried: bool
) -> None:
    # tenacity records its policy on the function it wraps, and functools.wraps
    # carries that through _translate_exceptions.
    retrying = vars(boundary_call).get("retry")
    if not is_retried:
        assert retrying is None or retrying.retry is not _TRANSIENT_RETRY
        return
    assert retrying is not None, f"{boundary_call.__qualname__} carries no retry"
    assert retrying.retry is _TRANSIENT_RETRY, f"{boundary_call.__qualname__} does not use the shared policy"
    assert retrying.stop is _TRANSIENT_STOP, f"{boundary_call.__qualname__} does not use the shared budget"


def test_every_boundary_call_declares_whether_it_is_safe_to_reissue() -> None:
    """A method added to the boundary has to state whether it is safe to re-issue."""
    declared = set(_IS_RETRIED_BY_BOUNDARY_CALL)
    defined = {method for cls in _BOUNDARY_CLASSES for method in _public_methods(cls)}

    assert sorted(method.__qualname__ for method in defined - declared) == []
    assert sorted(method.__qualname__ for method in declared - defined) == []


# Per-instance credentials


def test_direct_modal_interface_uses_the_sdk_default_client_without_tokens() -> None:
    assert DirectModalInterface()._resolve_client() is None


def test_direct_modal_interface_builds_a_credentials_client_from_its_tokens() -> None:
    """With tokens set, every SDK call goes through one client built from exactly those credentials.

    Building the client opens no connection (the SDK dials lazily on the first
    RPC), so this needs neither a network nor a real token.
    """
    iface = DirectModalInterface(token_id="ak-test", token_secret=SecretStr("as-test"))

    client = iface._resolve_client()

    assert isinstance(client, modal.Client)
    assert iface._resolve_client() is client, "the credentials client is built once and reused"


_SDK_CLASSES_BY_NAME: Final[dict[str, type]] = {
    "App": modal.App,
    "Client": modal.Client,
    "Function": modal.Function,
    "Image": modal.Image,
    "Sandbox": modal.Sandbox,
    "Secret": modal.Secret,
    "Volume": modal.Volume,
}


def test_every_sdk_call_that_accepts_a_client_receives_the_instance_client() -> None:
    """A per-instance token pair reaches Modal only through ``client=``, so every SDK classmethod call in
    direct.py whose signature takes one has to pass it, or that call silently falls back to the ambient
    credentials."""
    source_path = inspect.getsourcefile(DirectModalInterface)
    assert source_path is not None
    missing: list[str] = []
    for node in ast.walk(ast.parse(Path(source_path).read_text())):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        owner = node.func.value
        if not (isinstance(owner, ast.Attribute) and isinstance(owner.value, ast.Name) and owner.value.id == "modal"):
            continue
        sdk_class = _SDK_CLASSES_BY_NAME.get(owner.attr)
        sdk_method = dict(inspect.getmembers(sdk_class)).get(node.func.attr) if sdk_class is not None else None
        if sdk_method is None or "client" not in inspect.signature(sdk_method).parameters:
            continue
        if not any(keyword.arg == "client" for keyword in node.keywords):
            missing.append(f"modal.{owner.attr}.{node.func.attr} at line {node.lineno}")
    assert missing == []


def test_direct_modal_interface_rejects_half_a_token() -> None:
    with pytest.raises(ModalProxyInvalidError, match="token_id and token_secret"):
        DirectModalInterface(token_id="ak-only")


def test_build_modal_cli_env_hands_the_tokens_to_the_cli_without_touching_the_base_env() -> None:
    base_env = {"PATH": "/usr/bin", "MODAL_TOKEN_ID": "ak-ambient", "MODAL_TOKEN_SECRET": "as-ambient"}

    env = build_modal_cli_env(base_env, "ak-instance", SecretStr("as-instance"))

    assert env["MODAL_TOKEN_ID"] == "ak-instance"
    assert env["MODAL_TOKEN_SECRET"] == "as-instance"
    assert env["PATH"] == "/usr/bin"
    assert base_env["MODAL_TOKEN_ID"] == "ak-ambient"


def test_build_modal_cli_env_leaves_the_base_env_alone_without_tokens() -> None:
    base_env = {"PATH": "/usr/bin", "MODAL_TOKEN_ID": "ak-ambient"}
    assert build_modal_cli_env(base_env, None, None) == base_env


def test_deploy_runs_the_cli_with_the_instance_tokens(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The ``modal deploy`` subprocess authenticates with the instance's tokens, not the ambient ones, and
    carries the caller's extra env (the deployed script reads its marker name from it)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    seen_env = tmp_path / "seen_env"
    script = bin_dir / "modal"
    script.write_text(
        f'#!/bin/sh\necho "$MODAL_TOKEN_ID:$MODAL_TOKEN_SECRET:$MNGR_MODAL_SOURCE_MARKER_NAME" > "{seen_env}"\nexit 0\n'
    )
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("MODAL_TOKEN_ID", "ak-ambient")
    monkeypatch.setenv("MODAL_TOKEN_SECRET", "as-ambient")

    DirectModalInterface(token_id="ak-instance", token_secret=SecretStr("as-instance")).deploy(
        tmp_path / "snapshot.py", app_name="my-app", extra_env={"MNGR_MODAL_SOURCE_MARKER_NAME": "marker-fn"}
    )

    assert seen_env.read_text().strip() == "ak-instance:as-instance:marker-fn"
    assert os.environ["MODAL_TOKEN_ID"] == "ak-ambient", "the instance tokens never leak into this process"


def test_deploy_returns_what_the_cli_printed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A deploy that reported success is the one whose output nothing else keeps."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "modal"
    script.write_text(
        '#!/bin/sh\necho "Created web function snapshot_and_shutdown"\necho "a deprecation warning" >&2\nexit 0\n'
    )
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    output = DirectModalInterface().deploy(tmp_path / "snapshot.py", app_name="my-app")

    assert output == "Created web function snapshot_and_shutdown\n\na deprecation warning"


def test_app_list_json_asks_the_cli_for_the_named_environment_with_the_instance_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    seen_call = tmp_path / "seen_call"
    script = bin_dir / "modal"
    script.write_text(
        f'#!/bin/sh\necho "$MODAL_TOKEN_ID $*" > "{seen_call}"\necho \'[{{"app_id": "ap-listed"}}]\'\nexit 0\n'
    )
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    listing = DirectModalInterface(token_id="ak-instance", token_secret=SecretStr("as-instance")).app_list_json(
        environment_name="mngr_test-listed-env"
    )

    assert seen_call.read_text().strip() == "ak-instance app list --env mngr_test-listed-env --json"
    assert listing.strip() == '[{"app_id": "ap-listed"}]'


def test_app_list_json_reports_a_listing_the_cli_refused_as_a_proxy_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = tmp_path / "bin"
    _write_fake_modal(bin_dir, tmp_path / "count", fail_times=1, error_message="Environment 'gone' not found")
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    with pytest.raises(ModalProxyError, match="Environment 'gone' not found"):
        DirectModalInterface().app_list_json(environment_name="gone")


def test_app_list_json_reports_a_cli_that_cannot_be_started_as_a_proxy_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its one caller annotates a failure with the listing and catches nothing but a proxy error."""
    bin_dir_without_modal = tmp_path / "bin"
    bin_dir_without_modal.mkdir()
    monkeypatch.setenv("PATH", str(bin_dir_without_modal))

    with pytest.raises(ModalProxyError, match="Failed to run `modal app list` for Modal environment 'listed-env'"):
        DirectModalInterface().app_list_json(environment_name="listed-env")


# The real Modal refusal when the modal-workspace has no deployed-app slots left.
_DEPLOYED_APP_LIMIT_MESSAGE = "Deployment failed: reached limit of 1000 deployed apps"


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        pytest.param(_DEPLOYED_APP_LIMIT_MESSAGE, True, id="real_modal_message"),
        pytest.param(
            "Error: Modal provider 'modal' failed to initialize: "
            "Deployment failed: reached limit of 1000 deployed apps\n"
            "Please upgrade your workspace plan and re-deploy: https://modal.com/settings/imbue/plans",
            True,
            id="wrapped_in_provider_init_failure",
        ),
        pytest.param("REACHED LIMIT OF 1000 DEPLOYED APPS", True, id="case_insensitive"),
        pytest.param("reached limit of 250 deployed apps", True, id="other_cap_size"),
        # The ephemeral-app cap shares the "reached limit of" wording but drains on
        # its own as concurrent runs finish, so it must stay retryable.
        pytest.param(
            "App creation failed: reached limit of 100 ephemeral apps", False, id="ephemeral_cap_is_not_this"
        ),
        pytest.param("Failed to deploy snapshot.py: some other error", False, id="unrelated_error"),
        pytest.param("", False, id="empty"),
    ],
)
def test_is_deployed_app_limit_error(message: str, expected: bool) -> None:
    assert is_deployed_app_limit_error(message) is expected


def test_deploy_reports_a_full_deployed_app_cap_as_not_retryable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No wait frees a deployed-app slot, so the caller's deploy retry must not treat this as retryable."""
    bin_dir = tmp_path / "bin"
    counter = tmp_path / "count"
    _write_fake_modal(bin_dir, counter, fail_times=10, error_message=_DEPLOYED_APP_LIMIT_MESSAGE)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    with pytest.raises(ModalProxyDeployedAppLimitError) as exc_info:
        DirectModalInterface().deploy(tmp_path / "snapshot.py", app_name="my-app")

    assert not isinstance(exc_info.value, ModalProxyDeployRetryableError)


def test_translate_modal_error_reads_the_deployed_app_cap_off_the_message() -> None:
    """Modal signals the cap through the message, so the wire status must not decide it.

    ``RESOURCE_EXHAUSTED`` maps to ``ResourceExhaustedError`` and thence to the
    retryable ``ModalProxyRateLimitError``, which would send ``_retry_transient``
    spinning on a cap that no wait can clear.
    """
    translated = _translate_modal_error(modal.exception.ResourceExhaustedError(_DEPLOYED_APP_LIMIT_MESSAGE))

    assert isinstance(translated, ModalProxyDeployedAppLimitError)
    assert not _is_transient_modal_error(translated)
