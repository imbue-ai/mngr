"""Agent create attempts for the desktop client.

Creates mngr agents from git repositories or local directories. The repo's
own ``.mngr/settings.toml`` drives all configuration -- no minds.toml,
vendoring, or parent tracking.

Agent create attempts run in background threads so the server remains responsive.
Callers can poll create attempt status via get_create_attempt_info() or stream logs
via get_log_sink().
"""

import json
import os
import re
import shlex
import shutil
import tempfile
import threading
import time
from abc import ABC
from abc import abstractmethod
from collections import deque
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from datetime import datetime
from datetime import timezone
from enum import auto
from pathlib import Path
from subprocess import TimeoutExpired
from typing import Any
from typing import Final
from typing import assert_never
from urllib.parse import urlsplit
from urllib.parse import urlunsplit

from loguru import logger
from pydantic import ConfigDict
from pydantic import Field
from pydantic import JsonValue
from pydantic import PrivateAttr
from pydantic import SkipValidation
from tenacity import RetryCallState
from tenacity import Retrying
from tenacity import retry_if_exception_type
from tenacity import retry_if_not_exception_type
from tenacity import stop_after_delay
from tenacity import wait_fixed

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.concurrency_group.errors import ConcurrencyGroupError
from imbue.concurrency_group.local_process import RunningProcess
from imbue.imbue_common.enums import UpperCaseStrEnum
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.logging import log_span
from imbue.imbue_common.mutable_model import MutableModel
from imbue.imbue_common.pure import pure
from imbue.minds.config.data_types import InstallationPaths
from imbue.minds.config.data_types import MNGR_BINARY
from imbue.minds.desktop_client.app_install import AppInstallOutcome
from imbue.minds.desktop_client.app_install import AppInstallResult
from imbue.minds.desktop_client.app_install import AppSource
from imbue.minds.desktop_client.app_install import app_install_message
from imbue.minds.desktop_client.backend_resolver import INSTANCE_TYPE_LABEL
from imbue.minds.desktop_client.backend_resolver import LAUNCH_MODE_LABEL
from imbue.minds.desktop_client.backend_resolver import NETWORK_RESTRICTED_LABEL
from imbue.minds.desktop_client.backend_resolver import SYSTEM_SERVICES_AGENT_NAME
from imbue.minds.desktop_client.backend_resolver import WORKSPACE_COLOR_LABEL
from imbue.minds.desktop_client.backup_provisioning import BackupSetupRequest
from imbue.minds.desktop_client.backup_provisioning import configure_backups_for_host
from imbue.minds.desktop_client.backup_provisioning import run_mngr_exec_on_agent
from imbue.minds.desktop_client.backup_setup_failures import BackupSetupFailureKind
from imbue.minds.desktop_client.backup_storage_supply import BackupStorageSupplyOutcome
from imbue.minds.desktop_client.backup_storage_supply import supply_awaited_backup_storage
from imbue.minds.desktop_client.connections.primitives import ConnectionBackend
from imbue.minds.desktop_client.connections.primitives import IMBUE_CLOUD_PROVIDER_NAME_PREFIX
from imbue.minds.desktop_client.connections.primitives import backend_for_connection_instance_name
from imbue.minds.desktop_client.connections.primitives import imbue_cloud_provider_name_for_user
from imbue.minds.desktop_client.create_progress import BracketedCommandEventSink
from imbue.minds.desktop_client.create_progress import OperationProgressSnapshot
from imbue.minds.desktop_client.create_progress import OperationProgressTracker
from imbue.minds.desktop_client.create_progress import apply_bootstrap_event_lines
from imbue.minds.desktop_client.create_progress_history import ProgressHistoryStore
from imbue.minds.desktop_client.create_progress_history import create_scope
from imbue.minds.desktop_client.create_progress_history import make_progress_history_store
from imbue.minds.desktop_client.data_types import CreateAttemptQuotaRefusal
from imbue.minds.desktop_client.data_types import MachineSizeSelection
from imbue.minds.desktop_client.data_types import WorkspaceProbeOutcome
from imbue.minds.desktop_client.imbue_cloud_cli import EMAIL_NOT_VERIFIED_ERROR_CLASS
from imbue.minds.desktop_client.imbue_cloud_cli import IMBUE_CLOUD_SESSION_EXPIRED_ERROR_CLASS
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudCli
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudClientTooOldCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudQuotaExceededCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudSessionExpiredCliError
from imbue.minds.desktop_client.imbue_cloud_cli import QUOTA_EXCEEDED_ERROR_CLASS
from imbue.minds.desktop_client.labeled_hosts import ListedHost
from imbue.minds.desktop_client.labeled_hosts import WORKSPACE_ID_LABELED_PROVIDER_NAMES
from imbue.minds.desktop_client.labeled_hosts import find_host_by_create_attempt_id_label
from imbue.minds.desktop_client.labeled_hosts import list_provider_hosts
from imbue.minds.desktop_client.lima_image_prefetch import LimaImageCreateGate
from imbue.minds.desktop_client.lima_image_prefetch import prebaked_image_mngr_setting_args
from imbue.minds.desktop_client.machine_size import machine_size_create_args
from imbue.minds.desktop_client.mngr_command import format_output_tail
from imbue.minds.desktop_client.mngr_command import run_mngr_to_completion
from imbue.minds.desktop_client.mngr_command import shell_quoted_create_flag
from imbue.minds.desktop_client.pending_create_attempts import CREATE_ATTEMPT_ID_HOST_LABEL
from imbue.minds.desktop_client.pending_create_attempts import FAILED_CREATE_ATTEMPT_LOG_TAIL_MAX_LINES
from imbue.minds.desktop_client.pending_create_attempts import PendingCreateAttemptRecord
from imbue.minds.desktop_client.pending_create_attempts import PendingCreateAttemptRequest
from imbue.minds.desktop_client.pending_create_attempts import PendingCreateAttemptState
from imbue.minds.desktop_client.pending_create_attempts import PendingCreateAttemptStore
from imbue.minds.desktop_client.skill_chat import USER_CREATED_LABEL
from imbue.minds.desktop_client.system_interface_health import ProbeGracePurpose
from imbue.minds.desktop_client.system_interface_health import SystemInterfaceHealthTracker
from imbue.minds.desktop_client.template_mngr_pin import InternalMngrCredentialError
from imbue.minds.desktop_client.template_mngr_pin import TemplateMngrPinError
from imbue.minds.desktop_client.template_mngr_pin import internal_mngr_credential
from imbue.minds.desktop_client.workspace_defaults import DEFAULT_WORKSPACE_TEMPLATE_GIT_URL
from imbue.minds.desktop_client.workspace_defaults import default_workspace_git_url
from imbue.minds.desktop_client.workspace_defaults import default_workspace_template_ref
from imbue.minds.desktop_client.workspace_defaults import is_local_workspace_defaults_opt_in
from imbue.minds.desktop_client.workspace_initial_data import INITIAL_DATA_REMOTE_PATH
from imbue.minds.desktop_client.workspace_initial_data import WorkspaceInitialData
from imbue.minds.desktop_client.workspace_initial_data import initial_data_upload_spec
from imbue.minds.desktop_client.workspace_initial_data import write_initial_data_file
from imbue.minds.desktop_client.workspace_routes import NEWER_WORKSPACE_SENTENCE
from imbue.minds.desktop_client.workspace_routes import WorkspaceInitialDataState
from imbue.minds.desktop_client.workspace_routes import WorkspaceRouteReach
from imbue.minds.desktop_client.workspace_routes import WorkspaceRoutesClient
from imbue.minds.desktop_client.workspace_service_route import MNGR_FORWARD_SCHEME
from imbue.minds.desktop_client.workspace_service_route import WORKSPACE_READY_TIMEOUT_SECONDS
from imbue.minds.desktop_client.workspace_service_route import make_workspace_probe_client
from imbue.minds.desktop_client.workspace_service_route import probe_workspace_through_plugin
from imbue.minds.errors import BackupProvisioningError
from imbue.minds.errors import CreateNotConfirmedError
from imbue.minds.errors import CreateOutcomeUnknownError
from imbue.minds.errors import CreateTargetUnresolvedError
from imbue.minds.errors import CreatedWorkspaceTooNewError
from imbue.minds.errors import GitCloneError
from imbue.minds.errors import GitOperationError
from imbue.minds.errors import GitRefNotFoundError
from imbue.minds.errors import LocalRepoPathMissingError
from imbue.minds.errors import MngrCommandError
from imbue.minds.errors import PendingCreateAttemptStoreError
from imbue.minds.errors import WorkspaceNameInUseError
from imbue.minds.lima_image.primitives import get_current_image_arch
from imbue.minds.mngr_settings.provider_blocks import WORKSPACE_HOST_DIR
from imbue.minds.primitives import BackupProvider
from imbue.minds.primitives import CreateAttemptId
from imbue.minds.primitives import DockerRuntime
from imbue.minds.primitives import GitBranch
from imbue.minds.primitives import GitUrl
from imbue.minds.primitives import LaunchMode
from imbue.minds.utils.secret_redaction import redact_secret_env_assignments
from imbue.minds.utils.secret_redaction import redact_url_credentials_in_text
from imbue.mngr.errors import HostNameConflictError
from imbue.mngr.errors import ProviderUnavailableError
from imbue.mngr.hosts.file_upload import UPLOAD_STAGING_DIR_PREFIX
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import AgentName
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import HostName
from imbue.mngr.primitives import ProgressStepId
from imbue.mngr.utils.git_utils import rsync_worktree_over_clone
from imbue.mngr.utils.progress import ProgressEvent
from imbue.mngr.utils.progress import ProgressStep
from imbue.mngr.utils.progress import parse_progress_event
from imbue.mngr.utils.thread_cleanup import start_mngr_thread
from imbue.mngr_imbue_cloud.errors import ImbueCloudAccountSuspendedError
from imbue.mngr_imbue_cloud.errors import ImbueCloudClientTooOldError
from imbue.mngr_imbue_cloud.errors import ImbueCloudEmailNotVerifiedError
from imbue.mngr_imbue_cloud.errors import ImbueCloudLeaseUnavailableError
from imbue.mngr_latchkey.agent_setup import AgentLatchkeySetup
from imbue.mngr_latchkey.agent_setup import LatchkeyGatewayLocation
from imbue.mngr_latchkey.agent_setup import SECRET_LATCHKEY_ENV_VAR_NAMES
from imbue.mngr_latchkey.agent_setup import finalize_host_permissions
from imbue.mngr_latchkey.agent_setup import prepare_agent_latchkey
from imbue.mngr_latchkey.core import Latchkey
from imbue.mngr_latchkey.core import LatchkeyError
from imbue.mngr_latchkey.remote.doorway_package import doorway_machine_marking_command
from imbue.mngr_latchkey.store import LatchkeyStoreError


def _make_child_cg(name: str, parent: ConcurrencyGroup | None) -> ConcurrencyGroup:
    """Create a ``ConcurrencyGroup`` named ``name`` that is a child of ``parent``.

    ``AgentCreator`` always supplies its ``root_concurrency_group`` (required
    field), so the ``parent is None`` branch only fires when a module-level
    helper (``clone_git_repo``, ``checkout_branch``, ``resolve_template_version``)
    is called standalone by a test that doesn't thread a root CG in. Those
    helpers still accept ``parent_cg=None`` for test ergonomics.
    """
    if parent is None:
        return ConcurrencyGroup(name=name)
    return parent.make_concurrency_group(name=name)


OutputCallback = Callable[[str, bool], None]

LOG_SENTINEL: Final[str] = "__DONE__"

# Cap on the replayable in-memory create attempt log. Re-entering a creating row
# replays this buffer before tailing live lines; older lines beyond the cap
# are dropped, which a replay surfaces via ``CreateAttemptLogChunk.is_truncated``.
CREATE_ATTEMPT_LOG_REPLAY_MAX_LINES: Final[int] = 10_000


def _new_create_attempt_log_buffer() -> deque[str]:
    return deque(maxlen=CREATE_ATTEMPT_LOG_REPLAY_MAX_LINES)


class CreateAttemptLogChunk(FrozenModel):
    """One reader's view of a create attempt log: the lines at and after its index."""

    lines: tuple[str, ...] = Field(description="Log lines from the requested index onward (possibly empty)")
    next_index: int = Field(description="The index to pass to the next read (past the returned lines)")
    is_done: bool = Field(description="Whether the create attempt has ended (no further lines will ever arrive)")
    is_truncated: bool = Field(
        default=False,
        description="Whether lines between the requested index and the returned ones were dropped by the buffer cap",
    )


class CreateAttemptLogSink(MutableModel):
    """Per-create-attempt replayable log buffer shared by the producer and any number of SSE readers.

    Lines are stored in a bounded in-memory buffer (the last
    ``CREATE_ATTEMPT_LOG_REPLAY_MAX_LINES``) and read by absolute line index, so a
    reader attaching mid-create-attempt -- or re-entering the creating page later --
    replays the retained history from index 0 and then tails live lines. The
    buffer also backs the FAILED pending-create-attempt record's log-tail snapshot
    (``tail_lines``). The buffer is lost on app restart; a restart makes the
    create attempt interrupted anyway, and interrupted/failed rows read the
    persisted record's tail instead.
    """

    buffered_lines: deque[str] = Field(
        default_factory=_new_create_attempt_log_buffer,
        frozen=True,
        description="Bounded buffer of every line put (the log sentinel excluded)",
    )
    appended_line_count: int = Field(
        default=0, description="Total lines ever appended; the buffer holds the most recent of them"
    )
    is_done: bool = Field(default=False, description="Whether the create attempt ended (set by the log sentinel)")
    state_condition: SkipValidation[threading.Condition] = Field(
        default_factory=threading.Condition,
        frozen=True,
        description="Guards the buffer; readers wait on it and every put notifies it",
    )

    model_config = ConfigDict(arbitrary_types_allowed=True)

    def put(self, line: str) -> None:
        with self.state_condition:
            if line == LOG_SENTINEL:
                self.is_done = True
            else:
                self.buffered_lines.append(line)
                self.appended_line_count = self.appended_line_count + 1
            self.state_condition.notify_all()

    def _read_available_locked(self, from_index: int) -> CreateAttemptLogChunk:
        first_index = self.appended_line_count - len(self.buffered_lines)
        start = max(from_index - first_index, 0)
        lines = tuple(self.buffered_lines)[start:] if start < len(self.buffered_lines) else ()
        return CreateAttemptLogChunk(
            lines=lines,
            next_index=self.appended_line_count,
            is_done=self.is_done,
            is_truncated=from_index < first_index,
        )

    def read_chunk(self, from_index: int, timeout_seconds: float) -> CreateAttemptLogChunk:
        """Return the log lines at/after ``from_index``; ``from_index=0`` replays the retained history.

        Blocks up to ``timeout_seconds`` when no new lines are available yet
        and the create attempt is still running, so a streaming reader can poll
        without spinning.
        """
        with self.state_condition:
            chunk = self._read_available_locked(from_index)
            if chunk.lines or chunk.is_done:
                return chunk
            self.state_condition.wait(timeout=timeout_seconds)
            return self._read_available_locked(from_index)

    def tail_lines(self, max_line_count: int) -> tuple[str, ...]:
        """The most recent ``max_line_count`` buffered lines (the FAILED-record snapshot)."""
        # Guard the slice: ``[-0:]`` would return the WHOLE buffer, not nothing.
        if max_line_count <= 0:
            return ()
        with self.state_condition:
            buffered = tuple(self.buffered_lines)
        return buffered[-max_line_count:]


def make_log_callback(log_sink: CreateAttemptLogSink) -> OutputCallback:
    """Create an output callback that puts lines into a create attempt log sink."""
    return lambda line, is_stdout: logger.info(line.rstrip("\n")) or log_sink.put(line.rstrip("\n"))


class AgentCreateAttemptStatus(UpperCaseStrEnum):
    """Status of a background agent create attempt.

    The non-terminal values correspond to the ordered phases the worker
    thread walks through; ``_stream_create_attempt_logs`` polls the current
    status and emits a SSE event each time it changes so the UI spinner
    caption stays in sync with what the backend is actually doing.
    Conditional phases (``CHECKING_OUT_BRANCH`` only if a branch was
    given, ``INSTALLING_APP`` only if the workspace is created with an app)
    are skipped when they don't apply -- the status simply jumps to the next
    applicable phase.
    """

    INITIALIZING = auto()
    CLONING_REPO = auto()
    CHECKING_OUT_BRANCH = auto()
    CREATING_WORKSPACE = auto()
    WAITING_FOR_READY = auto()
    INSTALLING_APP = auto()
    DONE = auto()
    FAILED = auto()


class CreateAttemptErrorKind(UpperCaseStrEnum):
    """Machine-readable classification of a create attempt failure.

    Carried alongside the raw ``error`` text so the creation page can say what
    went wrong in its own words (and offer the controls that fit) instead of
    showing the text, or matching it client-side. Unclassified failures carry
    no kind and the page falls back to its generic sentence.
    """

    # A clone or fetch of a github.com https source failed: the repo may be
    # private (GitHub answers a private and a missing repo the same way), a
    # requested commit may not exist, or the network failed. A missing branch
    # or tag on a remote that answers is GIT_REF_NOT_FOUND instead.
    GITHUB_AUTH_REQUIRED = auto()

    # The same for any other http(s) / git:// remote.
    GIT_AUTH_REQUIRED = auto()

    # The same for an ssh remote (``ssh://`` or ``user@host:path``), where access
    # is decided by this computer's SSH key rather than by a sign-in.
    GIT_SSH_AUTH_REQUIRED = auto()

    # The requested branch could not be checked out.
    BRANCH_CHECKOUT_FAILED = auto()

    # A local repository path does not name a folder on this computer.
    LOCAL_PATH_MISSING = auto()

    # The provider the create runs on is not reachable (e.g. Docker not running).
    PROVIDER_UNAVAILABLE = auto()

    # A workspace with this name already exists on the provider.
    NAME_TAKEN = auto()

    # Imbue Cloud refused the create until the account's email is verified.
    EMAIL_NOT_VERIFIED = auto()

    # Imbue Cloud refused the create because the account is suspended.
    ACCOUNT_SUSPENDED = auto()

    # Imbue Cloud refused this version of Imbue Studio as too old.
    CLIENT_TOO_OLD = auto()

    # Imbue Cloud had no free machine to lease.
    NO_CLOUD_CAPACITY = auto()

    # Imbue Cloud refused the create because the account is a guest (a quota
    # refusal whose limit is zero: the guest plan grants nothing).
    # 'WAITLISTED' here is a legacy synonym for 'is a guest account'.
    WAITLISTED = auto()

    # Imbue Cloud refused the create because a plan limit is reached; the limit
    # rides along as ``quota_refusal``.
    QUOTA_EXCEEDED = auto()

    # ``mngr create`` finished without a readable report of the workspace it
    # made, so the workspace may or may not exist.
    OUTCOME_UNKNOWN = auto()

    # Imbue Studio could not work out which provider or account to run on.
    TARGET_UNRESOLVED = auto()

    # The template's settings file could not be read.
    TEMPLATE_UNREADABLE = auto()

    # The workspace was made, and did not confirm that it applied the settings
    # it was created with (its initial data). The workspace is still there, and
    # has its record like any other.
    SETTINGS_NOT_CONFIRMED = auto()

    # The workspace was made, on a template too new for this version of Imbue
    # Studio, which did nothing more inside it. It is still there too.
    WORKSPACE_TOO_NEW = auto()

    # The clone reached the remote, but it has no branch or tag with the name
    # the create asked for (e.g. ``main`` on a repo whose default branch is
    # ``master``). Not an access problem, so the creating page points at the
    # Branch field instead of at credentials.
    GIT_REF_NOT_FOUND = auto()

    # The account's Imbue Cloud session can no longer be refreshed (expired,
    # revoked, or missing), so the create could not authenticate. The creating
    # page asks for a fresh sign-in and then retries the same create.
    IMBUE_CLOUD_SIGN_IN_REQUIRED = auto()


# What a create attempt that failed for an expired Imbue Cloud session reports.
IMBUE_CLOUD_SIGN_IN_REQUIRED_MESSAGE: Final[str] = "Your Imbue sign-in has expired. Sign in again to continue."


class AgentCreateAttemptInfo(FrozenModel):
    """Snapshot of agent create attempt state, returned to callers for status polling.

    The agent create attempt flow is keyed by ``create_attempt_id`` (a minds-internal
    handle returned synchronously from :py:meth:`AgentCreator.start_create_attempt`)
    because the canonical ``AgentId`` is only known *after* the inner
    ``mngr create`` returns -- for imbue_cloud agents the id is dictated
    by the leased pool host's pre-baked agent, not by Imbue Studio. ``agent_id``
    is therefore ``None`` until the inner ``mngr create`` emits its
    ``"event": "created"`` JSONL line; consumers that need to redirect
    to ``/goto/<agent_id>/`` should poll ``redirect_url`` instead, which
    is populated atomically with the ``DONE`` status.
    """

    create_attempt_id: CreateAttemptId = Field(
        description="Internal handle, used only inside Imbue Studio, for this in-flight create attempt"
    )
    agent_id: AgentId | None = Field(
        default=None,
        description="Canonical mngr agent id; populated once ``mngr create`` returns, ``None`` while in-flight",
    )
    status: AgentCreateAttemptStatus = Field(description="Current create attempt status")
    launch_mode: LaunchMode = Field(
        description=(
            "Launch mode for this create attempt. Carried alongside status so consumers can resolve "
            "mode-aware status captions without a separate lookup."
        ),
    )
    host_name: str = Field(
        default="",
        description=(
            "Resolved workspace/host name for this create attempt (the form's Name field, or a "
            "repo-derived fallback). Carried alongside status as create attempt metadata."
        ),
    )
    provider_instance_name: str = Field(
        default="",
        description=(
            "Provider instance this create attempt targets (the host-name uniqueness scope), or empty when "
            "it could not be resolved. Lets the create-attempt-rows derivation label rows per provider."
        ),
    )
    redirect_url: str | None = Field(default=None, description="URL to redirect to when the create attempt is done")
    error: str | None = Field(default=None, description="Error message, set when status is FAILED")
    error_kind: CreateAttemptErrorKind | None = Field(
        default=None,
        description=(
            "Machine-readable classification of the failure, set alongside ``error`` when the "
            "failure is recognized (see ``classify_create_attempt_error``); ``None`` otherwise"
        ),
    )
    quota_refusal: CreateAttemptQuotaRefusal | None = Field(
        default=None, description="The Imbue Cloud plan limit that refused the create, when that is why it failed"
    )
    provider_remediation: str | None = Field(
        default=None,
        description="The next step the provider named when it could not be reached, when that is why it failed",
    )
    progress: OperationProgressSnapshot | None = Field(
        default=None, description="The attempt's progress as of this snapshot, once the attempt is tracked"
    )
    app_install: AppInstallOutcome | None = Field(
        default=None,
        description=(
            "What installing the attempt's app into the new workspace came to; None for a create without an "
            "app, and until the install step has finished"
        ),
    )


def extract_repo_name(git_url: str) -> str:
    """Extract a short name from a git URL or path for use as agent name.

    Strips .git suffix and trailing slashes, then takes the last path component.
    Non-alphanumeric characters (except hyphens and underscores) are replaced
    with hyphens. Falls back to 'workspace' if the URL doesn't yield a usable name.
    """
    url = git_url.rstrip("/")
    if url.endswith(".git"):
        url = url[:-4]
    name = url.rsplit("/", 1)[-1]
    cleaned = "".join(c if c.isalnum() or c in "-_" else "-" for c in name)
    cleaned = cleaned.strip("-")
    return cleaned if cleaned else "workspace"


SCRATCH_CLONE_DIR_PREFIX: Final = "minds-clone-"
ORPHANED_SCRATCH_CLONE_AGE_SECONDS: Final = 24 * 60 * 60


