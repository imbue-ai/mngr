# Direct implementation of ModalInterface that wraps the real Modal Python SDK.
#
# All modal.exception.* errors are translated to ModalProxy* errors at the
# boundary so that callers never need to import the modal package.
# Calls that are safe to issue twice wait out a transient Modal failure; see
# _retry_transient. Where a method carries both decorators, `@_translate_exceptions`
# goes innermost and `@retry` above it, so every retry predicate here decides on
# ModalProxy* types rather than keeping its own list of the Modal classes they
# came from.

import concurrent.futures
import gc
import io
import os
import subprocess
import tempfile
import time
from collections.abc import Callable
from collections.abc import Coroutine
from collections.abc import Generator
from contextlib import AbstractContextManager
from datetime import datetime
from datetime import timezone
from functools import wraps
from io import StringIO
from pathlib import Path
from types import AsyncGeneratorType
from types import CoroutineType
from types import FrameType
from types import GeneratorType
from typing import Any
from typing import Final
from typing import Mapping
from typing import NoReturn
from typing import ParamSpec
from typing import Sequence
from typing import TypeVar

import modal
import modal.exception
from grpclib.exceptions import ProtocolError
from grpclib.exceptions import StreamTerminatedError
from loguru import logger
from modal._utils.async_utils import synchronizer
from modal.stream_type import StreamType as ModalStreamType
from modal.types import FileEntryType as ModalFileEntryType
from modal.volume import AbstractVolumeUploadContextManager
from pydantic import ConfigDict
from pydantic import Field
from pydantic import PrivateAttr
from pydantic import SecretStr
from tenacity import RetryCallState
from tenacity import retry
from tenacity import retry_if_exception
from tenacity import retry_if_exception_type
from tenacity import retry_if_result
from tenacity import stop_after_attempt
from tenacity import stop_after_delay
from tenacity import wait_exponential
from tenacity import wait_random

from imbue.concurrency_group.concurrency_group import ConcurrencyExceptionGroup
from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.imbue_common.mutable_model import MutableModel
from imbue.modal_proxy.data_types import FileEntry
from imbue.modal_proxy.data_types import FileEntryType
from imbue.modal_proxy.data_types import StreamType
from imbue.modal_proxy.data_types import TunnelInfo
from imbue.modal_proxy.errors import ModalProxyAppLockedError
from imbue.modal_proxy.errors import ModalProxyAuthError
from imbue.modal_proxy.errors import ModalProxyBlockStorageError
from imbue.modal_proxy.errors import ModalProxyCallTimeoutError
from imbue.modal_proxy.errors import ModalProxyConnectionError
from imbue.modal_proxy.errors import ModalProxyDeployFunctionNotFoundError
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
from imbue.modal_proxy.interface import ExecOutput
from imbue.modal_proxy.interface import ExecProcess
from imbue.modal_proxy.interface import FunctionInterface
from imbue.modal_proxy.interface import ImageInterface
from imbue.modal_proxy.interface import ModalInterface
from imbue.modal_proxy.interface import SandboxInterface
from imbue.modal_proxy.interface import SecretInterface
from imbue.modal_proxy.interface import VolumeInterface
from imbue.modal_proxy.log_utils import ModalLoguruWriter
from imbue.modal_proxy.log_utils import enable_modal_output_capture


def _translate_modal_cli_not_found(e: FileNotFoundError) -> NoReturn:
    """Translate a FileNotFoundError into ModalProxyError when the modal CLI binary is missing, otherwise re-raise."""
    if e.filename == "modal":
        raise ModalProxyError("The 'modal' CLI command was not found. Install it with: uv tool install modal") from e
    raise e


def _translate_modal_error(e: modal.exception.Error) -> ModalProxyError:
    """Convert a modal exception to the corresponding ModalProxy exception."""
    # Must stay ahead of the isinstance ladder: Modal sends the deployed-app cap
    # as RESOURCE_EXHAUSTED, which maps to the retryable ModalProxyRateLimitError
    # and would set _retry_transient spinning on a cap no wait can clear.
    if is_deployed_app_limit_error(str(e)):
        return ModalProxyDeployedAppLimitError(str(e))
    if isinstance(e, modal.exception.AuthError):
        return ModalProxyAuthError(str(e))
    # A transient status means Modal failed the request rather than answering it, and
    # no wording it carries makes that a verdict.
    if isinstance(e, (modal.exception.NotFoundError, modal.exception.InvalidError)) and is_sandbox_gone_error(str(e)):
        return ModalProxySandboxGoneError(str(e))
    if isinstance(e, modal.exception.NotFoundError):
        return ModalProxyNotFoundError(str(e))
    if isinstance(e, modal.exception.InvalidError):
        return ModalProxyInvalidError(str(e))
    if isinstance(e, modal.exception.InternalError):
        return ModalProxyInternalError(str(e))
    if isinstance(e, modal.exception.ServiceError):
        return ModalProxyServiceError(str(e))
    if isinstance(e, modal.exception.ResourceExhaustedError):
        return ModalProxyRateLimitError(str(e))
    # ExecutionError is also Modal's class for programming errors, so only the wording tells
    # a block-storage failure from one of those.
    if isinstance(e, modal.exception.ExecutionError) and is_block_storage_server_error(str(e)):
        return ModalProxyBlockStorageError(str(e))
    # Checked before RemoteError, which it subclasses.
    if isinstance(e, modal.exception.ImageBuildError):
        return ModalProxyImageBuildError(str(e))
    if isinstance(e, modal.exception.RemoteError):
        return ModalProxyRemoteError(str(e))
    # The SDK raises this when it cannot open a connection to the control plane
    # at all (it folds a connect timeout into the same class), so it is the one
    # branch here that means "Modal was never reached" rather than "Modal said
    # no". Callers act on that difference, so it must not fall through below.
    if isinstance(e, modal.exception.ConnectionError):
        return ModalProxyConnectionError(str(e))
    return ModalProxyError(str(e))