def make_scratch_clone_root(repo_name: str, temp_dir: Path | None = None) -> Path:
    """Create a private temp directory to clone one create attempt's source into.

    Returns the *root*; the caller clones into ``<root>/<repo_name>`` (a fresh
    subdirectory, because :func:`clone_git_repo` requires its target not to
    exist) and removes the whole root when the attempt ends.

    One directory per attempt is load-bearing. This used to be a single
    ``<tmp>/minds-clone-<repo_name>`` shared by every attempt for a repo and
    rmtree'd on the way in, so a second create deleted the directory an
    in-flight create was using as its ``mngr create`` cwd. That cwd is what the
    relative build context (``"."`` in every ``[create_templates.*]`` block)
    resolves against, so the older attempt died minutes later inside
    ``Path.resolve()`` with a bare ``FileNotFoundError`` from posixpath. Any two
    overlapping creates from one repo collided, whatever their launch modes --
    the path was keyed on the repo name alone.

    The repo name stays in the prefix purely so ``ls`` on the temp dir is
    readable; uniqueness comes from ``mkdtemp``. ``temp_dir`` defaults to the
    system temp dir and is only passed explicitly by tests.
    """
    parent = None if temp_dir is None else str(temp_dir)
    return Path(tempfile.mkdtemp(prefix="{}{}-".format(SCRATCH_CLONE_DIR_PREFIX, repo_name), dir=parent))


def sweep_orphaned_scratch_clones(temp_dir: Path) -> None:
    """Delete scratch clone roots left behind by a previous session.

    Per-attempt roots are removed in the create attempt's ``finally``, which
    does not run when the app is force-quit or killed (the create worker is a
    daemon thread). A full default-workspace-template clone is ~240MB, so
    without this sweep the shared-path fix above would trade a crash for a slow
    disk leak -- the old shared path was accidentally self-reclaiming, since the
    next create for that repo deleted it.

    Only roots untouched for a day are removed, so a clone belonging to a
    *concurrently running* second Imbue Studio instance is never deleted out from under
    it, which is the exact failure this whole change is about.
    """
    _remove_directories_untouched_for_a_day(temp_dir, SCRATCH_CLONE_DIR_PREFIX, "scratch clone")


INITIAL_DATA_DIR_PREFIX: Final = "minds-initial-data-"


def sweep_orphaned_initial_data_copies(temp_dir: Path) -> None:
    """Delete the copies of a create's initial data that a previous session left behind.

    The document is on this computer only while ``mngr create`` uploads it: in a directory of this app's and,
    for a provider that uploads by rsync, in mngr's staging directory as well. Both are removed when the upload
    ends, which a force-quit or a kill skips, and the document can hold the credentials of the user's own
    backup storage. Only directories untouched for a day are removed, as for the scratch clones.
    """
    _remove_directories_untouched_for_a_day(temp_dir, INITIAL_DATA_DIR_PREFIX, "initial data directory")
    _remove_directories_untouched_for_a_day(temp_dir, UPLOAD_STAGING_DIR_PREFIX, "upload staging directory")


def _remove_directories_untouched_for_a_day(temp_dir: Path, prefix: str, description: str) -> None:
    cutoff = time.time() - ORPHANED_SCRATCH_CLONE_AGE_SECONDS
    for path in temp_dir.glob(prefix + "*"):
        try:
            if path.is_dir() and path.stat().st_mtime < cutoff:
                logger.info("Removing orphaned {} {}", description, path)
                shutil.rmtree(path, ignore_errors=True)
        except OSError as e:
            logger.debug("Skipping orphaned {} {}: {}", description, path, e)


def _is_local_path(repo_source: str) -> bool:
    """Check if a repo source is a local path rather than a URL.

    Anything starting with /, ./, ../, or ~ is treated as a local path.
    Anything containing :// is treated as a URL.
    """
    if "://" in repo_source:
        return False
    return repo_source.startswith(("/", "./", "../", "~"))


def _is_github_https_url(repo_source: str) -> bool:
    """Check if a repo source is an http(s) URL on github.com.

    Gates the private-repo failure classification (and the sign-in guidance
    the creating page shows for it, which recommends the GitHub CLI) to
    sources where that guidance is actually correct.
    """
    parts = urlsplit(repo_source)
    if parts.scheme not in ("http", "https"):
        return False
    return parts.hostname in ("github.com", "www.github.com")


def _is_remote_git_source(repo_source: str) -> bool:
    """Check if a repo source is a REMOTE git source (a URL or ssh remote).

    True for any ``scheme://`` URL (https/http/ssh/git) and for scp-style ssh
    remotes (``user@host:path``). False for local paths and for bare strings
    that are neither -- so a clone failure on a local path (not an access
    problem) or on garbage input does not get the "you need access" guidance.
    """
    if "://" in repo_source:
        return True
    # scp-style ssh remote, e.g. git@gitlab.example.com:group/repo.git. The
    # host part (before the first ':') must contain no '/', which distinguishes
    # it from a local path like ``./a:b``.
    return bool(re.match(r"^[A-Za-z0-9_.-]+@[A-Za-z0-9_.-]+:", repo_source))


# The git steps that talk to the remote: only their failure says anything
# about reaching the repository (a failed local checkout of what was fetched
# does not).
_REMOTE_GIT_STEPS: Final[frozenset[str]] = frozenset({"clone", "fetch"})

# ``mngr create``'s JSONL ``error_class`` for each provider-side refusal the
# creation page words itself.
_ERROR_KIND_BY_MNGR_ERROR_CLASS: Final[Mapping[str, CreateAttemptErrorKind]] = {
    ProviderUnavailableError.__name__: CreateAttemptErrorKind.PROVIDER_UNAVAILABLE,
    HostNameConflictError.__name__: CreateAttemptErrorKind.NAME_TAKEN,
    ImbueCloudEmailNotVerifiedError.__name__: CreateAttemptErrorKind.EMAIL_NOT_VERIFIED,
    ImbueCloudAccountSuspendedError.__name__: CreateAttemptErrorKind.ACCOUNT_SUSPENDED,
    ImbueCloudClientTooOldError.__name__: CreateAttemptErrorKind.CLIENT_TOO_OLD,
    ImbueCloudLeaseUnavailableError.__name__: CreateAttemptErrorKind.NO_CLOUD_CAPACITY,
}


def _is_ssh_git_source(repo_source: str) -> bool:
    """Check if a repo source is an ssh remote: an ``ssh://`` URL or an scp-style ``user@host:path``."""
    if "://" in repo_source:
        return urlsplit(repo_source).scheme in ("ssh", "git+ssh", "ssh+git")
    return _is_remote_git_source(repo_source)


def classify_create_attempt_error(repo_source: str, error: Exception) -> CreateAttemptErrorKind | None:
    """Classify a create attempt failure into a ``CreateAttemptErrorKind``, when recognizable.

    Classification is by exception type and structured fields only, never by
    matching git's or mngr's text (git has no structured error output, and
    text matching is brittle across versions and locales):

    - a missing branch or tag -> ``GIT_REF_NOT_FOUND``: :func:`clone_git_repo`
      establishes it from ``git ls-remote``'s exit code and raises
      ``GitRefNotFoundError``, whatever the source.
    - a clone or fetch of a REMOTE source -> GitHub https, any other https, or
      ssh; a failure at a local step of the clone, or of a local source, is not
      an access problem and stays unclassified.
    - a failed branch checkout, a missing local folder, an unresolvable
      provider, an unreadable template, a create with no readable result, a
      workspace that did not confirm its settings, and one too new for this
      build each have their own exception type.
    - a failed ``mngr create`` by the ``error_class`` of its JSONL error event;
      a quota refusal with a zero limit is the guest refusal (the guest plan
      grants nothing).
    - a failure caused by an Imbue Cloud session that can no longer be
      refreshed -> ``IMBUE_CLOUD_SIGN_IN_REQUIRED``, whatever the source: the
      plugin's session-expired error, raised by a ``mngr imbue_cloud`` call or
      named on ``mngr create``'s structured error event.
    """
    if is_imbue_cloud_session_expired(error):
        return CreateAttemptErrorKind.IMBUE_CLOUD_SIGN_IN_REQUIRED
    if isinstance(error, GitRefNotFoundError):
        return CreateAttemptErrorKind.GIT_REF_NOT_FOUND
    if isinstance(error, GitCloneError):
        if error.failed_step not in _REMOTE_GIT_STEPS:
            return None
        if _is_github_https_url(repo_source):
            return CreateAttemptErrorKind.GITHUB_AUTH_REQUIRED
        if _is_ssh_git_source(repo_source):
            return CreateAttemptErrorKind.GIT_SSH_AUTH_REQUIRED
        if _is_remote_git_source(repo_source):
            return CreateAttemptErrorKind.GIT_AUTH_REQUIRED
        return None
    if isinstance(error, GitOperationError):
        return CreateAttemptErrorKind.BRANCH_CHECKOUT_FAILED
    if isinstance(error, TemplateMngrPinError):
        return CreateAttemptErrorKind.TEMPLATE_UNREADABLE
    if isinstance(error, LocalRepoPathMissingError):
        return CreateAttemptErrorKind.LOCAL_PATH_MISSING
    if isinstance(error, CreateTargetUnresolvedError):
        return CreateAttemptErrorKind.TARGET_UNRESOLVED
    if isinstance(error, CreateOutcomeUnknownError):
        return CreateAttemptErrorKind.OUTCOME_UNKNOWN
    if isinstance(error, CreatedWorkspaceTooNewError):
        return CreateAttemptErrorKind.WORKSPACE_TOO_NEW
    if isinstance(error, CreateNotConfirmedError):
        return CreateAttemptErrorKind.SETTINGS_NOT_CONFIRMED
    if isinstance(error, MngrCommandError) and error.error_class is not None:
        if error.error_class == QUOTA_EXCEEDED_ERROR_CLASS:
            refusal = quota_refusal_of(error)
            if refusal is None:
                return None
            return CreateAttemptErrorKind.WAITLISTED if refusal.limit == 0 else CreateAttemptErrorKind.QUOTA_EXCEEDED
        return _ERROR_KIND_BY_MNGR_ERROR_CLASS.get(error.error_class)
    return None


def is_imbue_cloud_session_expired(error: Exception) -> bool:
    """Whether ``error`` is, or was caused by, the plugin's error for a session that must sign in again."""
    if isinstance(error, ImbueCloudSessionExpiredCliError):
        return True
    return isinstance(error, MngrCommandError) and _names_imbue_cloud_session_expired(
        error.error_class, error.cause_error_classes
    )


@pure
def _names_imbue_cloud_session_expired(error_class: str | None, cause_error_classes: tuple[str, ...]) -> bool:
    """Whether an mngr error event's class or its cause chain is the plugin's session-expired error."""
    return IMBUE_CLOUD_SESSION_EXPIRED_ERROR_CLASS in (error_class, *cause_error_classes)


def quota_refusal_of(error: Exception) -> CreateAttemptQuotaRefusal | None:
    """The plan limit an Imbue Cloud quota refusal names, or None for any other failure."""
    if not isinstance(error, MngrCommandError) or error.error_class != QUOTA_EXCEEDED_ERROR_CLASS:
        return None
    entitlement = error.error_details.get("entitlement")
    limit = error.error_details.get("limit")
    if not isinstance(entitlement, str) or isinstance(limit, bool) or not isinstance(limit, (int, float)):
        return None
    return CreateAttemptQuotaRefusal(entitlement=entitlement, limit=float(limit))


def provider_remediation_of(error: Exception) -> str | None:
    """The next step an unreachable provider named for its failure ("start Docker"), or None."""
    if not isinstance(error, MngrCommandError) or error.error_class != ProviderUnavailableError.__name__:
        return None
    remediation = error.error_details.get("short_remediation")
    return remediation if isinstance(remediation, str) and remediation else None


def _redact_url_credentials(url: str) -> str:
    """Strip any ``user[:password]@`` userinfo from a URL's netloc for logging.

    Used to avoid leaking tokens like ``https://x-access-token:<TOKEN>@...`` into
    debug logs. Strings that urlsplit parses with no netloc userinfo -- local
    paths and SCP-style SSH URLs (``git@github.com:user/repo.git``, which has no
    scheme so urlsplit produces an empty netloc) -- are returned unchanged.
    Schemed URLs that do have userinfo (including ``ssh://git@host/...``) have
    that userinfo stripped; losing the schemed ``user@`` prefix is harmless
    since it isn't a secret and the remaining URL still identifies the repo.
    """
    parts = urlsplit(url)
    if "@" not in parts.netloc:
        return url
    _, _, host = parts.netloc.rpartition("@")
    return urlunsplit((parts.scheme, host, parts.path, parts.query, parts.fragment))


class _RedactingOutputCallback(FrozenModel):
    """OutputCallback wrapper that scrubs embedded credentials from each line.

    Used by :func:`clone_git_repo` to forward git's streamed stdout/stderr to
    the caller's callback with any ``scheme://user[:password]@...`` URLs
    redacted.
    """

    inner: OutputCallback

    def __call__(self, line: str, is_stdout: bool) -> None:
        self.inner(redact_url_credentials_in_text(line), is_stdout)


def _is_git_worktree(repo_dir: Path) -> bool:
    """Check if a directory is a git worktree (not the main repo).

    In a worktree, ``.git`` is a file containing ``gitdir: <path>`` rather
    than a directory. Docker copies this file as-is, but the target path
    doesn't exist inside the container, breaking git operations.
    """
    dot_git = repo_dir / ".git"
    return dot_git.is_file()


def _git_noninteractive_env() -> dict[str, str]:
    """Environment for the desktop client's git calls: never prompt for credentials.

    Git prompts for a username/password on the controlling terminal when a
    remote needs auth and no credential is available -- but the desktop client
    has no terminal for the user to answer on, and when Imbue Studio is launched from
    a dev shell the prompt would hang the create attempt thread forever. With
    ``GIT_TERMINAL_PROMPT=0``, cloning a repo this machine lacks credentials
    for fails fast with git's stable "could not read Username ... terminal
    prompts disabled" error instead of hanging. Credential helpers (e.g. the
    macOS keychain) still work as usual -- only interactive terminal
    prompting is disabled.

    Deliberately a small per-file copy of the same one-line helper the default
    workspace template's ``bootstrap.manager`` and ``runtime_backup.runner``
    carry (same name, same body), rather than a shared cross-package import.
    """
    return {**os.environ, "GIT_TERMINAL_PROMPT": "0"}


def clone_git_repo(
    git_url: GitUrl,
    clone_dir: Path,
    on_output: OutputCallback | None = None,
    *,
    branch: GitBranch | None = None,
    parent_cg: ConcurrencyGroup | None = None,
    timeout_seconds: float | None = None,
    git_config: Mapping[str, str] | None = None,
) -> None:
    """Clone a git repository into the specified directory.

    The clone_dir must not already exist -- this function creates it.
    ``timeout_seconds`` bounds each git step; None lets git run as long as it does.
    ``git_config`` is set on every git step as ``git -c`` would, so it is not
    written into the clone's own config.

    The two cases take deliberately different code paths:

    No ``branch`` given: a plain ``git clone <url> <dir>``. This resolves
    the remote's default branch natively (in one connection), creates a
    matching *named* local branch, and checks it out -- exactly the state a
    user gets from ``git clone``. The named branch is load-bearing: the
    downstream ``mngr create`` mirror push only pushes ``refs/heads/*`` +
    ``refs/tags/*`` (a detached HEAD leaves ``refs/heads/*`` empty and the
    push fails with "No refs in common and none specified; doing nothing"),
    and the resolved name becomes the agent's source-base branch. Letting
    git resolve the default branch avoids parsing ``ls-remote`` output or
    making a second round trip whose name could disagree with the fetch.

    Explicit ``branch`` (a branch name, tag name, or commit SHA): ``git
    init`` + ``git remote add origin`` + ``git fetch origin <ref>`` + ``git
    checkout --detach FETCH_HEAD``, then the caller renames the detached
    HEAD to a real local branch via :func:`checkout_branch`. We avoid ``git
    clone --branch <ref>`` here because ``--branch`` rejects commit SHAs
    (``fatal: Remote branch <sha> not found in upstream origin``); ``git
    fetch`` accepts a branch, tag, or SHA uniformly. The fetch downloads
    only the requested ref's full ancestry.

    Both paths materialise a checked-out working tree, which is
    load-bearing: callers that overlay a worktree via
    :func:`rsync_worktree_over_clone` need a *checked-out* clone, else the
    rsync'd files land untracked and the subsequent ``checkout_branch``
    aborts with "untracked working tree files would be overwritten by
    checkout".

    We deliberately do NOT shallow-clone (no ``--depth``): this clone is
    the source ``mngr create`` mirror-pushes into the agent container's
    bare repo, and git rejects pushes from a shallow source with "shallow
    update not allowed" (the pushed tip's parent is missing from the pack).

    Raises GitCloneError if any step fails. When the explicit-ref fetch fails
    for a ``branch`` that is not a full commit SHA, a ``git ls-remote`` probe
    (on the failure path only) tells a missing ref apart from every other
    failure, and raises the ``GitRefNotFoundError`` subclass for it.
    """
    logger.debug("Cloning {} to {}", _redact_url_credentials(str(git_url)), clone_dir)
    clone_dir.mkdir(parents=True, exist_ok=False)

    # Wrap the caller's on_output so git's per-line stdout/stderr is scrubbed
    # of embedded credentials before being forwarded. Git commonly echoes the
    # full clone URL in error messages (e.g. `fatal: unable to access '...'`),
    # which would otherwise leak tokens from credentialed URLs into logs.
    redacted_on_output = _RedactingOutputCallback(inner=on_output) if on_output is not None else None

    git_env = _git_noninteractive_env()

    # All steps run under the same child concurrency group so cancellation is
    # uniform; the failure is raised AFTER the `with cg` block to keep
    # GitCloneError from being wrapped in a ConcurrencyExceptionGroup. For the
    # explicit-ref path, `init`/`remote add` are local-only and never fail in
    # healthy environments; `fetch` is the step that can legitimately error
    # (auth, network, ref-not-found).
    config_args = [arg for key, value in (git_config or {}).items() for arg in ("-c", f"{key}={value}")]
    cg = _make_child_cg("git-clone", parent_cg)
    failed: tuple[str, str] | None = None
    is_timed_out = False
    with cg:
        if branch is None:
            # Plain clone: git resolves the remote's default branch and leaves a
            # named local branch checked out (see docstring for why this matters).
            git_steps: tuple[list[str], ...] = (["clone", str(git_url), str(clone_dir)],)
        else:
            git_steps = (
                ["init", "-q"],
                ["remote", "add", "origin", str(git_url)],
                ["fetch", "origin", str(branch)],
                ["checkout", "--detach", "FETCH_HEAD"],
            )
        for git_step in git_steps:
            result = cg.run_process_to_completion(
                command=["git", *config_args, *git_step],
                timeout=timeout_seconds,
                cwd=clone_dir,
                is_checked_after=False,
                on_output=redacted_on_output,
                env=git_env,
            )
            if result.is_timed_out:
                failed = (git_step[0], "timed out after {}s".format(timeout_seconds))
                is_timed_out = True
                break
            if result.returncode != 0:
                stderr = result.stderr.strip()
                stdout = result.stdout.strip()
                failed = (git_step[0], stderr if stderr else stdout)
                break
    if failed is not None:
        step_name, output = failed
        message = "git {} failed:\n{}".format(step_name, redact_url_credentials_in_text(output))
        if (
            step_name == "fetch"
            and not is_timed_out
            and branch is not None
            and not _FULL_SHA_RE.match(str(branch))
            and _is_ref_missing_on_remote(clone_dir, branch, git_env, config_args, timeout_seconds, parent_cg)
        ):
            raise GitRefNotFoundError(message, failed_step=step_name)
        raise GitCloneError(message, failed_step=step_name)


def _is_ref_missing_on_remote(
    clone_dir: Path,
    branch: GitBranch,
    git_env: dict[str, str],
    config_args: Sequence[str],
    timeout_seconds: float | None,
    parent_cg: ConcurrencyGroup | None,
) -> bool:
    """Whether the ``origin`` remote of ``clone_dir`` answers but has no ref named ``branch``.

    ``git ls-remote --exit-code`` exits 2 exactly when it talked to the
    remote and no ref matched; an unreachable, private or nonexistent remote
    exits 128 instead. Full commit SHAs must not be probed: ``ls-remote``
    lists refs, never commits, so a valid SHA would read as missing.

    ``ls-remote`` matches a pattern against the trailing path components of
    each ref, so a bare ``main`` would also match ``refs/heads/release/main``.
    A short name is therefore probed as the branch and tag that ``git fetch``
    would resolve it to; an already-qualified ``refs/...`` name as itself.
    """
    ref = str(branch)
    patterns = [ref] if ref.startswith("refs/") else [f"refs/heads/{ref}", f"refs/tags/{ref}"]
    cg = _make_child_cg("git-ls-remote", parent_cg)
    with cg:
        result = cg.run_process_to_completion(
            command=["git", *config_args, "ls-remote", "--exit-code", "origin", *patterns],
            timeout=timeout_seconds,
            cwd=clone_dir,
            is_checked_after=False,
            env=git_env,
        )
    return result.returncode == 2


_FULL_SHA_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{40}$")


def checkout_branch(
    repo_dir: Path,
    branch: GitBranch,
    on_output: OutputCallback | None = None,
    *,
    parent_cg: ConcurrencyGroup | None = None,
) -> None:
    """Check out the just-fetched ref as a named local branch.

    Uses ``git checkout -B <local-name> FETCH_HEAD`` -- FETCH_HEAD is the
    pseudo-ref :func:`clone_git_repo`'s fetch just landed on, so this is
    the unambiguous source whether the input was a branch, a tag, or a
    SHA. ``-B`` creates the local branch (rather than leaving HEAD
    detached) so downstream ``mngr.create``'s source-base autodetection
    (``git rev-parse --abbrev-ref HEAD``) returns a real branch name.

    When ``branch`` is a 40-char lowercase hex SHA, the local branch is
    named ``sha-<sha>`` instead of ``<sha>`` to avoid git's "refname is
    ambiguous" warning that fires on any subsequent operation that types
    a 40-hex string. Cosmetic only -- operations work either way.

    Raises GitOperationError if the checkout fails.
    """
    ref = str(branch)
    local_name = f"sha-{ref}" if _FULL_SHA_RE.match(ref) else ref
    logger.debug("Checking out {} as local branch {} in {}", ref, local_name, repo_dir)
    cg = _make_child_cg("git-checkout", parent_cg)
    with cg:
        result = cg.run_process_to_completion(
            command=["git", "checkout", "-B", local_name, "FETCH_HEAD"],
            cwd=repo_dir,
            is_checked_after=False,
            on_output=on_output,
        )
    if result.returncode != 0:
        raise GitOperationError(
            "git checkout failed for ref '{}' (exit code {}):\n{}".format(
                branch,
                result.returncode,
                result.stderr.strip() if result.stderr.strip() else result.stdout.strip(),
            )
        )


def checkout_existing_branch(
    repo_dir: Path,
    branch: GitBranch,
    on_output: OutputCallback | None = None,
    *,
    parent_cg: ConcurrencyGroup | None = None,
) -> None:
    """Check out ``branch`` by name in a repo that was NOT just fetched into.

    Used for plain local-directory sources, where :func:`checkout_branch`'s
    ``git checkout -B <branch> FETCH_HEAD`` would be wrong twice over: a fresh
    clone has no FETCH_HEAD at all (the checkout fails with "'FETCH_HEAD' is
    not a commit"), and a *stale* FETCH_HEAD left by an unrelated earlier fetch
    would silently reset the user's branch tip to that old commit. This is the
    user's own checkout, not a scratch clone, so the branch tip must never be
    moved.

    A no-op when the repo is already on ``branch``. Otherwise a plain
    ``git checkout <branch>`` (git's remote-branch DWIM applies).

    Raises GitOperationError if the checkout fails (e.g. no such branch).
    """
    cg = _make_child_cg("git-checkout-existing", parent_cg)
    with cg:
        head_result = cg.run_process_to_completion(
            command=["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=repo_dir,
            is_checked_after=False,
            on_output=on_output,
        )
        if head_result.returncode == 0 and head_result.stdout.strip() == str(branch):
            logger.debug("Repo {} is already on branch {}; skipping checkout", repo_dir, branch)
            return
        logger.debug("Checking out existing branch {} in {}", branch, repo_dir)
        result = cg.run_process_to_completion(
            command=["git", "checkout", str(branch)],
            cwd=repo_dir,
            is_checked_after=False,
            on_output=on_output,
        )
    if result.returncode != 0:
        raise GitOperationError(
            "git checkout failed for branch '{}' (exit code {}):\n{}".format(
                branch,
                result.returncode,
                result.stderr.strip() if result.stderr.strip() else result.stdout.strip(),
            )
        )


def _rsync_worktree_over_clone(
    worktree_dir: Path,
    clone_dir: Path,
    on_output: OutputCallback | None = None,
    *,
    parent_cg: ConcurrencyGroup | None = None,
) -> None:
    """Rsync a worktree's working directory over a fresh clone.

    Thin wrapper around :func:`imbue.mngr.utils.git_utils.rsync_worktree_over_clone`
    that owns the per-call ``rsync-worktree`` child CG. The shared helper
    is also what ``mngr_vps`` uses for its docker-build-context
    assembly, so the two paths can't drift again.
    """
    cg = _make_child_cg("rsync-worktree", parent_cg)
    with cg:
        rsync_worktree_over_clone(worktree_dir, clone_dir, cg=cg, on_output=on_output)


class TemplateCloneCacheInterface(MutableModel, ABC):
    """A local source of template clones that spares a create the network clone of a release it already holds."""

    @abstractmethod
    def materialize_clone(
        self,
        repo_url: str,
        ref: str,
        clone_dir: Path,
        stall_timeout_seconds: float,
        on_waiting: Callable[[], None],
    ) -> bool:
        """Leave ``clone_dir`` as ``clone_git_repo(repo_url, clone_dir, branch=ref)`` would and return True, else return False with ``clone_dir`` absent.

        A download of the release that is still running is waited for (``on_waiting`` is
        called first) for as long as it keeps receiving data; ``stall_timeout_seconds``
        without any ends the wait.
        """


# Constant agent name for every agent Imbue Studio creates. Imbue Studio runs one agent
# per host, so the agent name carries no per-workspace information; the
# workspace is identified by its host name. Kept as a SafeName-typed
# constant so callers can pass it to ``mngr`` without re-validating. The
# bare string lives in ``backend_resolver`` (the lower-level module that
# also needs it, for the recovery flow's system-services lookup).
_DEFAULT_AGENT_NAME: Final[AgentName] = AgentName(SYSTEM_SERVICES_AGENT_NAME)

# imbue_cloud create-path knobs forwarded as ``-b fast_mode=<value>``. ``require``
# adopts an exact-attribute pre-baked pool host (fast); ``prevent`` leases any
# available host and rebuilds it from the DEFAULT_WORKSPACE_TEMPLATE Dockerfile (slow).
_FAST_MODE_REQUIRE: Final[str] = "require"
_FAST_MODE_PREVENT: Final[str] = "prevent"

# ``error_class`` of the imbue_cloud provider's ``FastPathUnavailableError``,
# emitted by ``mngr create --format jsonl`` as a structured
# ``{"event": "error", "error_class": ...}`` line when ``fast_mode=require``
# finds no exact-attribute pool match. Imbue Studio matches on this (not on
# human-formatted error text) to fall back to the slow path. Kept in sync with
# ``imbue.mngr_imbue_cloud.errors.FastPathUnavailableError``.
_FAST_PATH_UNAVAILABLE_ERROR_CLASS: Final[str] = "FastPathUnavailableError"

# The ``error_class`` values of the connector's refusals of the account itself,
# whose own sentence is all the creating page needs to show.
_ACCOUNT_REFUSAL_ERROR_CLASSES: Final[frozenset[str]] = frozenset(
    {QUOTA_EXCEEDED_ERROR_CLASS, EMAIL_NOT_VERIFIED_ERROR_CLASS}
)

# How long a gated Lima create blocks waiting for the prefetched image before giving up
# on it and building the workspace in-VM instead. A cold download of the real image
# measures ~6 minutes, so this leaves generous headroom for a slower link while bounding
# the case where the download is not slow but stuck: past this, building in-VM (~5 min)
# gets the user a workspace sooner than continuing to wait. The download keeps running,
# so the next create still gets the fast path.
_PREBAKED_IMAGE_WAIT_TIMEOUT_SECONDS: Final[float] = 600.0
_PREBAKED_IMAGE_POLL_INTERVAL_SECONDS: Final[float] = 1.0

# How long a create waiting on the template download the app started at launch lets it
# go without receiving data before cloning the template itself. While data still arrives
# the create keeps waiting: a second clone in parallel would only split the bandwidth.
_TEMPLATE_CACHE_STALL_TIMEOUT_SECONDS: Final[float] = 60.0

# Readiness window for a Lima create with no pre-baked image. Such a create
# builds the whole workspace inside the VM (setup_system.sh +
# install_dependencies.sh + build_workspace.sh, serially, at 2 vCPU / 4 GB)
# before supervisord ever starts the system interface, which routinely takes
# 15+ minutes cold -- far beyond the standard ``workspace_ready_timeout_seconds``
# window. Deliberately a hardcoded constant (not a config knob): it only
# applies to the one create shape whose provisioning time is structural.
# Docker creates keep the standard window (their build happens before
# ``mngr create`` returns, so the post-create exposure is small).
_BUILD_IN_VM_LIMA_READY_TIMEOUT_SECONDS: Final[float] = 900.0

# Only log the download's progress once it has moved this much, so a 1s poll does not
# flood the create log with near-identical lines.
_PREBAKED_IMAGE_PROGRESS_LOG_STEP_BYTES: Final[int] = 500 * 1000 * 1000

# Ceilings for the implicit-discard mngr subprocesses that clean up a dead
# same-name create attempt before a fresh create: ``mngr list --hosts`` runs a live
# provider discovery, and ``mngr destroy`` tears down a VM. Both are one-shot
# pre-create work, so the ceilings are generous rather than tight (matching
# the startup reconcile's).
_DEAD_CREATE_ATTEMPT_HOST_LIST_TIMEOUT_SECONDS: Final[float] = 120.0
_DEAD_CREATE_ATTEMPT_HOST_DESTROY_TIMEOUT_SECONDS: Final[float] = 300.0


# The desktop's own steps around the ``mngr create`` call, as the progress bar plans them.
_CLONE_STEP: Final[ProgressStepId] = ProgressStepId("clone_repo")
_CHECKOUT_STEP: Final[ProgressStepId] = ProgressStepId("checkout_branch")
_MNGR_CREATE_STEP: Final[ProgressStepId] = ProgressStepId("mngr_create")
_READY_STEP: Final[ProgressStepId] = ProgressStepId("wait_for_ready")
_APP_INSTALL_STEP: Final[ProgressStepId] = ProgressStepId("install_app")
_DESKTOP_STEP_LABELS: Final[dict[ProgressStepId, str]] = {
    _CLONE_STEP: "Getting things ready",
    _CHECKOUT_STEP: "Building your workspace",
    _MNGR_CREATE_STEP: "Installing your tools",
    _READY_STEP: "Almost there",
    _APP_INSTALL_STEP: "Installing the app",
}
# The desktop's own work inside the ``mngr create`` step, on either side of the steps mngr reports: until mngr's
# first report (its process starting up, and what the desktop prepares before spawning it), and from its ``created``
# event until the readiness wait begins (the desktop's bookkeeping for the new workspace).
_MNGR_STARTING_STEP: Final[ProgressStep] = ProgressStep(
    step_id=ProgressStepId("mngr_create.starting"), label="Starting up"
)
_MNGR_FINISHING_STEP: Final[ProgressStep] = ProgressStep(
    step_id=ProgressStepId("mngr_create.finishing"), label="Finishing up"
)
# How long the bootstrap tail gets to exit on SIGTERM before it is killed, and the
# bound on stopping it once the readiness wait ends; the stop must outlast the
# grace, or terminating the tail raises while the kill is still pending.
_BOOTSTRAP_TAIL_SIGTERM_GRACE_SECONDS: Final[float] = 1.0
_BOOTSTRAP_TAIL_STOP_SECONDS: Final[float] = 5.0


@pure
def _bootstrap_follow_command(
    mngr_binary: str, agent_id: AgentId, host_id: HostId | None, provider_instance_name: str
) -> tuple[str, ...]:
    """The ``mngr event`` command that follows the booting workspace's bootstrap events.

    The agent is named by its ids and its provider when the create reported
    them: that address needs no discovery, which on a machine with many
    containers and providers takes longer than a Docker boot. The whole file
    is followed; the reader drops the events of earlier boots by their
    timestamps (see :func:`apply_bootstrap_event_lines`).
    """
    target = f"{agent_id}@{host_id}.{provider_instance_name}" if host_id and provider_instance_name else str(agent_id)
    return (mngr_binary, "event", target, "bootstrap", "--follow")


class _BootstrapProgressTail(MutableModel):
    """Follows a booting workspace's bootstrap events into the ready step's progress for as long as the wait runs.

    One ``mngr event`` follow subprocess (see :func:`_bootstrap_follow_command`)
    for the whole wait, the way the desktop's other agent-side streams are
    consumed, so a remote workspace is read over one connection rather than one
    per poll. The template's bootstrap writes one event per step it runs; a
    template that writes none leaves the ready step a single timed step. Nothing
    here can fail the create: a tail that cannot start, or that ends before the
    wait does, is logged, and the wait goes on without it.
    """

    model_config = {"arbitrary_types_allowed": True}

    command: tuple[str, ...] = Field(frozen=True, description="The follow command, the mngr binary first")
    concurrency_group: ConcurrencyGroup = Field(frozen=True, description="The group the subprocess runs under")
    tracker: OperationProgressTracker = Field(frozen=True, description="Where the bootstrap steps land")
    parent_step_id: str = Field(frozen=True, description="The step the bootstrap steps nest under")
    not_before: datetime | None = Field(
        default=None, frozen=True, description="Events stamped before this (less clock skew) belong to an earlier boot"
    )
    process: RunningProcess | None = Field(default=None, description="The follow subprocess while it runs")

    def start(self) -> None:
        try:
            self.process = self.concurrency_group.run_process_in_background(
                list(self.command),
                is_checked_by_group=False,
                on_output=self._on_output,
                shutdown_timeout_sec=_BOOTSTRAP_TAIL_SIGTERM_GRACE_SECONDS,
            )
        except ConcurrencyGroupError as exc:
            logger.warning("Could not follow the bootstrap events ({}); the boot wait shows no finer steps", exc)

    def stop(self) -> None:
        process = self.process
        if process is None:
            return
        self.process = None
        if process.is_finished():
            # The follow is meant to outlive the wait; one that ended on its own
            # failed (the agent could not be resolved, mngr refused), and would
            # otherwise leave no trace beyond a bar with no bootstrap steps.
            logger.warning(
                "The bootstrap event tail exited early with code {}; the boot wait showed no finer steps. stderr: {}",
                process.returncode,
                process.read_stderr().strip(),
            )
            return
        try:
            process.terminate(force_kill_seconds=_BOOTSTRAP_TAIL_STOP_SECONDS)
        except (TimeoutExpired, OSError, ConcurrencyGroupError) as exc:
            logger.warning("Could not stop the bootstrap event tail ({}); it is left to the process group", exc)

    def _on_output(self, line: str, is_stdout: bool) -> None:
        if is_stdout:
            apply_bootstrap_event_lines(self.tracker, [line], self.parent_step_id, self.not_before)
        else:
            logger.debug("bootstrap event tail: {}", line.rstrip())


class _PrebakedImageProgressReporter(MutableModel):
    """Reports how much of the pre-baked image has downloaded into the create log.

    A create blocked on the image would otherwise show nothing at all: desync draws its
    progress bar only on a tty, so a packaged app sees no output from the download.
    """

    log_line: Callable[[str], None] = Field(frozen=True, description="Sink for one create-log line")
    last_logged_bytes: int = Field(
        default=0, description="Bytes reported by the last line, so a per-second poll does not flood the log"
    )

    def __call__(self, fetched_bytes: int) -> None:
        if fetched_bytes - self.last_logged_bytes < _PREBAKED_IMAGE_PROGRESS_LOG_STEP_BYTES:
            return
        self.last_logged_bytes = fetched_bytes
        self.log_line(f"[Imbue Studio] Downloading pre-baked Lima image... {fetched_bytes / 1e9:.1f} GB")


class _PrebakedImageFallbackReporter(MutableModel):
    """Tells the create log why the workspace is being built in-VM rather than from the image."""

    log_line: Callable[[str], None] = Field(frozen=True, description="Sink for one create-log line")

    def __call__(self, reason: str) -> None:
        self.log_line(f"[Imbue Studio] Building the workspace in the VM (slower): {reason}.")


class _TemplateCacheWaitReporter(MutableModel):
    """Tells the create log that the create is waiting on the template download the app started at launch."""

    log_line: Callable[[str], None] = Field(frozen=True, description="Sink for one create-log line")

    def __call__(self) -> None:
        self.log_line("[Imbue Studio] Waiting for the workspace template download that started with the app...")


def provider_instance_name_for_launch(
    launch_mode: LaunchMode,
    imbue_cloud_user_id: str | None = None,
    cloud_account: str | None = None,
) -> str:
    """Return the mngr provider-instance name a ``mngr create`` on ``launch_mode`` targets.

    This is the scope within which host names must be unique: the create address
    is ``system-services@<host_name>.<provider-instance>`` and the provider's
    ``create_host`` raises ``HostNameConflictError`` only against existing hosts on
    this same instance. Imbue Cloud is per-account (``imbue_cloud_<user id>``);
    the other remote clouds are reachable only through a connection instance.

    Kept as the single source of truth for that mapping so the create command and
    the create form's availability check (which must agree on what "taken" means)
    never drift apart. ``imbue_cloud_user_id`` is the account's full SuperTokens
    user id (the account instance minds materializes for it).

    ``cloud_account`` is a connection's provider instance name
    (``<backend>_<hex>``, written by the settings materializer). When set it IS
    the provider instance name, so it short-circuits the per-mode mapping (the
    block already pins backend + credentials + placement).
    """
    if cloud_account:
        return cloud_account
    match launch_mode:
        case LaunchMode.DOCKER:
            return "docker"
        case LaunchMode.LIMA:
            return "lima"
        case LaunchMode.VULTR:
            return "vultr"
        case LaunchMode.IMBUE_CLOUD:
            if not imbue_cloud_user_id:
                raise CreateTargetUnresolvedError("IMBUE_CLOUD mode requires imbue_cloud_user_id")
            return imbue_cloud_provider_name_for_user(imbue_cloud_user_id)
        case LaunchMode.AWS | LaunchMode.GCP | LaunchMode.AZURE | LaunchMode.MODAL:
            # The remote clouds have no ambient provider instances in minds --
            # they are reachable only through a connection instance, which the
            # ``cloud_account`` short-circuit above already returned.
            raise CreateTargetUnresolvedError(f"{launch_mode.value} mode requires a cloud account")
        case _ as unreachable:
            assert_never(unreachable)


# The single-instance backends, keyed by the provider name their create targets.
_LAUNCH_MODE_BY_BARE_PROVIDER_NAME: Final[Mapping[str, LaunchMode]] = {
    provider_instance_name_for_launch(launch_mode): launch_mode
    for launch_mode in (LaunchMode.DOCKER, LaunchMode.LIMA, LaunchMode.VULTR)
}


@pure
def launch_mode_for_provider_name(provider_name: str) -> LaunchMode | None:
    """The inverse of :func:`provider_instance_name_for_launch`: the mode whose create targets ``provider_name``.

    None for a provider instance minds does not create on (a workspace adopted
    from elsewhere, or a record predating connections).
    """
    connection_backend = backend_for_connection_instance_name(provider_name)
    if connection_backend is not None:
        match connection_backend:
            case ConnectionBackend.AWS:
                return LaunchMode.AWS
            case ConnectionBackend.GCP:
                return LaunchMode.GCP
            case ConnectionBackend.AZURE:
                return LaunchMode.AZURE
            case ConnectionBackend.MODAL:
                return LaunchMode.MODAL
            case _ as unreachable:
                assert_never(unreachable)
    if provider_name.startswith(IMBUE_CLOUD_PROVIDER_NAME_PREFIX):
        return LaunchMode.IMBUE_CLOUD
    return _LAUNCH_MODE_BY_BARE_PROVIDER_NAME.get(provider_name)


def latchkey_gateway_location_for_launch(launch_mode: LaunchMode) -> LatchkeyGatewayLocation:
    """Select the intended gateway topology before the workspace host exists."""
    match launch_mode:
        case LaunchMode.DOCKER | LaunchMode.LIMA | LaunchMode.MODAL:
            return LatchkeyGatewayLocation.DESKTOP
        case LaunchMode.VULTR | LaunchMode.IMBUE_CLOUD | LaunchMode.AWS | LaunchMode.GCP | LaunchMode.AZURE:
            return LatchkeyGatewayLocation.VPS
        case _ as unreachable:
            assert_never(unreachable)


@pure
def is_doorway_available_for_launch(launch_mode: LaunchMode) -> bool:
    """Whether a workspace of this mode has a machine of its own, which is what can run the doorway."""
    return latchkey_gateway_location_for_launch(launch_mode) is LatchkeyGatewayLocation.VPS


def _build_arg_flag(value: str) -> list[str]:
    """``-b <value>`` for ``mngr create``, shell-quoted (see ``shell_quoted_create_flag``)."""
    return shell_quoted_create_flag("-b", value)


# The Modal provider's build options that restrict the sandbox's outbound network
# (``SandboxConfig.offline`` / ``cidr_allowlist``), in the flag and bare spellings
# ``-b`` accepts.
_NETWORK_RESTRICTING_BUILD_OPTIONS: Final[frozenset[str]] = frozenset(
    {"--offline", "offline", "--cidr-allowlist", "cidr_allowlist"}
)


@pure
def is_network_restricting_build_arg(value: str) -> bool:
    """Whether one shell-quoted ``-b`` value restricts the new host's outbound network.

    The value arrives as ``_build_arg_flag`` quoted it, whole; ``mngr create`` tokenizes it again,
    so the option name is the first word of the unquoted value (a value such as ``repo_url=...`` may
    hold a stray quote, so the inner split is on whitespace rather than a second shell parse).
    """
    unquoted = shlex.split(value)
    words = unquoted[0].split() if unquoted else []
    if not words:
        return False
    option = words[0].split("=", 1)[0]
    return option in _NETWORK_RESTRICTING_BUILD_OPTIONS


@pure
def network_restricted_label_args(mngr_command: Sequence[str]) -> list[str]:
    """The ``--label network_restricted=true`` to append when the create's ``-b`` values restrict the network.

    The label is the desktop's record of the restriction: its relay broker refuses such a workspace
    a TURN credential (``specs/turn-relay/spec.md``, section 3), which would otherwise be an egress
    tunnel around the allowlist. Empty for a create that restricts nothing.
    """
    build_arg_values = [value for flag, value in zip(mngr_command, mngr_command[1:], strict=False) if flag == "-b"]
    if any(is_network_restricting_build_arg(value) for value in build_arg_values):
        return ["--label", f"{NETWORK_RESTRICTED_LABEL}=true"]
    return []


def _build_mngr_create_command(
    launch_mode: LaunchMode,
    host_name: HostName,
    display_name: str = "",
    imbue_cloud_user_id: str | None = None,
    imbue_cloud_repo_url: str | None = None,
    imbue_cloud_branch_or_tag: str | None = None,
    imbue_cloud_fast_mode: str | None = None,
    region: str | None = None,
    cloud_account: str | None = None,
    instance_type: str | None = None,
    machine_size: MachineSizeSelection | None = None,
    modal_sandbox_timeout_seconds: int | None = None,
    latchkey_env: Mapping[str, str] | None = None,
    color: str | None = None,
    docker_runtime: DockerRuntime = DockerRuntime.RUNC,
    original_minds_version: str | None = None,
    original_branch: str | None = None,
    prebaked_lima_image_raw_path: Path | None = None,
    create_attempt_id_label: str | None = None,
    is_machine_on_doorway: bool = False,
    initial_data_path: Path | None = None,
) -> list[str]:
    """Build the ``mngr create`` command for a freshly-provisioned workspace.

    ``--format jsonl`` is appended so the caller can
    parse the canonical ``AgentId`` out of the trailing ``"event":
    "created"`` line; Imbue Studio no longer pre-generates an id because for
    imbue_cloud the lease forces it back to the pool host's pre-baked
    id anyway, and pre-generating one led to bugs (e.g. keying gateway
    state under a fictional id).

    DOCKER mode: --template main --template docker (runs in a Docker container);
        for ``docker_runtime == RUNSC`` the gVisor overlay is stacked on top
        (--template docker_runsc) so the container runs under runsc. RUNC is the
        docker template's default, so it adds no extra template.
    LIMA mode: --template main --template lima (runs in Lima VM)
    VULTR mode: --template main --template vultr (runs in Docker on a Vultr VPS)
    AWS mode: --new-host on the ``aws_<hex>`` connection instance named by
        ``cloud_account``, --template main --template aws (runs in a runsc
        Docker container on an EC2 instance; the connection block is written
        by the settings materializer and pins the region)
    IMBUE_CLOUD mode: --new-host on the imbue_cloud_<user id> provider (the
        plugin's create_host adopts the pool's pre-baked agent under
        the lease's baked name); ``imbue_cloud_*`` arguments encode the
        lease attributes (--build-arg).

    Every mode creates a separate host, so the agent address uses
    ``system-services@<host_name>`` -- the agent name is constant across
    every Imbue Studio workspace; the host name (the user's input from the
    create-project form) is the workspace identifier. Only IMBUE_CLOUD
    passes ``--reuse`` (to satisfy the pre-baked services-agent on the
    pool host); the other modes rely on ``--new-host`` for fresh-host
    intent and pass neither ``--reuse`` nor ``--update`` because
    mngr's ``--reuse`` matches on agent name without host scope.

    No Claude credentials ride the create: the workspace signs in to a provider
    account from its own UI (an Imbue key comes from ``ai_keys``), so nothing here
    or in DEFAULT_WORKSPACE_TEMPLATE forwards ``ANTHROPIC_API_KEY`` or
    ``ANTHROPIC_BASE_URL``.

    ``create_attempt_id_label`` is the opaque pending-create-attempt id stamped on the
    new HOST as a ``create-attempt-id`` host label (LIMA and DOCKER only -- the
    callers pass None for the other modes). It is what lets the startup
    reconcile re-associate a host with its pending-create-attempt record after a
    crash or quit mid-create; account/display metadata deliberately stays in
    the local record, never on the host.

    ``latchkey_env`` is the latchkey wiring (gateway URL, password, JWT,
    disable-counting flag) computed by
    :func:`imbue.mngr_latchkey.agent_setup.prepare_agent_latchkey`. The
    caller decides whether the agent is tunneled (constant agent-side
    loopback URL) or running on the bare host (live gateway port);
    this function just lifts the entries into ``--host-env`` flags so
    every agent that ever runs on the new host inherits the same
    gateway wiring. Pass ``None`` or an empty dict to opt the host out
    of latchkey wiring.

    ``initial_data_path`` is the local file holding the workspace's initial
    data (see ``workspace_initial_data``), which rides the create as an
    upload to the new machine's host directory, where the workspace's boot
    applies it.
    """
    # The provider instance the create targets (and thus the scope its host-name
    # uniqueness check runs in) is derived once here so the create address and the
    # form's availability check share a single mapping.
    provider_instance = provider_instance_name_for_launch(
        launch_mode, imbue_cloud_user_id=imbue_cloud_user_id, cloud_account=cloud_account
    )
    address = f"{_DEFAULT_AGENT_NAME}@{host_name}.{provider_instance}"

    # ``--format jsonl`` makes mngr emit ``{"event": "created", "agent_id": ..., "host_id": ...}``
    # as the final stdout line; ``run_mngr_create`` parses that to recover
    # the canonical agent id (and the canonical host id, used to swing
    # the latchkey opaque permissions handle onto its canonical path).
    latchkey_host_env_args: list[str] = []
    if latchkey_env:
        for key, value in latchkey_env.items():
            # ``--host-env`` (not ``--env``) so the wiring is written to
            # the host's env file once and every agent on the host
            # inherits the same gateway URL / password / JWT.
            latchkey_host_env_args.extend(["--host-env", f"{key}={value}"])

    # Extra env vars this creating host wants forwarded onto every created workspace host, named (not
    # valued) in ``MINDS_EXTRA_PASS_HOST_ENV`` (space-separated). ``--pass-host-env`` reads each from
    # THIS process's env, so the values ride the creating process rather than the command line. The
    # eval harness sets this on its box to push feature flags into eval workspaces; a normal create
    # leaves it unset.
    extra_pass_host_env_args: list[str] = []
    for name in os.environ.get("MINDS_EXTRA_PASS_HOST_ENV", "").split():
        extra_pass_host_env_args.extend(["--pass-host-env", name])

    color_label_args: list[str] = []
    if color is not None:
        # Pre-normalized by the caller (or the form POST handler) to
        # ``#rrggbb`` lowercase; defended in depth by the same
        # ``normalize_workspace_color`` call on the create-route side.
        color_label_args = ["--label", f"{WORKSPACE_COLOR_LABEL}={color}"]

    # Stamp the Imbue Studio version the workspace was created at as an immutable
    # label. This is the resolved template ref (a ``minds-v*`` tag in prod,
    # or a branch/``main`` in dev); the workspace's own git history records
    # any later upgrades. Read back by the ``/api/v1/workspaces/<id>/version``
    # route -- the one version fact knowable even for an offline workspace.
    version_label_args: list[str] = []
    if original_minds_version:
        version_label_args = ["--label", f"original_minds_version={original_minds_version}"]

    # Stamp the branch/tag the workspace was created from -- the literal value the
    # user entered in the create form / API ``branch`` field -- as an immutable
    # label, read back by ``/api/v1/workspaces/<id>`` as the ``branch`` field.
    # Absent when the field was left blank (the provider's default branch was
    # used). Distinct from ``original_minds_version`` (the resolved template ref,
    # which for imbue_cloud can be a semver tag rather than a branch).
    branch_label_args: list[str] = []
    if original_branch:
        branch_label_args = ["--label", f"original_branch={original_branch}"]

    # An agent inside cannot read its placement off the sandbox (gVisor hides
    # the CPU model and the cloud's metadata service), so the create stamps it.
    placement_label_args: list[str] = ["--label", f"{LAUNCH_MODE_LABEL}={launch_mode.value}"]
    if instance_type:
        placement_label_args.extend(["--label", f"{INSTANCE_TYPE_LABEL}={instance_type}"])

    mngr_command: list[str] = [
        MNGR_BINARY,
        "create",
        address,
        "--no-connect",
        "--format",
        "jsonl",
        # The workspace's arbitrary human-readable display name lives on the
        # primary (system-services) agent; the host's normalized slug name lives
        # on the host itself. There is no ``workspace`` label. Falls back to the
        # host name when no separate display name is supplied.
        "--label",
        f"workspace_display_name={display_name or host_name}",
        # Pin the agent's per-workspace branch to the host name. mngr's
        # default for ``--branch`` is ``:mngr/*`` where ``*`` expands to the
        # agent name, but our agent name is the constant ``system-services``
        # -- without this override every workspace would share the same
        # branch ``mngr/system-services``. ``:`` keeps the base branch as
        # ``current`` so we just rename the *new* branch.
        "--branch",
        f":mngr/{host_name}",
        "--label",
        USER_CREATED_LABEL,
        *latchkey_host_env_args,
        *extra_pass_host_env_args,
        "--label",
        "is_primary=true",
        *color_label_args,
        *version_label_args,
        *branch_label_args,
        *placement_label_args,
    ]

    match launch_mode:
        case LaunchMode.IMBUE_CLOUD:
            # The pool host already has a baked ``system-services`` agent
            # (per ``_BAKED_SERVICES_AGENT_NAME`` in
            # the operator pool-bake CLI) which the lease/adopt path
            # in ``ImbueCloudHost.create_agent_state`` will hydrate in
            # place. mngr's core create flow runs an "agent already
            # exists on this host" pre-flight that fires before the
            # adopt path -- without ``--reuse`` it aborts with
            # ``An agent named 'system-services' already exists``.
            # ``--reuse`` tells mngr's pre-flight to expect the existing
            # agent; the adopt path then keeps the baked id intact.
            # ``--update`` is intentionally NOT passed: the adopt path
            # already patches the labels + command in place; running
            # mngr's standard provisioning on top would re-do the file
            # transfer + provisioning round the bake already paid for.
            mngr_command.append("--reuse")
        case _:
            # Non-IMBUE_CLOUD modes pass neither ``--reuse`` nor ``--update``:
            # the create form is "give me a new agent on a new host", and
            # ``--reuse`` matches only on agent name (``system-services``)
            # without scoping to host, so it collides across hosts. The
            # ``--new-host`` flag below already covers fresh-host intent.
            pass

    # Per-mode template + per-mode runtime flags. All modes use
    # ``--template main --template <mode>``; the per-mode template provides
    # the provider-specific knobs (idle_mode, pass_host_env, build_arg, ...)
    # while runtime-only knobs that vary per-invocation (``--new-host``,
    # ``-b lease_attributes``) stay inline.
    # The opaque pending-create-attempt id rides on the host as a ``create-attempt-id``
    # host label so the startup reconcile can re-attach an orphaned host to its
    # local pending-create-attempt record. Only the local-VM modes get it (the
    # callers pass None otherwise): Modal sandboxes self-expire and imbue_cloud
    # pool hosts have their own reconcile.
    create_attempt_host_label_args: list[str] = []
    if create_attempt_id_label:
        create_attempt_host_label_args = ["--host-label", f"{CREATE_ATTEMPT_ID_HOST_LABEL}={create_attempt_id_label}"]

    # The machine's size, in whichever flags this mode's provider takes it (the
    # root disk alone for the clouds, whose CPUs and RAM come from the instance
    # type; none for the connector-sized imbue_cloud and for vultr).
    size_args = machine_size_create_args(launch_mode, machine_size) if machine_size is not None else []

    match launch_mode:
        case LaunchMode.DOCKER:
            mngr_command.extend(["--new-host", "--template", "main", "--template", "docker"])
            if docker_runtime is DockerRuntime.RUNSC:
                # gVisor overlay: reuses the docker template body and only flips
                # the container runtime to runsc. runc is the docker template's
                # default, so RUNC needs no extra template.
                mngr_command.extend(["--template", "docker_runsc"])
            mngr_command.extend(_remote_host_env_flags())
            mngr_command.extend(create_attempt_host_label_args)
            mngr_command.extend(size_args)
        case LaunchMode.LIMA:
            mngr_command.extend(["--new-host", "--template", "main", "--template", "lima"])
            mngr_command.extend(_remote_host_env_flags())
            mngr_command.extend(create_attempt_host_label_args)
            mngr_command.extend(size_args)
            # Point Lima at the baked raw image via the provider's existing per-arch
            # image-url override, so the VM boots the baked toolchain instead of building it.
            if prebaked_lima_image_raw_path is not None:
                mngr_command.extend(
                    prebaked_image_mngr_setting_args(get_current_image_arch(), prebaked_lima_image_raw_path)
                )
        case LaunchMode.VULTR:
            mngr_command.extend(["--new-host", "--template", "main", "--template", "vultr"])
            mngr_command.extend(_remote_host_env_flags())
            # The user always picks a Vultr region in the create form (advanced
            # settings). It is a hard placement requirement: the VPS is created
            # in exactly this region.
            if region:
                mngr_command.extend(_build_arg_flag(f"--vultr-region={region}"))
        case LaunchMode.AWS:
            mngr_command.extend(["--new-host", "--template", "main", "--template", "aws"])
            mngr_command.extend(_remote_host_env_flags())
            # The create address already selects the ``aws_<hex>`` connection
            # instance (whose block is pinned to this region). Pass the matching
            # ``--aws-region`` build arg too so intent is explicit and the
            # provider's cross-region guard confirms the placement.
            if region:
                mngr_command.extend(_build_arg_flag(f"--aws-region={region}"))
            # Per-create machine size (the form's picker); overrides the
            # provider block's default_instance_type when set.
            if instance_type:
                mngr_command.extend(_build_arg_flag(f"--aws-instance-type={instance_type}"))
            mngr_command.extend(size_args)
        case LaunchMode.IMBUE_CLOUD:
            # imbue_cloud follows the same shape as the other modes: the
            # ``main`` + ``imbue_cloud`` templates set ``idle_mode = disabled``
            # + ``pass_host_env`` for ``MNGR_PREFIX``, and the runtime-only
            # lease-attribute ``-b`` flags stay inline because they vary per
            # invocation.
            mngr_command.extend(["--new-host", "--template", "main", "--template", "imbue_cloud"])
            if imbue_cloud_repo_url:
                mngr_command.extend(_build_arg_flag(f"repo_url={imbue_cloud_repo_url}"))
            if imbue_cloud_branch_or_tag:
                mngr_command.extend(_build_arg_flag(f"repo_branch_or_tag={imbue_cloud_branch_or_tag}"))
            # ``fast_mode`` selects the imbue_cloud create path: ``require``
            # adopts an exact-attribute pre-baked pool host (fast); ``prevent``
            # leases any available host and rebuilds it from the DEFAULT_WORKSPACE_TEMPLATE Dockerfile
            # (slow, but always works). Imbue Studio tries ``require`` first and falls
            # back to ``prevent`` on FastPathUnavailableError (see
            # ``_run_imbue_cloud_create_with_fallback``).
            if imbue_cloud_fast_mode:
                mngr_command.extend(_build_arg_flag(f"fast_mode={imbue_cloud_fast_mode}"))
            # ``region`` is the explicit datacenter the user picked in the create
            # form (advanced settings). It is a hard requirement: the lease only
            # adopts/leases a host in this region, and the user gets a clear
            # "no capacity in <region>" error if none is available there.
            if region:
                mngr_command.extend(_build_arg_flag(f"region={region}"))
        case LaunchMode.MODAL:
            # Same remote shape as vultr/aws: the ``main`` + ``modal`` templates
            # run the provisioning chain over SSH on the freshly-created sandbox.
            mngr_command.extend(["--new-host", "--template", "main", "--template", "modal"])
            mngr_command.extend(_remote_host_env_flags())
            # Modal places each sandbox per create (one of its broad region
            # names); the connection block carries no placement, and an empty
            # region passes no flag, so Modal places the sandbox anywhere.
            if region:
                mngr_command.extend(_build_arg_flag(f"--region={region}"))
            mngr_command.extend(size_args)
            # The connection block carries the day-long default; a create that
            # wants a shorter sandbox says so as the provider's own build arg
            # (``--timeout`` defaults to the block's ``default_sandbox_timeout``).
            # A ``-S providers.<instance>...`` override cannot do this: the
            # setting is parsed on its own, where a connection instance name
            # is not a known backend.
            if modal_sandbox_timeout_seconds is not None:
                mngr_command.extend(_build_arg_flag(f"--timeout={modal_sandbox_timeout_seconds}"))
        case LaunchMode.GCP:
            # Same shape as aws; the address already selects the ``gcp_<hex>``
            # connection instance. GCE is zonal, so the placement flag is ``--gcp-zone``
            # (the form's "region" value for GCP is a zone).
            mngr_command.extend(["--new-host", "--template", "main", "--template", "gcp"])
            mngr_command.extend(_remote_host_env_flags())
            if region:
                mngr_command.extend(_build_arg_flag(f"--gcp-zone={region}"))
            if instance_type:
                mngr_command.extend(_build_arg_flag(f"--gcp-machine-type={instance_type}"))
            mngr_command.extend(size_args)
        case LaunchMode.AZURE:
            # Same shape as aws; the address already selects the ``azure_<hex>``
            # connection instance.
            mngr_command.extend(["--new-host", "--template", "main", "--template", "azure"])
            mngr_command.extend(_remote_host_env_flags())
            if region:
                mngr_command.extend(_build_arg_flag(f"--azure-region={region}"))
            if instance_type:
                mngr_command.extend(_build_arg_flag(f"--azure-vm-size={instance_type}"))
            mngr_command.extend(size_args)
        case _ as unreachable:
            assert_never(unreachable)

    if is_machine_on_doorway:
        if not is_doorway_available_for_launch(launch_mode):
            raise CreateTargetUnresolvedError(
                f"{launch_mode.value} mode has no machine of its own for the doorway to run on"
            )
        # Run on the new machine itself, before the workspace has an agent a
        # desktop could discover, so the first provisioning pass already finds
        # the machine marked and installs the doorway rather than the gateway.
        mngr_command.extend(["--post-host-create-outer-command", doorway_machine_marking_command()])
    if initial_data_path is not None:
        mngr_command.extend(["--upload-file", initial_data_upload_spec(initial_data_path)])

    mngr_command.extend(network_restricted_label_args(mngr_command))
    return mngr_command


def _remote_host_env_flags() -> list[str]:
    """Return the --host-env / --pass-host-env flags for a new remote host.

    Every provider block minds writes keeps mngr's data at the workspace layout's
    container-internal path (``/home/user/.mngr``), so the host env names it. It must
    match the provider's real host dir: every agent's own env carries that real one,
    while bash reads the host env again through ``.bashrc``, so a host env that named
    another path would split the host's processes across two host dirs. It is
    independent of the local ``MNGR_HOST_DIR`` (which could be ``~/.minds/mngr`` for
    production or ``~/.minds-<env-name>/mngr`` for any other activated env). We only
    propagate ``MNGR_PREFIX`` so the inner mngr's tmux/session names match the local
    ones, avoiding confusion when the same name has to refer to the "same" thing on
    both sides.
    """
    return [
        "--host-env",
        f"MNGR_HOST_DIR={WORKSPACE_HOST_DIR}",
        "--pass-host-env",
        "MNGR_PREFIX",
    ]


# The two release-tag schemes a template repo may carry: the ``minds-v*`` tags
# every Imbue Studio release cuts, and plain ``v*`` semver tags. When both exist the
# ``minds-v*`` scheme wins outright -- the plain tags on the default template
# predate it and are older than the in-place update floor, so "latest" across
# both schemes would pick a template no current app can run.
_RELEASE_TAG_SCHEMES: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"^refs/tags/(minds-v(\d+)\.(\d+)\.(\d+))$"),
    re.compile(r"^refs/tags/(v(\d+)\.(\d+)\.(\d+))$"),
)