_P = ParamSpec("_P")
_R = TypeVar("_R")


def _translate_exceptions(func: Callable[_P, _R]) -> Callable[_P, _R]:
    """Decorator that translates modal.exception.Error to ModalProxyError at the boundary."""

    @wraps(func)
    def wrapper(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        try:
            return func(*args, **kwargs)
        except modal.exception.Error as e:
            raise _translate_modal_error(e) from e

    return wrapper


def build_modal_cli_env(
    base_env: Mapping[str, str], token_id: str | None, token_secret: SecretStr | None
) -> dict[str, str]:
    """The environment for a ``modal`` CLI subprocess: ``base_env`` plus the instance's own tokens, if any.

    The CLI resolves credentials the same way the SDK does (``MODAL_TOKEN_*``
    env, then ``~/.modal.toml``), so an instance that carries its own tokens
    hands them to the subprocess through its environment rather than mutating
    this process's ``os.environ``. Without tokens the base environment is
    returned unchanged, so the CLI's own resolution applies.
    """
    env = dict(base_env)
    if token_id is not None and token_secret is not None:
        env["MODAL_TOKEN_ID"] = token_id
        env["MODAL_TOKEN_SECRET"] = token_secret.get_secret_value()
    return env


# Conversion helpers


def _to_modal_stream_type(st: StreamType) -> ModalStreamType:
    """Convert our StreamType to modal's StreamType."""
    match st:
        case StreamType.PIPE:
            return ModalStreamType.PIPE
        case StreamType.DEVNULL:
            return ModalStreamType.DEVNULL
        case _:
            raise ModalProxyError(f"Unsupported StreamType: {st}")


def _to_file_entry_type(modal_type: ModalFileEntryType) -> FileEntryType:
    """Convert modal's FileEntryType to ours."""
    match modal_type:
        case ModalFileEntryType.FILE:
            return FileEntryType.FILE
        case ModalFileEntryType.DIRECTORY:
            return FileEntryType.DIRECTORY
        case _:
            raise ModalProxyError(f"Unsupported Modal FileEntryType: {modal_type}")


def _unwrap_image(iface: ImageInterface) -> modal.Image:
    """Extract the modal.Image from a DirectImage."""
    if not isinstance(iface, DirectImage):
        raise ModalProxyTypeError(f"Expected DirectImage, got {type(iface).__name__}")
    return iface.image


def _unwrap_app(iface: AppInterface) -> modal.App:
    """Extract the modal.App from a DirectApp."""
    if not isinstance(iface, DirectApp):
        raise ModalProxyTypeError(f"Expected DirectApp, got {type(iface).__name__}")
    return iface.app


def _unwrap_volume(iface: VolumeInterface) -> modal.Volume:
    """Extract the modal.Volume from a DirectVolume."""
    if not isinstance(iface, DirectVolume):
        raise ModalProxyTypeError(f"Expected DirectVolume, got {type(iface).__name__}")
    return iface.volume


def _unwrap_secret(iface: SecretInterface) -> modal.Secret:
    """Extract the modal.Secret from a DirectSecret."""
    if not isinstance(iface, DirectSecret):
        raise ModalProxyTypeError(f"Expected DirectSecret, got {type(iface).__name__}")
    return iface.secret


def _is_transient_modal_error(e: BaseException) -> bool:
    """Decide whether a Modal failure is a blip worth re-issuing the call for.

    Runs above ``_translate_exceptions``, so it reads our own vocabulary:
    ``ModalProxyTransientError`` already states which Modal failures are
    transient, and asking for the base covers a new subclass without an edit
    here. ``StreamTerminatedError`` / ``ProtocolError`` come from grpclib beneath
    the SDK, so they are not ``modal.exception.Error`` and arrive untranslated.

    A not-found answer is a verdict, not a blip: an environment that does not
    exist stays missing for the whole budget, and the one case where it is
    about to appear (a host create that just made it) is retried by the
    caller that created it.
    """
    return isinstance(e, (ModalProxyTransientError, StreamTerminatedError, ProtocolError))


# How long Modal is allowed to keep failing a call before we stop waiting it
# out. Modal's own client sizes the same quantity at 63s -- the `total_timeout`
# it gives a failing control-plane connection. Its per-call retry covers only
# about 0.7s, which a multi-second blip outlasts, so the wait has to live here.
_TRANSIENT_RETRY_BUDGET_SECONDS: Final[int] = 60
_TRANSIENT_RETRY = retry_if_exception(_is_transient_modal_error)
_TRANSIENT_STOP = stop_after_delay(_TRANSIENT_RETRY_BUDGET_SECONDS)

# Discovery fans dozens of reads at one volume at once, so a blip fails them
# all at the same instant; undithered, they march back in lockstep and turn the
# blip into the rate limit below.
_MAX_RETRY_JITTER_SECONDS: Final[int] = 2
_RETRY_JITTER = wait_random(0, _MAX_RETRY_JITTER_SECONDS)
_TRANSIENT_WAIT = wait_exponential(multiplier=1, min=1, max=10) + _RETRY_JITTER
_RATE_LIMIT_WAIT = wait_exponential(multiplier=5, min=5, max=30) + _RETRY_JITTER


def _transient_wait(retry_state: RetryCallState) -> float:
    """Pick the backoff for a transient-failure retry based on the failure kind.

    A rate limit ("VolumeListFiles rate limit exceeded. Please wait and retry.")
    is shared across every concurrent client, so retrying one as eagerly as an
    ordinary transient keeps it exhausted.
    """
    exception = retry_state.outcome.exception() if retry_state.outcome is not None else None
    if isinstance(exception, ModalProxyRateLimitError):
        return _RATE_LIMIT_WAIT(retry_state)
    return _TRANSIENT_WAIT(retry_state)


def _log_transient_retry(retry_state: RetryCallState) -> None:
    """Report each blip we wait out, so how long Modal's blips last is measurable."""
    outcome = retry_state.outcome
    logger.warning(
        "Modal failed transiently ({}); retrying (attempt {}, {:.0f}s of a {}s budget spent)",
        outcome.exception() if outcome is not None else "unknown",
        retry_state.attempt_number,
        retry_state.seconds_since_start or 0.0,
        _TRANSIENT_RETRY_BUDGET_SECONDS,
    )


# Apply to control-plane calls that are safe to issue twice. Never to a create,
# or to anything else a retry could perform a second time: Modal may have
# applied a call it then failed to report on.
#
# The budget gates whether another attempt starts, so a call can overrun it by
# a backoff plus an attempt.
_retry_transient = retry(
    retry=_TRANSIENT_RETRY,
    stop=_TRANSIENT_STOP,
    wait=_transient_wait,
    before_sleep=_log_transient_retry,
    reraise=True,
)


# How long one attempt at a volume call may go without progress -- an answer, or, for a
# read, another chunk of the file -- before it is cancelled and re-issued. Modal's SDK
# sets no deadline on these calls, so an attempt Modal never answers would otherwise wait
# forever (MIND-290). Modal's own client gives a control-plane attempt 10s where it
# bounds one at all; this leaves room to re-issue within the transient retry budget.
_ATTEMPT_STALL_SECONDS: Final[float] = 20.0


class _AttemptDeadline(MutableModel):
    """When one attempt at a Modal call counts as stalled: ``stall_seconds`` after it last made progress."""

    stall_seconds: float = Field(frozen=True, description="How long the attempt may go without progress")
    last_progress_at: float = Field(
        default_factory=time.monotonic, description="time.monotonic() at the attempt's start or latest progress"
    )

    def extend(self, **_progress_report: Any) -> None:
        """Record progress; shaped as Modal's ``progress_cb``, which Modal calls from its event loop thread."""
        self.last_progress_at = time.monotonic()

    def seconds_remaining(self) -> float:
        return max(0.0, self.last_progress_at + self.stall_seconds - time.monotonic())


def _start_cancellable_call(
    modal_call: Callable[_P, _R], *args: _P.args, **kwargs: _P.kwargs
) -> concurrent.futures.Future[_R]:
    """Start a Modal SDK call as a future whose cancellation stops the call.

    synchronicity, which generates Modal's blocking API, accepts ``_future=True`` on any
    call and returns the ``concurrent.futures.Future`` of the call's task on Modal's event
    loop; cancelling the future cancels the task. Modal's stubs do not declare the keyword.
    """
    return modal_call(*args, **kwargs, _future=True)  # ty: ignore[invalid-argument-type, invalid-explicit-return]


def _start_cancellable_upload_exit(
    upload: AbstractContextManager[AbstractVolumeUploadContextManager],
) -> tuple[concurrent.futures.Future[Any], Coroutine[Any, Any, Any]]:
    """Run a batch upload's exit, where the upload actually happens, as a future whose cancellation stops it.

    synchronicity refuses ``_future=True`` on a context manager's exit, so this goes through
    its private API instead: translate the blocking context manager back to the async one it
    wraps, then schedule that one's exit on Modal's event loop, as ``_future=True`` would.
    The exit's coroutine comes back with the future, so a stall can name the step it is stuck in.
    """
    async_upload = synchronizer._translate_in(upload)
    exit_coroutine = async_upload.__aexit__(None, None, None)
    return synchronizer._run_function_sync_future(exit_coroutine, async_upload.__aexit__), exit_coroutine


def _describe_frame(frame: FrameType) -> str:
    source_path = Path(frame.f_code.co_filename)
    return f"{frame.f_code.co_qualname} ({source_path.parent.name}/{source_path.name}:{frame.f_lineno})"


def _describe_where_suspended(coroutine: Coroutine[Any, Any, Any]) -> str:
    """Name each function a coroutine is suspended in, outermost first, ending with what it last awaits.

    Python 3.12 offers no public way from an awaited ``async_generator_asend`` or ``Task`` to the
    generator or coroutine behind it, so those hops follow the single one among its GC referents.
    Modal's loop may resume the coroutine while another thread reads it, so this is a snapshot.
    """
    steps: list[str] = []
    awaited: object = coroutine
    visited_ids: set[int] = set()
    while awaited is not None and id(awaited) not in visited_ids:
        visited_ids.add(id(awaited))
        match awaited:
            case CoroutineType():
                frame, awaited = awaited.cr_frame, awaited.cr_await
            case AsyncGeneratorType():
                frame, awaited = awaited.ag_frame, awaited.ag_await
            case GeneratorType():
                frame, awaited = awaited.gi_frame, awaited.gi_yieldfrom
            case _:
                behind = [
                    referent
                    for referent in gc.get_referents(awaited)
                    if isinstance(referent, (CoroutineType, AsyncGeneratorType))
                ]
                if len(behind) != 1:
                    steps.append(type(awaited).__name__)
                    break
                awaited = behind[0]
                continue
        if frame is not None:
            steps.append(_describe_frame(frame))
    return " > ".join(steps)


# Slowest upload rate a write is allowed before it counts as stalled: a 2 Mbit/s link.
# Modal reports no progress for an upload, so its deadline has to cover the whole transfer.
_SLOWEST_UPLOAD_BYTES_PER_SECOND: Final[int] = 256 * 1024


def _upload_stall_seconds(attempt_stall_seconds: float, byte_count: int) -> float:
    return attempt_stall_seconds + byte_count / _SLOWEST_UPLOAD_BYTES_PER_SECOND


def _await_attempt(
    attempt: concurrent.futures.Future[_R],
    deadline: _AttemptDeadline,
    call_description: str,
    # The coroutine the attempt runs; None when synchronicity started the call and keeps it hidden
    attempt_coroutine: Coroutine[Any, Any, Any] | None,
) -> _R:
    """Wait for one attempt at a Modal call, cancelling it once it has stalled past its deadline."""
    while not concurrent.futures.wait((attempt,), timeout=deadline.seconds_remaining()).done:
        if deadline.seconds_remaining() <= 0.0:
            # Described before the cancel, which unwinds the coroutine out of the step it is stuck in.
            where_stalled = (
                ""
                if attempt_coroutine is None
                else f" while it waited in {_describe_where_suspended(attempt_coroutine)}"
            )
            if attempt.cancel():
                raise ModalProxyCallTimeoutError(
                    f"Modal made no progress on {call_description} for {deadline.stall_seconds:.3g}s; "
                    f"cancelled the attempt{where_stalled}"
                )
    return attempt.result()


# How long one `modal deploy` subprocess may run before it is considered hung.
# Every deploy failure another attempt could clear is reported as a
# ModalProxyDeployRetryableError and left at that; `mngr_modal.routes.deployment`
# owns the retry, and states why there.
DEPLOY_ATTEMPT_TIMEOUT_SECONDS: Final[int] = 180

# How long `modal app list` may run before it is cut off as hung.
_APP_LIST_TIMEOUT_SECONDS: Final[float] = 30.0


# Looking up a function immediately after deploying it can lose a
# deploy-then-lookup eventual-consistency race: the freshly-deployed function is
# not yet registered/propagated, so the lookup fails not-found when get_web_url
# hydrates the object. The function shows up within a few seconds, so retry with
# backoff. min=1/max=4 over 5 attempts gives ~11s of headroom, which keeps a
# genuinely-missing function failing reasonably fast. The retry lives on
# get_web_url rather than function_from_name because the latter is lazy: the
# server lookup (and thus the NotFoundError) surfaces when get_web_url hydrates.
_LOOKUP_RETRY = retry_if_exception_type(ModalProxyNotFoundError)
_LOOKUP_STOP = stop_after_attempt(5)
_LOOKUP_WAIT = wait_exponential(multiplier=1, min=1, max=4)


# Modal's build-failure result is not ordered against its build logs: the
# ImageBuildError arrives seconds before the failing layer's output is
# queryable, and the log then fills in a piece at a time, so an early fetch
# returns a prefix that stops short of the failing command's output.
#
# Nothing structural marks the end. The batches carry `eof` and `app_done`
# flags and the entries carry a `task_state`, but on this path Modal leaves
# all three unset, and its public log API drops them regardless. The only
# end-of-build signal it gives is a line its builder writes as it terminates
# the failed task, so that is what this waits for -- and because that is prose
# and not protocol, `test_modal_still_reports_a_failed_build_terminating`
# holds Modal to it, and giving up warns rather than quietly truncating.
BUILD_TERMINATION_MARKER: Final[str] = "Terminating task"
_BUILD_LOG_STOP = stop_after_delay(15)
_BUILD_LOG_WAIT = wait_exponential(multiplier=1, min=1, max=4)


def _is_build_log_incomplete(build_log: str) -> bool:
    """Whether a fetched build log has yet to show the build terminating."""
    return BUILD_TERMINATION_MARKER not in build_log


def _last_fetched_build_log(retry_state: RetryCallState) -> str:
    """Report the last log Modal gave us, rather than raising, once the budget is spent."""
    logger.warning(
        "Gave up waiting for Modal to report the build terminating (looking for {!r}); the build log "
        "below may be truncated. If Modal has reworded that line, this marker needs updating.",
        BUILD_TERMINATION_MARKER,
    )
    outcome = retry_state.outcome
    if outcome is None:
        return ""
    return str(outcome.result())


_BUILD_LOG_RETRY = retry_if_result(_is_build_log_incomplete)


class DirectExecOutput(ExecOutput):
    """Wraps the stdout stream from a modal sandbox exec result."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    stream: Any = Field(description="The modal stdout stream object", repr=False)

    @_translate_exceptions
    def read(self) -> str:
        return self.stream.read()


class DirectExecProcess(ExecProcess):
    """Wraps the process object returned by modal sandbox.exec()."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    process: Any = Field(description="The modal ContainerProcess object", repr=False)

    def get_stdout(self) -> ExecOutput:
        return DirectExecOutput.model_construct(stream=self.process.stdout)

    @_translate_exceptions
    def wait(self) -> int:
        return self.process.wait()


class DirectSecret(SecretInterface):
    """Wraps a modal.Secret."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    secret: modal.Secret = Field(description="The underlying modal.Secret", repr=False)


class DirectFunction(FunctionInterface):
    """Wraps a modal.Function."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    function: modal.Function = Field(description="The underlying modal.Function", repr=False)

    @retry(retry=_LOOKUP_RETRY, stop=_LOOKUP_STOP, wait=_LOOKUP_WAIT, reraise=True)
    @_translate_exceptions
    def get_web_url(self) -> str | None:
        return self.function.get_web_url()


class DirectImage(ImageInterface):
    """Wraps a modal.Image."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    image: modal.Image = Field(description="The underlying modal.Image", repr=False)

    def get_object_id(self) -> str:
        return self.image.object_id

    @_translate_exceptions
    def apt_install(self, *packages: str) -> "ImageInterface":
        return DirectImage.model_construct(image=self.image.apt_install(*packages))

    @_translate_exceptions
    def dockerfile_commands(
        self,
        commands: Sequence[str],
        *,
        context_dir: Path | None = None,
        secrets: Sequence[SecretInterface] = (),
        build_args: Mapping[str, str] = {},
    ) -> "ImageInterface":
        modal_secrets = [_unwrap_secret(s) for s in secrets]
        expanded_context_dir = context_dir.expanduser() if context_dir is not None else None
        new_image = self.image.dockerfile_commands(
            list(commands),
            context_dir=expanded_context_dir,
            secrets=modal_secrets,
            build_args=dict(build_args),
        )
        return DirectImage.model_construct(image=new_image)

    @_translate_exceptions
    def build(self, app: AppInterface) -> None:
        self.image.build(_unwrap_app(app))

    @_translate_exceptions
    @retry(
        retry=_BUILD_LOG_RETRY,
        stop=_BUILD_LOG_STOP,
        wait=_BUILD_LOG_WAIT,
        retry_error_callback=_last_fetched_build_log,
    )
    def fetch_build_logs(self) -> str:
        # One layer back is the one that failed; the layers under it succeeded.
        # Modal resolves the fetch through the failed build attempt it keeps on
        # this object, so a fresh handle from an image id would not serve.
        return "".join(entry.message for entry in self.image.logs.fetch(layers=1))


class DirectVolume(VolumeInterface):
    """Wraps a modal.Volume."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    volume: modal.Volume = Field(description="The underlying modal.Volume", repr=False)
    volume_name: str | None = Field(default=None, description="Volume name if known")
    created_at: datetime | None = Field(default=None, description="When the volume was created, if known")
    attempt_stall_seconds: float = Field(
        default=_ATTEMPT_STALL_SECONDS,
        gt=0,
        frozen=True,
        description="How long one attempt at a volume call may go without progress before it is cancelled",
    )

    def get_name(self) -> str | None:
        return self.volume_name

    def get_created_at(self) -> datetime | None:
        return self.created_at

    def _hydrate_within_deadline(self) -> None:
        deadline = _AttemptDeadline(stall_seconds=self.attempt_stall_seconds)
        _await_attempt(_start_cancellable_call(self.volume.hydrate), deadline, "hydrate", attempt_coroutine=None)

    @_retry_transient
    @_translate_exceptions
    def get_object_id(self) -> str:
        # from_name hands back an unhydrated handle, so hydrating is what actually
        # asks the server to resolve the name -- and raises NotFoundError if it cannot.
        self._hydrate_within_deadline()
        return self.volume.object_id

    @_retry_transient
    @_translate_exceptions
    def listdir(self, path: str) -> list[FileEntry]:
        deadline = _AttemptDeadline(stall_seconds=self.attempt_stall_seconds)
        entries = _await_attempt(
            _start_cancellable_call(self.volume.listdir, path), deadline, f"listdir({path!r})", attempt_coroutine=None
        )
        return [
            FileEntry(
                path=e.path,
                type=_to_file_entry_type(e.type),
                mtime=e.mtime,
                size=e.size,
            )
            for e in entries
        ]

    @_retry_transient
    @_translate_exceptions
    def read_file(self, path: str) -> bytes:
        # read_file_into_fileobj rather than read_file: a generator cannot be started as a
        # future, and its progress reports let a long transfer outlast the stall deadline.
        contents = io.BytesIO()
        deadline = _AttemptDeadline(stall_seconds=self.attempt_stall_seconds)
        _await_attempt(
            _start_cancellable_call(self.volume.read_file_into_fileobj, path, contents, progress_cb=deadline.extend),
            deadline,
            f"read_file({path!r})",
            attempt_coroutine=None,
        )
        return contents.getvalue()

    @_retry_transient
    @_translate_exceptions
    def remove_file(self, path: str, *, recursive: bool = False) -> None:
        deadline = _AttemptDeadline(stall_seconds=self.attempt_stall_seconds)
        _await_attempt(
            _start_cancellable_call(self.volume.remove_file, path, recursive=recursive),
            deadline,
            f"remove_file({path!r})",
            attempt_coroutine=None,
        )

    @_retry_transient
    @_translate_exceptions
    def write_files(self, file_contents_by_path: Mapping[str, bytes]) -> None:
        # Entering a batch upload hydrates the volume, so hydrating first, under its own
        # deadline, leaves the exit -- the upload itself -- as the only network step.
        self._hydrate_within_deadline()
        upload = self.volume.batch_upload(force=True)
        batch = upload.__enter__()
        for path, file_data in file_contents_by_path.items():
            batch.put_file(io.BytesIO(file_data), path)
        byte_count = sum(len(file_data) for file_data in file_contents_by_path.values())
        deadline = _AttemptDeadline(stall_seconds=_upload_stall_seconds(self.attempt_stall_seconds, byte_count))
        upload_attempt, upload_exit_coroutine = _start_cancellable_upload_exit(upload)
        _await_attempt(
            upload_attempt,
            deadline,
            f"write_files({sorted(file_contents_by_path)!r})",
            attempt_coroutine=upload_exit_coroutine,
        )

    @_translate_exceptions
    def reload(self) -> None:
        self.volume.reload()

    @_translate_exceptions
    def commit(self) -> None:
        self.volume.commit()


class DirectSandbox(SandboxInterface):
    """Wraps a modal.Sandbox."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    sandbox: modal.Sandbox = Field(description="The underlying modal.Sandbox", repr=False)

    def get_object_id(self) -> str:
        return self.sandbox.object_id

    @_translate_exceptions
    def exec(
        self,
        *args: str,
        stdout: StreamType = StreamType.PIPE,
        stderr: StreamType = StreamType.PIPE,
    ) -> ExecProcess:
        process = self.sandbox.exec(
            *args,
            stdout=_to_modal_stream_type(stdout),
            stderr=_to_modal_stream_type(stderr),
        )
        return DirectExecProcess.model_construct(process=process)

    @_retry_transient
    @_translate_exceptions
    def tunnels(self, *, timeout: int = 50) -> dict[int, TunnelInfo]:
        raw_tunnels = self.sandbox.tunnels(timeout=timeout)
        return {port: TunnelInfo(tcp_socket=tunnel.tcp_socket) for port, tunnel in raw_tunnels.items()}

    @_retry_transient
    @_translate_exceptions
    def get_tags(self) -> dict[str, str]:
        return self.sandbox.get_tags()

    @_translate_exceptions
    def set_tags(self, tags: Mapping[str, str]) -> None:
        self.sandbox.set_tags(dict(tags))

    @_translate_exceptions
    def snapshot_filesystem(self, timeout: int = 120) -> ImageInterface:
        image = self.sandbox.snapshot_filesystem(timeout=timeout)
        return DirectImage.model_construct(image=image)

    @_retry_transient
    @_translate_exceptions
    def poll(self) -> int | None:
        return self.sandbox.poll()

    @_translate_exceptions
    def terminate(self) -> None:
        # wait=True blocks until the sandbox has actually terminated. Modal's V2
        # terminate is otherwise fire-and-forget, so the sandbox keeps appearing
        # in Sandbox.list and polling as running for a window afterward, which
        # makes callers (e.g. start_host) mistake a just-terminated host for a
        # live one. Synchronous termination also matches the FakeSandbox contract.
        self.sandbox.terminate(wait=True)


class DirectApp(AppInterface):
    """Wraps a modal.App."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    app: modal.App = Field(description="The underlying modal.App", repr=False)
    client: modal.Client | None = Field(
        default=None,
        description="Credentials-built client the app's run context authenticates with (None: SDK default)",
        repr=False,
    )

    def get_app_id(self) -> str:
        app_id = self.app.app_id
        if app_id is None:
            raise ModalProxyError("App has no app_id (not yet initialized)")
        return app_id

    def get_name(self) -> str:
        name = self.app.name
        if name is None:
            raise ModalProxyError("App has no name")
        return name

    def run(self, *, environment_name: str) -> Generator[AppInterface, None, None]:
        try:
            with self.app.run(client=self.client, environment_name=environment_name):
                yield self
        except modal.exception.Error as e:
            raise _translate_modal_error(e) from e


class DirectModalInterface(ModalInterface):
    """Implementation of ModalInterface that calls the real Modal Python SDK.

    With ``token_id`` / ``token_secret`` set, every SDK call authenticates
    through a client built from exactly those credentials (``client=``), so a
    provider instance can carry its own Modal account independent of the
    ``MODAL_TOKEN_*`` environment and ``~/.modal.toml``. Unset, the SDK's own
    credential resolution applies unchanged.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    token_id: str | None = Field(default=None, description="Modal token id to authenticate with (None: SDK default)")
    token_secret: SecretStr | None = Field(
        default=None, description="Modal token secret to authenticate with (None: SDK default)"
    )
    _client: modal.Client | None = PrivateAttr(default=None)

    deploy_attempt_timeout_seconds: float = Field(
        default=DEPLOY_ATTEMPT_TIMEOUT_SECONDS,
        gt=0,
        le=DEPLOY_ATTEMPT_TIMEOUT_SECONDS,
        description=(
            "How long one `modal deploy` subprocess may run before it is cut off as hung. "
            "Only shortening it is allowed, because mngr_modal.routes.deployment sizes "
            "DEPLOY_MAX_DURATION_SECONDS from the default."
        ),
    )

    def model_post_init(self, context: Any) -> None:
        if (self.token_id is None) != (self.token_secret is None):
            raise ModalProxyInvalidError("token_id and token_secret must be set together (or both left unset)")
        # Opt every real Modal Sandbox operation into Modal's V2 Sandbox backend. Modal
        # reads MODAL_SANDBOX_V2 from the environment live on each Sandbox call,
        # and Sandbox.list only returns V2 sandboxes when it is set, so it must
        # be process-wide rather than per-create. setdefault preserves an
        # explicit MODAL_SANDBOX_V2=0 opt-out; GPU sandboxes fall back to V1.
        os.environ.setdefault("MODAL_SANDBOX_V2", "1")

    def _resolve_client(self) -> modal.Client | None:
        """The client every SDK call authenticates with: built once from the instance's tokens, or None.

        None means "use the SDK's own credential resolution" (the ``client=``
        default). Building the client opens no connection -- the SDK dials
        lazily on the first RPC -- so this is safe to call eagerly.
        """
        if self.token_id is None or self.token_secret is None:
            return None
        if self._client is None:
            try:
                self._client = modal.Client.from_credentials(self.token_id, self.token_secret.get_secret_value())
            except modal.exception.Error as e:
                raise _translate_modal_error(e) from e
        return self._client

    def _cli_env(self) -> dict[str, str]:
        return build_modal_cli_env(os.environ, self.token_id, self.token_secret)

    # Environment

    def environment_create(self, name: str) -> None:
        try:
            result = subprocess.run(
                ["modal", "environment", "create", name],
                timeout=30,
                check=False,
                capture_output=True,
                text=True,
                env=self._cli_env(),
            )
        except FileNotFoundError as e:
            _translate_modal_cli_not_found(e)
        if result.returncode != 0:
            raise ModalProxyError(f"Failed to create Modal environment '{name}': {result.stderr or result.stdout}")

    # App

    def app_create(self, name: str) -> AppInterface:
        return DirectApp.model_construct(app=modal.App(name), client=self._resolve_client())

    @_retry_transient
    @_translate_exceptions
    def app_lookup(
        self,
        name: str,
        *,
        create_if_missing: bool = True,
        environment_name: str,
    ) -> AppInterface:
        # Get-or-create keyed by name, so re-issuing it cannot produce a second app.
        app = modal.App.lookup(
            name,
            client=self._resolve_client(),
            create_if_missing=create_if_missing,
            environment_name=environment_name,
        )
        return DirectApp.model_construct(app=app, client=self._resolve_client())

    def app_list_json(self, *, environment_name: str) -> str:
        try:
            with ConcurrencyGroup(name="modal-app-list") as concurrency_group:
                result = concurrency_group.run_process_to_completion(
                    ["modal", "app", "list", "--env", environment_name, "--json"],
                    timeout=_APP_LIST_TIMEOUT_SECONDS,
                    is_checked_after=False,
                    env=self._cli_env(),
                )
        except ConcurrencyExceptionGroup as e:
            # A group re-raises whatever left it wrapped in one of these, a CLI that could not be started included.
            failures = "; ".join(str(failure) for failure in e.exceptions)
            raise ModalProxyError(
                f"Failed to run `modal app list` for Modal environment '{environment_name}': {failures}"
            ) from e
        if result.is_timed_out:
            raise ModalProxyError(
                f"Listing the apps of Modal environment '{environment_name}' outran {_APP_LIST_TIMEOUT_SECONDS}s"
            )
        if result.returncode != 0:
            raise ModalProxyError(
                f"Failed to list the apps of Modal environment '{environment_name}': {result.stderr or result.stdout}"
            )
        return result.stdout

    # Image

    def image_debian_slim(self) -> ImageInterface:
        return DirectImage.model_construct(image=modal.Image.debian_slim())

    def image_from_registry(self, name: str) -> ImageInterface:
        return DirectImage.model_construct(image=modal.Image.from_registry(name))

    def image_from_id(self, image_id: str) -> ImageInterface:
        return DirectImage.model_construct(image=modal.Image.from_id(image_id, client=self._resolve_client()))

    # Sandbox

    def sandbox_create(
        self,
        *,
        image: ImageInterface,
        app: AppInterface,
        timeout: int,
        cpu: float,
        memory: int,
        unencrypted_ports: Sequence[int] = (),
        gpu: str | None = None,
        region: str | None = None,
        cidr_allowlist: Sequence[str] | None = None,
        volumes: Mapping[str, VolumeInterface] | None = None,
        experimental_options: Mapping[str, bool] | None = None,
    ) -> SandboxInterface:
        modal_volumes: dict[str | os.PathLike[str], modal.Volume | modal.CloudBucketMount] = {}
        if volumes is not None:
            modal_volumes = {path: _unwrap_volume(vol) for path, vol in volumes.items()}

        try:
            sandbox = modal.Sandbox.create(
                image=_unwrap_image(image),
                app=_unwrap_app(app),
                timeout=timeout,
                cpu=cpu,
                memory=memory,
                unencrypted_ports=list(unencrypted_ports),
                gpu=gpu,
                region=region,
                cidr_allowlist=list(cidr_allowlist) if cidr_allowlist is not None else None,
                volumes=modal_volumes,
                experimental_options=dict(experimental_options) if experimental_options is not None else None,
                client=self._resolve_client(),
            )
        except modal.exception.Error as e:
            raise _translate_modal_error(e) from e
        return DirectSandbox.model_construct(sandbox=sandbox)

    @_retry_transient
    @_translate_exceptions
    def sandbox_list(self, *, app_id: str) -> list[SandboxInterface]:
        return [
            DirectSandbox.model_construct(sandbox=sb)
            for sb in modal.Sandbox.list(app_id=app_id, client=self._resolve_client())
        ]

    @_retry_transient
    @_translate_exceptions
    def sandbox_from_id(self, sandbox_id: str) -> SandboxInterface:
        return DirectSandbox.model_construct(sandbox=modal.Sandbox.from_id(sandbox_id, client=self._resolve_client()))

    # Volume

    def volume_from_name(
        self,
        name: str,
        *,
        create_if_missing: bool = True,
        environment_name: str,
        version: int | None = None,
    ) -> VolumeInterface:
        try:
            if version is not None:
                vol = modal.Volume.from_name(
                    name,
                    create_if_missing=create_if_missing,
                    environment_name=environment_name,
                    version=version,
                    client=self._resolve_client(),
                )
            else:
                vol = modal.Volume.from_name(
                    name,
                    create_if_missing=create_if_missing,
                    environment_name=environment_name,
                    client=self._resolve_client(),
                )
        except modal.exception.Error as e:
            raise _translate_modal_error(e) from e
        return DirectVolume.model_construct(volume=vol, volume_name=name)

    @_retry_transient
    @_translate_exceptions
    def volume_list(self, *, environment_name: str) -> list[VolumeInterface]:
        return [
            # A listed volume carries its metadata, so info() makes no request.
            DirectVolume.model_construct(
                volume=vol, volume_name=vol.name, created_at=vol.info().created_at.astimezone(timezone.utc)
            )
            for vol in modal.Volume.objects.list(environment_name=environment_name, client=self._resolve_client())
        ]

    def volume_delete(self, name: str, *, environment_name: str) -> None:
        try:
            modal.Volume.objects.delete(name, environment_name=environment_name, client=self._resolve_client())
        except modal.exception.Error as e:
            raise _translate_modal_error(e) from e

    # Secret

    def secret_from_dict(self, values: Mapping[str, str | None]) -> SecretInterface:
        return DirectSecret.model_construct(secret=modal.Secret.from_dict(dict(values)))

    # Function

    @_translate_exceptions
    def function_from_name(
        self,
        name: str,
        *,
        app_name: str,
        environment_name: str | None = None,
    ) -> FunctionInterface:
        func = modal.Function.from_name(
            name=name, app_name=app_name, environment_name=environment_name, client=self._resolve_client()
        )
        return DirectFunction.model_construct(function=func)

    @_retry_transient
    @_translate_exceptions
    def is_function_deployed(
        self,
        name: str,
        *,
        app_name: str,
        environment_name: str | None = None,
    ) -> bool:
        # from_name is lazy, so the server lookup happens in hydrate()
        func = modal.Function.from_name(
            name=name, app_name=app_name, environment_name=environment_name, client=self._resolve_client()
        )
        try:
            func.hydrate()
        except modal.exception.NotFoundError:
            return False
        return True

    # CLI

    def deploy(
        self,
        script_path: Path,
        *,
        app_name: str,
        environment_name: str | None = None,
        extra_env: Mapping[str, str] = {},
    ) -> str:
        cmd = ["modal", "deploy"]
        if environment_name is not None:
            cmd.extend(["--env", environment_name])
        cmd.append(str(script_path))

        with tempfile.TemporaryDirectory() as tmpdir:
            try:
                result = subprocess.run(
                    cmd,
                    timeout=self.deploy_attempt_timeout_seconds,
                    check=False,
                    capture_output=True,
                    text=True,
                    env={
                        **self._cli_env(),
                        **extra_env,
                        "MNGR_MODAL_APP_NAME": app_name,
                        "MNGR_MODAL_APP_BUILD_PATH": tmpdir,
                    },
                )
            except FileNotFoundError as e:
                _translate_modal_cli_not_found(e)
            except subprocess.TimeoutExpired as e:
                raise ModalProxyDeployTimeoutError(
                    f"Deploying {script_path} outran the {self.deploy_attempt_timeout_seconds}s one attempt is given"
                ) from e
        output = (result.stdout + "\n" + result.stderr).strip()
        if result.returncode != 0:
            missing_function_id = find_deploy_missing_function_id(output)
            if missing_function_id is not None:
                raise ModalProxyDeployFunctionNotFoundError(
                    missing_function_id,
                    f"Failed to deploy {script_path} (function {missing_function_id} not found): {output}",
                )
            # A concurrent modification to the same app is transient: the lock
            # clears once the other operation finishes, so raise the type the
            # caller's retry rides through.
            if is_app_locked_error(output):
                raise ModalProxyAppLockedError(f"Failed to deploy {script_path} (concurrent modification): {output}")
            if is_image_builder_lost_error(output):
                raise ModalProxyImageBuilderLostError(
                    f"Failed to deploy {script_path} (image build lost its worker): {output}"
                )
            # Nothing this deploy can wait for frees a slot.
            if is_deployed_app_limit_error(output):
                raise ModalProxyDeployedAppLimitError(
                    f"Failed to deploy {script_path} (modal-workspace deployed-app limit reached): {output}"
                )
            raise ModalProxyError(f"Failed to deploy {script_path}: {output}")
        return output

    def enable_output_capture(
        self, is_logging_to_loguru: bool = True
    ) -> AbstractContextManager[tuple[StringIO, ModalLoguruWriter | None]]:
        """Tee Modal SDK output into the yielded StringIO and optionally into loguru."""
        return enable_modal_output_capture(is_logging_to_loguru=is_logging_to_loguru)