@pure
def _normalized_repo_url(url: str) -> str:
    return url.strip().lower().rstrip("/").removesuffix(".git")


def is_default_workspace_template_url(git_url: str) -> bool:
    """Whether the create targets the default template repo (modulo a trailing ``.git`` or slash)."""
    return _normalized_repo_url(git_url) == _normalized_repo_url(default_workspace_git_url())


def is_released_workspace_template_url(git_url: str) -> bool:
    """Whether the create targets the public default template repo that releases ship from.

    Unlike :func:`is_default_workspace_template_url`, this ignores the operator's
    ``MINDS_WORKSPACE_GIT_URL`` override, under which the "default" is their own
    local template worktree.
    """
    return _normalized_repo_url(git_url) == _normalized_repo_url(DEFAULT_WORKSPACE_TEMPLATE_GIT_URL)


@pure
def latest_release_tag_from_ls_remote_output(ls_remote_stdout: str) -> str | None:
    """The newest release tag named in ``git ls-remote --tags`` output, or None when it names none.

    Newest by scheme first (``minds-v*`` over plain ``v*``), then by version.
    """
    ranked: list[tuple[int, int, int, int, str]] = []
    for line in ls_remote_stdout.strip().splitlines():
        parts = line.split("\t", 1)
        if len(parts) < 2:
            continue
        ref = parts[1].strip()
        for scheme_rank, pattern in enumerate(_RELEASE_TAG_SCHEMES):
            match = pattern.match(ref)
            if match is not None:
                tag, major, minor, patch = match.groups()
                ranked.append((-scheme_rank, int(major), int(minor), int(patch), tag))
                break
    if not ranked:
        return None
    return max(ranked)[4]


def resolve_template_version(
    git_url: str,
    branch: str,
    *,
    parent_cg: ConcurrencyGroup | None = None,
) -> str:
    """Resolve the template version to use when leasing a host.

    A non-empty branch is the version as given (the dev workflow). With no
    branch, the default template resolves to this app's own pinned release
    tag -- the tag the pool is baked at and the ceiling ``update-self``
    honors -- so an empty Version field can never ask for a template newer or
    older than the app. Any other repo resolves to its newest release tag via
    ``git ls-remote --tags`` (``minds-v*`` preferred over plain ``v*``),
    falling back to ``"main"`` when it carries none.
    """
    if branch:
        return branch
    if is_default_workspace_template_url(git_url):
        return default_workspace_template_ref()

    cg = _make_child_cg("git-ls-remote-tags", parent_cg)
    with cg:
        result = cg.run_process_to_completion(
            command=["git", "ls-remote", "--tags", git_url],
            is_checked_after=False,
        )

    if result.returncode != 0:
        logger.warning("git ls-remote --tags failed for {}, falling back to 'main'", git_url)
        return "main"

    latest = latest_release_tag_from_ls_remote_output(result.stdout)
    if latest is None:
        logger.debug("No release tags found for {}, falling back to 'main'", git_url)
        return "main"
    logger.debug("Resolved latest release tag for {}: {}", git_url, latest)
    return latest


@pure
def _parse_jsonl_event(line: str) -> dict[str, Any] | None:
    """The JSON object a stdout line carries when it is one of mngr's JSONL event records, else None."""
    stripped = line.strip()
    if not stripped or not stripped.startswith("{"):
        return None
    try:
        event = json.loads(stripped)
    except json.JSONDecodeError:
        return None
    return event if isinstance(event, dict) else None


class _CreateEventCapture(MutableModel):
    """Forwards each child-process line to ``on_output`` while sniffing for mngr's JSONL events.

    Fronts the stdout of ``mngr create --format jsonl`` and of the provider
    ``prepare`` commands a connection setup runs the same way. Both write
    structured event records to stdout, with ``{"event": "progress", ...}``
    step reports ahead of the terminal record: ``{"event": "created",
    "agent_id": "...", "host_id": "..."}`` for a create that succeeded, or
    ``{"event": "error", "error_class": "...", "message": "..."}`` for either
    command's failure. The progress lines are consumed here (parsed and handed
    to ``on_progress``) and kept out of the caller's ``on_output``: they are
    the machine protocol behind the progress bar, not log. Every other line
    still goes through to ``on_output`` so log streaming behaviour is
    unchanged; this wrapper just records the canonical agent id when it sees
    the ``created`` event (so the create can return it without a follow-up
    ``mngr list`` lookup) and the failure's class and message when it sees the
    ``error`` event.
    """

    inner_on_output: OutputCallback | None = Field(
        default=None,
        description="Caller's per-line callback that gets every stdout/stderr line, regardless of parsing",
    )
    canonical_agent_id: AgentId | None = Field(
        default=None,
        description="Populated when a JSONL ``created`` event is seen on stdout",
    )
    canonical_host_id: str | None = Field(
        default=None,
        description="Populated alongside ``canonical_agent_id`` from the same JSONL event",
    )
    error_class: str | None = Field(
        default=None,
        description=(
            "Populated when a JSONL ``error`` event is seen on stdout. Carries mngr's exception "
            "class name (e.g. ``FastPathUnavailableError``) so callers can branch on the error "
            "*type* instead of substring-matching human-formatted text."
        ),
    )
    error_message: str | None = Field(
        default=None,
        description=(
            "The ``message`` of the JSONL ``error`` event that set ``error_class``: mngr's own wording "
            "of the failure. The two are always taken from one event, so they describe the same error."
        ),
    )
    cause_error_classes: tuple[str, ...] = Field(
        default=(),
        description=(
            "The ``cause_error_classes`` of the same JSONL ``error`` event: the class names along the "
            "error's cause chain, outermost first (e.g. what a ``ProviderDiscoveryError`` was raised from)."
        ),
    )
    error_details: dict[str, JsonValue] = Field(
        default_factory=dict,
        description="The same event's structured ``details`` (e.g. a quota refusal's limit); empty when it has none",
    )
    on_progress: Callable[[ProgressEvent], None] | None = Field(
        default=None,
        description="Receives each ``progress`` event mngr streams (its plan and step reports), parsed",
    )
    on_created: Callable[[], None] | None = Field(
        default=None,
        description="Called when the ``created`` event is seen: mngr's own work is done, though its process may run on",
    )

    def __call__(self, line: str, is_stdout: bool) -> None:
        event = _parse_jsonl_event(line) if is_stdout else None
        if event is not None and event.get("event") == "progress":
            progress_event = parse_progress_event(event)
            if progress_event is not None and self.on_progress is not None:
                self.on_progress(progress_event)
            return
        if self.inner_on_output is not None:
            self.inner_on_output(line, is_stdout)
        if event is None:
            return
        event_type = event.get("event")
        if event_type == "error":
            error_class_raw = event.get("error_class")
            if not (isinstance(error_class_raw, str) and error_class_raw):
                return
            self.error_class = error_class_raw
            error_message_raw = event.get("message")
            self.error_message = (
                error_message_raw.strip() if isinstance(error_message_raw, str) and error_message_raw.strip() else None
            )
            cause_error_classes_raw = event.get("cause_error_classes")
            self.cause_error_classes = (
                tuple(name for name in cause_error_classes_raw if isinstance(name, str))
                if isinstance(cause_error_classes_raw, list)
                else ()
            )
            error_details_raw = event.get("details")
            self.error_details = error_details_raw if isinstance(error_details_raw, dict) else {}
            return
        if event_type != "created":
            return
        agent_id_raw = event.get("agent_id")
        if isinstance(agent_id_raw, str) and agent_id_raw:
            self.canonical_agent_id = AgentId(agent_id_raw)
        host_id_raw = event.get("host_id")
        if isinstance(host_id_raw, str) and host_id_raw:
            self.canonical_host_id = host_id_raw
        if self.on_created is not None:
            self.on_created()


def run_mngr_create(
    launch_mode: LaunchMode,
    workspace_dir: Path | None,
    host_name: HostName,
    display_name: str = "",
    on_output: OutputCallback | None = None,
    imbue_cloud_user_id: str | None = None,
    imbue_cloud_repo_url: str | None = None,
    imbue_cloud_branch_or_tag: str | None = None,
    imbue_cloud_fast_mode: str | None = None,
    region: str | None = None,
    cloud_account: str | None = None,
    instance_type: str | None = None,
    machine_size: MachineSizeSelection | None = None,
    modal_sandbox_timeout_seconds: int | None = None,
    latchkey_env: Mapping[str, str] | None = None,
    color: str | None = None,
    docker_runtime: DockerRuntime = DockerRuntime.RUNC,
    original_minds_version: str | None = None,
    original_branch: str | None = None,
    prebaked_lima_image_raw_path: Path | None = None,
    create_attempt_id_label: str | None = None,
    is_machine_on_doorway: bool = False,
    *,
    parent_cg: ConcurrencyGroup | None = None,
    on_progress: Callable[[ProgressEvent], None] | None = None,
    on_created: Callable[[], None] | None = None,
    initial_data_path: Path | None = None,
) -> tuple[AgentId, HostId]:
    """Create an mngr agent via ``mngr create --format jsonl``.

    The repo's own ``.mngr/settings.toml`` defines agent types, templates,
    environment variables, and all other configuration. ``workspace_dir`` is
    the cwd the subprocess runs in (so ``mngr create`` picks up the local
    repo's ``.mngr/`` settings); IMBUE_CLOUD passes ``None`` because the
    pool host has its own pre-baked ``.mngr/`` and the local repo is
    irrelevant.

    No Anthropic credentials are involved at create time: workspace Claude
    auth lives in the env block of the workspace's shared ~/.claude/settings.json,
    written by the in-workspace sign-in modal after the workspace boots.

    A template that pins mngr from the private mngr-internal repo (a branch
    iterating on a paired mngr change) needs a credential for its build; it rides
    the subprocess env, plus an uploaded file for the SSH-provisioned modes. Read
    off the pin in ``workspace_dir`` (see ``template_mngr_pin``), so a create that
    could not fetch its mngr fails here rather than minutes into the build.

    Returns ``(canonical_agent_id, canonical_host_id)``. Both canonical
    ids are parsed out of the ``"event": "created"`` JSONL line that
    ``mngr create`` emits as its final stdout record; the host id is
    what Imbue Studio keys per-host latchkey state (permissions, opaque handle
    symlink target) by.

    Raises ``MngrCommandError`` if the command fails or never emits a
    ``created`` event (e.g. crashed before final-output stage).
    """
    mngr_command = _build_mngr_create_command(
        launch_mode,
        host_name,
        display_name,
        imbue_cloud_user_id=imbue_cloud_user_id,
        imbue_cloud_repo_url=imbue_cloud_repo_url,
        imbue_cloud_branch_or_tag=imbue_cloud_branch_or_tag,
        imbue_cloud_fast_mode=imbue_cloud_fast_mode,
        region=region,
        cloud_account=cloud_account,
        instance_type=instance_type,
        machine_size=machine_size,
        modal_sandbox_timeout_seconds=modal_sandbox_timeout_seconds,
        latchkey_env=latchkey_env,
        color=color,
        docker_runtime=docker_runtime,
        original_minds_version=original_minds_version,
        original_branch=original_branch,
        prebaked_lima_image_raw_path=prebaked_lima_image_raw_path,
        create_attempt_id_label=create_attempt_id_label,
        is_machine_on_doorway=is_machine_on_doorway,
        initial_data_path=initial_data_path,
    )

    capture = _CreateEventCapture(inner_on_output=on_output, on_progress=on_progress, on_created=on_created)
    cg = _make_child_cg("mngr-create", parent_cg)
    # The Vault fallback for the private-pin credential is an operator convenience:
    # the same opt-in that routes the create form at a local template worktree.
    # Entered around the create's group, not inside it, so a missing credential
    # raises as itself rather than wrapped in a ConcurrencyExceptionGroup.
    with internal_mngr_credential(
        launch_mode,
        workspace_dir,
        os.environ,
        is_vault_fallback_allowed=is_local_workspace_defaults_opt_in(),
        parent_concurrency_group=parent_cg,
    ) as credential:
        command = [*mngr_command, *credential.create_args]
        # The command carries the latchkey gateway password + permissions-override
        # JWT as ``--host-env NAME=VALUE`` flags; mask their values before logging
        # so the persistent logs (uploaded with bug reports) never carry the raw
        # secrets. The subprocess below still receives the unredacted command.
        loggable_command = redact_secret_env_assignments(command, secret_env_var_names=SECRET_LATCHKEY_ENV_VAR_NAMES)
        loggable_command_str = " ".join(loggable_command)
        logger.info("Running: {}", loggable_command_str)

        credential_env = credential.subprocess_env()
        with cg:
            result = cg.run_process_to_completion(
                command=command,
                cwd=workspace_dir,
                is_checked_after=False,
                on_output=capture,
                env={**os.environ, **credential_env} if credential_env else None,
                # Name the reader thread with the redacted command so the gateway
                # password + JWT never reach the JSONL log's ``thread_name`` (nor any
                # ProcessError message); the real command is still what executes.
                name=loggable_command_str,
            )

    if result.returncode != 0:
        raise _mngr_create_failure(result.returncode, result.stdout, result.stderr, capture)

    if capture.canonical_agent_id is None or capture.canonical_host_id is None:
        # Exit-zero without a created event almost certainly means the
        # JSONL output got mangled or some pre-emit error path took over.
        # Fail loudly rather than fall through with a sentinel id.
        raise CreateOutcomeUnknownError(
            "mngr create exited 0 but did not emit a JSONL 'created' event; stdout tail:\n{}".format(
                result.stdout.strip()[-2000:]
            )
        )

    try:
        canonical_host_id = HostId(capture.canonical_host_id)
    except ValueError as e:
        raise CreateOutcomeUnknownError(
            f"mngr create emitted an invalid host_id {capture.canonical_host_id!r}: {e}"
        ) from e

    return capture.canonical_agent_id, canonical_host_id


@pure
def _mngr_create_failure(
    returncode: int | None, stdout: str, stderr: str, capture: _CreateEventCapture
) -> MngrCommandError:
    """The error a failed ``mngr create`` surfaces: the subprocess transcript, or just the refusal it was told.

    A quota or email-verification refusal comes with the connector's own
    sentence for the person (the guest refusal message, "N of M used", where the
    verification link went), so that sentence is the whole message and the
    transcript moves to ``output_tail``; an expired Imbue Cloud session gets the
    sign-in-again sentence the same way. Every other failure keeps the
    transcript in the message, since nothing shorter names its cause.
    """
    error_message = capture.error_message
    if capture.error_class in _ACCOUNT_REFUSAL_ERROR_CLASSES and error_message is not None:
        return MngrCommandError(
            error_message,
            error_class=capture.error_class,
            cause_error_classes=capture.cause_error_classes,
            error_details=capture.error_details,
            output_tail=format_output_tail(stdout, stderr),
        )
    if _names_imbue_cloud_session_expired(capture.error_class, capture.cause_error_classes):
        return MngrCommandError(
            IMBUE_CLOUD_SIGN_IN_REQUIRED_MESSAGE,
            error_class=capture.error_class,
            cause_error_classes=capture.cause_error_classes,
            error_details=capture.error_details,
            output_tail=format_output_tail(stdout, stderr),
        )
    transcript = stderr.strip() if stderr.strip() else stdout.strip()
    return MngrCommandError(
        f"mngr create failed (exit code {returncode}):\n{transcript}",
        error_class=capture.error_class,
        cause_error_classes=capture.cause_error_classes,
        error_details=capture.error_details,
    )


def run_mngr_aws_prepare(
    region: str,
    provider_name: str,
    on_output: OutputCallback | None = None,
    *,
    parent_cg: ConcurrencyGroup | None = None,
    on_progress: Callable[[ProgressEvent], None] | None = None,
) -> None:
    """Ensure the AWS security group for ``region`` exists before an AWS create.

    Runs ``mngr aws prepare --provider <provider_name> --region <region>`` on the
    AWS connection instance (``aws_<hex>``) whose block carries the pasted
    credentials prepare should authenticate with. The command is
    read-only-first: when the ``mngr-aws`` security group already exists with the
    required SSH ingress it issues no write call, so this succeeds even with an
    AWS key that only has ``ec2:DescribeSecurityGroups``. It only attempts the
    privileged create/authorize when the group (or a rule) is missing.

    ``AwsProvider.create_host`` refuses to launch an instance when the security
    group is absent (it looks it up read-only), so Imbue Studio runs this first for the
    chosen region. Failures -- missing credentials, or a missing group the key
    cannot create -- raise ``MngrCommandError`` so the create attempt flow surfaces a
    clear message on the creating page rather than a deferred opaque create
    failure.
    """
    # AWS is region-locked per provider instance, so prepare needs the region
    # the connection instance is pinned to. Fail fast with the same message
    # ``_build_mngr_create_command`` raises so the empty-region case is rejected
    # consistently regardless of which step trips first.
    if not region:
        raise CreateTargetUnresolvedError("AWS mode requires a region")
    _run_mngr_prepare_command(
        [MNGR_BINARY, "aws", "prepare", "--provider", provider_name, "--region", region, "--format", "jsonl"],
        f"aws prepare for region {region}",
        on_output,
        parent_cg,
        on_progress,
    )


def run_mngr_provider_prepare(
    backend: str,
    provider_name: str,
    on_output: OutputCallback | None = None,
    *,
    parent_cg: ConcurrencyGroup | None = None,
    on_progress: Callable[[ProgressEvent], None] | None = None,
) -> None:
    """Run ``mngr <backend> prepare --provider <provider_name>`` (gcp / azure).

    Unlike the AWS path there is no ``--region`` flag: the connection
    block named by ``provider_name`` already pins the placement
    (``default_zone`` / ``default_region``), the credentials, and the project /
    subscription, and prepare reads all of them from the resolved provider
    config. Idempotent like the AWS prepare; failures raise ``MngrCommandError``.
    """
    _run_mngr_prepare_command(
        [MNGR_BINARY, backend, "prepare", "--provider", provider_name, "--format", "jsonl"],
        f"{backend} prepare for provider {provider_name}",
        on_output,
        parent_cg,
        on_progress,
    )


def run_mngr_modal_connection_check(
    provider_name: str,
    on_output: OutputCallback | None = None,
    *,
    parent_cg: ConcurrencyGroup | None = None,
) -> None:
    """Run ``mngr list --provider <provider_name>`` to prove a Modal connection's token works.

    Modal has no ``prepare``; a listing on the instance is the first
    privileged call against the pasted token, and a bad token fails it as
    not authorized. Failures raise ``MngrCommandError`` like the prepares.
    """
    _run_mngr_prepare_command(
        [MNGR_BINARY, "list", "--provider", provider_name, "--format", "json"],
        f"modal connection check for provider {provider_name}",
        on_output,
        parent_cg,
        None,
    )


def _run_mngr_prepare_command(
    command: list[str],
    description: str,
    on_output: OutputCallback | None,
    parent_cg: ConcurrencyGroup | None,
    on_progress: Callable[[ProgressEvent], None] | None,
) -> None:
    """Shared runner for the per-provider ``mngr <backend> prepare`` subprocess."""
    logger.info("Running: {}", " ".join(command))
    cg = _make_child_cg("mngr-provider-prepare", parent_cg)
    with cg:
        result = cg.run_process_to_completion(
            command=command,
            is_checked_after=False,
            on_output=_CreateEventCapture(inner_on_output=on_output, on_progress=on_progress),
        )
    if result.returncode != 0:
        raise MngrCommandError(
            "mngr {} failed (exit code {}):\n{}".format(
                description,
                result.returncode,
                result.stderr.strip() if result.stderr.strip() else result.stdout.strip(),
            )
        )


class _MngrCreateAttemptParams(FrozenModel):
    """Per-create-attempt inputs shared across a ``fast_mode`` retry loop.

    Bundles everything ``_attempt_mngr_create`` needs except the ``fast_mode``
    knob, which is the only value that differs between the fast-path and
    slow-path attempts.
    """

    launch_mode: LaunchMode
    workspace_dir: Path | None
    host_name: HostName
    display_name: str
    on_output: OutputCallback
    # Receives mngr's parsed progress events, nested by the caller under its own create step.
    on_progress: Callable[[ProgressEvent], None]
    # Called when mngr reports the agent created, ahead of its process exiting.
    on_created: Callable[[], None]
    latchkey_env: Mapping[str, str] | None
    # The owning account's user id (names the imbue_cloud account instance), or None for a private workspace.
    account_id: str | None
    repo_source: str | None
    branch_or_tag: str | None
    region: str | None
    # Connection instance name (``<backend>_<hex>``), or
    # None for the ambient per-mode providers.
    cloud_account: str | None
    # Per-create EC2 machine size (AWS modes only), or None for the block default.
    instance_type: str | None
    # Per-create size for the modes sized by numbers (DOCKER / LIMA / MODAL), or None for the template default.
    machine_size: MachineSizeSelection | None
    # Per-create sandbox lifetime (MODAL only), or None for the connection block's default.
    modal_sandbox_timeout_seconds: int | None
    parent_cg: ConcurrencyGroup | None
    color: str | None
    docker_runtime: DockerRuntime
    original_minds_version: str | None
    original_branch: str | None
    # Resolved ready pre-baked Lima raw image path, or None to build in-VM.
    prebaked_lima_image_raw_path: Path | None = None
    # Opaque pending-create-attempt id stamped on the host as a ``create-attempt-id``
    # label (LIMA / DOCKER only), or None for the other modes.
    create_attempt_id_label: str | None = None
    # Whether the new machine is marked to run the doorway (the modes with a machine of their own only).
    is_machine_on_doorway: bool = False
    # The local file of the workspace's initial data, uploaded by the create; None hands the workspace none.
    initial_data_path: Path | None = None


def _attempt_mngr_create(fast_mode: str | None, params: _MngrCreateAttemptParams) -> tuple[AgentId, HostId]:
    """Run a single ``mngr create`` attempt for ``create``'s ``fast_mode`` retry loop.

    ``fast_mode`` is the only knob that varies between the fast-path and
    slow-path attempts; the imbue_cloud-only inputs are gated on ``launch_mode``
    exactly as before.
    """
    is_imbue_cloud = params.launch_mode is LaunchMode.IMBUE_CLOUD
    return run_mngr_create(
        launch_mode=params.launch_mode,
        workspace_dir=params.workspace_dir,
        host_name=params.host_name,
        display_name=params.display_name,
        on_output=params.on_output,
        latchkey_env=params.latchkey_env,
        imbue_cloud_user_id=params.account_id if is_imbue_cloud else None,
        # Pass the form's repository through verbatim (a remote URL in
        # production, a local clone path in dev). The provider canonicalizes it
        # -- resolving a local path to its ``origin`` remote -- so the fast path
        # adopts a pool host only when the request's repo *and* branch genuinely
        # match what was baked. Imbue Studio must not canonicalize here (it shells out
        # to ``mngr`` and cannot import the plugin).
        imbue_cloud_repo_url=(params.repo_source if is_imbue_cloud and params.repo_source else None),
        imbue_cloud_branch_or_tag=(params.branch_or_tag if is_imbue_cloud and params.branch_or_tag else None),
        imbue_cloud_fast_mode=fast_mode,
        # ``region`` is honored by IMBUE_CLOUD (-b region=), VULTR
        # (-b --vultr-region=), MODAL (-b --region=), and the pinned clouds
        # (-b --aws-region= and friends); the command builder ignores it for
        # DOCKER/LIMA.
        region=(params.region or None),
        cloud_account=params.cloud_account,
        instance_type=params.instance_type,
        machine_size=params.machine_size,
        modal_sandbox_timeout_seconds=params.modal_sandbox_timeout_seconds,
        color=params.color,
        docker_runtime=params.docker_runtime,
        original_minds_version=params.original_minds_version,
        original_branch=params.original_branch,
        prebaked_lima_image_raw_path=params.prebaked_lima_image_raw_path,
        create_attempt_id_label=params.create_attempt_id_label,
        is_machine_on_doorway=params.is_machine_on_doorway,
        parent_cg=params.parent_cg,
        on_progress=params.on_progress,
        on_created=params.on_created,
        initial_data_path=params.initial_data_path,
    )


class _InitialDataOutcome(UpperCaseStrEnum):
    """What a new workspace's status said of the initial data its create handed it."""

    # The workspace's boot applied the document: nothing is left for this app to write into it.
    APPLIED = auto()
    # The workspace's template is from before the initial data and ignored the document, so this app writes
    # what such a workspace needs by its own commands.
    FROM_BEFORE_INITIAL_DATA = auto()
    # This creator has no way to ask a workspace anything, so nothing was confirmed.
    NOT_ASKED = auto()


def _write_record_of_made_workspace(
    write_record: Callable[[AgentId, HostId], None] | None, agent_id: AgentId, host_id: HostId
) -> None:
    """Write the record of a workspace a create has made, where the create has one to write.

    Never raises for a record that could not be written: the machine exists whatever became of its record, so
    the create ends as it would have, and what failed is logged.
    """
    if write_record is None:
        return
    try:
        write_record(agent_id, host_id)
    except (ImbueCloudCliError, MngrCommandError, ValueError, OSError) as e:
        logger.warning("Could not write the record of {}, which a create made: {}", agent_id, e)


def _log_backup_attempt(agent_id: AgentId, retry_state: RetryCallState) -> None:
    """Debug-log a backup-setup retry, called at the start of each retry attempt.

    The first attempt has no prior outcome and is not logged; subsequent attempts
    log the previous attempt's failure so retries are traceable without spamming.
    """
    outcome = retry_state.outcome
    if outcome is None:
        return
    logger.debug(
        "Backup setup attempt {} for agent {} (previous failed: {}); retrying",
        retry_state.attempt_number,
        agent_id,
        outcome.exception(),
    )


class AgentCreator(MutableModel):
    """Creates mngr agents in the background from git repositories or local paths.

    Tracks create attempt status so the desktop client can show progress
    and redirect users to agents when the create attempt is complete.

    Thread-safe: all status reads/writes are guarded by an internal lock.
    """

    paths: InstallationPaths = Field(frozen=True, description="Filesystem paths for Imbue Studio data")
    server_port: int = Field(
        default=0,
        frozen=True,
        description=(
            "Port the desktop client is listening on. Used to build the absolute "
            "http://<agent-id>.localhost:<port>/ redirect URL after agent create attempt. "
            "The default of 0 is only appropriate for tests that never exercise the "
            "happy-path redirect."
        ),
    )
    imbue_cloud_cli: ImbueCloudCli | None = Field(
        default=None,
        frozen=True,
        description=(
            "Wrapper around `mngr imbue_cloud …`. Used by IMBUE_CLOUD-mode create attempts to mint "
            "a LiteLLM virtual key before the standard ``mngr create`` invocation, and by "
            "destruction to release the lease. The lease + SSH bootstrap + agent rename "
            "themselves run inside the plugin's ``ImbueCloudProvider.create_host``, so Imbue Studio "
            "no longer maintains its own SuperTokens session, host pool, or LiteLLM key code. "
            "Other launch modes do not consult this client."
        ),
    )
    workspace_routes: WorkspaceRoutesClient | None = Field(
        default=None,
        frozen=True,
        description=(
            "Asks a new workspace's status whether it applied its initial data, and hands the workspace its "
            "backup storage. None is a creator that cannot ask a workspace anything: it confirms nothing and "
            "does nothing more inside the workspace, which is only appropriate for tests that never exercise that."
        ),
    )
    backup_quota_evictor_factory: Callable[[str], Callable[[], bool] | None] | None = Field(
        default=None,
        frozen=True,
        description=(
            "Given an account email, returns the callback that frees room on the account's plan when the "
            "connector refuses a new workspace's backup repository for want of it (or None when the account "
            "is unknown). None frees nothing."
        ),
    )
    write_profile_of_older_template: Callable[[AgentId], None] | None = Field(
        default=None,
        frozen=True,
        description=(
            "Writes into a new workspace whose template is from before the initial data, by this app's own "
            "command, whichever of the profile snapshot and the timezone the workspace's status names no route "
            "for; a workspace that serves both routes is written by the front end when it is opened. None writes "
            "neither"
        ),
    )
    note_backup_credentials_set: Callable[[AgentId], None] | None = Field(
        default=None,
        frozen=True,
        description=(
            "Tells the record of a new workspace on a template from before workspaces set up their own backups "
            "that it uses the credentials this app just installed; None for a creator with no records"
        ),
    )
    report_backup_setup_failure: Callable[[AgentId, BackupSetupFailureKind], None] | None = Field(
        default=None,
        description=(
            "Tells the user that this app gave up setting up the backups of a new workspace on a template from "
            "before workspaces set up their own (the notification feed, in the app). Bound by "
            "create_desktop_client once the feed exists; None only logs."
        ),
    )
    latchkey: Latchkey | None = Field(
        default=None,
        frozen=True,
        description=(
            "Latchkey wrapper that owns the shared ``latchkey gateway`` subprocess. When "
            "provided, agent create attempt derives the gateway's shared password and a per-host "
            "permissions-override JWT, injecting both into the ``mngr create`` env "
            "(``LATCHKEY_GATEWAY_PASSWORD`` so the agent's ``latchkey`` CLI authenticates, "
            "and ``LATCHKEY_GATEWAY_PERMISSIONS_OVERRIDE`` so the gateway evaluates the "
            "agent's calls against its own deny-all-by-default ``latchkey_permissions.json`` "
            "instead of the gateway's shared default). ``None`` degrades gracefully: the "
            "agent still gets ``LATCHKEY_GATEWAY=...`` (the URL is useful by itself for "
            "tests / non-password-protected gateways), but no password or JWT injection happens."
        ),
    )

    root_concurrency_group: ConcurrencyGroup = Field(
        frozen=True,
        description=(
            "Top-level ``ConcurrencyGroup`` owned by ``start_desktop_client`` and entered for "
            "the duration of the FastAPI lifespan. Every subprocess and thread spawned by this "
            "creator is tracked under it so the desktop-client shutdown can cleanly wait on "
            "(or cancel) in-flight work."
        ),
    )
    lima_image_gate: LimaImageCreateGate | None = Field(
        default=None,
        frozen=True,
        description=(
            "Pre-baked Lima image create gate. When set and the create matches the default "
            "workspace (Lima + default workspace template repo + current release tag), the create "
            "gates on the verified image and points Lima at it; None disables the path."
        ),
    )
    template_clone_cache: TemplateCloneCacheInterface | None = Field(
        default=None,
        frozen=True,
        description=(
            "Local copy of the pinned workspace template release. A create from exactly that repo URL at "
            "that release tag copies its clone from here instead of cloning from the network; any other "
            "source, any cache failure, or None clones from the network."
        ),
    )
    pending_create_attempt_store: PendingCreateAttemptStore | None = Field(
        default=None,
        frozen=True,
        description=(
            "Durable pending-create-attempt record store. When set, a record carrying the full create "
            "request is written before the ``mngr create`` subprocess spawns, updated on the "
            "terminal states, and (on success) deleted only once discovery confirms the workspace "
            "-- the crash-safe half of the workspace<->account association. None disables the "
            "records (appropriate for tests that don't exercise the reconcile)."
        ),
    )
    mngr_forward_port: int = Field(
        default=0,
        frozen=True,
        description=(
            "Port the ``mngr forward`` plugin is bound to. Used by ``_wait_for_workspace_ready`` to "
            "probe the freshly-created agent's system_interface through the plugin's per-subdomain "
            "endpoint before publishing the redirect URL. The default of 0 disables readiness "
            "probing -- only appropriate for tests that never exercise the happy-path redirect."
        ),
    )
    mngr_forward_preauth_cookie: str = Field(
        default="",
        frozen=True,
        description=(
            "Pre-shared ``mngr_forward_session`` cookie value. Sent on readiness probes so the plugin "
            "treats them as authenticated without requiring the OTP-issued cookie. Empty disables "
            "readiness probing alongside ``mngr_forward_port=0``."
        ),
    )
    mngr_forward_ca_cert_path: Path | None = Field(
        default=None,
        frozen=True,
        description=(
            "The ``mngr forward`` plugin's local CA certificate, which readiness probes verify the "
            "plugin's TLS against (see ``imbue.mngr_forward.tls.local_ca_cert_path``). None disables "
            "readiness probing alongside ``mngr_forward_port=0``."
        ),
    )
    system_interface_health_tracker: SystemInterfaceHealthTracker = Field(
        frozen=True,
        description=(
            "Per-process health tracker shared with the ``mngr forward`` ``system_interface_backend_failure`` "
            "envelope consumer and the background system-interface-health probe loop. ``_wait_for_workspace_ready`` "
            "calls ``record_probe_success`` on the probe that breaks out of its readiness loop, which clears "
            "the probe-failure run the container's warmup failures have accumulated. Without this call, "
            "a workspace create attempt whose ``system-interface`` takes a while to bind ``:8000`` would let the "
            "background probe loop drive the agent to STUCK and jump the chrome to the recovery page right "
            "after the user lands on the workspace."
        ),
    )
    workspace_ready_timeout_seconds: float = Field(
        default=WORKSPACE_READY_TIMEOUT_SECONDS,
        frozen=True,
        description=(
            "Maximum time to wait for the new agent's system_interface to return HTTP 200, and then for the "
            "workspace's status to say what became of its initial data. Defaults to the shared cold-boot "
            "budget (``WORKSPACE_READY_TIMEOUT_SECONDS``); see that constant for how it is sized. A workspace "
            "whose status has not answered by then fails the create."
        ),
    )
    workspace_ready_poll_interval_seconds: float = Field(
        default=0.5,
        frozen=True,
        description="Sleep between probe attempts when the system_interface is not yet ready.",
    )
    workspace_ready_probe_timeout_seconds: float = Field(
        default=2.0,
        frozen=True,
        description="Per-request timeout for the readiness probe HTTP GET.",
    )
    backup_setup_retry_budget_seconds: float = Field(
        default=300.0,
        frozen=True,
        description=(
            "Total wall-clock budget for retrying, on a detached thread, the backup setup of a new workspace on a "
            "template from before workspaces set up their own. Never blocks the create call."
        ),
    )
    backup_setup_retry_wait_seconds: float = Field(
        default=10.0,
        frozen=True,
        description="Wait between those backup-setup retry attempts.",
    )
    on_create_attempts_changed: Callable[[], None] | None = Field(
        default=None,
        frozen=True,
        description=(
            "Fired whenever the set of visible create attempt rows changes (a create attempt starts, reaches a "
            "terminal state, or is forgotten). Wired to the backend resolver's notify_change so the "
            "chrome SSE rebuilds the workspace-list payload without waiting for a discovery tick."
        ),
    )
    app_installer: Callable[[AgentId, AppSource], AppInstallOutcome] | None = Field(
        default=None,
        frozen=True,
        description=(
            "Installs a create attempt's app into its new workspace once the workspace is ready, hands it to "
            "the workspace's first chat, and answers what both came to; it never raises for a failed install. "
            "None reports every such install as failed, which is only appropriate for tests that create no "
            "workspace with an app."
        ),
    )
    mngr_binary: str = Field(
        default=MNGR_BINARY,
        frozen=True,
        description=(
            "mngr binary the implicit-discard cleanup subprocesses invoke (listing / destroying a "
            "dead same-name create attempt's leftover host). Tests point this at a fake executable."
        ),
    )

    # In-flight create attempt state is keyed by ``str(CreateAttemptId)`` because the
    # canonical ``AgentId`` doesn't exist until ``mngr create`` returns.
    # Once it does, the corresponding ``CreateAttemptId`` row in
    # ``_canonical_agent_ids`` gets populated and ``AgentCreateAttemptInfo``
    # snapshots include the new ``agent_id`` field.
    _statuses: dict[str, AgentCreateAttemptStatus] = PrivateAttr(default_factory=dict)
    _canonical_agent_ids: dict[str, AgentId] = PrivateAttr(default_factory=dict)
    _redirect_urls: dict[str, str] = PrivateAttr(default_factory=dict)
    _errors: dict[str, str] = PrivateAttr(default_factory=dict)
    _error_kinds: dict[str, CreateAttemptErrorKind] = PrivateAttr(default_factory=dict)
    _quota_refusals: dict[str, CreateAttemptQuotaRefusal] = PrivateAttr(default_factory=dict)
    _provider_remediations: dict[str, str] = PrivateAttr(default_factory=dict)
    _launch_modes: dict[str, LaunchMode] = PrivateAttr(default_factory=dict)
    _host_names: dict[str, str] = PrivateAttr(default_factory=dict)
    # Provider instance each create attempt targets (the scope of host-name
    # uniqueness), so in-flight duplicate-name checks match mngr's own
    # per-provider conflict semantics. Empty string when the instance could
    # not be resolved (the create will fail downstream with its own error).
    _provider_instance_names: dict[str, str] = PrivateAttr(default_factory=dict)
    # The owning account's user id per create attempt (empty for a private
    # workspace), so a signout can wait for a create that will associate with it.
    _account_ids: dict[str, str] = PrivateAttr(default_factory=dict)
    _log_sinks: dict[str, CreateAttemptLogSink] = PrivateAttr(default_factory=dict)
    _progress_trackers: dict[str, OperationProgressTracker] = PrivateAttr(default_factory=dict)
    _app_install_outcomes: dict[str, AppInstallOutcome] = PrivateAttr(default_factory=dict)
    _progress_history: ProgressHistoryStore = PrivateAttr()
    _threads: list[threading.Thread] = PrivateAttr(default_factory=list)
    _lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)

    def model_post_init(self, __context: object) -> None:
        self._progress_history = make_progress_history_store(self.paths.data_dir)

    def start_create_attempt(
        self,
        repo_source: str,
        host_name: str = "",
        display_name: str = "",
        branch: str = "",
        launch_mode: LaunchMode = LaunchMode.DOCKER,
        account_email: str = "",
        branch_or_tag: str = "",
        region: str = "",
        cloud_account: str = "",
        instance_type: str = "",
        machine_size: MachineSizeSelection | None = None,
        modal_sandbox_timeout_seconds: int | None = None,
        on_created: Callable[[AgentId, HostId], None] | None = None,
        backup_request: BackupSetupRequest | None = None,
        color: str | None = None,
        docker_runtime: DockerRuntime = DockerRuntime.RUNC,
        original_minds_version: str = "",
        account_id: str = "",
        is_machine_on_doorway: bool = False,
        initial_data: WorkspaceInitialData | None = None,
        write_record: Callable[[AgentId, HostId], None] | None = None,
        app_source: AppSource | None = None,
    ) -> CreateAttemptId:
        """Start creating an agent from a git URL or local path in a background thread.

        Raises ``WorkspaceNameInUseError`` when a live (non-terminal) create attempt
        on the same provider instance already holds the requested name --
        mngr's own conflict pre-flight cannot see a create that has not yet
        reserved its host name, so two concurrent Imbue Studio create attempts would
        otherwise race.

        ``account_id`` is the owning account's user id (empty for a private
        workspace); it is persisted only into the local pending-create-attempt
        record so the startup reconcile can restore the workspace<->account
        association after a crash mid-create.

        No AI credentials are chosen or injected at create time: the
        workspace boots unauthenticated and its in-UI sign-in modal is the
        sole auth surface (subscription setup-token, Imbue LiteLLM key, or
        raw API key -- all written into the shared Claude settings env).
        ``account_email`` is recorded only into the pending-create-attempt
        record (the attempt's account, as the create-attempt rows show it);
        the imbue_cloud account instance is named from ``account_id``.

        ``docker_runtime`` selects the container runtime for
        ``LaunchMode.DOCKER`` (runc vs gVisor's runsc); it is ignored by every
        other launch mode, which pin their own runtime.

        ``app_source`` names an app to install into the workspace once it is
        ready, as a step of its own before ``DONE``. The workspace is created
        from ``repo_source`` exactly as without one, and an install that fails
        does not fail the create: its result rides the attempt's info.

        For ``LaunchMode.IMBUE_CLOUD``, the agent runs on a leased pool host
        via the ``imbue_cloud_<user id>`` provider; the plugin's
        ``ImbueCloudProvider.create_host`` runs the lease + SSH bootstrap
        and the rest of mngr's create pipeline adopts the pool host's
        pre-baked agent under the requested name. The plugin owns the
        SuperTokens session, so Imbue Studio only needs to know which account to
        ask for.

        ``initial_data`` is what the new workspace is handed (see
        ``workspace_initial_data``): it rides ``mngr create`` as an upload, the
        workspace's boot applies it, and the create is DONE only once the
        workspace's status says so. A status that says the workspace failed to
        apply it, or found none, fails the create, and so does a workspace
        whose status does not answer in the readiness window. A workspace on a
        template from before the initial data ignores the document; this app
        then removes the document from the machine before the create is DONE,
        and writes what such a workspace needs by its own commands once it is.

        ``write_record`` is called with the canonical ``AgentId`` and
        ``HostId`` once the workspace has confirmed, and before the create's
        last step and DONE: it writes the workspace's record, which the
        connector needs before it issues the workspace's backup storage. The
        last step supplies that storage to a workspace that awaits it (see
        ``backup_storage_supply``), and never fails the create. It is called
        as well before the create fails for a workspace that did not confirm:
        the machine is made by then, and what the attempt leaves is a
        workspace like any other.

        When ``on_created`` is provided, it is called with the same ids
        immediately after the status flips to ``DONE``. Both ids are parsed
        from the inner ``mngr create``'s JSONL ``"event": "created"`` line, not
        pre-generated; for imbue_cloud agents they are the leased pool
        host's pre-baked ids.

        Returns a ``CreateAttemptId`` immediately for tracking the in-flight
        create attempt. Use ``get_create_attempt_info()`` to poll status (and read
        ``info.agent_id`` once it's populated) or ``get_log_sink()`` to
        stream create attempt logs. The minds-internal ``CreateAttemptId`` and the
        canonical ``AgentId`` are different namespaces by design (different
        ``RandomId`` prefixes) so they can never accidentally be swapped.
        """
        # The replayable buffer retains the last lines put into it so re-entry
        # into the creating page replays history and a FAILED pending-create-attempt
        # record can snapshot the create attempt log's tail.
        log_sink = CreateAttemptLogSink()
        # ``host_name`` falls back to a repo-derived name when blank so the
        # API path (``POST /api/v1/workspaces``) doesn't need to compute it
        # itself. The form path already requires the field. ``HostName(...)`` is
        # invoked downstream in ``_create_agent_background`` so any invalid
        # input fails inside the background thread with an error_message
        # rather than crashing this synchronous entry point.
        effective_name = host_name.strip() if host_name.strip() else extract_repo_name(repo_source)
        # The arbitrary human-readable display name. Falls back to the host-name
        # slug when the caller did not supply a separate display name (e.g. an
        # auto-generated ``workspace-N``).
        effective_display_name = display_name.strip() if display_name.strip() else effective_name
        effective_branch = branch.strip()

        create_attempt_id = CreateAttemptId()

        # Resolve the provider instance this create targets so the in-flight
        # duplicate-name guard scopes exactly like mngr's own per-provider
        # host-name conflict check.
        try:
            provider_instance_name = provider_instance_name_for_launch(
                launch_mode,
                imbue_cloud_user_id=account_id or None,
                cloud_account=cloud_account or None,
            )
        except MngrCommandError as e:
            # Missing account/region context is rejected by the create routes
            # before reaching here; if a caller slips through anyway, the
            # background create fails with the same error, so only the
            # in-flight name guard is skipped.
            logger.debug("Could not resolve a provider instance for create attempt {}: {}", create_attempt_id, e)
            provider_instance_name = ""

        progress_tracker = self._new_create_progress_tracker(
            launch_mode, is_branch_checked_out=bool(effective_branch), is_app_installed=app_source is not None
        )
        with self._lock:
            # Check-and-register under one lock hold so two concurrent
            # same-name creates cannot both pass the guard.
            if provider_instance_name and effective_name.casefold() in self._live_in_flight_names_locked(
                provider_instance_name
            ):
                raise WorkspaceNameInUseError(
                    f"A workspace named '{effective_name}' is already being created. "
                    "Wait for that create attempt to finish or pick a different name."
                )
            self._statuses[str(create_attempt_id)] = AgentCreateAttemptStatus.INITIALIZING
            self._launch_modes[str(create_attempt_id)] = launch_mode
            self._host_names[str(create_attempt_id)] = effective_name
            self._provider_instance_names[str(create_attempt_id)] = provider_instance_name
            self._account_ids[str(create_attempt_id)] = account_id
            self._log_sinks[str(create_attempt_id)] = log_sink
            self._progress_trackers[str(create_attempt_id)] = progress_tracker

        # Persist the pending-create-attempt record BEFORE spawning anything: from
        # here on, a crash or quit can no longer orphan the create silently.
        self._write_pending_create_attempt_record(
            create_attempt_id=create_attempt_id,
            provider_instance_name=provider_instance_name,
            repo_source=repo_source,
            host_name=effective_name,
            display_name=effective_display_name,
            branch=effective_branch,
            launch_mode=launch_mode,
            account_id=account_id,
            account_email=account_email,
            branch_or_tag=branch_or_tag,
            region=region,
            cloud_account=cloud_account,
            instance_type=instance_type,
            machine_size=machine_size,
            color=color,
            docker_runtime=docker_runtime,
            original_minds_version=original_minds_version,
            backup_request=backup_request,
            app_source=app_source,
        )

        thread = threading.Thread(
            target=self._create_agent_background,
            args=(
                create_attempt_id,
                repo_source,
                effective_name,
                effective_display_name,
                effective_branch,
                log_sink,
                launch_mode,
                branch_or_tag,
                region,
                cloud_account,
                instance_type,
                machine_size,
                modal_sandbox_timeout_seconds,
                on_created,
                backup_request,
                color,
                docker_runtime,
                original_minds_version,
                account_id,
                is_machine_on_doorway,
                initial_data,
                write_record,
                app_source,
            ),
            daemon=True,
            name="agent-creator-{}".format(create_attempt_id),
        )
        thread.start()
        with self._lock:
            self._threads.append(thread)
        self._notify_create_attempts_changed()
        return create_attempt_id

    def wait_for_all(self, timeout: float = 10.0) -> None:
        """Wait for all background create attempt threads to finish."""
        with self._lock:
            threads = list(self._threads)
        for t in threads:
            t.join(timeout=timeout)

    def _live_in_flight_names_locked(self, provider_instance_name: str | None) -> set[str]:
        """Casefolded host names of live (non-terminal) create attempts. Must hold ``self._lock``.

        ``provider_instance_name`` scopes the result to one provider instance
        (matching mngr's per-provider host-name uniqueness); ``None`` returns
        every live create attempt's name (the cross-provider set the ``workspace-N``
        auto-namer avoids). Terminal (DONE / FAILED) create attempts do not reserve
        their names: a finished workspace is visible to discovery-based checks
        and a dead create attempt's name is free to reuse.
        """
        names: set[str] = set()
        for cid_str, status in self._statuses.items():
            if status in (AgentCreateAttemptStatus.DONE, AgentCreateAttemptStatus.FAILED):
                continue
            if provider_instance_name is not None and self._provider_instance_names.get(cid_str) != (
                provider_instance_name
            ):
                continue
            name = self._host_names.get(cid_str)
            if name:
                names.add(name.casefold())
        return names

    def live_in_flight_host_names(self, provider_instance_name: str | None = None) -> set[str]:
        """Casefolded host names held by live (non-terminal) create attempts.

        Scoped to ``provider_instance_name`` when given (the create form's
        availability check), or across all providers when ``None`` (the
        ``workspace-N`` auto-namer). Thread-safe.
        """
        with self._lock:
            return self._live_in_flight_names_locked(provider_instance_name)

    def live_in_flight_provider_instance_names(self) -> set[str]:
        """Provider instance names that a live (non-terminal) create attempt targets.

        A connection or an account whose provider is in this set must keep its
        block: the create's later ``mngr`` calls fail on an unknown provider,
        leaving the VM in the user's cloud with no record and no block.
        """
        with self._lock:
            return self._live_in_flight_values_locked(self._provider_instance_names)

    def live_in_flight_account_ids(self) -> set[str]:
        """User ids of the accounts that live (non-terminal) create attempts will associate their workspace with.

        A create on a device provider (docker, lima, a this-device-only
        connection) keeps its block through a signout, but the association it
        performs at the end needs the account still signed in.
        """
        with self._lock:
            return self._live_in_flight_values_locked(self._account_ids)

    def _live_in_flight_values_locked(self, value_by_create_attempt_id: dict[str, str]) -> set[str]:
        """The non-empty values the dict holds for live (non-terminal) create attempts. Must hold ``self._lock``."""
        return {
            value_by_create_attempt_id[cid_str]
            for cid_str, status in self._statuses.items()
            if status not in (AgentCreateAttemptStatus.DONE, AgentCreateAttemptStatus.FAILED)
            and value_by_create_attempt_id.get(cid_str)
        }

    def live_in_flight_create_attempt_ids(self) -> set[str]:
        """CreateAttempt ids (as strings) of live (non-terminal) create attempts.

        The startup reconcile consults this so a labeled half-built host whose
        create is running in THIS process is never mistaken for an orphan.
        """
        with self._lock:
            return {
                cid_str
                for cid_str, status in self._statuses.items()
                if status not in (AgentCreateAttemptStatus.DONE, AgentCreateAttemptStatus.FAILED)
            }

    def _write_pending_create_attempt_record(
        self,
        create_attempt_id: CreateAttemptId,
        provider_instance_name: str,
        repo_source: str,
        host_name: str,
        display_name: str,
        branch: str,
        launch_mode: LaunchMode,
        account_id: str,
        account_email: str,
        branch_or_tag: str,
        region: str,
        cloud_account: str,
        instance_type: str,
        machine_size: MachineSizeSelection | None,
        color: str | None,
        docker_runtime: DockerRuntime,
        original_minds_version: str,
        backup_request: BackupSetupRequest | None,
        app_source: AppSource | None,
    ) -> None:
        """Write the IN_FLIGHT pending-create-attempt record, downgrading store errors to warnings.

        The record is the crash-safety net, not a precondition: a disk hiccup
        must not fail an otherwise-valid create, so a write failure only costs
        that net for this one create attempt.
        """
        if self.pending_create_attempt_store is None:
            return
        now = datetime.now(timezone.utc)
        record = PendingCreateAttemptRecord(
            create_attempt_id=str(create_attempt_id),
            state=PendingCreateAttemptState.IN_FLIGHT,
            provider_instance_name=provider_instance_name,
            created_at=now,
            updated_at=now,
            request=PendingCreateAttemptRequest(
                repo_source=repo_source,
                host_name=host_name,
                display_name=display_name,
                branch=branch,
                launch_mode=launch_mode,
                account_id=account_id,
                account_email=account_email,
                branch_or_tag=branch_or_tag,
                region=region,
                cloud_account=cloud_account,
                instance_type=instance_type,
                cpu_count=machine_size.cpu_count if machine_size is not None else None,
                memory_gb=machine_size.memory_gb if machine_size is not None else None,
                disk_gb=machine_size.disk_gb if machine_size is not None else None,
                color=color,
                docker_runtime=docker_runtime,
                original_minds_version=original_minds_version,
                backup_provider=(
                    backup_request.backup_provider if backup_request is not None else BackupProvider.CONFIGURE_LATER
                ),
                backup_api_key_env=(backup_request.api_key_env_text if backup_request is not None else ""),
                app_git_url=app_source.git_url if app_source is not None else "",
                app_branch=app_source.branch if app_source is not None else "",
            ),
        )
        try:
            self.pending_create_attempt_store.write_record(record)
        except PendingCreateAttemptStoreError as e:
            logger.warning("Could not write the pending-create-attempt record for {}: {}", create_attempt_id, e)

    def _mark_pending_create_attempt_done(
        self, create_attempt_id_str: str, agent_id_str: str, host_id_str: str
    ) -> None:
        """Flip the pending record to DONE, downgrading store errors to warnings.

        Same policy as the initial record write: the record is the crash-safety
        net, not a precondition, so a disk hiccup here must not fail (or hang)
        a create whose ``mngr create`` already succeeded.
        """
        if self.pending_create_attempt_store is None:
            return
        try:
            self.pending_create_attempt_store.mark_done(create_attempt_id_str, agent_id_str, host_id_str)
        except PendingCreateAttemptStoreError as e:
            logger.warning(
                "Could not mark the pending-create-attempt record DONE for {}: {}", create_attempt_id_str, e
            )

    def _mark_pending_create_attempt_failed(
        self,
        create_attempt_id_str: str,
        error: str,
        error_kind: str | None,
        log_tail: tuple[str, ...],
        quota_refusal: CreateAttemptQuotaRefusal | None,
        provider_remediation: str | None,
    ) -> None:
        """Flip the pending record to FAILED, downgrading store errors to warnings.

        The caller sets the in-memory FAILED status right after this returns;
        losing the durable failure snapshot only costs the failed row across
        restarts.
        """
        if self.pending_create_attempt_store is None:
            return
        try:
            self.pending_create_attempt_store.mark_failed(
                create_attempt_id_str,
                error=error,
                error_kind=error_kind,
                log_tail=log_tail,
                quota_refusal=quota_refusal,
                provider_remediation=provider_remediation,
            )
        except PendingCreateAttemptStoreError as e:
            logger.warning(
                "Could not mark the pending-create-attempt record FAILED for {}: {}", create_attempt_id_str, e
            )

    def get_create_attempt_info(self, create_attempt_id: CreateAttemptId) -> AgentCreateAttemptInfo | None:
        """Get the current create attempt status for an in-flight create attempt, or None if not tracked.

        ``info.agent_id`` is ``None`` until the inner ``mngr create``
        returns and emits its JSONL ``"event": "created"`` line, after
        which it's populated with the canonical mngr id. ``info.redirect_url``
        is populated atomically with ``DONE``, so the UI doesn't need to
        wait for ``agent_id`` to know where to redirect.
        """
        cid_str = str(create_attempt_id)
        with self._lock:
            if cid_str not in self._statuses:
                return None
            return self._build_create_attempt_info_locked(cid_str)

    def _build_create_attempt_info_locked(self, cid_str: str) -> AgentCreateAttemptInfo:
        """Assemble the info snapshot for a tracked create attempt. Must hold ``self._lock``."""
        return AgentCreateAttemptInfo(
            create_attempt_id=CreateAttemptId(cid_str),
            agent_id=self._canonical_agent_ids.get(cid_str),
            status=self._statuses[cid_str],
            launch_mode=self._launch_modes.get(cid_str, LaunchMode.DOCKER),
            host_name=self._host_names.get(cid_str, ""),
            provider_instance_name=self._provider_instance_names.get(cid_str, ""),
            redirect_url=self._redirect_urls.get(cid_str),
            error=self._errors.get(cid_str),
            error_kind=self._error_kinds.get(cid_str),
            quota_refusal=self._quota_refusals.get(cid_str),
            provider_remediation=self._provider_remediations.get(cid_str),
            progress=tracker.snapshot() if (tracker := self._progress_trackers.get(cid_str)) is not None else None,
            app_install=self._app_install_outcomes.get(cid_str),
        )

    def list_create_attempt_infos(self) -> list[AgentCreateAttemptInfo]:
        """Snapshot every tracked create attempt (live and terminal), for the create-attempt-rows derivation."""
        with self._lock:
            return [self._build_create_attempt_info_locked(cid_str) for cid_str in self._statuses]

    def forget_create_attempt(self, create_attempt_id: CreateAttemptId) -> bool:
        """Drop a TERMINAL create attempt from the in-memory registry (a dismissed row). Returns whether it was dropped.

        Live create attempts are never forgotten -- their background thread still
        publishes into these maps. A dismissed failed row also deletes its
        pending record (the caller's job); this only clears the in-memory twin
        so the row does not linger until the next app restart.
        """
        cid_str = str(create_attempt_id)
        with self._lock:
            status = self._statuses.get(cid_str)
            if status not in (AgentCreateAttemptStatus.DONE, AgentCreateAttemptStatus.FAILED):
                return False
            for tracked in (
                self._statuses,
                self._canonical_agent_ids,
                self._redirect_urls,
                self._errors,
                self._error_kinds,
                self._quota_refusals,
                self._provider_remediations,
                self._launch_modes,
                self._host_names,
                self._provider_instance_names,
                self._account_ids,
                self._log_sinks,
                self._progress_trackers,
                self._app_install_outcomes,
            ):
                tracked.pop(cid_str, None)
        self._notify_create_attempts_changed()
        return True

    def _notify_create_attempts_changed(self) -> None:
        if self.on_create_attempts_changed is not None:
            self.on_create_attempts_changed()

    def _new_create_progress_tracker(
        self, launch_mode: LaunchMode, *, is_branch_checked_out: bool, is_app_installed: bool
    ) -> OperationProgressTracker:
        """A tracker weighted by what creates on ``launch_mode`` have taken here, with the desktop's own steps planned."""
        tracker = self._progress_history.expected_durations(create_scope(launch_mode)).new_tracker()
        planned = [
            _CLONE_STEP,
            *([_CHECKOUT_STEP] if is_branch_checked_out else []),
            _MNGR_CREATE_STEP,
            _READY_STEP,
            *([_APP_INSTALL_STEP] if is_app_installed else []),
        ]
        tracker.announce_plan(
            [ProgressStep(step_id=step_id, label=_DESKTOP_STEP_LABELS[step_id]) for step_id in planned], None
        )
        return tracker

    def _record_progress_durations(self, launch_mode: LaunchMode, tracker: OperationProgressTracker) -> None:
        self._progress_history.record(
            create_scope(launch_mode), tracker.drain_durations(), tracker.drain_skipped_step_ids()
        )

    def get_log_sink(self, create_attempt_id: CreateAttemptId) -> CreateAttemptLogSink | None:
        """Get the replayable log sink for a tracked create attempt, or None if not tracked."""
        with self._lock:
            return self._log_sinks.get(str(create_attempt_id))

    def _create_agent_background(
        self,
        create_attempt_id: CreateAttemptId,
        repo_source: str,
        host_name: str,
        display_name: str,
        branch: str,
        log_sink: CreateAttemptLogSink,
        launch_mode: LaunchMode,
        branch_or_tag: str = "",
        region: str = "",
        cloud_account: str = "",
        instance_type: str = "",
        machine_size: MachineSizeSelection | None = None,
        modal_sandbox_timeout_seconds: int | None = None,
        on_created: Callable[[AgentId, HostId], None] | None = None,
        backup_request: BackupSetupRequest | None = None,
        color: str | None = None,
        docker_runtime: DockerRuntime = DockerRuntime.RUNC,
        original_minds_version: str = "",
        account_id: str = "",
        is_machine_on_doorway: bool = False,
        initial_data: WorkspaceInitialData | None = None,
        write_record: Callable[[AgentId, HostId], None] | None = None,
        app_source: AppSource | None = None,
    ) -> None:
        """Background thread that resolves the repo source and creates an mngr agent.

        No Anthropic credentials are minted or injected here: the workspace
        boots unauthenticated and the in-workspace sign-in modal writes the
        credentials into the shared Claude settings env after first boot.

        For ``LaunchMode.IMBUE_CLOUD``, the plugin's provider backend
        handles the lease + SSH bootstrap inside ``create_host``; the
        canonical agent id is parsed from ``mngr create``'s JSONL
        ``"event": "created"`` line (no follow-up ``mngr list`` lookup --
        which used to fail when the SSH provider had stale dynamic_hosts
        entries).
        """
        cid_str = str(create_attempt_id)
        # Bootstrap events stamped before this are an earlier boot's (see the ready wait's follow).
        create_started_at = datetime.now(timezone.utc)
        emit_log = make_log_callback(log_sink)
        with self._lock:
            tracker = self._progress_trackers[cid_str]
        workspace_dir: Path | None = None
        # Bound the moment the scratch root is created, NOT alongside
        # workspace_dir: in the worktree branch the clone and the rsync over it
        # both happen before workspace_dir is assigned, so a failure in between
        # would leak a full clone that nothing else will ever reclaim (the old
        # shared path was reclaimed by the next create for that repo).
        scratch_clone_root: Path | None = None
        try:
            with log_span(
                "Creating agent for create attempt {} from {} (mode: {})",
                create_attempt_id,
                _redact_url_credentials(repo_source),
                launch_mode,
            ):
                # Resolve / clone the repo locally for *every* launch mode so
                # ``mngr create``'s cwd is a checkout of the template repo
                # (which has the ``[create_templates.<mode>]`` blocks). For
                # IMBUE_CLOUD this clone is "wasted" in the sense that the
                # leased pool host has its own pre-baked checkout, but it's
                # what gives the local mngr a place to read the per-mode
                # template + agent_types from -- the alternative was Imbue Studio
                # inlining all those flags as command-line args, which let
                # the imbue_cloud command-construction drift from the other
                # modes' (and was hard to keep in sync with the bake's view
                # of the same config).
                # Worker thread takes over from the initial ``INITIALIZING``
                # status that ``start_create_attempt`` set; cloning is the first
                # real action. The caption rendered for this status is
                # launch-mode-aware via ``_STATUS_TEXT_IMBUE_CLOUD``.
                with self._lock:
                    self._statuses[cid_str] = AgentCreateAttemptStatus.CLONING_REPO
                tracker.start_step(_CLONE_STEP, _DESKTOP_STEP_LABELS[_CLONE_STEP], None, None)

                if _is_local_path(repo_source):
                    resolved_path = Path(os.path.expanduser(repo_source)).resolve()
                    if not resolved_path.is_dir():
                        raise LocalRepoPathMissingError("Local path does not exist: {}".format(resolved_path))

                    if _is_git_worktree(resolved_path):
                        # Worktrees have a .git file pointing to the parent repo's
                        # .git/worktrees/ dir, which breaks when copied into Docker.
                        # Clone locally to get a standalone repo.
                        #
                        # Full clone (no --depth=1): a shallow clone only pulls
                        # the default branch (e.g. main) and not the user's
                        # target branch (e.g. pilot), so the subsequent
                        # `git checkout <branch>` fails with `pathspec did not
                        # match`. mngr's downstream mirror push into the agent
                        # container's bare receiver also rejects shallow source
                        # packs with "shallow update not allowed". Cloning
                        # deeply avoids both. Local file:// clones are cheap.
                        log_sink.put("[Imbue Studio] Cloning local worktree: {}".format(resolved_path))
                        repo_name = extract_repo_name(repo_source)
                        scratch_clone_root = make_scratch_clone_root(repo_name)
                        clone_target = scratch_clone_root / repo_name
                        file_url = GitUrl("file://{}".format(resolved_path))
                        # Pass the branch through (like the remote-URL case
                        # below) so that when one is requested the clone takes
                        # the fetch-into-FETCH_HEAD path that the subsequent
                        # ``checkout_branch`` depends on. With no branch, the
                        # plain ``git clone`` lands on the worktree's own branch
                        # and ``checkout_branch`` is skipped.
                        clone_git_repo(
                            file_url,
                            clone_target,
                            on_output=emit_log,
                            branch=GitBranch(branch) if branch else None,
                            parent_cg=self.root_concurrency_group,
                        )
                        # Rsync the worktree's working directory over so that
                        # uncommitted changes are included in the Docker build context.
                        _rsync_worktree_over_clone(
                            resolved_path,
                            clone_target,
                            on_output=emit_log,
                            parent_cg=self.root_concurrency_group,
                        )
                        workspace_dir = clone_target
                        is_workspace_dir_scratch_clone = True
                    else:
                        workspace_dir = resolved_path
                        is_workspace_dir_scratch_clone = False
                        log_sink.put("[Imbue Studio] Using local directory: {}".format(workspace_dir))
                else:
                    repo_name = extract_repo_name(repo_source)
                    scratch_clone_root = make_scratch_clone_root(repo_name)
                    clone_target = scratch_clone_root / repo_name
                    if not self._copy_clone_from_template_cache(repo_source, branch, clone_target, log_sink):
                        log_sink.put("[Imbue Studio] Cloning {}...".format(_redact_url_credentials(repo_source)))
                        # Clone only the requested branch (non-shallow) when one is
                        # given: cheaper than a full clone, yet keeps the complete
                        # ancestry that the downstream mirror-push into the agent
                        # container requires (a shallow clone would be rejected with
                        # "shallow update not allowed"). Every launch mode reaches
                        # mngr create's git-mirror push (a cloned-repo source + a
                        # new host always resolves to TransferMode.GIT_MIRROR), so a
                        # shallow clone is never safe here regardless of mode. The
                        # checkout below is then a no-op for this path, but still
                        # does the work when the source is a pre-existing local
                        # directory.
                        clone_git_repo(
                            GitUrl(repo_source),
                            clone_target,
                            on_output=emit_log,
                            branch=GitBranch(branch) if branch else None,
                            parent_cg=self.root_concurrency_group,
                        )
                    workspace_dir = clone_target
                    is_workspace_dir_scratch_clone = True

                if branch:
                    with self._lock:
                        self._statuses[cid_str] = AgentCreateAttemptStatus.CHECKING_OUT_BRANCH
                    tracker.start_step(_CHECKOUT_STEP, _DESKTOP_STEP_LABELS[_CHECKOUT_STEP], None, None)
                    log_sink.put("[Imbue Studio] Checking out branch '{}'...".format(branch))
                    # Scratch clones were just fetched into, so FETCH_HEAD is the
                    # requested ref; a plain local directory has no such fetch, and
                    # is the user's own checkout whose branch tip must not be reset.
                    if is_workspace_dir_scratch_clone:
                        checkout_branch(
                            workspace_dir,
                            GitBranch(branch),
                            on_output=emit_log,
                            parent_cg=self.root_concurrency_group,
                        )
                    else:
                        checkout_existing_branch(
                            workspace_dir,
                            GitBranch(branch),
                            on_output=emit_log,
                            parent_cg=self.root_concurrency_group,
                        )

                with self._lock:
                    self._statuses[cid_str] = AgentCreateAttemptStatus.CREATING_WORKSPACE
                tracker.start_step(_MNGR_CREATE_STEP, _DESKTOP_STEP_LABELS[_MNGR_CREATE_STEP], None, None)
                mngr_progress = BracketedCommandEventSink(
                    tracker=tracker,
                    parent_id=str(_MNGR_CREATE_STEP),
                    opening_step=_MNGR_STARTING_STEP,
                    closing_step=_MNGR_FINISHING_STEP,
                )
                mngr_progress.start()

                # Pre-create the shared latchkey gateway password and a
                # per-host permissions-override JWT before invoking
                # ``mngr create``. The JWT references an *opaque*
                # UUID-named permissions handle that we materialize
                # here with a deny-all baseline; after ``mngr create``
                # returns the canonical host id, ``finalize_host_permissions``
                # replaces that handle with a symlink to the canonical
                # ``permissions_path_for_host`` location. The env vars are
                # injected into the ``mngr create`` env so they are present
                # from the start, avoiding any post-create re-provisioning
                # step. Every launch mode is ``is_tunneled=True`` since the
                # only on-host launch mode (DEV) was removed -- all remaining
                # modes reach a gateway ``LatchkeyDiscoveryHandler`` wires up
                # post-discovery (the desktop gateway reverse-tunneled in, or
                # the VPS-resident gateway on the container's outer host).
                #
                # ``prepare_agent_latchkey`` raises on infrastructure
                # failures (latchkey CLI broken, on-disk write failed,
                # etc.). Imbue Studio tolerates those by falling back to an
                # empty setup so the agent still comes up -- it just
                # won't authenticate to a password-protected gateway and
                # won't have its own permissions file. The user can
                # recover by fixing the latchkey installation and
                # re-creating the agent.
                latchkey_setup = self._prepare_latchkey_or_warn(log_sink, launch_mode)

                # No prepare step here: a connection's cloud scaffolding (AWS
                # security group + state bucket, GCP/Azure equivalents) is
                # created once when the connection is *added*
                # (``_handle_create_cloud_account``), against the connection's pinned
                # placement -- the same region every workspace on it uses. The
                # other modes (docker / lima / vultr / imbue_cloud / modal) need
                # no pre-created scaffolding at all.

                parsed_host = HostName(host_name)
                log_sink.put(
                    "[Imbue Studio] Creating workspace '{}' (mode: {})...".format(host_name, launch_mode.value)
                )

                # A dead (interrupted / failed) earlier create attempt holding this
                # same name on this provider is implicitly discarded before the
                # new create runs: destroy its leftover half-built host (when
                # one exists) and delete its record -- clean up, then try
                # making it again. Provider-scoped: a dead row with the same
                # name on ANOTHER provider neither blocks nor gets destroyed.
                with self._lock:
                    provider_instance_name = self._provider_instance_names.get(cid_str, "")
                self._discard_dead_create_attempts_holding_name(
                    current_create_attempt_id_str=cid_str,
                    provider_instance_name=provider_instance_name,
                    host_name=host_name,
                    log_sink=log_sink,
                )

                # Returns None (build in-VM) for any non-default create, an unpublished
                # version, or a download that stalled or ran out the wait; raises a retryable
                # error only when a published image failed to fetch or verify.
                prebaked_lima_image_raw_path: Path | None = None
                if self.lima_image_gate is not None:
                    is_lima = launch_mode is LaunchMode.LIMA
                    if is_lima:
                        log_sink.put("[Imbue Studio] Checking for a pre-baked Lima image...")
                    prebaked_lima_image_raw_path = self.lima_image_gate.resolve_image_for_create(
                        is_lima_launch_mode=is_lima,
                        repo_url=repo_source or "",
                        branch_or_tag=branch_or_tag,
                        environ=os.environ,
                        wait_timeout_seconds=_PREBAKED_IMAGE_WAIT_TIMEOUT_SECONDS,
                        poll_interval_seconds=_PREBAKED_IMAGE_POLL_INTERVAL_SECONDS,
                        on_download_progress=_PrebakedImageProgressReporter(log_line=log_sink.put),
                        # Only a Lima create was ever going to use the image, so only it is owed
                        # an explanation for building the workspace the slow way instead.
                        on_fallback_to_in_vm=_PrebakedImageFallbackReporter(log_line=log_sink.put)
                        if is_lima
                        else None,
                    )
                    if prebaked_lima_image_raw_path is not None:
                        log_sink.put("[Imbue Studio] Using pre-baked Lima image (fast create).")

                # The document is on this computer only for as long as ``mngr create`` needs it to upload:
                # it can hold the credentials of the user's own backup storage.
                with tempfile.TemporaryDirectory(prefix=INITIAL_DATA_DIR_PREFIX) as initial_data_dir:
                    # ``fast_mode`` is the only knob that varies between the fast-
                    # path and slow-path attempts; bundle the rest of the per-
                    # create attempt inputs so each attempt takes just it.
                    attempt_params = _MngrCreateAttemptParams(
                        launch_mode=launch_mode,
                        workspace_dir=workspace_dir,
                        host_name=parsed_host,
                        display_name=display_name or str(parsed_host),
                        on_output=emit_log,
                        on_progress=mngr_progress,
                        on_created=mngr_progress.note_command_answered,
                        latchkey_env=latchkey_setup.env,
                        account_id=account_id or None,
                        repo_source=repo_source,
                        branch_or_tag=branch_or_tag,
                        region=region,
                        cloud_account=cloud_account or None,
                        instance_type=instance_type or None,
                        machine_size=machine_size,
                        modal_sandbox_timeout_seconds=modal_sandbox_timeout_seconds,
                        parent_cg=self.root_concurrency_group,
                        color=color,
                        docker_runtime=docker_runtime,
                        original_minds_version=original_minds_version or None,
                        original_branch=branch or None,
                        prebaked_lima_image_raw_path=prebaked_lima_image_raw_path,
                        is_machine_on_doorway=is_machine_on_doorway,
                        # The pending-create-attempt id rides on LIMA / DOCKER hosts as a
                        # ``create-attempt-id`` host label so the startup reconcile can
                        # re-attach an orphaned host to its record. Modal is excluded
                        # (sandboxes self-expire) and imbue_cloud pool hosts have
                        # their own reconcile.
                        create_attempt_id_label=(
                            str(create_attempt_id) if launch_mode in (LaunchMode.LIMA, LaunchMode.DOCKER) else None
                        ),
                        initial_data_path=(
                            write_initial_data_file(Path(initial_data_dir), initial_data)
                            if initial_data is not None
                            else None
                        ),
                    )

                    if launch_mode is LaunchMode.IMBUE_CLOUD:
                        canonical_id, canonical_host_id = self._create_imbue_cloud_with_fallback(
                            attempt_params, log_sink
                        )
                    else:
                        canonical_id, canonical_host_id = _attempt_mngr_create(None, attempt_params)

                # Record the canonical ids as soon as they exist: from here a
                # crash can no longer lose the workspace<->record association.
                # The DONE record is only deleted once discovery confirms the
                # workspace (see the resolver sweep in ``cli/run.py``).
                self._mark_pending_create_attempt_done(cid_str, str(canonical_id), str(canonical_host_id))

                # Publish the canonical agent id now, not at DONE: discovery can
                # see the workspace during the (for build-in-VM Lima, very long)
                # ready wait below, and the create-attempt row is only suppressed
                # once ``info.agent_id`` matches a discovered id -- without this,
                # the workspace row and the "Creating..." row show side by side.
                with self._lock:
                    self._canonical_agent_ids[cid_str] = canonical_id

                # Now that we know the canonical host id, point the
                # opaque permissions handle (which the JWT references)
                # at the canonical host-keyed permissions file. After
                # this, a grant can be written to
                # the canonical path and the gateway will see the
                # changes via the symlink. Keying by host (not agent)
                # matches the ``--host-env`` injection above: every
                # agent on the host shares the same gateway wiring and
                # the same permissions file.
                #
                # We downgrade ``LatchkeyStoreError`` here to a warning
                # rather than failing agent create attempt: the gateway still
                # has the deny-all baseline at the opaque path (the JWT
                # already points there), so the agent comes up working.
                # If the link is never established, the first permission
                # request the agent files is repaired on the fly by
                # ``recover_missing_host_permissions`` (see
                # ``_StreamedPermissionRequestHandler`` in ``cli/run.py``),
                # which swings the opaque handle to the canonical path so
                # later UI-driven grants take effect without a re-create.
                if self.latchkey is not None:
                    try:
                        finalize_host_permissions(
                            self.latchkey,
                            latchkey_setup.opaque_permissions_path,
                            canonical_host_id,
                        )
                    except LatchkeyStoreError as link_error:
                        logger.warning(
                            "Failed to link latchkey permissions handle for host {}: {}",
                            canonical_host_id,
                            link_error,
                        )
                        log_sink.put(
                            "[Imbue Studio] Warning: could not link latchkey permissions handle to "
                            f"canonical path for host {canonical_host_id}; this will be repaired "
                            f"automatically the first time the agent requests a permission. Reason: {link_error}"
                        )
                # Notified after the link, not before: the latchkey auto-register
                # retries an agent it deferred for a missing host permissions
                # file only on a resolver change, and this is the one that
                # follows the file landing.
                self._notify_create_attempts_changed()

                log_sink.put("[Imbue Studio] Agent created successfully.")

                # Wait for the agent's system_interface to actually answer 200
                # through the plugin before publishing the redirect. Without
                # this poll, the user gets dropped on a hard error page (404
                # /503) for the few seconds between ``mngr create`` returning
                # and the system_interface inside the agent finishing
                # startup. The workspace's status is asked next, in the same
                # window: the create is done only once it says the workspace
                # applied its initial data.
                with self._lock:
                    self._statuses[cid_str] = AgentCreateAttemptStatus.WAITING_FOR_READY
                tracker.start_step(_READY_STEP, _DESKTOP_STEP_LABELS[_READY_STEP], None, None)
                # A Lima create with no pre-baked image builds the workspace
                # inside the VM, which routinely outlives the standard window;
                # give it the build-in-VM window instead. While the wait runs,
                # a create attempt grace suppresses the health tracker's STUCK
                # takeover -- 503s from a still-provisioning workspace are
                # expected, and bouncing the user to the recovery page
                # mid-create is exactly the bug this prevents. The grace ends
                # when the wait returns (probe success, window expiry, or the
                # create attempt going terminal), so a genuinely wedged workspace
                # still reaches STUCK after its window.
                is_build_in_vm_lima = launch_mode is LaunchMode.LIMA and prebaked_lima_image_raw_path is None
                ready_timeout_seconds = (
                    _BUILD_IN_VM_LIMA_READY_TIMEOUT_SECONDS
                    if is_build_in_vm_lima
                    else self.workspace_ready_timeout_seconds
                )
                ready_deadline = time.monotonic() + ready_timeout_seconds
                self.system_interface_health_tracker.begin_probe_grace(
                    canonical_id, ProbeGracePurpose.CREATE_ATTEMPT, ready_deadline
                )
                try:
                    self._wait_for_workspace_ready(
                        canonical_id,
                        log_sink,
                        ready_timeout_seconds,
                        tracker,
                        host_id=canonical_host_id,
                        provider_instance_name=provider_instance_name,
                        create_started_at=create_started_at,
                    )
                    # The workspace applies its initial data during the boot the wait above watched, so its
                    # status says what became of it as soon as the workspace answers at all.
                    initial_data_outcome = self._confirm_initial_data(
                        canonical_id, log_sink, ready_deadline, ready_timeout_seconds
                    )
                except CreateNotConfirmedError:
                    # The machine is made and stays until its owner removes it, so it gets its record as
                    # any workspace does: one that is kept then belongs to its account, and its key is in
                    # its record.
                    # The create still ends as not confirmed, which is what tells the page that a workspace was
                    # made and offers to keep or to remove it.
                    _write_record_of_made_workspace(write_record, canonical_id, canonical_host_id)
                    raise
                finally:
                    self.system_interface_health_tracker.end_probe_grace(
                        canonical_id, ProbeGracePurpose.CREATE_ATTEMPT
                    )

                if initial_data_outcome is _InitialDataOutcome.FROM_BEFORE_INITIAL_DATA and initial_data is not None:
                    # CLEANUP: remove this branch with ``_finish_create_on_older_template``, at the release
                    # its own marker names. The document is removed inside the create, so that an app that
                    # quits once the create is done leaves none behind.
                    self._remove_ignored_initial_data(canonical_id, canonical_host_id, provider_instance_name)

                # The record comes before the create's last step: the connector issues backup storage only
                # for a workspace whose record exists, and a workspace on any provider but Imbue Cloud has
                # none until this writes it. A record that could not be written does not fail the create of
                # a workspace that is made and holds its settings.
                _write_record_of_made_workspace(write_record, canonical_id, canonical_host_id)
                if initial_data_outcome is _InitialDataOutcome.APPLIED:
                    self._supply_awaited_backup_storage(canonical_id, backup_request, log_sink)

                if app_source is not None:
                    with self._lock:
                        self._statuses[cid_str] = AgentCreateAttemptStatus.INSTALLING_APP
                    tracker.start_step(_APP_INSTALL_STEP, _DESKTOP_STEP_LABELS[_APP_INSTALL_STEP], None, None)
                    app_install = self._install_app(canonical_id, app_source, log_sink)
                    with self._lock:
                        self._app_install_outcomes[cid_str] = app_install

                # The redirect URL is *absolute* and points at the plugin's
                # bare origin. The SPA creating page does
                # ``window.location.href = data.redirect_url`` directly; a
                # relative ``/goto/...`` would navigate to the Imbue Studio origin
                # (port :8420) where ``/goto/`` is unrouted -- the user
                # would land on FastAPI's default ``{"detail":"Not Found"}``
                # response instead of being bridged into the agent
                # subdomain. The plugin owns ``/goto/<agent>/``.
                redirect_url = self._build_redirect_url(canonical_id)

                # Publish DONE + redirect_url atomically so the UI sees both
                # at once (the canonical agent id was already published when
                # ``mngr create`` returned, above). ``on_created`` runs after
                # publication: what it does (web access, the remembered region)
                # is not part of the create and must not hold the redirect back.
                tracker.complete_all()
                self._record_progress_durations(launch_mode, tracker)
                with self._lock:
                    self._statuses[cid_str] = AgentCreateAttemptStatus.DONE
                    self._redirect_urls[cid_str] = redirect_url
                self._notify_create_attempts_changed()

                if on_created is not None:
                    on_created(canonical_id, canonical_host_id)

                if initial_data_outcome is _InitialDataOutcome.FROM_BEFORE_INITIAL_DATA:
                    # CLEANUP: remove this branch, with ``_finish_create_on_older_template`` and everything
                    # only it reaches, once SECURITY_FLOOR_VERSION reaches the first template release in which
                    # a workspace applies its own initial data.
                    start_mngr_thread(
                        self.root_concurrency_group,
                        target=self._finish_create_on_older_template,
                        kwargs={"agent_id": canonical_id, "backup_request": backup_request},
                        name=f"older-template-create-{canonical_id}",
                        # What it does is not the create, so a failure must not poison the root CG; its
                        # failures reach the user through the notification feed and the log.
                        is_checked=False,
                    )

        except (
            GitCloneError,
            GitOperationError,
            MngrCommandError,
            ImbueCloudCliError,
            InternalMngrCredentialError,
            TemplateMngrPinError,
            CreateNotConfirmedError,
            ValueError,
            OSError,
        ) as e:
            if isinstance(e, MngrCommandError) and e.error_class in _ACCOUNT_REFUSAL_ERROR_CLASSES:
                # A refusal of the account (a guest, an unverified email) is a
                # correct outcome the creating page explains, not a fault to report.
                logger.info("Create attempt {} was refused for the account: {}", create_attempt_id, e)
            elif is_imbue_cloud_session_expired(e):
                # The account's session can no longer be refreshed: the creating
                # page asks for a fresh sign-in and retries, so this is not a
                # fault for error reporting either.
                logger.info("Create attempt {} needs the account to sign in again: {}", create_attempt_id, e)
            elif isinstance(e, CreatedWorkspaceTooNewError):
                # The template is ahead of this build, which the creating page explains: not a fault to report.
                logger.info("Create attempt {} made a workspace too new for this build: {}", create_attempt_id, e)
            elif isinstance(e, GitRefNotFoundError) and not is_default_workspace_template_url(repo_source):
                # The requested branch or tag does not exist on a remote that
                # answered: a mistake in the create's input, which the creating
                # page explains, not a fault for error reporting. The default
                # template repo is excluded: its ref is the release's pinned tag,
                # so a missing one there is a broken release and stays an error.
                logger.info(
                    "Failed create attempt {}: it named a branch or tag the repository does not have: {}",
                    create_attempt_id,
                    e,
                )
            elif isinstance(e, InternalMngrCredentialError) and not is_released_workspace_template_url(repo_source):
                # A template pinned to the private mngr repo with no credential to
                # fetch it: an operator's dev setup (a template branch iterating on an
                # unmerged mngr change) whose remedy the error itself spells out on the
                # creating page, not a fault to report. The public default template is
                # excluded: no release pins the private repo, so a private pin there is
                # a broken release that would fail every create, and stays an error.
                # That check ignores the operator's MINDS_WORKSPACE_GIT_URL override,
                # which points the "default" at their local template worktree.
                logger.info(
                    "Failed create attempt {}: the template pins the private mngr repo and no credential for it "
                    "was found: {}",
                    create_attempt_id,
                    e,
                )
            else:
                logger.opt(exception=e).error("Failed to create agent for create attempt {}", create_attempt_id)
            log_sink.put("[Imbue Studio] ERROR: {}".format(e))
            # The steps that did finish measured something real; only they are kept.
            self._record_progress_durations(launch_mode, tracker)
            error_kind = classify_create_attempt_error(repo_source, e)
            error_text = (
                IMBUE_CLOUD_SIGN_IN_REQUIRED_MESSAGE
                if error_kind is CreateAttemptErrorKind.IMBUE_CLOUD_SIGN_IN_REQUIRED
                else str(e)
            )
            quota_refusal = quota_refusal_of(e)
            provider_remediation = provider_remediation_of(e)
            # Snapshot the failure (and the create attempt log's tail) into the
            # pending-create-attempt record BEFORE publishing the in-memory
            # FAILED status (mirroring the DONE path): anyone who observes
            # FAILED can rely on the durable record already being terminal.
            self._mark_pending_create_attempt_failed(
                cid_str,
                error=error_text,
                error_kind=error_kind.value if error_kind is not None else None,
                log_tail=log_sink.tail_lines(FAILED_CREATE_ATTEMPT_LOG_TAIL_MAX_LINES),
                quota_refusal=quota_refusal,
                provider_remediation=provider_remediation,
            )
            with self._lock:
                self._statuses[cid_str] = AgentCreateAttemptStatus.FAILED
                self._errors[cid_str] = error_text
                if error_kind is not None:
                    self._error_kinds[cid_str] = error_kind
                if quota_refusal is not None:
                    self._quota_refusals[cid_str] = quota_refusal
                if provider_remediation is not None:
                    self._provider_remediations[cid_str] = provider_remediation
            self._notify_create_attempts_changed()
        finally:
            if scratch_clone_root is not None:
                shutil.rmtree(scratch_clone_root, ignore_errors=True)
            log_sink.put(LOG_SENTINEL)

    def _copy_clone_from_template_cache(
        self, repo_source: str, branch: str, clone_target: Path, log_sink: CreateAttemptLogSink
    ) -> bool:
        """Copy the create's clone from the template cache when it holds this repo at this release; False means clone it."""
        if self.template_clone_cache is None or not branch:
            return False
        is_copied = self.template_clone_cache.materialize_clone(
            repo_url=repo_source,
            ref=branch,
            clone_dir=clone_target,
            stall_timeout_seconds=_TEMPLATE_CACHE_STALL_TIMEOUT_SECONDS,
            on_waiting=_TemplateCacheWaitReporter(log_line=log_sink.put),
        )
        if is_copied:
            log_sink.put(
                "[Imbue Studio] Copied the workspace template ({}) from this computer's cache.".format(branch)
            )
        return is_copied

    def _discard_dead_create_attempts_holding_name(
        self,
        current_create_attempt_id_str: str,
        provider_instance_name: str,
        host_name: str,
        log_sink: CreateAttemptLogSink,
    ) -> None:
        """Implicitly discard dead same-name create attempts on this provider before a fresh create.

        A dead create attempt is a pending record that is not DONE and has no live
        create attempt behind it (interrupted by a restart, or failed). Its leftover
        half-built host -- found through the ``create-attempt-id`` host label on the
        labeled providers -- is destroyed and its record deleted, so the fresh
        create does not trip mngr's host-name conflict pre-flight. A failed
        cleanup keeps the record (its row stays for a manual discard) and lets
        the create proceed to mngr's own conflict error.

        An attempt whose record names a host is never one of these: ``mngr
        create`` finished making that machine, so it is a workspace, which its
        owner may have kept and still carries the attempt's label. Nothing here
        touches it or its record, and a create under its name fails on mngr's
        conflict as a create under any taken name does.
        """
        if self.pending_create_attempt_store is None or not provider_instance_name:
            return
        live_create_attempt_ids = self.live_in_flight_create_attempt_ids()
        dead_records = [
            record
            for record in self.pending_create_attempt_store.list_records()
            if record.create_attempt_id != current_create_attempt_id_str
            and record.create_attempt_id not in live_create_attempt_ids
            and record.state is not PendingCreateAttemptState.DONE
            and record.host_id is None
            and record.provider_instance_name == provider_instance_name
            and record.request.host_name.casefold() == host_name.casefold()
        ]
        if not dead_records:
            return

        # Only the labeled providers can have a findable leftover host; the
        # other providers' dead records are deleted record-only.
        mngr_env = dict(os.environ)
        leftover_hosts: list[ListedHost] = []
        if provider_instance_name in WORKSPACE_ID_LABELED_PROVIDER_NAMES:
            try:
                leftover_hosts = list_provider_hosts(
                    self.root_concurrency_group,
                    self.mngr_binary,
                    mngr_env,
                    provider_instance_name,
                    timeout_seconds=_DEAD_CREATE_ATTEMPT_HOST_LIST_TIMEOUT_SECONDS,
                )
            except MngrCommandError as e:
                logger.warning(
                    "Could not list {} hosts to discard a dead create attempt: {}", provider_instance_name, e
                )
                log_sink.put(
                    "[Imbue Studio] Warning: could not check for a leftover host from a previous attempt; "
                    f"continuing anyway: {e}"
                )
                return

        for record in dead_records:
            leftover = find_host_by_create_attempt_id_label(leftover_hosts, record.create_attempt_id)
            if leftover is not None:
                log_sink.put(
                    f"[Imbue Studio] Cleaning up the previous attempt's unfinished host '{leftover.name}' ({leftover.id})..."
                )
                destroy_argv = [self.mngr_binary, "destroy", f"@{leftover.id}.{leftover.provider}", "--force"]
                try:
                    run_mngr_to_completion(
                        self.root_concurrency_group,
                        destroy_argv,
                        mngr_env,
                        timeout_seconds=_DEAD_CREATE_ATTEMPT_HOST_DESTROY_TIMEOUT_SECONDS,
                    )
                except MngrCommandError as e:
                    logger.warning(
                        "Could not destroy leftover host {} for dead create attempt {}: {}",
                        leftover.id,
                        record.create_attempt_id,
                        e,
                    )
                    log_sink.put(
                        f"[Imbue Studio] Warning: could not remove the previous attempt's host {leftover.id}: {e}"
                    )
                    continue
            self.pending_create_attempt_store.delete_record(record.create_attempt_id)
            self.forget_create_attempt(CreateAttemptId(record.create_attempt_id))
            logger.info(
                "Implicitly discarded dead create attempt {} (name '{}' reused)", record.create_attempt_id, host_name
            )
        self._notify_create_attempts_changed()

    def _create_imbue_cloud_with_fallback(
        self,
        attempt_params: _MngrCreateAttemptParams,
        log_sink: CreateAttemptLogSink,
    ) -> tuple[AgentId, HostId]:
        """Try the fast (adopt) path, then fall back to the slow (rebuild) path.

        The first attempt requests ``fast_mode=require`` -- the imbue_cloud
        provider adopts a pre-baked pool host whose attributes exactly match.
        If none is available the provider raises ``FastPathUnavailableError``,
        which ``mngr create --format jsonl`` surfaces as a structured
        ``{"event": "error", "error_class": "FastPathUnavailableError"}`` line;
        Imbue Studio matches on that ``error_class`` and retries with
        ``fast_mode=prevent``, which leases any available host and rebuilds it
        from the DEFAULT_WORKSPACE_TEMPLATE Dockerfile (full client-side setup). Any other failure
        (including a genuinely empty pool) propagates unchanged.
        """
        log_sink.put("[Imbue Studio] Trying fast path (adopt a matching pre-baked pool host)...")
        try:
            return _attempt_mngr_create(_FAST_MODE_REQUIRE, attempt_params)
        except MngrCommandError as exc:
            if exc.error_class != _FAST_PATH_UNAVAILABLE_ERROR_CLASS:
                raise
            logger.info("imbue_cloud fast path unavailable; retrying with the slow path (full rebuild)")
            log_sink.put(
                "[Imbue Studio] No matching pre-baked pool host; falling back to slow path (leasing any host "
                "and rebuilding it). This is slower but always works when the pool has free hosts..."
            )
            return _attempt_mngr_create(_FAST_MODE_PREVENT, attempt_params)

    def _prepare_latchkey_or_warn(
        self,
        log_sink: CreateAttemptLogSink,
        launch_mode: LaunchMode,
    ) -> AgentLatchkeySetup:
        """Run :func:`prepare_agent_latchkey` and downgrade its errors to warnings.

        The plugin raises on infrastructure failures so the caller can
        decide. Imbue Studio's policy is to fall back to an empty setup -- the
        agent still comes up without latchkey wiring, and the user can
        fix the latchkey installation and re-create the agent.
        """
        try:
            return prepare_agent_latchkey(
                self.latchkey,
                is_tunneled=True,
                gateway_location=latchkey_gateway_location_for_launch(launch_mode),
            )
        except LatchkeyError as e:
            logger.warning("Failed to prepare latchkey wiring: {}", e)
            log_sink.put("[Imbue Studio] Warning: latchkey wiring skipped: {}".format(e))
            return AgentLatchkeySetup(env={}, opaque_permissions_path=None)
        except LatchkeyStoreError as e:
            logger.warning("Failed to materialize latchkey permissions handle: {}", e)
            log_sink.put("[Imbue Studio] Warning: latchkey wiring skipped: {}".format(e))
            return AgentLatchkeySetup(env={}, opaque_permissions_path=None)

    def _install_app(
        self, agent_id: AgentId, app_source: AppSource, log_sink: CreateAttemptLogSink
    ) -> AppInstallOutcome:
        """Install the attempt's app into its ready workspace and say what came of it in the create log.

        The workspace is usable whatever the install comes to, so nothing here fails the create.
        """
        log_sink.put(
            "[Imbue Studio] Installing the app from {}...".format(_redact_url_credentials(app_source.git_url))
        )
        if self.app_installer is None:
            outcome = AppInstallOutcome(
                result=AppInstallResult.FAILED, detail="Imbue Studio was started without a way to install apps"
            )
        else:
            outcome = self.app_installer(agent_id, app_source)
        detail = f" ({outcome.detail})" if outcome.detail else ""
        log_sink.put(f"[Imbue Studio] {app_install_message(outcome)}{detail}")
        return outcome

    def _build_redirect_url(self, agent_id: AgentId) -> str:
        """Build the absolute URL the UI should navigate to after the create attempt.

        Always points at the plugin's ``/goto/<workspace-id>/`` route, never
        Imbue Studio's bare origin -- Imbue Studio doesn't serve ``/goto/`` and would 404.
        When ``mngr_forward_port`` isn't configured (test fixtures, etc.),
        falls back to the relative form so legacy callers that don't set the
        field keep working.
        """
        if self.mngr_forward_port == 0:
            return f"/goto/{agent_id}/"
        return f"{MNGR_FORWARD_SCHEME}://localhost:{self.mngr_forward_port}/goto/{agent_id}/"

    def _wait_for_workspace_ready(
        self,
        agent_id: AgentId,
        log_sink: CreateAttemptLogSink,
        # The readiness window for this create: ``workspace_ready_timeout_seconds``
        # normally, or the longer build-in-VM window for an imageless Lima create.
        timeout_seconds: float,
        tracker: OperationProgressTracker | None = None,
        host_id: HostId | None = None,
        provider_instance_name: str = "",
        create_started_at: datetime | None = None,
    ) -> None:
        """Poll the agent's system_interface through the plugin until it responds 200.

        Probes the plugin on loopback (with the workspace's ``agent-<hex>.localhost``
        vhost in the ``Host`` header) and the preauth cookie set, treating any
        200 as ready. Other status codes (typically
        503 from the plugin's auto-refresh page when the system_interface
        isn't yet listening, or 502 when SSH info hasn't propagated) are
        treated as not-yet-ready and re-polled until the timeout elapses.

        If probing is unconfigured (``mngr_forward_port=0``, empty
        preauth or no CA certificate, e.g. tests that bypass the plugin) we
        return immediately.
        On timeout we log + emit to the log queue and return: the caller asks
        the workspace's status next (``_confirm_initial_data``), which is what
        fails the create of a workspace that never answered.
        """
        ca_cert_path = self.mngr_forward_ca_cert_path
        if self.mngr_forward_port == 0 or not self.mngr_forward_preauth_cookie or ca_cert_path is None:
            logger.debug("Machine readiness probe disabled (port=0, empty preauth or no CA certificate); skipping")
            return

        deadline = time.monotonic() + timeout_seconds
        log_sink.put("[Imbue Studio] Waiting for system interface to be ready...")
        bootstrap_tail = (
            _BootstrapProgressTail(
                command=_bootstrap_follow_command(self.mngr_binary, agent_id, host_id, provider_instance_name),
                concurrency_group=self.root_concurrency_group,
                tracker=tracker,
                parent_step_id=str(_READY_STEP),
                not_before=create_started_at,
            )
            if tracker is not None
            else None
        )
        if bootstrap_tail is not None:
            bootstrap_tail.start()
        try:
            self._probe_until_ready(agent_id, log_sink, deadline, timeout_seconds, ca_cert_path)
        finally:
            if bootstrap_tail is not None:
                bootstrap_tail.stop()

    def _probe_until_ready(
        self,
        agent_id: AgentId,
        log_sink: CreateAttemptLogSink,
        deadline: float,
        timeout_seconds: float,
        ca_cert_path: Path,
    ) -> None:
        """The readiness loop proper: probe the system interface until it answers 200 or the deadline passes."""
        last_outcome: WorkspaceProbeOutcome | None = None
        attempt = 0
        with make_workspace_probe_client(
            preauth_cookie=self.mngr_forward_preauth_cookie,
            probe_timeout_seconds=self.workspace_ready_probe_timeout_seconds,
            ca_cert_path=ca_cert_path,
        ) as probe_client:
            while time.monotonic() < deadline:
                attempt += 1
                outcome = probe_workspace_through_plugin(
                    probe_client=probe_client,
                    mngr_forward_port=self.mngr_forward_port,
                    workspace_id=str(agent_id),
                )
                last_outcome = outcome
                if outcome.is_ready:
                    logger.debug("Machine ready for {} after {} probe(s)", agent_id, attempt)
                    log_sink.put("[Imbue Studio] System interface is ready.")
                    # Propagate the success into the shared health tracker,
                    # clearing the suspect flag and probe-failure run that
                    # the warmup failures enrolled, so the chrome does not
                    # jump to the recovery page right after the user lands on
                    # their freshly-created workspace. (See the tracker's
                    # ``system_interface_health_tracker`` field docstring.)
                    # Idempotent if the tracker has no record for this agent.
                    self.system_interface_health_tracker.record_probe_success(agent_id)
                    return
                threading.Event().wait(timeout=self.workspace_ready_poll_interval_seconds)
        logger.warning(
            "Machine readiness probe for {} timed out after {:.0f}s (last probe: {})",
            agent_id,
            timeout_seconds,
            last_outcome.summary if last_outcome is not None else "never probed",
        )
        log_sink.put(f"[Imbue Studio] Warning: workspace did not become ready within {timeout_seconds:.0f}s.")

    def _confirm_initial_data(
        self,
        agent_id: AgentId,
        log_sink: CreateAttemptLogSink,
        deadline: float,
        # The whole readiness window, for the sentence that says the workspace never answered within it.
        timeout_seconds: float,
    ) -> _InitialDataOutcome:
        """Ask the new workspace's status, afresh, what became of the initial data its create handed it.

        The workspace's boot applies the document before any of its services run, so the first status the
        workspace answers settles it. A status that cannot be read is asked again until ``deadline``.

        Raises ``CreateNotConfirmedError`` when the workspace says it could not apply the document (with its
        reason), when it says it found none, and when it has not answered by ``deadline``. Raises its subclass
        ``CreatedWorkspaceTooNewError`` when the workspace is too new for this build, which then does nothing
        inside it.
        """
        workspace_routes = self.workspace_routes
        if workspace_routes is None:
            logger.debug("This creator cannot ask a workspace its status; not confirming {}'s initial data", agent_id)
            return _InitialDataOutcome.NOT_ASKED
        log_sink.put("[Imbue Studio] Checking that the workspace applied its settings...")
        status = workspace_routes.read_status(agent_id, is_fresh=True)
        # A workspace once read as too new stays so while its status goes unanswered, so it is not waited on.
        while (
            status.reach is WorkspaceRouteReach.NOT_REACHED
            and not workspace_routes.is_status_too_new(agent_id, status)
            and time.monotonic() < deadline
        ):
            threading.Event().wait(timeout=self.workspace_ready_poll_interval_seconds)
            status = workspace_routes.read_status(agent_id, is_fresh=True)
        if workspace_routes.is_status_too_new(agent_id, status):
            raise CreatedWorkspaceTooNewError(NEWER_WORKSPACE_SENTENCE)
        if status.reach is WorkspaceRouteReach.NOT_REACHED:
            raise CreateNotConfirmedError(
                f"The new workspace did not answer within {timeout_seconds:.0f} seconds, so it never confirmed "
                f"the settings it was created with ({status.failure_detail})."
            )

        initial_data = status.status.initial_data if status.status is not None else None
        if initial_data is None:
            # No status at all, or one without the member: a template from before the initial data.
            # CLEANUP: fail the create here as one the workspace did not confirm, and remove the outcome, once
            # SECURITY_FLOOR_VERSION reaches the first template release in which a workspace applies its own
            # initial data: a status without the member is then a fault.
            logger.info("Workspace {} is on a template from before the initial data, which ignores it", agent_id)
            return _InitialDataOutcome.FROM_BEFORE_INITIAL_DATA
        if initial_data.state == WorkspaceInitialDataState.APPLIED:
            log_sink.put("[Imbue Studio] The workspace applied its settings.")
            return _InitialDataOutcome.APPLIED
        if initial_data.state == WorkspaceInitialDataState.FAILED:
            raise CreateNotConfirmedError(
                "The new workspace could not apply the settings it was created with"
                + (f": {initial_data.detail}" if initial_data.detail else ".")
            )
        raise CreateNotConfirmedError("The new workspace did not take the settings it was created with.")

    def _supply_awaited_backup_storage(
        self, agent_id: AgentId, backup_request: BackupSetupRequest | None, log_sink: CreateAttemptLogSink
    ) -> None:
        """The create's last step: hand a workspace that awaits its Imbue Cloud backup storage that storage.

        The workspace's record is written by now, which the connector needs before it issues a repository.
        Nothing here fails the create: a workspace left awaiting storage says so itself, and a window
        supplies it later.
        """
        if (
            backup_request is None
            or backup_request.backup_provider is not BackupProvider.IMBUE_CLOUD
            or not backup_request.account_email
            or self.imbue_cloud_cli is None
            or self.workspace_routes is None
        ):
            return
        outcome = supply_awaited_backup_storage(
            agent_id=agent_id,
            account_email=backup_request.account_email,
            workspace_routes=self.workspace_routes,
            imbue_cloud_cli=self.imbue_cloud_cli,
            quota_evictor=self._backup_quota_evictor_for(backup_request.account_email),
        )
        match outcome:
            case BackupStorageSupplyOutcome.SUPPLIED:
                log_sink.put("[Imbue Studio] Handed the workspace the storage for its backups.")
            case BackupStorageSupplyOutcome.NOT_AWAITED:
                pass
            case BackupStorageSupplyOutcome.NO_ROOM:
                log_sink.put(
                    "[Imbue Studio] Your Imbue Cloud plan has no room for this workspace's backups, so they are "
                    "not running yet."
                )
            case BackupStorageSupplyOutcome.NOT_ISSUED | BackupStorageSupplyOutcome.NOT_TAKEN:
                log_sink.put(
                    "[Imbue Studio] The workspace was not handed the storage for its backups yet; Imbue Studio "
                    "supplies it once the workspace is open."
                )
            case _ as unreachable:
                assert_never(unreachable)

    def _backup_quota_evictor_for(self, account_email: str) -> Callable[[], bool] | None:
        if self.backup_quota_evictor_factory is None or not account_email:
            return None
        return self.backup_quota_evictor_factory(account_email)

    def _finish_create_on_older_template(
        self, *, agent_id: AgentId, backup_request: BackupSetupRequest | None
    ) -> None:
        """Detached-thread entry point: what a new workspace on a template from before the initial data still needs.

        Such a workspace ignored the document, which its create has removed from the machine by now, so this
        app does what it did before a workspace applied its own. By its command it writes whichever of the
        profile snapshot and the timezone the workspace's status names no route for (a workspace that serves
        both routes is written by the front end when it is opened), and it sets the backups up from here.
        """
        if self.write_profile_of_older_template is not None:
            self.write_profile_of_older_template(agent_id)
        if backup_request is not None and backup_request.backup_provider is not BackupProvider.CONFIGURE_LATER:
            self._provision_backups(agent_id=agent_id, backup_request=backup_request)

    def _remove_ignored_initial_data(self, agent_id: AgentId, host_id: HostId, provider_instance_name: str) -> None:
        """Delete the document from a machine whose template ignored it: it can hold storage credentials, and
        nothing on the machine would delete it. A removal that fails is logged and does not fail the create."""
        # Named by its ids and provider where the create resolved them, so mngr reads that one host.
        address = f"{agent_id}@{host_id}.{provider_instance_name}" if provider_instance_name else str(agent_id)
        result = run_mngr_exec_on_agent(
            address, f"rm -f {shlex.quote(INITIAL_DATA_REMOTE_PATH)}", parent_cg=self.root_concurrency_group
        )
        if result.returncode != 0:
            logger.warning(
                "Could not remove the initial data document that workspace {} ignored: {}",
                agent_id,
                result.stderr.strip() or result.stdout.strip(),
            )

    def _provision_backups(self, *, agent_id: AgentId, backup_request: BackupSetupRequest) -> None:
        """Configure restic backups for a new workspace on a template from before workspaces set up their own.

        ``configure_backups_for_host`` is idempotent, so we retry it within a
        bounded wall-clock budget: by the time this thread runs the workspace
        readiness probe has already passed, but a slow host's ``mngr exec`` can
        still race the agent's reachability for a while after that. Transient
        failures are retried quietly (debug-logged per attempt); only if the
        whole budget is exhausted do we surface it to the user. Either way
        this is non-fatal to the already-created workspace -- the user can
        configure backups later -- and it never blocks the create call.
        """
        try:
            # Structured quota, client-too-old and expired-session refusals are deterministic
            # (retrying cannot succeed), so they are excluded from the retry
            # predicate and fall straight through to the notification below.
            for attempt in Retrying(
                retry=retry_if_exception_type((BackupProvisioningError, ImbueCloudCliError))
                & retry_if_not_exception_type(
                    (ImbueCloudQuotaExceededCliError, ImbueCloudClientTooOldCliError, ImbueCloudSessionExpiredCliError)
                ),
                stop=stop_after_delay(self.backup_setup_retry_budget_seconds),
                wait=wait_fixed(self.backup_setup_retry_wait_seconds),
                reraise=True,
            ):
                with attempt:
                    _log_backup_attempt(agent_id, attempt.retry_state)
                    configure_backups_for_host(
                        agent_id=agent_id,
                        # Discovery has not seen a workspace this new, so there is no host to pin yet.
                        agent_address=str(agent_id),
                        request=backup_request,
                        imbue_cloud_cli=self.imbue_cloud_cli,
                        paths=self.paths,
                        note_credentials_set=lambda: self._note_backup_credentials_set(agent_id),
                        parent_cg=self.root_concurrency_group,
                        quota_evictor=self._backup_quota_evictor_for(backup_request.account_email),
                        workspace_routes=self.workspace_routes,
                    )
        except (BackupProvisioningError, ImbueCloudCliError) as exc:
            logger.opt(exception=exc).warning(
                "Failed to configure backups for agent {} after {:.0f}s of retries",
                agent_id,
                self.backup_setup_retry_budget_seconds,
            )
            if self.report_backup_setup_failure is not None:
                self.report_backup_setup_failure(
                    agent_id,
                    BackupSetupFailureKind.STORAGE_QUOTA
                    if isinstance(exc, ImbueCloudQuotaExceededCliError)
                    else BackupSetupFailureKind.OTHER,
                )

    def _note_backup_credentials_set(self, agent_id: AgentId) -> None:
        if self.note_backup_credentials_set is not None:
            self.note_backup_credentials_set(agent_id)
