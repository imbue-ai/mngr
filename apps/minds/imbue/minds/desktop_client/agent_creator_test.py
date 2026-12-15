"""Unit tests for agent_creator.

IMBUE_CLOUD-mode lease/rename/env-injection no longer happens in this
module: it runs inside ``ImbueCloudProvider.create_host``, reached
through the standard ``mngr create`` invocation. The plugin's own test
suite (``libs/mngr_imbue_cloud``) covers the lease + adopt path; this
file covers Imbue Studio's command-building and helpers.
"""

import json
import os
import shlex
import shutil
import subprocess
import threading
import time
from collections.abc import Callable
from collections.abc import Generator
from collections.abc import Mapping
from collections.abc import Sequence
from contextlib import contextmanager
from datetime import datetime
from datetime import timezone
from http.server import BaseHTTPRequestHandler
from http.server import HTTPServer
from pathlib import Path
from typing import Final
from uuid import uuid4

import httpx2
import pytest
from pydantic import Field
from pydantic import PrivateAttr

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.imbue_common.mutable_model import MutableModel
from imbue.minds.config.data_types import InstallationPaths
from imbue.minds.config.data_types import MNGR_BINARY
from imbue.minds.desktop_client.agent_creator import AgentCreateAttemptInfo
from imbue.minds.desktop_client.agent_creator import AgentCreateAttemptStatus
from imbue.minds.desktop_client.agent_creator import AgentCreator
from imbue.minds.desktop_client.agent_creator import CREATE_ATTEMPT_LOG_REPLAY_MAX_LINES
from imbue.minds.desktop_client.agent_creator import CreateAttemptErrorKind
from imbue.minds.desktop_client.agent_creator import CreateAttemptLogSink
from imbue.minds.desktop_client.agent_creator import IMBUE_CLOUD_SIGN_IN_REQUIRED_MESSAGE
from imbue.minds.desktop_client.agent_creator import INITIAL_DATA_DIR_PREFIX
from imbue.minds.desktop_client.agent_creator import LOG_SENTINEL
from imbue.minds.desktop_client.agent_creator import ORPHANED_SCRATCH_CLONE_AGE_SECONDS
from imbue.minds.desktop_client.agent_creator import SCRATCH_CLONE_DIR_PREFIX
from imbue.minds.desktop_client.agent_creator import TemplateCloneCacheInterface
from imbue.minds.desktop_client.agent_creator import _BootstrapProgressTail
from imbue.minds.desktop_client.agent_creator import _CreateEventCapture
from imbue.minds.desktop_client.agent_creator import _bootstrap_follow_command
from imbue.minds.desktop_client.agent_creator import _build_mngr_create_command
from imbue.minds.desktop_client.agent_creator import _is_git_worktree
from imbue.minds.desktop_client.agent_creator import _is_github_https_url
from imbue.minds.desktop_client.agent_creator import _is_local_path
from imbue.minds.desktop_client.agent_creator import _mngr_create_failure
from imbue.minds.desktop_client.agent_creator import _redact_url_credentials
from imbue.minds.desktop_client.agent_creator import _rsync_worktree_over_clone
from imbue.minds.desktop_client.agent_creator import checkout_branch
from imbue.minds.desktop_client.agent_creator import checkout_existing_branch
from imbue.minds.desktop_client.agent_creator import classify_create_attempt_error
from imbue.minds.desktop_client.agent_creator import clone_git_repo
from imbue.minds.desktop_client.agent_creator import extract_repo_name
from imbue.minds.desktop_client.agent_creator import is_default_workspace_template_url
from imbue.minds.desktop_client.agent_creator import is_network_restricting_build_arg
from imbue.minds.desktop_client.agent_creator import is_released_workspace_template_url
from imbue.minds.desktop_client.agent_creator import latchkey_gateway_location_for_launch
from imbue.minds.desktop_client.agent_creator import latest_release_tag_from_ls_remote_output
from imbue.minds.desktop_client.agent_creator import launch_mode_for_provider_name
from imbue.minds.desktop_client.agent_creator import make_scratch_clone_root
from imbue.minds.desktop_client.agent_creator import network_restricted_label_args
from imbue.minds.desktop_client.agent_creator import provider_instance_name_for_launch
from imbue.minds.desktop_client.agent_creator import quota_refusal_of
from imbue.minds.desktop_client.agent_creator import resolve_template_version
from imbue.minds.desktop_client.agent_creator import run_mngr_aws_prepare
from imbue.minds.desktop_client.agent_creator import run_mngr_create
from imbue.minds.desktop_client.agent_creator import sweep_orphaned_initial_data_copies
from imbue.minds.desktop_client.agent_creator import sweep_orphaned_scratch_clones
from imbue.minds.desktop_client.app_install import AppInstallOutcome
from imbue.minds.desktop_client.app_install import AppInstallResult
from imbue.minds.desktop_client.app_install import AppSource
from imbue.minds.desktop_client.backend_resolver import NETWORK_RESTRICTED_LABEL
from imbue.minds.desktop_client.backup_env_store import write_canonical_env
from imbue.minds.desktop_client.backup_provisioning import BackupSetupRequest
from imbue.minds.desktop_client.backup_setup_failures import BackupSetupFailureKind
from imbue.minds.desktop_client.conftest import FAKE_CONNECTOR_URL
from imbue.minds.desktop_client.conftest import FakeImbueCloudCli
from imbue.minds.desktop_client.conftest import UnreachableBackupStoreCli
from imbue.minds.desktop_client.conftest import make_fake_imbue_cloud_cli
from imbue.minds.desktop_client.connections.primitives import imbue_cloud_provider_name_for_user
from imbue.minds.desktop_client.create_progress import OperationProgressTracker
from imbue.minds.desktop_client.create_progress import ProgressStepStatus
from imbue.minds.desktop_client.data_types import CreateAttemptQuotaRefusal
from imbue.minds.desktop_client.data_types import MachineSizeSelection
from imbue.minds.desktop_client.imbue_cloud_cli import BackupRepositoryCredentials
from imbue.minds.desktop_client.imbue_cloud_cli import EMAIL_NOT_VERIFIED_ERROR_CLASS
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudCli
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudSessionExpiredCliError
from imbue.minds.desktop_client.imbue_cloud_cli import QUOTA_EXCEEDED_ERROR_CLASS
from imbue.minds.desktop_client.machine_size import narrow_machine_size_to_launch_mode
from imbue.minds.desktop_client.pending_create_attempts import PendingCreateAttemptRecord
from imbue.minds.desktop_client.pending_create_attempts import PendingCreateAttemptRequest
from imbue.minds.desktop_client.pending_create_attempts import PendingCreateAttemptState
from imbue.minds.desktop_client.pending_create_attempts import PendingCreateAttemptStore
from imbue.minds.desktop_client.system_interface_health import AgentHealth
from imbue.minds.desktop_client.system_interface_health import SystemInterfaceHealthTracker
from imbue.minds.desktop_client.template_mngr_pin import INTERNAL_GIT_TOKEN_ENV_VAR
from imbue.minds.desktop_client.template_mngr_pin import INTERNAL_GIT_TOKEN_REMOTE_PATH
from imbue.minds.desktop_client.template_mngr_pin import INTERNAL_GIT_TOKEN_VAULT_KEY
from imbue.minds.desktop_client.template_mngr_pin import INTERNAL_MNGR_REPO_URL
from imbue.minds.desktop_client.template_mngr_pin import PUBLIC_MNGR_REPO_URL
from imbue.minds.desktop_client.template_mngr_pin import TemplateMngrPinError
from imbue.minds.desktop_client.testing import ForwardAnswer
from imbue.minds.desktop_client.testing import READ_BACKUP_STATE_ROUTE
from imbue.minds.desktop_client.testing import WORKSPACE_STATUS_NOT_FOUND
from imbue.minds.desktop_client.testing import WRITE_BACKUP_DESTINATION_ROUTE
from imbue.minds.desktop_client.testing import applied_initial_data_status
from imbue.minds.desktop_client.testing import capture_error_logs
from imbue.minds.desktop_client.testing import install_stub_mngr_on_path
from imbue.minds.desktop_client.testing import install_stub_on_path
from imbue.minds.desktop_client.testing import make_fake_workspace_routes_client
from imbue.minds.desktop_client.testing import make_test_workspace_template_cache
from imbue.minds.desktop_client.testing import mngr_create_stub_body
from imbue.minds.desktop_client.testing import routing_workspace_forward
from imbue.minds.desktop_client.testing import scripted_workspace_probe_server
from imbue.minds.desktop_client.testing import too_new_workspace_status_response
from imbue.minds.desktop_client.testing import vault_kv_stub_body
from imbue.minds.desktop_client.testing import workspace_backup_state_body
from imbue.minds.desktop_client.testing import workspace_route_requests
from imbue.minds.desktop_client.testing import workspace_status_response
from imbue.minds.desktop_client.testing import write_template_pyproject_pinning_mngr
from imbue.minds.desktop_client.workspace_defaults import DEFAULT_WORKSPACE_TEMPLATE_GIT_URL
from imbue.minds.desktop_client.workspace_defaults import default_workspace_template_ref
from imbue.minds.desktop_client.workspace_initial_data import INITIAL_DATA_FILE_NAME
from imbue.minds.desktop_client.workspace_initial_data import INITIAL_DATA_REMOTE_PATH
from imbue.minds.desktop_client.workspace_initial_data import InitialDataUpdateSettings
from imbue.minds.desktop_client.workspace_initial_data import WorkspaceInitialData
from imbue.minds.desktop_client.workspace_initial_data import build_workspace_initial_data
from imbue.minds.desktop_client.workspace_initial_data import initial_data_document
from imbue.minds.desktop_client.workspace_profile_writer import build_profile_snapshot_document
from imbue.minds.desktop_client.workspace_routes import NEWER_WORKSPACE_SENTENCE
from imbue.minds.desktop_client.workspace_routes import WORKSPACE_STATUS_PATH
from imbue.minds.desktop_client.workspace_routes import WorkspaceRoutesClient
from imbue.minds.desktop_client.workspace_template_cache import WorkspaceTemplateCache
from imbue.minds.desktop_client.workspace_template_cache import WorkspaceTemplateCacheStatus
from imbue.minds.errors import CreateOutcomeUnknownError
from imbue.minds.errors import CreateTargetUnresolvedError
from imbue.minds.errors import GitCloneError
from imbue.minds.errors import GitOperationError
from imbue.minds.errors import GitRefNotFoundError
from imbue.minds.errors import LocalRepoPathMissingError
from imbue.minds.errors import MngrCommandError
from imbue.minds.errors import PendingCreateAttemptStoreError
from imbue.minds.errors import WorkspaceNameInUseError
from imbue.minds.mngr_settings.provider_blocks import WORKSPACE_HOST_DIR
from imbue.minds.primitives import BackupProvider
from imbue.minds.primitives import CreateAttemptId
from imbue.minds.primitives import DockerRuntime
from imbue.minds.primitives import GitBranch
from imbue.minds.primitives import GitUrl
from imbue.minds.primitives import LaunchMode
from imbue.minds.primitives import TemplateReleaseTag
from imbue.minds.utils.secret_redaction import redact_secret_env_assignments
from imbue.mngr.hosts.file_upload import UPLOAD_STAGING_DIR_PREFIX
from imbue.mngr.interfaces.host import UploadFileSpec
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import HostName
from imbue.mngr.primitives import ProgressStepId
from imbue.mngr.utils.git_utils import GIT_MIRROR_PUSH_REFSPECS
from imbue.mngr.utils.polling import poll_until
from imbue.mngr.utils.polling import wait_for
from imbue.mngr.utils.progress import ProgressEvent
from imbue.mngr.utils.progress import ProgressEventKind
from imbue.mngr.utils.progress import ProgressStep
from imbue.mngr.utils.testing import capture_log_warnings
from imbue.mngr.utils.testing import capture_loguru
from imbue.mngr_latchkey.agent_setup import LatchkeyGatewayLocation
from imbue.mngr_latchkey.agent_setup import SECRET_LATCHKEY_ENV_VAR_NAMES
from imbue.mngr_latchkey.core import Latchkey
from imbue.mngr_latchkey.remote.doorway_package import doorway_machine_marking_command
from imbue.mngr_latchkey.store import permissions_path_for_host
from imbue.mngr_latchkey.testing import make_full_fake_latchkey

# A SuperTokens user id (UUID v4) and a connection instance name, as the create path carries them.
_USER_ID = "3f2a9c1e-5b7d-4a8e-9c0f-1d2e3f4a5b6c"
_AWS_CONNECTION = f"aws_{uuid4().hex}"
_MODAL_CONNECTION = f"modal_{uuid4().hex}"


def test_latest_release_tag_prefers_the_minds_scheme_over_newer_plain_semver_tags() -> None:
    output = (
        "aaaa\trefs/tags/v0.3.0\n"
        "bbbb\trefs/tags/minds-v0.5.2\n"
        "cccc\trefs/tags/minds-v0.6.0\n"
        "dddd\trefs/tags/minds-v0.6.0^{}\n"
        "eeee\trefs/tags/v9.9.9\n"
    )
    assert latest_release_tag_from_ls_remote_output(output) == "minds-v0.6.0"


def test_latest_release_tag_falls_back_to_plain_semver_when_no_minds_tags_exist() -> None:
    output = "aaaa\trefs/tags/v1.2.3\nbbbb\trefs/tags/v1.10.0\ncccc\trefs/tags/v1.9.9\n"
    assert latest_release_tag_from_ls_remote_output(output) == "v1.10.0"


def test_latest_release_tag_is_none_when_nothing_matches() -> None:
    assert latest_release_tag_from_ls_remote_output("aaaa\trefs/tags/release-candidate\n") is None
    assert latest_release_tag_from_ls_remote_output("") is None


@pytest.mark.parametrize(
    "url",
    [
        DEFAULT_WORKSPACE_TEMPLATE_GIT_URL,
        DEFAULT_WORKSPACE_TEMPLATE_GIT_URL.removesuffix(".git"),
        DEFAULT_WORKSPACE_TEMPLATE_GIT_URL.removesuffix(".git") + "/",
        DEFAULT_WORKSPACE_TEMPLATE_GIT_URL.upper(),
    ],
)
def test_is_default_workspace_template_url_tolerates_suffix_and_case_variants(url: str) -> None:
    assert is_default_workspace_template_url(url)


def test_is_default_workspace_template_url_rejects_other_repos() -> None:
    assert not is_default_workspace_template_url("https://github.com/imbue-ai/mngr.git")


def test_is_released_workspace_template_url_ignores_the_operator_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under ``just minds-start`` the "default" template is the operator's worktree, but not the one releases ship from."""
    monkeypatch.setenv("MINDS_USE_LOCAL_WORKSPACE_DEFAULTS", "1")
    monkeypatch.setenv("MINDS_WORKSPACE_GIT_URL", str(tmp_path))

    assert is_default_workspace_template_url(str(tmp_path))
    assert not is_released_workspace_template_url(str(tmp_path))
    assert is_released_workspace_template_url(DEFAULT_WORKSPACE_TEMPLATE_GIT_URL.removesuffix(".git") + "/")


def test_resolve_template_version_uses_the_app_pin_for_the_default_template_with_no_branch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Scrub any operator dev-loop vars left in the shell (`just minds-start`
    # sets them): under the opt-in the default repo is a local path, and the
    # public URL would fall through to the network.
    monkeypatch.delenv("MINDS_USE_LOCAL_WORKSPACE_DEFAULTS", raising=False)
    monkeypatch.delenv("MINDS_WORKSPACE_GIT_URL", raising=False)
    monkeypatch.delenv("MINDS_WORKSPACE_BRANCH", raising=False)
    # No network: the default template never reaches ``git ls-remote``.
    assert resolve_template_version(DEFAULT_WORKSPACE_TEMPLATE_GIT_URL, "") == default_workspace_template_ref()


def test_resolve_template_version_keeps_an_explicit_branch() -> None:
    assert resolve_template_version(DEFAULT_WORKSPACE_TEMPLATE_GIT_URL, "mngr/some-branch") == "mngr/some-branch"


def test_extract_repo_name_strips_dot_git_and_trailing_slash() -> None:
    assert extract_repo_name("https://github.com/user/repo.git") == "repo"
    assert extract_repo_name("https://github.com/user/repo/") == "repo"
    assert extract_repo_name("https://github.com/user/Some-Repo_Name") == "Some-Repo_Name"


def test_extract_repo_name_falls_back_to_workspace() -> None:
    assert extract_repo_name("/") == "workspace"
    assert extract_repo_name("///") == "workspace"


def test_create_event_capture_records_error_class_from_jsonl_error_event() -> None:
    """A structured ``{"event":"error","error_class":...}`` line populates ``error_class``.

    This is what lets the fast->slow fallback branch on the error *type* rather
    than substring-matching human text.
    """
    capture = _CreateEventCapture()
    capture(
        '{"event": "error", "error_class": "FastPathUnavailableError", "message": "no match"}',
        is_stdout=True,
    )
    assert capture.error_class == "FastPathUnavailableError"
    assert capture.canonical_agent_id is None


def test_create_event_capture_says_when_the_created_event_arrives_and_not_before() -> None:
    """The create's progress bar begins its closing step on this call, ahead of the mngr process exiting."""
    calls: list[str] = []
    capture = _CreateEventCapture(on_created=lambda: calls.append("created"))

    capture('{"event": "progress", "kind": "started", "step": "preparing", "label": "Preparing"}', is_stdout=True)
    capture("Creating the host...", is_stdout=True)
    assert calls == []

    capture('{"event": "created", "agent_id": "agent-0123456789abcdef0123456789abcdef", "host_id": "host-1"}', True)

    assert calls == ["created"]
    assert capture.canonical_host_id == "host-1"


def test_create_event_capture_consumes_progress_lines_and_forwards_everything_else() -> None:
    """Progress reports feed the bar and stay out of the human log; ordinary lines and other events still reach it."""
    forwarded: list[tuple[str, bool]] = []
    progress: list[ProgressEvent] = []
    capture = _CreateEventCapture(
        inner_on_output=lambda line, is_stdout: forwarded.append((line, is_stdout)), on_progress=progress.append
    )

    capture('{"event": "progress", "kind": "started", "step": "creating_host", "label": "Creating the host"}', True)
    capture("Building the image...", False)
    capture('{"event": "created", "agent_id": "agent-b40593cc326a41cd832e3dc5c3d951de", "host_id": "host-xyz"}', True)

    assert [(event.kind, str(event.step_id)) for event in progress] == [(ProgressEventKind.STARTED, "creating_host")]
    assert forwarded == [
        ("Building the image...", False),
        ('{"event": "created", "agent_id": "agent-b40593cc326a41cd832e3dc5c3d951de", "host_id": "host-xyz"}', True),
    ]
    assert capture.canonical_agent_id == AgentId("agent-b40593cc326a41cd832e3dc5c3d951de")


def test_create_event_capture_still_records_created_event() -> None:
    """The error-event handling must not regress the existing ``created`` parsing."""
    capture = _CreateEventCapture()
    capture(
        '{"event": "created", "agent_id": "agent-b40593cc326a41cd832e3dc5c3d951de", "host_id": "host-xyz"}',
        is_stdout=True,
    )
    assert str(capture.canonical_agent_id) == "agent-b40593cc326a41cd832e3dc5c3d951de"
    assert capture.canonical_host_id == "host-xyz"
    assert capture.error_class is None


def test_create_event_capture_ignores_error_event_without_error_class() -> None:
    """An error event lacking ``error_class`` leaves the field unset (no crash)."""
    capture = _CreateEventCapture()
    capture('{"event": "error", "message": "something failed"}', is_stdout=True)
    assert capture.error_class is None


def test_create_event_capture_records_error_message_from_jsonl_error_event() -> None:
    capture = _CreateEventCapture()
    capture(
        '{"event": "error", "error_class": "ImbueCloudQuotaExceededError", "message": " This account is on the waitlist. "}',
        is_stdout=True,
    )
    assert capture.error_class == "ImbueCloudQuotaExceededError"
    assert capture.error_message == "This account is on the waitlist."


def test_create_event_capture_takes_error_class_and_message_from_one_event() -> None:
    """A later error event replaces both fields, so the message never belongs to an earlier event's class."""
    capture = _CreateEventCapture()
    capture(
        '{"event": "error", "error_class": "ImbueCloudQuotaExceededError", "message": "This account is on the waitlist."}',
        is_stdout=True,
    )
    capture('{"event": "error", "error_class": "MngrError"}', is_stdout=True)
    assert capture.error_class == "MngrError"
    assert capture.error_message is None


def test_mngr_create_failure_shows_only_the_quota_refusal_message() -> None:
    """A quota refusal surfaces mngr's own sentence; the transcript moves to output_tail."""
    capture = _CreateEventCapture()
    capture(
        '{"event": "error", "error_class": "ImbueCloudQuotaExceededError", "message": "This account is on the waitlist."}',
        is_stdout=True,
    )
    error = _mngr_create_failure(
        1, "", "imbue_cloud[x] FAST PATH: leasing\nError: This account is on the waitlist.", capture
    )
    assert str(error) == "This account is on the waitlist."
    assert error.error_class == "ImbueCloudQuotaExceededError"
    assert error.output_tail is not None
    assert "FAST PATH" in error.output_tail


def test_mngr_create_failure_shows_only_the_email_verification_refusal_message() -> None:
    """A lease refused for an unverified email says where the link went, not mngr's transcript.

    The start flow can send a cloud create on the sign-in's client-side verdict
    alone, and the connector still checks the email on the lease, so a
    disagreement between the two reaches the person as this refusal.
    """
    message = (
        "Creating a remote workspace requires a verified email address. We just emailed a verification link "
        "to alice@example.com -- check your inbox (and your spam folder), click the link, then retry."
    )
    capture = _CreateEventCapture()
    capture(
        json.dumps({"event": "error", "error_class": EMAIL_NOT_VERIFIED_ERROR_CLASS, "message": message}),
        is_stdout=True,
    )
    error = _mngr_create_failure(1, "", f"imbue_cloud[x] FAST PATH: leasing\nError: {message}", capture)
    assert str(error) == message
    assert error.error_class == EMAIL_NOT_VERIFIED_ERROR_CLASS
    assert error.output_tail is not None
    assert "FAST PATH" in error.output_tail


def test_mngr_create_failure_keeps_the_transcript_for_other_errors() -> None:
    capture = _CreateEventCapture()
    capture('{"event": "error", "error_class": "FastPathUnavailableError", "message": "no match"}', is_stdout=True)
    error = _mngr_create_failure(1, "", "Error: no match", capture)
    assert str(error) == "mngr create failed (exit code 1):\nError: no match"
    assert error.error_class == "FastPathUnavailableError"
    assert error.output_tail is None


_SESSION_EXPIRED_DISCOVERY_EVENT = (
    '{"event": "error", "error_class": "ProviderDiscoveryError", '
    '"message": "Discovery failed for provider \'imbue_cloud_user-1\': Refresh rejected by connector: '
    'Session missing in db or has expired", "cause_error_classes": ["ImbueCloudSessionExpiredError"]}'
)


def test_create_event_capture_records_the_cause_chain_of_the_error_event() -> None:
    capture = _CreateEventCapture()
    capture(_SESSION_EXPIRED_DISCOVERY_EVENT, is_stdout=True)
    assert capture.error_class == "ProviderDiscoveryError"
    assert capture.cause_error_classes == ("ImbueCloudSessionExpiredError",)


def test_mngr_create_failure_asks_for_a_sign_in_when_discovery_found_the_session_expired() -> None:
    """The discovery wrapper names where it failed and its cause what: the sentence is the sign-in prompt."""
    capture = _CreateEventCapture()
    capture(_SESSION_EXPIRED_DISCOVERY_EVENT, is_stdout=True)
    error = _mngr_create_failure(
        1, "", "Error: Discovery failed for provider 'imbue_cloud_user-1': Refresh rejected", capture
    )

    assert str(error) == IMBUE_CLOUD_SIGN_IN_REQUIRED_MESSAGE
    assert error.output_tail is not None
    assert "Refresh rejected" in error.output_tail
    assert (
        classify_create_attempt_error(DEFAULT_WORKSPACE_TEMPLATE_GIT_URL, error)
        is CreateAttemptErrorKind.IMBUE_CLOUD_SIGN_IN_REQUIRED
    )


def test_classify_create_attempt_error_flags_the_session_expired_cli_error() -> None:
    error = ImbueCloudSessionExpiredCliError("auth is-verified: Refresh rejected by connector: UNAUTHORISED")
    assert (
        classify_create_attempt_error(DEFAULT_WORKSPACE_TEMPLATE_GIT_URL, error)
        is CreateAttemptErrorKind.IMBUE_CLOUD_SIGN_IN_REQUIRED
    )


def test_classify_create_attempt_error_leaves_a_plain_discovery_failure_unclassified() -> None:
    capture = _CreateEventCapture()
    capture(
        '{"event": "error", "error_class": "ProviderDiscoveryError", "message": "boom", '
        '"cause_error_classes": ["ImbueCloudAuthError"]}',
        is_stdout=True,
    )
    error = _mngr_create_failure(1, "", "Error: boom", capture)
    assert str(error).startswith("mngr create failed")
    assert classify_create_attempt_error(DEFAULT_WORKSPACE_TEMPLATE_GIT_URL, error) is None


def test_mngr_create_failure_keeps_the_transcript_for_a_quota_event_without_a_message() -> None:
    """A quota refusal whose event carried no sentence has nothing shorter to show than the transcript."""
    capture = _CreateEventCapture()
    capture('{"event": "error", "error_class": "ImbueCloudQuotaExceededError", "message": "  "}', is_stdout=True)
    error = _mngr_create_failure(1, "", "Error: quota", capture)
    assert str(error) == "mngr create failed (exit code 1):\nError: quota"
    assert error.error_class == "ImbueCloudQuotaExceededError"
    assert error.output_tail is None


def test_mngr_command_error_carries_error_class() -> None:
    """MngrCommandError exposes the parsed error class for fallback decisions."""
    err = MngrCommandError("mngr create failed", error_class="FastPathUnavailableError")
    assert err.error_class == "FastPathUnavailableError"
    assert MngrCommandError("plain failure").error_class is None


def test_is_local_path_recognises_relative_and_absolute_paths() -> None:
    assert _is_local_path("/tmp/foo")
    assert _is_local_path("./foo")
    assert _is_local_path("../foo")
    assert _is_local_path("~/foo")
    assert not _is_local_path("https://example.com/foo")
    assert not _is_local_path("git@github.com:user/repo.git")


def test_is_github_https_url_matches_only_github_http_urls() -> None:
    assert _is_github_https_url("https://github.com/acme/private-repo.git")
    assert _is_github_https_url("http://www.github.com/acme/private-repo")
    assert not _is_github_https_url("https://gitlab.example.com/acme/repo.git")
    assert not _is_github_https_url("git@github.com:acme/repo.git")
    assert not _is_github_https_url("ssh://git@github.com/acme/repo.git")
    assert not _is_github_https_url("/local/path/to/repo")
    # A github.com path segment on another host must not match.
    assert not _is_github_https_url("https://evil.example.com/github.com/acme/repo")


def test_classify_create_attempt_error_flags_any_failed_github_clone() -> None:
    """ANY failed clone or fetch of a github.com source classifies -- no matching
    of git's error text (deliberately: substring matching is brittle, and the
    page's sentence claims neither cause, while the raw error stays behind
    See details)."""
    url = "https://github.com/acme/private-repo.git"
    failures = (
        ("clone", "fatal: could not read Username for 'https://github.com': terminal prompts disabled"),
        ("clone", "fatal: Authentication failed for 'https://github.com/acme/private-repo.git/'"),
        (
            "fetch",
            "remote: Repository not found.\nfatal: repository 'https://github.com/acme/private-repo.git/' not found",
        ),
        ("clone", "fatal: unable to access 'https://github.com/acme/repo.git/': Could not resolve host: github.com"),
    )
    for step, output in failures:
        error = GitCloneError(f"git {step} failed:\n{output}", failed_step=step)
        assert classify_create_attempt_error(url, error) is CreateAttemptErrorKind.GITHUB_AUTH_REQUIRED, output


def test_classify_create_attempt_error_flags_a_missing_ref_on_any_remote() -> None:
    """A clone that reached the remote but found no such branch or tag is not an
    access problem, so it classifies as GIT_REF_NOT_FOUND ahead of the
    host-based auth kinds."""
    error = GitRefNotFoundError("git fetch failed:\nfatal: couldn't find remote ref main", failed_step="fetch")
    for source in ("https://github.com/acme/repo", "https://gitlab.example.com/acme/repo.git"):
        assert classify_create_attempt_error(source, error) is CreateAttemptErrorKind.GIT_REF_NOT_FOUND, source


def test_classify_create_attempt_error_tells_https_remotes_from_ssh_remotes() -> None:
    """A failed clone of another https host is a sign-in question; an ssh remote is
    a question about this computer's SSH key, so the page words it differently."""
    error = GitCloneError("git clone failed:\nfatal: Authentication failed", failed_step="clone")
    assert (
        classify_create_attempt_error("https://gitlab.example.com/acme/repo.git", error)
        is CreateAttemptErrorKind.GIT_AUTH_REQUIRED
    )
    assert (
        classify_create_attempt_error("git@gitlab.example.com:acme/repo.git", error)
        is CreateAttemptErrorKind.GIT_SSH_AUTH_REQUIRED
    )
    assert (
        classify_create_attempt_error("ssh://git@gitlab.example.com/acme/repo.git", error)
        is CreateAttemptErrorKind.GIT_SSH_AUTH_REQUIRED
    )
    assert (
        classify_create_attempt_error("git@github.com:acme/repo.git", error)
        is CreateAttemptErrorKind.GIT_SSH_AUTH_REQUIRED
    )


def test_classify_create_attempt_error_ignores_a_clone_that_failed_after_the_download() -> None:
    """The fetched ref's local checkout failing says nothing about reaching the
    repository, so it gets no access sentence."""
    error = GitCloneError("git checkout failed:\nerror: pathspec", failed_step="checkout")
    assert classify_create_attempt_error("https://github.com/acme/repo.git", error) is None


def test_classify_create_attempt_error_ignores_local_paths_and_bare_input() -> None:
    """A clone failure on a local path is not an access problem, and a bare
    non-remote string is not a recognizable remote -- neither classifies."""
    error = GitCloneError("git clone failed:\nfatal: repository not found", failed_step="clone")
    assert classify_create_attempt_error("/local/path/to/repo", error) is None
    assert classify_create_attempt_error("./relative/repo", error) is None
    assert classify_create_attempt_error("~/repo", error) is None
    assert classify_create_attempt_error("just-a-name", error) is None


def test_classify_create_attempt_error_ignores_auth_shaped_text_in_other_failures() -> None:
    """A downstream mngr failure that happens to echo an auth-shaped string, with
    no structured class, must not be read as a clone failure."""
    error = MngrCommandError("mngr create failed:\nfatal: could not read Username for 'https://github.com'")
    assert classify_create_attempt_error("https://github.com/acme/repo.git", error) is None


def test_classify_create_attempt_error_reads_the_local_failures_by_type() -> None:
    url = "https://github.com/acme/repo.git"
    assert (
        classify_create_attempt_error(url, GitOperationError("git checkout failed for ref 'nope' (exit code 1)"))
        is CreateAttemptErrorKind.BRANCH_CHECKOUT_FAILED
    )
    assert (
        classify_create_attempt_error("/no/such/dir", LocalRepoPathMissingError("Local path does not exist: /no"))
        is CreateAttemptErrorKind.LOCAL_PATH_MISSING
    )
    assert (
        classify_create_attempt_error(
            url, CreateTargetUnresolvedError("IMBUE_CLOUD mode requires imbue_cloud_account")
        )
        is CreateAttemptErrorKind.TARGET_UNRESOLVED
    )
    assert (
        classify_create_attempt_error(url, CreateOutcomeUnknownError("mngr create exited 0 but ..."))
        is CreateAttemptErrorKind.OUTCOME_UNKNOWN
    )
    assert (
        classify_create_attempt_error(url, TemplateMngrPinError("the template's pyproject.toml is not valid TOML"))
        is CreateAttemptErrorKind.TEMPLATE_UNREADABLE
    )


def _failed_mngr_create(jsonl_error_event: str) -> MngrCommandError:
    """The error a failed ``mngr create`` raises after printing ``jsonl_error_event``."""
    capture = _CreateEventCapture()
    capture(jsonl_error_event, is_stdout=True)
    return _mngr_create_failure(1, "", "Error: refused", capture)


def test_classify_create_attempt_error_names_each_provider_refusal_by_its_error_class() -> None:
    url = "https://github.com/acme/repo.git"
    for error_class, expected in (
        ("ProviderUnavailableError", CreateAttemptErrorKind.PROVIDER_UNAVAILABLE),
        ("HostNameConflictError", CreateAttemptErrorKind.NAME_TAKEN),
        ("ImbueCloudEmailNotVerifiedError", CreateAttemptErrorKind.EMAIL_NOT_VERIFIED),
        ("ImbueCloudAccountSuspendedError", CreateAttemptErrorKind.ACCOUNT_SUSPENDED),
        ("ImbueCloudClientTooOldError", CreateAttemptErrorKind.CLIENT_TOO_OLD),
        ("ImbueCloudLeaseUnavailableError", CreateAttemptErrorKind.NO_CLOUD_CAPACITY),
    ):
        error = _failed_mngr_create(json.dumps({"event": "error", "error_class": error_class, "message": "no"}))
        assert classify_create_attempt_error(url, error) is expected, error_class
    unknown = _failed_mngr_create('{"event": "error", "error_class": "ConfigParseError", "message": "merge"}')
    assert classify_create_attempt_error(url, unknown) is None


def test_a_quota_refusal_carries_its_limit_and_a_zero_limit_reads_as_the_guest_refusal() -> None:
    """The limit rides mngr's JSONL error event as structured details; the guest
    plan grants nothing, so its refusal is the one with a zero limit."""
    url = "https://github.com/acme/repo.git"
    over_limit = _failed_mngr_create(
        json.dumps(
            {
                "event": "error",
                "error_class": "ImbueCloudQuotaExceededError",
                "message": "Quota exceeded: this account allows 2 remote workspaces and 2 are already in use.",
                "details": {"entitlement": "max_remote_workspaces", "limit": 2.0, "current": 2.0},
            }
        )
    )
    assert classify_create_attempt_error(url, over_limit) is CreateAttemptErrorKind.QUOTA_EXCEEDED
    assert quota_refusal_of(over_limit) == CreateAttemptQuotaRefusal(entitlement="max_remote_workspaces", limit=2.0)

    guest_refusal = _failed_mngr_create(
        json.dumps(
            {
                "event": "error",
                "error_class": "ImbueCloudQuotaExceededError",
                "message": "This account is on the waitlist.",
                "details": {"entitlement": "max_remote_workspaces", "limit": 0, "current": 0},
            }
        )
    )
    assert classify_create_attempt_error(url, guest_refusal) is CreateAttemptErrorKind.WAITLISTED

    # An older mngr that sends no details leaves the refusal unclassified rather than guessing.
    without_details = _failed_mngr_create(
        '{"event": "error", "error_class": "ImbueCloudQuotaExceededError", "message": "Quota exceeded"}'
    )
    assert classify_create_attempt_error(url, without_details) is None
    assert quota_refusal_of(without_details) is None


def test_redact_url_credentials_strips_userinfo_for_schemed_urls() -> None:
    # Assembled at runtime so no credential-shaped URL literal sits in the source.
    userinfo = ":".join(("x-access-token", "tok"))
    assert _redact_url_credentials(f"https://{userinfo}@github.com/user/repo") == "https://github.com/user/repo"
    assert _redact_url_credentials("https://github.com/user/repo") == "https://github.com/user/repo"


def test_build_mngr_create_command_lifts_latchkey_env_to_host_env_flags() -> None:
    """``_build_mngr_create_command`` lifts each entry of ``latchkey_env`` into a ``--host-env`` flag.

    The shape of the env (which keys are set, which URL is used, etc.) is decided
    upstream by ``prepare_agent_latchkey``; this command-builder just plumbs
    whatever it gets through to ``mngr create``. The plugin's
    ``agent_setup_test.py`` covers all the per-mode permutations.

    ``--host-env`` (not ``--env``) is used so the wiring is written to the
    new host's env file once and every agent that ever runs on the host
    inherits the same gateway URL / password / JWT.
    """
    command = _build_mngr_create_command(
        launch_mode=LaunchMode.DOCKER,
        host_name=HostName("hello"),
        latchkey_env={
            "LATCHKEY_GATEWAY": "http://127.0.0.1:1989",
            "LATCHKEY_GATEWAY_PASSWORD": "sup3rs3cret",
            "LATCHKEY_GATEWAY_PERMISSIONS_OVERRIDE": "eyJhbGc.fake.jwt",
            "LATCHKEY_DISABLE_COUNTING": "1",
        },
    )
    assert "LATCHKEY_GATEWAY=http://127.0.0.1:1989" in command
    assert "LATCHKEY_GATEWAY_PASSWORD=sup3rs3cret" in command
    assert "LATCHKEY_GATEWAY_PERMISSIONS_OVERRIDE=eyJhbGc.fake.jwt" in command
    assert "LATCHKEY_DISABLE_COUNTING=1" in command

    # Each latchkey entry must be preceded by ``--host-env`` (not ``--env``)
    # so every agent on the host shares the same gateway wiring.
    latchkey_keys = {
        "LATCHKEY_GATEWAY",
        "LATCHKEY_GATEWAY_PASSWORD",
        "LATCHKEY_GATEWAY_PERMISSIONS_OVERRIDE",
        "LATCHKEY_DISABLE_COUNTING",
    }
    for index, arg in enumerate(command):
        if any(arg.startswith(f"{key}=") for key in latchkey_keys):
            assert index > 0
            assert command[index - 1] == "--host-env", (
                f"Latchkey arg {arg!r} should be passed via --host-env, got {command[index - 1]!r}"
            )


@pytest.mark.parametrize(
    ("value", "is_restricting"),
    [
        ("--offline", True),
        ("offline", True),
        ("--cidr-allowlist=10.0.0.0/8", True),
        ("'--cidr-allowlist 10.0.0.0/8'", True),
        ("cidr_allowlist=10.0.0.0/8", True),
        ("--region=us-east", False),
        ("--timeout=3600", False),
        ("'--cpu 16'", False),
        ("", False),
    ],
)
def test_is_network_restricting_build_arg_recognizes_modals_offline_and_cidr_allowlist(
    value: str, is_restricting: bool
) -> None:
    assert is_network_restricting_build_arg(value) is is_restricting


def test_network_restricted_label_is_stamped_only_when_a_build_arg_restricts_the_network() -> None:
    restricted = ["mngr", "create", "a@b.modal", "-b", "--region=us-east", "-b", "--offline"]
    assert network_restricted_label_args(restricted) == ["--label", f"{NETWORK_RESTRICTED_LABEL}=true"]
    # A ``--offline`` that is not a ``-b`` value (a positional, say) restricts nothing.
    assert network_restricted_label_args(["mngr", "create", "--offline", "-b", "--region=us-east"]) == []
    assert network_restricted_label_args(["mngr", "create", "-b"]) == []


def test_modal_create_command_carries_no_network_restricted_label_today() -> None:
    """The create form has no restricted-network option, so a Modal create restricts nothing and stamps no label."""
    command = _build_mngr_create_command(
        launch_mode=LaunchMode.MODAL,
        host_name=HostName("hello"),
        cloud_account="modal_0123456789abcdef",
        region="us-east",
        modal_sandbox_timeout_seconds=3600,
    )
    assert "--region=us-east" in command
    assert not any(arg.startswith(f"{NETWORK_RESTRICTED_LABEL}=") for arg in command)


def _host_env_host_dir(command: Sequence[str]) -> str:
    """The ``MNGR_HOST_DIR`` a create command writes into the new host's env file."""
    values = [
        command[index + 1].removeprefix("MNGR_HOST_DIR=")
        for index, arg in enumerate(command[:-1])
        if arg == "--host-env" and command[index + 1].startswith("MNGR_HOST_DIR=")
    ]
    assert len(values) == 1, command
    return values[0]


def test_remote_create_commands_name_the_workspace_host_dir_in_the_host_env() -> None:
    """Every remote provider block keeps mngr's data at the workspace layout's host dir, Modal included."""
    for mode in (LaunchMode.DOCKER, LaunchMode.LIMA, LaunchMode.VULTR):
        command = _build_mngr_create_command(launch_mode=mode, host_name=HostName("hello"))
        assert _host_env_host_dir(command) == WORKSPACE_HOST_DIR, mode
    modal_command = _build_mngr_create_command(
        launch_mode=LaunchMode.MODAL,
        host_name=HostName("hello"),
        cloud_account="modal_0123456789abcdef",
        modal_sandbox_timeout_seconds=3600,
    )
    assert _host_env_host_dir(modal_command) == WORKSPACE_HOST_DIR


def test_create_command_secrets_are_masked_for_logging() -> None:
    """The command ``run_mngr_create`` renders into the ``Running:`` log line masks the
    latchkey gateway password and permissions-override JWT while keeping the flag, the
    variable names, and the non-secret gateway URL / counting flag intact.

    This mirrors exactly what the log site does: build the real command, then run it
    through :func:`redact_secret_env_assignments` with the latchkey secret-name set
    before joining it for the log.
    """
    command = _build_mngr_create_command(
        launch_mode=LaunchMode.DOCKER,
        host_name=HostName("hello"),
        latchkey_env={
            "LATCHKEY_GATEWAY": "http://127.0.0.1:1989",
            "LATCHKEY_GATEWAY_PASSWORD": "sup3rs3cret",
            "LATCHKEY_GATEWAY_PERMISSIONS_OVERRIDE": "eyJhbGc.fake.jwt",
            "LATCHKEY_DISABLE_COUNTING": "1",
        },
    )

    loggable = redact_secret_env_assignments(command, secret_env_var_names=SECRET_LATCHKEY_ENV_VAR_NAMES)
    rendered = " ".join(loggable)

    # The two secrets must not survive into the log rendering.
    assert "sup3rs3cret" not in rendered
    assert "eyJhbGc.fake.jwt" not in rendered
    assert "LATCHKEY_GATEWAY_PASSWORD=***" in loggable
    assert "LATCHKEY_GATEWAY_PERMISSIONS_OVERRIDE=***" in loggable
    # The non-secret wiring stays legible so the log remains diagnostic.
    assert "LATCHKEY_GATEWAY=http://127.0.0.1:1989" in loggable
    assert "LATCHKEY_DISABLE_COUNTING=1" in loggable
    # The real command handed to the subprocess is untouched.
    assert "LATCHKEY_GATEWAY_PASSWORD=sup3rs3cret" in command


def test_build_mngr_create_command_attaches_color_label_when_provided() -> None:
    """The create form's color picker passes a hex through; the command builder
    lifts it into a --label color=<hex> flag alongside the existing
    workspace / is_primary / user_created labels so the workspace ships
    with its color from create time onward (no post-create write needed)."""
    command = _build_mngr_create_command(
        launch_mode=LaunchMode.DOCKER,
        host_name=HostName("hello"),
        color="#0b292b",
    )
    # The label must be expressed as two consecutive argv tokens so the
    # CLI parser binds the value to ``-l``/``--label``.
    joined = " ".join(command)
    assert "--label color=#0b292b" in joined


def test_build_mngr_create_command_omits_color_label_when_unset() -> None:
    command = _build_mngr_create_command(
        launch_mode=LaunchMode.DOCKER,
        host_name=HostName("hello"),
    )
    joined = " ".join(command)
    assert "color=" not in joined


def test_build_mngr_create_command_points_lima_at_prebaked_image_when_provided() -> None:
    """A resolved pre-baked image path is lifted into a ``-S providers.lima.default_image_url_*`` override."""
    command = _build_mngr_create_command(
        launch_mode=LaunchMode.LIMA,
        host_name=HostName("hello"),
        prebaked_lima_image_raw_path=Path("/data/lima-images/image.raw"),
    )
    joined = " ".join(command)
    assert "-S providers.lima.default_image_url_" in joined
    assert "/data/lima-images/image.raw" in joined


def test_build_mngr_create_command_omits_prebaked_image_override_when_unset() -> None:
    command = _build_mngr_create_command(
        launch_mode=LaunchMode.LIMA,
        host_name=HostName("hello"),
    )
    assert "default_image_url" not in " ".join(command)


def test_build_mngr_create_command_stamps_original_minds_version_label() -> None:
    """The resolved template ref is stamped as an immutable
    ``original_minds_version`` label so the version API can report what
    version the machine was created at even when it is offline."""
    command = _build_mngr_create_command(
        launch_mode=LaunchMode.DOCKER,
        host_name=HostName("hello"),
        original_minds_version="minds-v0.3.3",
    )
    joined = " ".join(command)
    assert "--label original_minds_version=minds-v0.3.3" in joined


def test_build_mngr_create_command_omits_version_label_when_unset() -> None:
    command = _build_mngr_create_command(
        launch_mode=LaunchMode.DOCKER,
        host_name=HostName("hello"),
    )
    joined = " ".join(command)
    assert "original_minds_version=" not in joined


def test_build_mngr_create_command_stamps_original_branch_label() -> None:
    """The create-time branch/tag is stamped as an immutable ``original_branch``
    label so the machine detail API can report which branch it was created
    from even when the machine is offline."""
    command = _build_mngr_create_command(
        launch_mode=LaunchMode.DOCKER,
        host_name=HostName("hello"),
        original_branch="feature/my-branch",
    )
    joined = " ".join(command)
    assert "--label original_branch=feature/my-branch" in joined


def test_build_mngr_create_command_omits_branch_label_when_unset() -> None:
    command = _build_mngr_create_command(
        launch_mode=LaunchMode.DOCKER,
        host_name=HostName("hello"),
    )
    joined = " ".join(command)
    assert "original_branch=" not in joined


def test_build_mngr_create_command_stamps_the_launch_mode_and_instance_type_labels() -> None:
    """The placement is stamped so the workspace listing can report it to an agent inside,
    which cannot read the instance type off the sandbox."""
    command = _build_mngr_create_command(
        launch_mode=LaunchMode.AWS,
        host_name=HostName("hello"),
        region="us-west-2",
        cloud_account=_AWS_CONNECTION,
        instance_type="t3.2xlarge",
    )
    joined = " ".join(command)
    assert "--label launch_mode=AWS" in joined
    assert "--label instance_type=t3.2xlarge" in joined


def test_build_mngr_create_command_omits_the_instance_type_label_when_none_was_named() -> None:
    command = _build_mngr_create_command(
        launch_mode=LaunchMode.DOCKER,
        host_name=HostName("hello"),
    )
    joined = " ".join(command)
    assert "--label launch_mode=DOCKER" in joined
    assert "instance_type=" not in joined


def test_build_mngr_create_command_does_not_inject_minds_api_key() -> None:
    """The per-agent ``MINDS_API_KEY`` is gone.

    There is now exactly one ``MINDS_API_KEY`` per Imbue Studio installation;
    the latchkey gateway's ``minds-api-proxy`` extension adds it as
    ``Authorization: Bearer <key>`` on every forwarded request, and the
    agent itself never sees the value. ``_build_mngr_create_command``
    must therefore neither generate nor reference it -- whether via
    ``--env`` or ``--host-env``.
    """
    for mode, account in (
        (LaunchMode.DOCKER, None),
        (LaunchMode.LIMA, None),
        (LaunchMode.VULTR, None),
        (LaunchMode.IMBUE_CLOUD, _USER_ID),
    ):
        command = _build_mngr_create_command(
            launch_mode=mode,
            host_name=HostName("hello"),
            imbue_cloud_user_id=account,
        )
        joined = " ".join(command)
        assert "MINDS_API_KEY" not in joined, f"{mode}: command must not mention MINDS_API_KEY"


def test_build_mngr_create_command_forwards_fast_mode_for_imbue_cloud() -> None:
    command = _build_mngr_create_command(
        launch_mode=LaunchMode.IMBUE_CLOUD,
        host_name=HostName("hello"),
        imbue_cloud_user_id=_USER_ID,
        imbue_cloud_fast_mode="require",
    )
    # The fast_mode knob must reach mngr as a -b build arg.
    assert "-b" in command
    assert "fast_mode=require" in command


def test_build_mngr_create_command_omits_fast_mode_when_unset() -> None:
    command = _build_mngr_create_command(
        launch_mode=LaunchMode.IMBUE_CLOUD,
        host_name=HostName("hello"),
        imbue_cloud_user_id=_USER_ID,
    )
    joined = " ".join(command)
    assert "fast_mode" not in joined


def test_build_mngr_create_command_forwards_region_for_imbue_cloud() -> None:
    command = _build_mngr_create_command(
        launch_mode=LaunchMode.IMBUE_CLOUD,
        host_name=HostName("hello"),
        imbue_cloud_user_id=_USER_ID,
        region="US-WEST-OR",
    )
    # The explicit region must reach mngr as a hard -b region= build arg.
    assert "region=US-WEST-OR" in command


def test_build_mngr_create_command_modal_targets_modal_provider() -> None:
    """Modal addresses the connection instance the create names (Modal is a connection, not ambient)."""
    modal_connection = f"modal_{uuid4().hex}"
    command = _build_mngr_create_command(
        launch_mode=LaunchMode.MODAL,
        host_name=HostName("hello"),
        cloud_account=modal_connection,
    )
    assert f"system-services@hello.{modal_connection}" in command
    assert "system-services@hello.modal" not in command
    # Same remote shape as vultr/aws: new host + main + modal templates.
    assert "--new-host" in command
    assert command.count("--template") == 2
    assert "modal" in command
    assert "main" in command
    # No --reuse (that is only for imbue_cloud pool adoption).
    assert "--reuse" not in command


def test_build_mngr_create_command_passes_no_region_flag_for_an_unplaced_modal_create() -> None:
    modal_connection = f"modal_{uuid4().hex}"
    unplaced = _build_mngr_create_command(
        launch_mode=LaunchMode.MODAL,
        host_name=HostName("hello"),
        cloud_account=modal_connection,
        region="",
    )
    assert not any("--region=" in part for part in unplaced)
    placed = _build_mngr_create_command(
        launch_mode=LaunchMode.MODAL,
        host_name=HostName("hello"),
        cloud_account=modal_connection,
        region="eu-west",
    )
    assert any("--region=eu-west" in part for part in placed)


def test_build_mngr_create_command_forwards_region_for_vultr() -> None:
    command = _build_mngr_create_command(
        launch_mode=LaunchMode.VULTR,
        host_name=HostName("hello"),
        region="lhr",
    )
    # Vultr takes the region as the --vultr-region build arg.
    assert "--vultr-region=lhr" in command


def test_build_mngr_create_command_aws_address_encodes_cloud_account() -> None:
    """AWS is connection-only: the address selects the connection instance."""
    command = _build_mngr_create_command(
        launch_mode=LaunchMode.AWS,
        host_name=HostName("hello"),
        region="us-west-2",
        cloud_account=_AWS_CONNECTION,
    )
    assert f"system-services@hello.{_AWS_CONNECTION}" in command
    assert "aws" in command
    assert "--template" in command


def test_build_mngr_create_command_forwards_region_for_aws() -> None:
    command = _build_mngr_create_command(
        launch_mode=LaunchMode.AWS,
        host_name=HostName("hello"),
        region="eu-west-1",
        cloud_account=_AWS_CONNECTION,
    )
    # AWS confirms the account's pinned placement with a matching build arg.
    assert "--aws-region=eu-west-1" in command


def test_build_mngr_create_command_aws_requires_cloud_account() -> None:
    with pytest.raises(MngrCommandError, match="AWS mode requires a cloud account"):
        _build_mngr_create_command(
            launch_mode=LaunchMode.AWS,
            host_name=HostName("hello"),
            region="us-west-2",
        )


def test_provider_instance_name_for_launch_local_backends() -> None:
    """The single-instance local/VPS backends map to their bare provider name."""
    assert provider_instance_name_for_launch(LaunchMode.DOCKER) == "docker"
    assert provider_instance_name_for_launch(LaunchMode.LIMA) == "lima"
    assert provider_instance_name_for_launch(LaunchMode.VULTR) == "vultr"


def test_launch_mode_for_provider_name_inverts_the_create_target() -> None:
    """The listing reads an unstamped workspace's mode off its provider instance, so every create target maps back."""
    connection_hex = uuid4().hex
    assert launch_mode_for_provider_name("docker") is LaunchMode.DOCKER
    assert launch_mode_for_provider_name("lima") is LaunchMode.LIMA
    assert launch_mode_for_provider_name("vultr") is LaunchMode.VULTR
    assert launch_mode_for_provider_name(imbue_cloud_provider_name_for_user("11111111-1111")) is LaunchMode.IMBUE_CLOUD
    assert launch_mode_for_provider_name(f"aws_{connection_hex}") is LaunchMode.AWS
    assert launch_mode_for_provider_name(f"gcp_{connection_hex}") is LaunchMode.GCP
    assert launch_mode_for_provider_name(f"azure_{connection_hex}") is LaunchMode.AZURE
    assert launch_mode_for_provider_name(f"modal_{connection_hex}") is LaunchMode.MODAL


def test_launch_mode_for_provider_name_is_none_for_a_provider_minds_does_not_create_on() -> None:
    assert launch_mode_for_provider_name("aws-us-west-2") is None
    assert launch_mode_for_provider_name("ssh") is None


@pytest.mark.parametrize("launch_mode", [LaunchMode.DOCKER, LaunchMode.LIMA, LaunchMode.MODAL])
def test_latchkey_gateway_location_for_launch_uses_desktop(launch_mode: LaunchMode) -> None:
    assert latchkey_gateway_location_for_launch(launch_mode) is LatchkeyGatewayLocation.DESKTOP


@pytest.mark.parametrize(
    "launch_mode",
    [
        LaunchMode.VULTR,
        LaunchMode.IMBUE_CLOUD,
        LaunchMode.AWS,
        LaunchMode.GCP,
        LaunchMode.AZURE,
    ],
)
def test_latchkey_gateway_location_for_launch_uses_vps(launch_mode: LaunchMode) -> None:
    assert latchkey_gateway_location_for_launch(launch_mode) is LatchkeyGatewayLocation.VPS


@pytest.mark.parametrize(
    ("launch_mode", "cloud_account"),
    [
        (LaunchMode.VULTR, None),
        (LaunchMode.IMBUE_CLOUD, None),
        (LaunchMode.AWS, _AWS_CONNECTION),
        (LaunchMode.GCP, "gcp_" + "0" * 32),
        (LaunchMode.AZURE, "azure_" + "0" * 32),
    ],
    ids=["vultr", "imbue_cloud", "aws", "gcp", "azure"],
)
def test_build_mngr_create_command_marks_the_machine_for_the_doorway(
    launch_mode: LaunchMode, cloud_account: str | None, tmp_path: Path
) -> None:
    command = _build_mngr_create_command(
        launch_mode=launch_mode,
        host_name=HostName("hello"),
        imbue_cloud_user_id="user-1",
        cloud_account=cloud_account,
        is_machine_on_doorway=True,
    )

    outer_command = command[command.index("--post-host-create-outer-command") + 1]
    assert outer_command == doorway_machine_marking_command()
    # What the command does on the machine, run against a scratch root in place of ``/``.
    assert "/etc/mngr-machine/generation" in outer_command
    generation_file = tmp_path / "etc" / "mngr-machine" / "generation"
    scratch_command = outer_command.replace("/etc/mngr-machine", str(generation_file.parent))
    completed = subprocess.run(["sh", "-c", scratch_command], capture_output=True, text=True, check=False)
    assert completed.returncode == 0, completed.stderr
    assert generation_file.read_text() == "2\n"
    assert [path.name for path in generation_file.parent.iterdir()] == ["generation"]


def test_build_mngr_create_command_leaves_the_machine_unmarked_unless_asked() -> None:
    command = _build_mngr_create_command(launch_mode=LaunchMode.VULTR, host_name=HostName("hello"))

    assert "--post-host-create-outer-command" not in command


@pytest.mark.parametrize("launch_mode", [LaunchMode.DOCKER, LaunchMode.LIMA, LaunchMode.MODAL])
def test_build_mngr_create_command_refuses_the_doorway_for_a_mode_with_no_machine_of_its_own(
    launch_mode: LaunchMode,
) -> None:
    with pytest.raises(MngrCommandError, match="no machine of its own"):
        _build_mngr_create_command(
            launch_mode=launch_mode,
            host_name=HostName("hello"),
            cloud_account=f"modal_{uuid4().hex}" if launch_mode is LaunchMode.MODAL else None,
            is_machine_on_doorway=True,
        )


def test_provider_instance_name_for_launch_aws_uses_cloud_account() -> None:
    """AWS resolves only through a connection instance name."""
    assert provider_instance_name_for_launch(LaunchMode.AWS, cloud_account=_AWS_CONNECTION) == _AWS_CONNECTION


def test_provider_instance_name_for_launch_aws_requires_cloud_account() -> None:
    with pytest.raises(MngrCommandError, match="AWS mode requires a cloud account"):
        provider_instance_name_for_launch(LaunchMode.AWS)


def test_provider_instance_name_for_launch_imbue_cloud_is_per_account() -> None:
    """Imbue Cloud is per-account; the instance carries the full user id, never an email."""
    assert (
        provider_instance_name_for_launch(LaunchMode.IMBUE_CLOUD, imbue_cloud_user_id=_USER_ID)
        == f"imbue_cloud_{_USER_ID}"
    )


def test_provider_instance_name_for_launch_imbue_cloud_requires_account() -> None:
    with pytest.raises(MngrCommandError, match="IMBUE_CLOUD mode requires imbue_cloud_user_id"):
        provider_instance_name_for_launch(LaunchMode.IMBUE_CLOUD)


def test_provider_instance_name_for_launch_modal_requires_a_connection() -> None:
    """Modal is a connection with credentials, not an ambient provider."""
    with pytest.raises(MngrCommandError, match="MODAL mode requires a cloud account"):
        provider_instance_name_for_launch(LaunchMode.MODAL)
    modal_connection = f"modal_{uuid4().hex}"
    assert provider_instance_name_for_launch(LaunchMode.MODAL, cloud_account=modal_connection) == modal_connection


def test_provider_instance_name_matches_create_address() -> None:
    """The create address suffix must equal the helper's instance name.

    The availability check scopes "taken" to ``provider_instance_name_for_launch``,
    so it has to be exactly the provider the create address selects -- otherwise
    the live check and the create-time conflict check would disagree.
    """
    instance = provider_instance_name_for_launch(LaunchMode.IMBUE_CLOUD, imbue_cloud_user_id=_USER_ID)
    command = _build_mngr_create_command(
        launch_mode=LaunchMode.IMBUE_CLOUD,
        host_name=HostName("hello"),
        imbue_cloud_user_id=_USER_ID,
    )
    assert f"system-services@hello.{instance}" in command


def test_run_mngr_aws_prepare_requires_region() -> None:
    # prepare runs before the create-command builder in the AWS create flow, so
    # it must reject an empty region with the same message rather than shelling
    # out to ``mngr aws prepare --provider aws_<hex> --region ''``.
    with pytest.raises(MngrCommandError, match="AWS mode requires a region"):
        run_mngr_aws_prepare("", _AWS_CONNECTION)


def test_build_mngr_create_command_omits_region_when_unset() -> None:
    command = _build_mngr_create_command(
        launch_mode=LaunchMode.IMBUE_CLOUD,
        host_name=HostName("hello"),
        imbue_cloud_user_id=_USER_ID,
    )
    joined = " ".join(command)
    assert "region=" not in joined


def test_build_mngr_create_command_ignores_region_for_docker() -> None:
    # Region is meaningful only for region-bearing providers; DOCKER drops it.
    command = _build_mngr_create_command(
        launch_mode=LaunchMode.DOCKER,
        host_name=HostName("hello"),
        region="US-WEST-OR",
    )
    joined = " ".join(command)
    assert "region=" not in joined and "vultr-region" not in joined


def test_build_mngr_create_command_docker_runsc_stacks_gvisor_overlay() -> None:
    """``DockerRuntime.RUNSC`` stacks the ``docker_runsc`` overlay on the docker template.

    The overlay reuses the docker template body and only flips the provider's
    container runtime to runsc, so the host runs under gVisor.
    """
    command = _build_mngr_create_command(
        launch_mode=LaunchMode.DOCKER,
        host_name=HostName("hello"),
        docker_runtime=DockerRuntime.RUNSC,
    )
    # The base docker template is always present; the runsc overlay is stacked
    # immediately after it.
    assert command.count("--template") >= 3
    docker_idx = command.index("docker")
    assert command[docker_idx - 1] == "--template"
    runsc_idx = command.index("docker_runsc")
    assert command[runsc_idx - 1] == "--template"
    # Order matters: the overlay must come AFTER the base so its provider
    # setting wins the stack.
    assert runsc_idx > docker_idx


def test_build_mngr_create_command_docker_runc_omits_gvisor_overlay() -> None:
    """``DockerRuntime.RUNC`` (the docker template's default) adds no extra template."""
    command = _build_mngr_create_command(
        launch_mode=LaunchMode.DOCKER,
        host_name=HostName("hello"),
        docker_runtime=DockerRuntime.RUNC,
    )
    assert "docker" in command
    assert "docker_runsc" not in command


@pytest.mark.witnesses("machine-size.create-size-reaches-the-provider")
@pytest.mark.parametrize(
    ("launch_mode", "expected_args"),
    [
        (LaunchMode.DOCKER, ["-s", "--cpus=4", "-s", "--memory=16g"]),
        (LaunchMode.LIMA, ["-s", "--cpus=4", "-s", "--memory=16", "-S", "providers.lima.host_data_disk_size=200GiB"]),
        (LaunchMode.MODAL, ["-b", "cpu=4", "-b", "memory=16"]),
        # The clouds take the root disk alone; CPUs and RAM ride the instance type.
        (LaunchMode.AWS, ["-b", "--aws-root-disk-gb=200"]),
        (LaunchMode.GCP, ["-b", "--gcp-root-disk-gb=200"]),
        (LaunchMode.AZURE, ["-b", "--azure-root-disk-gb=200"]),
    ],
)
def test_build_mngr_create_command_passes_the_machine_size_in_the_providers_own_flags(
    launch_mode: LaunchMode, expected_args: list[str]
) -> None:
    # Modal and the clouds are reachable only through a connection; the local modes ignore the account.
    connection_by_mode = {
        LaunchMode.MODAL: "modal_" + "0" * 32,
        LaunchMode.AWS: _AWS_CONNECTION,
        LaunchMode.GCP: "gcp_" + "0" * 32,
        LaunchMode.AZURE: "azure_" + "0" * 32,
    }
    command = _build_mngr_create_command(
        launch_mode=launch_mode,
        host_name=HostName("hello"),
        machine_size=narrow_machine_size_to_launch_mode(
            MachineSizeSelection(cpu_count=4, memory_gb=16, disk_gb=200), launch_mode
        ),
        region="us-west-2" if launch_mode in connection_by_mode else None,
        cloud_account=connection_by_mode.get(launch_mode),
    )
    rendered = " ".join(command)
    assert " ".join(expected_args) in rendered
    # The size follows the templates, so it is what docker and lima keep as the last spelling of each flag.
    assert rendered.index("--template") < rendered.index(expected_args[1])


def test_build_mngr_create_command_passes_the_modal_sandbox_timeout_as_a_build_arg() -> None:
    connection = "modal_" + "0" * 32
    command = _build_mngr_create_command(
        launch_mode=LaunchMode.MODAL,
        host_name=HostName("hello"),
        cloud_account=connection,
        modal_sandbox_timeout_seconds=10710,
    )
    timeout_index = command.index("--timeout=10710")
    assert command[timeout_index - 1] == "-b"
    # Never as a settings override: a connection instance name is not a backend
    # the standalone -S parse knows, so mngr would refuse the create outright.
    assert not any(arg.startswith("providers.") for arg in command)

    without_override = _build_mngr_create_command(
        launch_mode=LaunchMode.MODAL, host_name=HostName("hello"), cloud_account=connection
    )
    assert not any(arg.startswith("--timeout=") for arg in without_override)


def test_build_mngr_create_command_passes_no_size_flags_when_none_was_chosen() -> None:
    command = _build_mngr_create_command(launch_mode=LaunchMode.DOCKER, host_name=HostName("hello"))
    assert "-s" not in command
    assert not any(token.startswith("--cpus") or token.startswith("--memory") for token in command)


@pytest.mark.parametrize("docker_runtime", [DockerRuntime.RUNC, DockerRuntime.RUNSC])
def test_build_mngr_create_command_runtime_ignored_for_non_docker(docker_runtime: DockerRuntime) -> None:
    """The runsc overlay is docker-only -- other launch modes never receive it."""
    command = _build_mngr_create_command(
        launch_mode=LaunchMode.LIMA,
        host_name=HostName("hello"),
        docker_runtime=docker_runtime,
    )
    assert "docker_runsc" not in command


def test_build_mngr_create_command_omits_latchkey_when_env_is_empty() -> None:
    """Empty / ``None`` ``latchkey_env`` opts the host out of latchkey wiring entirely."""
    for latchkey_env in (None, {}):
        command = _build_mngr_create_command(
            launch_mode=LaunchMode.DOCKER,
            host_name=HostName("hello"),
            latchkey_env=latchkey_env,
        )
        joined = " ".join(command)
        assert "LATCHKEY_GATEWAY" not in joined
        assert "LATCHKEY_DISABLE_COUNTING" not in joined


@pytest.mark.parametrize("launch_mode", [LaunchMode.DOCKER, LaunchMode.LIMA, LaunchMode.VULTR])
def test_build_mngr_create_command_non_imbue_cloud_passes_new_host_without_reuse(
    launch_mode: LaunchMode,
) -> None:
    """Non-IMBUE_CLOUD modes express "fresh host" via ``--new-host`` and never pass ``--reuse`` / ``--update``.

    mngr's ``--reuse`` matches on agent name only (``system-services``
    here) without scoping to a host, so passing it from the create-form
    would adopt the wrong host's agent whenever any other machine
    shared the constant agent name. ``--new-host`` already encodes
    fresh-host intent; ``--reuse`` is reserved for IMBUE_CLOUD where the
    pool host comes pre-baked with a ``system-services`` agent.
    """
    command = _build_mngr_create_command(
        launch_mode=launch_mode,
        host_name=HostName("hello"),
    )
    assert "--new-host" in command
    assert "--reuse" not in command
    assert "--update" not in command
    assert "--template" in command
    assert "main" in command
    assert "--message" not in command
    # Imbue Studio no longer pre-generates an agent id; mngr generates one and we
    # parse it out of the JSONL ``created`` event in run_mngr_create.
    assert "--id" not in command
    # We always emit JSONL so the canonical agent id can be parsed from the
    # trailing ``"event": "created"`` line.
    assert "--format" in command
    assert "jsonl" in command


def test_build_mngr_create_command_imbue_cloud_targets_account_provider() -> None:
    command = _build_mngr_create_command(
        launch_mode=LaunchMode.IMBUE_CLOUD,
        host_name=HostName("hello"),
        imbue_cloud_user_id=_USER_ID,
        imbue_cloud_repo_url="https://github.com/imbue-ai/default-workspace-template",
        imbue_cloud_branch_or_tag="v1.2.3",
    )
    joined = " ".join(command)
    # Address points at the imbue_cloud_<user id> provider so mngr routes
    # create_host to ImbueCloudProvider. The agent name is now the constant
    # ``system-services``; the user's input drives the host name.
    assert f"system-services@hello.imbue_cloud_{_USER_ID}" in joined
    # IMBUE_CLOUD passes ``--reuse`` because the bake's services agent
    # is named ``system-services`` too, which mngr's pre-flight "agent
    # already exists on this host" check would otherwise reject. It
    # does NOT pass ``--update`` (the adopt path in
    # ``ImbueCloudHost.create_agent_state`` already patches the agent
    # in place; ``--update`` would re-run the bake's file-transfer
    # provisioning unnecessarily). No ``--id`` either: the canonical
    # id is parsed from the JSONL ``created`` event.
    assert "--id" not in command
    assert "--reuse" in command
    assert "--update" not in command
    # Lease attributes flow through --build-arg.
    assert "-b" in command
    assert "repo_url=https://github.com/imbue-ai/default-workspace-template" in command
    assert "repo_branch_or_tag=v1.2.3" in command
    # No secret env vars in argv: forwarding is declared by the DEFAULT_WORKSPACE_TEMPLATE
    # ``imbue_cloud`` template's own ``pass_host_env`` and the values live
    # in the subprocess env ``run_mngr_create`` populates.
    assert "ANTHROPIC_API_KEY" not in joined
    assert "ANTHROPIC_BASE_URL" not in joined
    assert "GH_TOKEN" not in joined
    assert "--pass-host-env" not in command
    # IMBUE_CLOUD now uses the symmetric ``--template main --template imbue_cloud``
    # shape (mirroring how DOCKER/LIMA/VULTR/AWS use ``--template main --template <provider>``).
    # The provider-specific knobs (idle_mode, pass_host_env) live in the
    # ``imbue_cloud`` template instead of being inlined here.
    assert "--template" in command
    template_args = [command[i + 1] for i, arg in enumerate(command) if arg == "--template" and i + 1 < len(command)]
    assert "main" in template_args
    assert "imbue_cloud" in template_args
    # ``--idle-mode disabled`` also moved into the template.
    assert "--idle-mode" not in command


def test_build_mngr_create_command_never_inlines_secret_env_flags() -> None:
    """Secret forwarding lives in DEFAULT_WORKSPACE_TEMPLATE, not Imbue Studio. The command line never carries
    ``--pass-(host-)env`` flags or secret values for any compute mode."""
    for mode, account in (
        (LaunchMode.DOCKER, None),
        (LaunchMode.LIMA, None),
        (LaunchMode.VULTR, None),
        (LaunchMode.IMBUE_CLOUD, _USER_ID),
    ):
        command = _build_mngr_create_command(
            launch_mode=mode,
            host_name=HostName("hello"),
            imbue_cloud_user_id=account,
        )
        joined = " ".join(command)
        assert "--pass-env" not in command, f"{mode} should not inline --pass-env"
        # IMBUE_CLOUD compute *does* still get _remote_host_env_flags() which
        # uses --pass-host-env MNGR_PREFIX -- that one is unrelated to the
        # secrets we moved into DEFAULT_WORKSPACE_TEMPLATE, so we only forbid the secret names here.
        assert "ANTHROPIC_API_KEY" not in joined, f"{mode} leaked ANTHROPIC_API_KEY"
        assert "ANTHROPIC_BASE_URL" not in joined, f"{mode} leaked ANTHROPIC_BASE_URL"
        assert "GH_TOKEN" not in joined, f"{mode} leaked GH_TOKEN"


def test_is_git_worktree_returns_false_for_nonexistent_path(tmp_path) -> None:
    assert not _is_git_worktree(tmp_path / "no-such-dir")


def _git(cwd: Path, *args: str) -> str:
    """Run a git command in ``cwd`` and return its stripped stdout."""
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _make_origin_repo_with_branch(origin: Path, branch: str) -> None:
    """Create a repo on ``main`` with a second branch ``branch`` that has its own tip.

    The branch tip has a parent commit, which is exactly the case a ``--depth 1``
    clone would turn into a shallow boundary (and thus an unpushable mirror).
    """
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    _git(origin, "config", "user.email", "test@example.com")
    _git(origin, "config", "user.name", "Test")
    (origin / "f").write_text("base\n")
    _git(origin, "add", "f")
    _git(origin, "commit", "-qm", "base commit")
    _git(origin, "checkout", "-q", "-b", branch)
    (origin / "f").write_text("on branch\n")
    _git(origin, "commit", "-qam", "branch commit")
    _git(origin, "checkout", "-q", "main")


# Times out at the 10s per-test budget while shelling out to git, under xdist
# contention on a loaded machine; passes in isolation. Retried rather than lengthened:
# the timeout is the suite-wide budget, and this test is only slow when it is
# competing, not when it is doing more work. Same shape as the group marked in
# backup_workspace_programs_test.py.
@pytest.mark.flaky
def test_clone_then_checkout_branch_is_non_shallow_and_mirror_pushable(tmp_path: Path) -> None:
    """Cloning then checking out a branch keeps full ancestry (non-shallow) and remains mirror-pushable.

    Regression for the deep-clone fix: a ``--depth 1`` clone is rejected
    by mngr create's mirror-push into the agent container ("shallow update
    not allowed"). The init + fetch implementation is non-shallow by
    default; we assert that here.

    The pair-of-calls (clone_git_repo then checkout_branch) mirrors
    production usage in :func:`AgentCreator.create_agent`.
    """
    origin = tmp_path / "origin"
    _make_origin_repo_with_branch(origin, "testing")

    dest = tmp_path / "clone"
    clone_git_repo(GitUrl("file://{}".format(origin)), dest, branch=GitBranch("testing"))
    checkout_branch(dest, GitBranch("testing"))

    # Checked out on the requested branch, with that branch's content.
    assert _git(dest, "rev-parse", "--abbrev-ref", "HEAD") == "testing"
    assert (dest / "f").read_text() == "on branch\n"
    # Clone is NOT shallow.
    assert not (dest / ".git" / "shallow").exists()

    # The mirror-push mngr create performs into the agent container's bare repo
    # must succeed -- this is what fails on a shallow clone.
    bare = tmp_path / "bare.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True, capture_output=True)
    push = subprocess.run(
        ["git", "-C", str(dest), "push", "--force", "--prune", str(bare), *GIT_MIRROR_PUSH_REFSPECS],
        capture_output=True,
        text=True,
    )
    assert push.returncode == 0, push.stderr
    assert _git(bare, "for-each-ref", "--format=%(refname:short)", "refs/heads") == "testing"


# Times out at the 10s per-test budget while shelling out to git under a loaded parallel
# run, as its sibling clone tests above do; passes alone in under a second.
@pytest.mark.flaky
def test_clone_git_repo_checks_out_working_tree(tmp_path: Path) -> None:
    """``clone_git_repo`` materialises a checked-out, tracked working tree --
    exactly what ``git clone`` produces.

    Regression for the SHA-support rewrite that swapped ``git clone`` for
    ``git init`` + ``git fetch`` and dropped the checkout, leaving an empty
    working tree. Callers that overlay a worktree via
    ``rsync_worktree_over_clone`` depend on the clone being checked out: with
    an empty tree the overlaid files land untracked and the follow-up
    ``checkout_branch`` aborts with "untracked working tree files would be
    overwritten by checkout", which silently broke every local-worktree
    create (docker, lima, smolvm).
    """
    origin = tmp_path / "origin"
    _make_origin_repo_with_branch(origin, "testing")

    dest = tmp_path / "clone"
    clone_git_repo(GitUrl("file://{}".format(origin)), dest)

    # Working tree is populated from the fetched HEAD (origin is left on main)...
    assert (dest / "f").read_text() == "base\n"
    # ...and the files are TRACKED (clean status), not untracked -- this is the
    # property the worktree overlay relies on.
    assert _git(dest, "status", "--porcelain") == ""


def test_clone_no_branch_lands_on_default_branch_and_is_mirror_pushable(tmp_path: Path) -> None:
    """Cloning a remote with no branch lands on a real local branch (the
    remote's default), so the downstream mngr-create mirror push succeeds.

    Regression for the github-URL create failure: the no-branch path used to
    leave a detached HEAD (no caller renames it, unlike the branch-given
    path), so ``refs/heads/*`` was empty and the mirror push -- which only
    pushes ``refs/heads/*`` + ``refs/tags/*`` -- failed with "No refs in
    common and none specified; doing nothing". The remote here defaults to
    ``main``; the clone must check that branch out by name.
    """
    origin = tmp_path / "origin"
    _make_origin_repo_with_branch(origin, "testing")

    dest = tmp_path / "clone"
    clone_git_repo(GitUrl("file://{}".format(origin)), dest)

    # Landed on the remote's default branch (a named branch, not detached HEAD).
    assert _git(dest, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    assert (dest / "f").read_text() == "base\n"
    assert not (dest / ".git" / "shallow").exists()

    # The mirror push mngr create performs must succeed -- this is the exact
    # operation that failed before the fix.
    bare = tmp_path / "bare.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True, capture_output=True)
    push = subprocess.run(
        ["git", "-C", str(dest), "push", "--force", "--prune", str(bare), *GIT_MIRROR_PUSH_REFSPECS],
        capture_output=True,
        text=True,
    )
    assert push.returncode == 0, push.stderr
    assert _git(bare, "for-each-ref", "--format=%(refname:short)", "refs/heads") == "main"


def test_clone_no_branch_uses_remotes_actual_default_branch_name(tmp_path: Path) -> None:
    """The no-branch clone lands on the remote's *actual* default branch name,
    not an assumed ``main``.

    Guards the choice to resolve the default branch via ``git clone`` rather
    than hardcoding ``main``: a repo whose default is ``master`` (or anything
    else) must produce a local branch with that real name, since the name
    becomes the agent's source-base branch downstream. A hardcoded ``main``
    would silently mislabel it.
    """
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "master")
    _git(origin, "config", "user.email", "test@example.com")
    _git(origin, "config", "user.name", "Test")
    (origin / "f").write_text("base\n")
    _git(origin, "add", "f")
    _git(origin, "commit", "-qm", "base commit")

    dest = tmp_path / "clone"
    clone_git_repo(GitUrl("file://{}".format(origin)), dest)

    assert _git(dest, "rev-parse", "--abbrev-ref", "HEAD") == "master"


@pytest.mark.rsync
def test_worktree_overlay_preserves_uncommitted_edits(tmp_path: Path) -> None:
    """The local-worktree create flow (clone -> rsync overlay -> checkout)
    succeeds and keeps the worktree's uncommitted edits.

    Regression for the create failure where ``clone_git_repo`` stopped
    checking out, so the overlay rsync'd files landed untracked and
    ``checkout_branch`` aborted with "untracked working tree files would be
    overwritten by checkout". Mirrors production's ordering for a git-worktree
    source on a branch (the ``minds-start`` dev flow).
    """
    origin = tmp_path / "origin"
    _make_origin_repo_with_branch(origin, "testing")

    # A real git worktree on "testing" with an UNCOMMITTED edit.
    worktree = tmp_path / "wt"
    _git(origin, "worktree", "add", "-q", str(worktree), "testing")
    (worktree / "f").write_text("uncommitted edit\n")

    dest = tmp_path / "clone"
    clone_git_repo(GitUrl("file://{}".format(worktree)), dest, branch=GitBranch("testing"))
    _rsync_worktree_over_clone(worktree, dest)
    checkout_branch(dest, GitBranch("testing"))

    assert _git(dest, "rev-parse", "--abbrev-ref", "HEAD") == "testing"
    assert (dest / "f").read_text() == "uncommitted edit\n"


# Seen timing out at the 10s mark under a parallel run, with the root
# concurrency group already EXITED -- a real git clone racing teardown under
# load rather than anything about the branch it is checking. Passes alone.
@pytest.mark.flaky
def test_clone_git_repo_raises_on_missing_branch(tmp_path: Path) -> None:
    """Requesting a branch that does not exist on a reachable remote fails at
    clone time with the ref-not-found error, not a generic clone failure."""
    origin = tmp_path / "origin"
    _make_origin_repo_with_branch(origin, "testing")

    dest = tmp_path / "clone"
    with pytest.raises(GitRefNotFoundError):
        clone_git_repo(GitUrl("file://{}".format(origin)), dest, branch=GitBranch("nonexistent"))


def test_clone_git_repo_raises_on_missing_branch_despite_a_ref_ending_in_its_name(tmp_path: Path) -> None:
    """``ls-remote`` tail-matches patterns, so a bare ``main`` probe would match
    ``refs/heads/release/main``; the probe is qualified so ``git fetch``'s
    "couldn't find remote ref main" is still reported as a missing ref."""
    origin = tmp_path / "origin"
    _make_origin_repo_with_branch(origin, "release/main")
    _git(origin, "branch", "-q", "-m", "main", "master")

    with pytest.raises(GitRefNotFoundError):
        clone_git_repo(GitUrl("file://{}".format(origin)), tmp_path / "clone", branch=GitBranch("main"))


def test_clone_git_repo_does_not_call_a_missing_commit_sha_a_missing_ref(tmp_path: Path) -> None:
    """A full SHA is never probed with ``ls-remote`` (which lists refs, not
    commits), so an unknown SHA stays a plain clone failure."""
    origin = tmp_path / "origin"
    _make_origin_repo_with_branch(origin, "testing")

    dest = tmp_path / "clone"
    with pytest.raises(GitCloneError) as exc_info:
        clone_git_repo(GitUrl("file://{}".format(origin)), dest, branch=GitBranch("0" * 40))
    assert not isinstance(exc_info.value, GitRefNotFoundError)


class _AlwaysUnauthorizedHandler(BaseHTTPRequestHandler):
    """Answers every request with 401 + a Basic challenge, like a private remote."""

    def do_GET(self) -> None:
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="test"')
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:
        del format, args


@contextmanager
def _serve_always_unauthorized_git_remote() -> Generator[GitUrl, None, None]:
    """Serve an ``_AlwaysUnauthorizedHandler`` remote on a daemon thread and yield its git URL."""
    server = HTTPServer(("127.0.0.1", 0), _AlwaysUnauthorizedHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield GitUrl("http://127.0.0.1:{}/acme/private-repo.git".format(server.server_address[1]))
    finally:
        server.shutdown()
        thread.join(timeout=5)


def test_clone_git_repo_fails_fast_with_auth_shaped_error_when_remote_requires_auth(tmp_path: Path) -> None:
    """A remote that answers with an auth challenge fails the clone quickly and
    with an authentication-shaped error, instead of hanging on a credential
    prompt: ``clone_git_repo`` runs git with terminal prompting disabled.

    The exact message varies with the machine's credential setup (no helper:
    "could not read Username ... terminal prompts disabled"; a helper that
    supplies rejected credentials: "Authentication failed"), so the assertion
    accepts either shape.
    """
    with _serve_always_unauthorized_git_remote() as url:
        with pytest.raises(GitCloneError) as exc_info:
            clone_git_repo(url, tmp_path / "clone")
    message = str(exc_info.value)
    assert "terminal prompts disabled" in message or "Authentication failed" in message, message


def test_clone_git_repo_with_a_branch_on_a_remote_that_requires_auth_is_not_a_missing_ref(tmp_path: Path) -> None:
    """When the remote never answers with its refs, the ``ls-remote`` probe
    fails too (exit 128, not 2), so the failure stays a plain clone error
    and keeps the access guidance."""
    with _serve_always_unauthorized_git_remote() as url:
        with pytest.raises(GitCloneError) as exc_info:
            clone_git_repo(url, tmp_path / "clone", branch=GitBranch("main"))
    assert not isinstance(exc_info.value, GitRefNotFoundError)


def test_clone_then_checkout_branch_accepts_full_commit_sha(tmp_path: Path) -> None:
    """``clone_git_repo(branch=<40-hex sha>)`` works -- the previous
    ``git clone --branch <sha>`` rejected SHAs outright.

    Drives a SHA pointing at the tip of the non-default branch so the
    resulting worktree must really land at that commit (not main).
    HEAD's local branch name is ``sha-<sha>`` so subsequent operations
    that type the SHA do not trigger git's "refname is ambiguous"
    warning. Mirror-push still succeeds because the fetch was
    non-shallow.
    """
    origin = tmp_path / "origin"
    _make_origin_repo_with_branch(origin, "testing")
    target_sha = _git(origin, "rev-parse", "testing")

    dest = tmp_path / "clone"
    clone_git_repo(GitUrl("file://{}".format(origin)), dest, branch=GitBranch(target_sha))
    checkout_branch(dest, GitBranch(target_sha))

    # Worktree lands at the requested commit.
    assert _git(dest, "rev-parse", "HEAD") == target_sha
    assert (dest / "f").read_text() == "on branch\n"
    # Local branch carries the sha- prefix (40-hex would otherwise warn).
    assert _git(dest, "rev-parse", "--abbrev-ref", "HEAD") == f"sha-{target_sha}"
    assert not (dest / ".git" / "shallow").exists()

    # Mirror-push must succeed.
    bare = tmp_path / "bare.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True, capture_output=True)
    push = subprocess.run(
        ["git", "-C", str(dest), "push", "--force", "--prune", str(bare), *GIT_MIRROR_PUSH_REFSPECS],
        capture_output=True,
        text=True,
    )
    assert push.returncode == 0, push.stderr


def test_clone_then_checkout_branch_accepts_annotated_tag(tmp_path: Path) -> None:
    """Annotated tags resolve through `git fetch` + `checkout -B name FETCH_HEAD` just like branches.

    This is the FALLBACK_BRANCH="minds-v0.3.1" path used by the released Imbue Studio
    binary: the input is a tag, not a branch.
    """
    origin = tmp_path / "origin"
    _make_origin_repo_with_branch(origin, "testing")
    _git(origin, "tag", "-a", "v1.0.0", "testing", "-m", "release v1.0.0")
    expected_sha = _git(origin, "rev-list", "-n1", "v1.0.0")

    dest = tmp_path / "clone"
    clone_git_repo(GitUrl("file://{}".format(origin)), dest, branch=GitBranch("v1.0.0"))
    checkout_branch(dest, GitBranch("v1.0.0"))

    assert _git(dest, "rev-parse", "HEAD") == expected_sha
    assert _git(dest, "rev-parse", "--abbrev-ref", "HEAD") == "v1.0.0"
    assert (dest / "f").read_text() == "on branch\n"


def _forward_ca_cert_path(tmp_path: Path) -> Path:
    """Where a test's plugin stand-in writes its CA certificate and the creator under test pins it."""
    return tmp_path / "forward-ca.pem"


def _fail_a_create_on_a_missing_ref(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, is_default_template: bool
) -> list[str]:
    """Run a create naming a ref its origin lacks, check it failed as GIT_REF_NOT_FOUND, and return its ERROR records.

    With ``is_default_template``, the origin is configured as the default workspace template repo.
    """
    install_stub_mngr_on_path(tmp_path / "fake-bin", monkeypatch, "exit 0")
    origin = tmp_path / "origin"
    _make_origin_repo_with_branch(origin, "testing")
    origin_url = "file://{}".format(origin)
    if is_default_template:
        monkeypatch.setenv("MINDS_USE_LOCAL_WORKSPACE_DEFAULTS", "1")
        monkeypatch.setenv("MINDS_WORKSPACE_GIT_URL", origin_url)
    creator = _make_test_creator(tmp_path)

    with capture_error_logs() as error_records:
        create_attempt_id = creator.start_create_attempt(
            origin_url, host_name="missing-ref-2165", branch="nonexistent"
        )
        _wait_until_finished(creator, create_attempt_id)
        creator.wait_for_all()

    info = creator.get_create_attempt_info(create_attempt_id)
    assert info is not None and info.status is AgentCreateAttemptStatus.FAILED
    assert info.error_kind is CreateAttemptErrorKind.GIT_REF_NOT_FOUND
    return error_records


def test_a_create_naming_a_missing_branch_fails_as_ref_not_found_without_an_error_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A branch the repository does not have is a mistake in the create's input,
    shown on the creating page: it classifies as GIT_REF_NOT_FOUND and files no
    ERROR record (ERROR records become error-tracker events)."""
    error_records = _fail_a_create_on_a_missing_ref(tmp_path, monkeypatch, is_default_template=False)
    assert error_records == []


def test_a_missing_ref_on_the_default_template_repo_still_logs_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default template's ref is the release's pinned tag, not the person's
    input, so a missing one is a broken release and must reach error reporting."""
    error_records = _fail_a_create_on_a_missing_ref(tmp_path, monkeypatch, is_default_template=True)
    assert any("Failed to create agent for create attempt" in record for record in error_records)


def _make_test_creator(
    tmp_path,
    *,
    mngr_forward_port: int = 0,
    preauth_cookie: str = "",
    is_forward_ca_configured: bool = True,
    timeout_seconds: float = 1.0,
    poll_interval_seconds: float = 0.05,
    probe_timeout_seconds: float = 0.5,
    system_interface_health_tracker: SystemInterfaceHealthTracker | None = None,
    pending_create_attempt_store: PendingCreateAttemptStore | None = None,
    mngr_binary: str | None = None,
    on_create_attempts_changed: Callable[[], None] | None = None,
    template_clone_cache: TemplateCloneCacheInterface | None = None,
    latchkey: Latchkey | None = None,
    workspace_routes: WorkspaceRoutesClient | None = None,
    imbue_cloud_cli: ImbueCloudCli | None = None,
    backup_quota_evictor_factory: Callable[[str], Callable[[], bool] | None] | None = None,
    write_profile_of_older_template: Callable[[AgentId], None] | None = None,
    note_backup_credentials_set: Callable[[AgentId], None] | None = None,
    report_backup_setup_failure: Callable[[AgentId, BackupSetupFailureKind], None] | None = None,
    app_installer: Callable[[AgentId, AppSource], AppInstallOutcome] | None = None,
) -> AgentCreator:
    paths = InstallationPaths(data_dir=tmp_path)
    cg = ConcurrencyGroup(name="agent-creator-test")
    cg.__enter__()
    return AgentCreator(
        paths=paths,
        root_concurrency_group=cg,
        template_clone_cache=template_clone_cache,
        mngr_forward_port=mngr_forward_port,
        mngr_forward_preauth_cookie=preauth_cookie,
        mngr_forward_ca_cert_path=_forward_ca_cert_path(tmp_path) if is_forward_ca_configured else None,
        workspace_ready_timeout_seconds=timeout_seconds,
        workspace_ready_poll_interval_seconds=poll_interval_seconds,
        workspace_ready_probe_timeout_seconds=probe_timeout_seconds,
        system_interface_health_tracker=system_interface_health_tracker or SystemInterfaceHealthTracker(),
        pending_create_attempt_store=pending_create_attempt_store,
        on_create_attempts_changed=on_create_attempts_changed,
        mngr_binary=mngr_binary if mngr_binary is not None else MNGR_BINARY,
        latchkey=latchkey,
        workspace_routes=workspace_routes,
        imbue_cloud_cli=imbue_cloud_cli,
        backup_quota_evictor_factory=backup_quota_evictor_factory,
        write_profile_of_older_template=write_profile_of_older_template,
        note_backup_credentials_set=note_backup_credentials_set,
        report_backup_setup_failure=report_backup_setup_failure,
        app_installer=app_installer,
        # A backup setup that fails is not tried again for five minutes in a test.
        backup_setup_retry_budget_seconds=0.0,
        backup_setup_retry_wait_seconds=0.0,
    )


def test_provision_backups_tells_the_workspaces_record_of_the_credentials_it_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The record's sync reads no change of backup credentials from the env files, so a setup that
    succeeded says what the workspace now uses."""
    install_stub_mngr_on_path(tmp_path / "fake-bin", monkeypatch, "exit 0")
    workspaces_told_of_credentials: list[AgentId] = []
    creator = _make_test_creator(tmp_path, note_backup_credentials_set=workspaces_told_of_credentials.append)
    agent_id = AgentId.generate()
    repository = str(tmp_path / "repo")
    # An env this device already holds is injected as it is, so no repository is initialized.
    write_canonical_env(creator.paths, agent_id, f"RESTIC_REPOSITORY={repository}\nRESTIC_PASSWORD=pw\n")

    creator._provision_backups(
        agent_id=agent_id,
        backup_request=BackupSetupRequest(
            backup_provider=BackupProvider.API_KEY, api_key_env_text=f"RESTIC_REPOSITORY={repository}\n"
        ),
    )

    assert workspaces_told_of_credentials == [agent_id]


def test_wait_for_workspace_ready_short_circuits_when_disabled(tmp_path) -> None:
    """Default construction (``mngr_forward_port=0``) skips the probe entirely."""
    creator = _make_test_creator(tmp_path, mngr_forward_port=0, preauth_cookie="anything")
    log_sink = CreateAttemptLogSink()
    aid = AgentId.generate()
    creator._wait_for_workspace_ready(aid, log_sink, creator.workspace_ready_timeout_seconds)
    # The probing path logs "Waiting for system interface" before its first probe.
    assert log_sink.appended_line_count == 0


def test_wait_for_workspace_ready_short_circuits_when_no_preauth(tmp_path) -> None:
    """Empty preauth cookie also disables the probe (the plugin requires auth)."""
    creator = _make_test_creator(tmp_path, mngr_forward_port=8421, preauth_cookie="")
    log_sink = CreateAttemptLogSink()
    aid = AgentId.generate()
    creator._wait_for_workspace_ready(aid, log_sink, creator.workspace_ready_timeout_seconds)
    assert log_sink.appended_line_count == 0


def test_wait_for_workspace_ready_short_circuits_without_a_ca_certificate(tmp_path) -> None:
    """No CA certificate to verify the plugin against also disables the probe."""
    creator = _make_test_creator(
        tmp_path, mngr_forward_port=8421, preauth_cookie="anything", is_forward_ca_configured=False
    )
    log_sink = CreateAttemptLogSink()
    aid = AgentId.generate()
    creator._wait_for_workspace_ready(aid, log_sink, creator.workspace_ready_timeout_seconds)
    assert log_sink.appended_line_count == 0


# A readiness wait returns at the first 200, so a budget far past what the scripted
# boot takes costs a passing test nothing, and keeps a starved sandbox from ending
# the wait before the probes it needs have answered.
_READY_BUDGET_SECONDS_FOR_A_PROBE_THAT_SUCCEEDS: Final[float] = 30.0


# Needs real TLS round trips to finish against a wall-clock budget, which a
# starved sandbox can outlast.
@pytest.mark.flaky
def test_wait_for_workspace_ready_returns_when_probe_succeeds(tmp_path) -> None:
    """The probe stops as soon as the (subdomain) endpoint returns 200."""
    with scripted_workspace_probe_server(ca_cert_path=_forward_ca_cert_path(tmp_path), not_ready_count=2) as port:
        creator = _make_test_creator(
            tmp_path,
            mngr_forward_port=port,
            preauth_cookie="any-preauth",
            timeout_seconds=_READY_BUDGET_SECONDS_FOR_A_PROBE_THAT_SUCCEEDS,
            poll_interval_seconds=0.02,
            probe_timeout_seconds=0.5,
        )
        log_sink = CreateAttemptLogSink()
        # The probe connects to the plugin on loopback and carries the agent
        # vhost only in the Host header, so the http.server bound to 127.0.0.1
        # answers it without any ``*.localhost`` name resolution. Construct a
        # plausible-looking AgentId so the Host header is well-formed.
        aid = AgentId.generate()
        creator._wait_for_workspace_ready(aid, log_sink, creator.workspace_ready_timeout_seconds)
    drained = list(log_sink.read_chunk(0, timeout_seconds=0.0).lines)
    assert any("Waiting for system interface" in line for line in drained)
    # Assert the *success* line specifically -- the timeout-warning line also
    # contains the word "ready", so a substring check would pass on a timeout.
    assert any("System interface is ready" in line for line in drained)


def test_wait_for_workspace_ready_calls_record_probe_success_on_ready(tmp_path) -> None:
    """Regression: a successful readiness probe must propagate to the health tracker.

    Without the ``record_probe_success`` call, the agent stays enrolled as a
    suspect probe target after an earlier ``system_interface_backend_failure``
    envelope, the background probe loop keeps accumulating a probe-failure run
    while the container warms up, and the agent would be driven to STUCK --
    landing the user on the recovery page seconds after their freshly created
    agent appeared healthy. See ``system_interface_health.py`` for the
    suspect / probe-failure-run lifecycle.
    """
    tracker = SystemInterfaceHealthTracker()
    aid = AgentId.generate()
    # Enroll the agent as a suspect the way an in-flight warmup failure would.
    # The agent stays HEALTHY; we want to verify ``record_probe_success``
    # de-enrolls it so the background probe loop stops polling it.
    tracker.record_failure(aid)
    assert tracker.get_health(aid) == AgentHealth.HEALTHY
    with scripted_workspace_probe_server(ca_cert_path=_forward_ca_cert_path(tmp_path), not_ready_count=0) as port:
        creator = _make_test_creator(
            tmp_path,
            mngr_forward_port=port,
            preauth_cookie="any-preauth",
            timeout_seconds=_READY_BUDGET_SECONDS_FOR_A_PROBE_THAT_SUCCEEDS,
            poll_interval_seconds=0.02,
            probe_timeout_seconds=0.5,
            system_interface_health_tracker=tracker,
        )
        creator._wait_for_workspace_ready(aid, CreateAttemptLogSink(), creator.workspace_ready_timeout_seconds)
    # ``record_probe_success`` de-enrolled the agent, so it is no longer a
    # probe target and the background loop will stop polling it.
    assert tracker.get_health(aid) == AgentHealth.HEALTHY
    assert aid not in tracker.snapshot_all()
    assert aid not in tracker.snapshot_probe_targets()


def test_build_redirect_url_uses_https_scheme(tmp_path) -> None:
    """The /goto redirect URL the UI navigates to uses the proxy's https scheme and the workspace id."""
    creator = _make_test_creator(tmp_path, mngr_forward_port=8421)
    agent_id = AgentId.generate()
    url = creator._build_redirect_url(agent_id)
    assert url == f"https://localhost:8421/goto/{agent_id}/"


def test_bootstrap_follow_command_names_the_agent_by_its_ids_when_the_create_reported_them() -> None:
    aid, hid = AgentId.generate(), HostId.generate()

    assert _bootstrap_follow_command("mngr", aid, hid, "docker") == (
        "mngr",
        "event",
        f"{aid}@{hid}.docker",
        "bootstrap",
        "--follow",
    )
    # Without a host id or a provider the bare agent id is all there is to go on.
    assert _bootstrap_follow_command("mngr", aid, None, "docker")[2] == str(aid)
    assert _bootstrap_follow_command("mngr", aid, hid, "")[2] == str(aid)


def test_wait_for_workspace_ready_follows_the_bootstrap_events_by_the_agents_ids(tmp_path: Path) -> None:
    """The wait tails the boot's events with one follow that names the agent by its ids, so mngr skips discovery."""
    calls_path = tmp_path / "mngr-calls.log"
    calls_path.write_text("")
    fake_mngr = tmp_path / "fake-mngr"
    fake_mngr.write_text(
        f'#!/bin/bash\necho "$@" >> "{calls_path}"\nif [ "$1" = "event" ]; then exec sleep 130006; fi\nexit 0\n'
    )
    fake_mngr.chmod(0o755)
    tracker = OperationProgressTracker(expected_seconds_by_step_id={}, default_expected_seconds=10.0)
    aid = AgentId.generate()

    def _hold_until_the_follow_recorded_its_call() -> None:
        # The follow starts before the first probe; holding that probe keeps the
        # ready answer from stopping the follow before it ran.
        poll_until(lambda: calls_path.read_text() != "", poll_interval=0.01)

    with scripted_workspace_probe_server(
        ca_cert_path=_forward_ca_cert_path(tmp_path),
        not_ready_count=0,
        on_first_request=_hold_until_the_follow_recorded_its_call,
    ) as port:
        creator = _make_test_creator(
            tmp_path,
            mngr_forward_port=port,
            preauth_cookie="any-preauth",
            timeout_seconds=5.0,
            poll_interval_seconds=0.02,
            probe_timeout_seconds=0.5,
            mngr_binary=str(fake_mngr),
        )
        hid = HostId.generate()
        creator._wait_for_workspace_ready(
            aid,
            CreateAttemptLogSink(),
            creator.workspace_ready_timeout_seconds,
            tracker,
            host_id=hid,
            provider_instance_name="docker",
        )

    assert calls_path.read_text().splitlines() == [f"event {aid}@{hid}.docker bootstrap --follow"]


def test_wait_for_workspace_ready_returns_on_timeout(tmp_path) -> None:
    """If the probe times out, the wait returns: asking the workspace's status is what then settles the create."""
    with scripted_workspace_probe_server(ca_cert_path=_forward_ca_cert_path(tmp_path), not_ready_count=10**6) as port:
        creator = _make_test_creator(
            tmp_path,
            mngr_forward_port=port,
            preauth_cookie="any-preauth",
            timeout_seconds=0.3,
            poll_interval_seconds=0.05,
            probe_timeout_seconds=0.2,
        )
        log_sink = CreateAttemptLogSink()
        aid = AgentId.generate()
        started = time.monotonic()
        creator._wait_for_workspace_ready(aid, log_sink, creator.workspace_ready_timeout_seconds)
        elapsed = time.monotonic() - started
    # The probe should give up around the timeout; allow a generous margin
    # so we don't flake under load.
    assert 0.2 <= elapsed <= 1.5
    drained = list(log_sink.read_chunk(0, timeout_seconds=0.0).lines)
    assert any("did not become ready" in line for line in drained)


def _make_fake_repo(tmp_path: Path) -> Path:
    """Create a directory that ``_create_agent_background`` will accept as a local
    repo (it just needs to exist and not look like a git worktree)."""
    repo_dir = tmp_path / "fake-repo"
    repo_dir.mkdir()
    return repo_dir


def _wait_until_finished(
    creator: AgentCreator, create_attempt_id: CreateAttemptId, deadline_seconds: float = 30.0
) -> None:
    """Poll ``get_create_attempt_info`` until status is DONE or FAILED, then return.

    The deadline is only a ceiling -- the loop returns the instant the status is
    terminal, so a passing test never waits for it. It is set below the budget these tests
    get for running real child processes, so an attempt that never finishes is reported here,
    by this assertion, rather than killed from outside by pytest-timeout.
    """
    deadline = time.monotonic() + deadline_seconds
    while time.monotonic() < deadline:
        info = creator.get_create_attempt_info(create_attempt_id)
        if info is not None and info.status in (AgentCreateAttemptStatus.DONE, AgentCreateAttemptStatus.FAILED):
            return
        threading.Event().wait(0.05)
    raise AssertionError(f"create attempt {create_attempt_id} did not finish within {deadline_seconds}s")


def test_checkout_existing_branch_is_noop_when_already_on_branch_without_fetch_head(tmp_path: Path) -> None:
    """A plain local-directory source is often a fresh clone with NO FETCH_HEAD.

    Regression: the create flow used to run ``git checkout -B <branch>
    FETCH_HEAD`` on plain local directories, which fails on a fresh clone
    ("'FETCH_HEAD' is not a commit") and, with a stale FETCH_HEAD, silently
    resets the user's branch. Already-on-branch must be a no-op.
    """
    origin = tmp_path / "origin"
    _make_origin_repo_with_branch(origin, "other-31875")

    dest = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(origin), str(dest)], check=True, capture_output=True)
    assert not (dest / ".git" / "FETCH_HEAD").exists()
    tip_before = _git(dest, "rev-parse", "HEAD")

    checkout_existing_branch(dest, GitBranch("main"))

    assert _git(dest, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    assert _git(dest, "rev-parse", "HEAD") == tip_before


def test_checkout_existing_branch_does_not_reset_branch_to_stale_fetch_head(tmp_path: Path) -> None:
    """A stale FETCH_HEAD (from some earlier unrelated fetch) must never move the
    user's branch tip -- the old ``checkout -B ... FETCH_HEAD`` behavior did."""
    origin = tmp_path / "origin"
    _make_origin_repo_with_branch(origin, "other-59313")

    dest = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(origin), str(dest)], check=True, capture_output=True)
    # Manufacture a stale FETCH_HEAD pointing at a different commit than main's tip.
    stale_sha = _git(dest, "rev-parse", "origin/other-59313")
    (dest / ".git" / "FETCH_HEAD").write_text("{}\t\t'other-59313' of {}\n".format(stale_sha, origin))
    tip_before = _git(dest, "rev-parse", "main")
    assert stale_sha != tip_before

    checkout_existing_branch(dest, GitBranch("main"))

    assert _git(dest, "rev-parse", "main") == tip_before
    assert _git(dest, "rev-parse", "--abbrev-ref", "HEAD") == "main"


def test_checkout_existing_branch_checks_out_remote_branch_via_dwim(tmp_path: Path) -> None:
    origin = tmp_path / "origin"
    _make_origin_repo_with_branch(origin, "feature-74102")

    dest = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(origin), str(dest)], check=True, capture_output=True)

    checkout_existing_branch(dest, GitBranch("feature-74102"))

    assert _git(dest, "rev-parse", "--abbrev-ref", "HEAD") == "feature-74102"
    assert (dest / "f").read_text() == "on branch\n"


def test_checkout_existing_branch_raises_for_missing_branch(tmp_path: Path) -> None:
    origin = tmp_path / "origin"
    _make_origin_repo_with_branch(origin, "other-90211")

    dest = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(origin), str(dest)], check=True, capture_output=True)

    with pytest.raises(GitOperationError) as excinfo:
        checkout_existing_branch(dest, GitBranch("no-such-branch-55307"))

    assert "no-such-branch-55307" in str(excinfo.value)


def test_build_mngr_create_command_forwards_extra_pass_host_env(monkeypatch) -> None:
    """MINDS_EXTRA_PASS_HOST_ENV (space-separated var names) becomes one --pass-host-env per name, so a
    creating host (e.g. the eval box) can push env vars onto every machine it creates."""
    monkeypatch.setenv("MINDS_EXTRA_PASS_HOST_ENV", "FEATURE_X FEATURE_Y")
    joined = " ".join(
        _build_mngr_create_command(
            launch_mode=LaunchMode.MODAL, host_name=HostName("hello"), cloud_account=_MODAL_CONNECTION
        )
    )
    assert "--pass-host-env FEATURE_X" in joined
    assert "--pass-host-env FEATURE_Y" in joined


def test_build_mngr_create_command_no_extra_pass_host_env_when_unset(monkeypatch) -> None:
    monkeypatch.delenv("MINDS_EXTRA_PASS_HOST_ENV", raising=False)
    joined = " ".join(
        _build_mngr_create_command(
            launch_mode=LaunchMode.MODAL, host_name=HostName("hello"), cloud_account=_MODAL_CONNECTION
        )
    )
    assert "FEATURE_X" not in joined


# Pending-create-attempt records, create-attempt-id host label, and in-flight name guard


def test_build_mngr_create_command_stamps_create_attempt_id_host_label_for_lima() -> None:
    command = _build_mngr_create_command(
        LaunchMode.LIMA, HostName("test-agent"), create_attempt_id_label="create-attempt-abc123"
    )
    label_idx = command.index("--host-label")
    assert command[label_idx + 1] == "create-attempt-id=create-attempt-abc123"


def test_build_mngr_create_command_stamps_create_attempt_id_host_label_for_docker() -> None:
    command = _build_mngr_create_command(
        LaunchMode.DOCKER, HostName("test-agent"), create_attempt_id_label="create-attempt-abc123"
    )
    label_idx = command.index("--host-label")
    assert command[label_idx + 1] == "create-attempt-id=create-attempt-abc123"


def test_build_mngr_create_command_omits_create_attempt_id_host_label_when_unset() -> None:
    for launch_mode in (LaunchMode.LIMA, LaunchMode.DOCKER):
        command = _build_mngr_create_command(launch_mode, HostName("test-agent"))
        assert "--host-label" not in command


def test_create_attempt_log_sink_replays_lines_and_marks_done_on_sentinel() -> None:
    log_sink = CreateAttemptLogSink()
    for line in ("one", "two", "three", "four"):
        log_sink.put(line)
    log_sink.put(LOG_SENTINEL)

    # A full replay from index 0 sees every real line; the sentinel is never
    # buffered -- it only flips the done flag.
    first = log_sink.read_chunk(0, timeout_seconds=0.0)
    assert first.lines == ("one", "two", "three", "four")
    assert first.is_done
    assert not first.is_truncated
    # A second reader replays the same history (the buffer is not consume-once).
    assert log_sink.read_chunk(0, timeout_seconds=0.0).lines == ("one", "two", "three", "four")
    # Reading past the end returns an empty terminal chunk.
    tail = log_sink.read_chunk(first.next_index, timeout_seconds=0.0)
    assert tail.lines == ()
    assert tail.is_done


def test_create_attempt_log_sink_truncates_replay_beyond_the_buffer_cap() -> None:
    log_sink = CreateAttemptLogSink()
    total_line_count = CREATE_ATTEMPT_LOG_REPLAY_MAX_LINES + 25
    for i in range(total_line_count):
        log_sink.put(f"line-{i}")

    replay = log_sink.read_chunk(0, timeout_seconds=0.0)
    # Only the most recent CREATE_ATTEMPT_LOG_REPLAY_MAX_LINES survive, and the
    # replay is flagged truncated so the streamer can emit a marker.
    assert replay.is_truncated
    assert len(replay.lines) == CREATE_ATTEMPT_LOG_REPLAY_MAX_LINES
    assert replay.lines[0] == "line-25"
    assert replay.lines[-1] == f"line-{total_line_count - 1}"
    assert replay.next_index == total_line_count
    # A reader already past the drop point is not flagged.
    assert not log_sink.read_chunk(total_line_count - 5, timeout_seconds=0.0).is_truncated
    # The FAILED-record snapshot takes the newest lines.
    assert log_sink.tail_lines(3) == (
        f"line-{total_line_count - 3}",
        f"line-{total_line_count - 2}",
        f"line-{total_line_count - 1}",
    )
    # A zero-line tail is empty (not the whole buffer via the [-0:] slice).
    assert log_sink.tail_lines(0) == ()


class _ParkedAgentCreator(AgentCreator):
    """Creator whose background worker parks until released, keeping create attempts live.

    ``start_create_attempt``'s bookkeeping (status maps, duplicate guard, pending
    record) runs unmodified; only the background thread body is replaced so
    the create attempt deterministically stays non-terminal for the duration of a
    test instead of racing a real clone + ``mngr create``.
    """

    _release: threading.Event = PrivateAttr(default_factory=threading.Event)

    def _create_agent_background(self, create_attempt_id: CreateAttemptId, *args: object, **kwargs: object) -> None:
        del create_attempt_id, args, kwargs
        self._release.wait(timeout=30.0)

    def release_all(self) -> None:
        self._release.set()


def _make_parked_creator(
    tmp_path: Path, pending_create_attempt_store: PendingCreateAttemptStore | None = None
) -> _ParkedAgentCreator:
    cg = ConcurrencyGroup(name="agent-creator-test")
    cg.__enter__()
    return _ParkedAgentCreator(
        paths=InstallationPaths(data_dir=tmp_path / "minds-data"),
        root_concurrency_group=cg,
        system_interface_health_tracker=SystemInterfaceHealthTracker(),
        pending_create_attempt_store=pending_create_attempt_store,
    )


def test_start_create_attempt_rejects_duplicate_in_flight_name_on_same_provider(tmp_path: Path) -> None:
    creator = _make_parked_creator(tmp_path)
    creator.start_create_attempt(
        "https://example.com/repo.git", host_name="dup-name-71503", launch_mode=LaunchMode.DOCKER
    )

    # Same name + same provider instance: hard reject (case-insensitively).
    with pytest.raises(WorkspaceNameInUseError):
        creator.start_create_attempt(
            "https://example.com/repo.git", host_name="DUP-Name-71503", launch_mode=LaunchMode.DOCKER
        )

    # Same name on a DIFFERENT provider instance is fine (per-provider scope).
    creator.start_create_attempt(
        "https://example.com/repo.git", host_name="dup-name-71503", launch_mode=LaunchMode.LIMA
    )

    creator.release_all()
    creator.wait_for_all()


def test_live_in_flight_host_names_scopes_by_provider(tmp_path: Path) -> None:
    creator = _make_parked_creator(tmp_path)
    creator.start_create_attempt(
        "https://example.com/repo.git", host_name="lima-name-88104", launch_mode=LaunchMode.LIMA
    )
    creator.start_create_attempt(
        "https://example.com/repo.git", host_name="docker-name-88104", launch_mode=LaunchMode.DOCKER
    )

    assert creator.live_in_flight_host_names("lima") == {"lima-name-88104"}
    assert creator.live_in_flight_host_names("docker") == {"docker-name-88104"}
    # Unscoped: the union across providers (feeds the automatic workspace namer).
    assert creator.live_in_flight_host_names() == {"lima-name-88104", "docker-name-88104"}

    creator.release_all()
    creator.wait_for_all()


def test_terminal_create_attempt_frees_its_name(tmp_path: Path) -> None:
    creator = _make_test_creator(tmp_path)
    create_attempt_id = creator.start_create_attempt("file:///nonexistent-repo-63927", host_name="freed-name-63927")
    _wait_until_finished(creator, create_attempt_id)

    assert creator.live_in_flight_host_names() == set()
    # A fresh create may reuse the dead create attempt's name without a conflict.
    second_id = creator.start_create_attempt("file:///nonexistent-repo-63927", host_name="freed-name-63927")
    _wait_until_finished(creator, second_id)
    creator.wait_for_all()


def test_start_create_attempt_writes_pending_record_before_spawn(tmp_path: Path) -> None:
    store = PendingCreateAttemptStore(records_dir=tmp_path / "pending")
    creator = _make_parked_creator(tmp_path, pending_create_attempt_store=store)

    create_attempt_id = creator.start_create_attempt(
        "https://example.com/repo.git",
        host_name="recorded-name-40118",
        display_name="Recorded Name",
        branch="feature-1",
        launch_mode=LaunchMode.LIMA,
        color="#a1b2c3",
        account_id="user-40118",
        account_email="user-40118@example.com",
    )

    record = store.read_record(str(create_attempt_id))
    assert record is not None
    assert record.state is PendingCreateAttemptState.IN_FLIGHT
    assert record.provider_instance_name == "lima"
    assert record.request.repo_source == "https://example.com/repo.git"
    assert record.request.host_name == "recorded-name-40118"
    assert record.request.display_name == "Recorded Name"
    assert record.request.branch == "feature-1"
    assert record.request.launch_mode is LaunchMode.LIMA
    assert record.request.color == "#a1b2c3"
    assert record.request.account_id == "user-40118"
    assert record.request.account_email == "user-40118@example.com"

    creator.release_all()
    creator.wait_for_all()


def test_failed_create_attempt_marks_pending_record_failed_with_log_tail(tmp_path: Path) -> None:
    store = PendingCreateAttemptStore(records_dir=tmp_path / "pending")
    creator = _make_test_creator(tmp_path, pending_create_attempt_store=store)

    create_attempt_id = creator.start_create_attempt("file:///nonexistent-repo-52977", host_name="failing-name-52977")
    _wait_until_finished(creator, create_attempt_id)

    info = creator.get_create_attempt_info(create_attempt_id)
    assert info is not None and info.status is AgentCreateAttemptStatus.FAILED
    # The worker flips the in-memory status to FAILED before writing the FAILED
    # record to the store, so a read taken the instant _wait_until_finished returns
    # can still see IN_FLIGHT. Join the worker first: wait_for_all makes the store
    # write happen-before the read.
    creator.wait_for_all()
    record = store.read_record(str(create_attempt_id))
    assert record is not None
    assert record.state is PendingCreateAttemptState.FAILED
    assert record.error
    assert record.log_tail, "the FAILED record must carry the create attempt log tail"


# The credential check fails before any build, so this is the only create-attempt test that
# runs no child process -- and running one is what earns the wider budget the shared conftest
# hands out (imbue_common/pytest_subprocess_budget.py). It keeps a budget of its own because
# ``_wait_until_finished`` may wait 30s, which is past the repo-wide default.
@pytest.mark.timeout(30)
def test_a_private_pin_without_a_credential_fails_the_create_attempt_with_the_remedy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The credential check runs before any build; its error must terminate the attempt like any other."""
    monkeypatch.delenv(INTERNAL_GIT_TOKEN_ENV_VAR, raising=False)
    monkeypatch.delenv("MINDS_USE_LOCAL_WORKSPACE_DEFAULTS", raising=False)
    template = tmp_path / "template-61483"
    template.mkdir()
    write_template_pyproject_pinning_mngr(template, INTERNAL_MNGR_REPO_URL)
    store = PendingCreateAttemptStore(records_dir=tmp_path / "pending")
    creator = _make_test_creator(tmp_path, pending_create_attempt_store=store)

    create_attempt_id = creator.start_create_attempt(
        str(template), host_name="private-pin-61483", launch_mode=LaunchMode.DOCKER
    )
    _wait_until_finished(creator, create_attempt_id)

    info = creator.get_create_attempt_info(create_attempt_id)
    assert info is not None and info.status is AgentCreateAttemptStatus.FAILED
    assert info.error is not None and f"export {INTERNAL_GIT_TOKEN_ENV_VAR}" in info.error
    creator.wait_for_all()
    record = store.read_record(str(create_attempt_id))
    assert record is not None
    assert record.state is PendingCreateAttemptState.FAILED


# Like the test above, this one runs no child process: the credential check fails first.
@pytest.mark.timeout(30)
def test_an_operator_template_with_a_private_pin_and_no_credential_is_not_reported_as_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The operator's dev setup, under ``just minds-start``: the remedy reaches the creating page, and no error is logged."""
    monkeypatch.delenv(INTERNAL_GIT_TOKEN_ENV_VAR, raising=False)
    template = tmp_path / "template-38940"
    template.mkdir()
    write_template_pyproject_pinning_mngr(template, INTERNAL_MNGR_REPO_URL)
    # The opt-in makes this local worktree the "default" template, as it was for the reported create.
    monkeypatch.setenv("MINDS_USE_LOCAL_WORKSPACE_DEFAULTS", "1")
    monkeypatch.setenv("MINDS_WORKSPACE_GIT_URL", str(template))
    # Vault, which the opt-in lets the credential lookup try, must find nothing (as with no login).
    install_stub_on_path(tmp_path / "bin", monkeypatch, "vault", "exit 2")
    creator = _make_test_creator(tmp_path)

    with capture_loguru(level="INFO") as log_output:
        create_attempt_id = creator.start_create_attempt(
            str(template), host_name="private-pin-38940", launch_mode=LaunchMode.DOCKER
        )
        _wait_until_finished(creator, create_attempt_id)
        creator.wait_for_all()

    info = creator.get_create_attempt_info(create_attempt_id)
    assert info is not None and info.status is AgentCreateAttemptStatus.FAILED
    assert info.error is not None and f"export {INTERNAL_GIT_TOKEN_ENV_VAR}" in info.error
    assert "the template pins the private mngr repo and no credential for it was found" in log_output.getvalue()
    assert "Failed to create agent" not in log_output.getvalue()


def _fail_create_attempt_with_mngr_error_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error_event: dict[str, object], host_name: str
) -> tuple[AgentCreateAttemptInfo, PendingCreateAttemptRecord]:
    """Run a create attempt whose ``mngr create`` prints ``error_event`` and exits 1; return its FAILED info and record."""
    install_stub_mngr_on_path(tmp_path / "fake-bin", monkeypatch, f"echo '{json.dumps(error_event)}'\nexit 1")
    template = tmp_path / f"template-{host_name}"
    template.mkdir()
    store = PendingCreateAttemptStore(records_dir=tmp_path / "pending")
    creator = _make_test_creator(tmp_path, pending_create_attempt_store=store)

    create_attempt_id = creator.start_create_attempt(str(template), host_name=host_name, launch_mode=LaunchMode.DOCKER)
    _wait_until_finished(creator, create_attempt_id)
    creator.wait_for_all()

    info = creator.get_create_attempt_info(create_attempt_id)
    assert info is not None and info.status is AgentCreateAttemptStatus.FAILED
    record = store.read_record(str(create_attempt_id))
    assert record is not None and record.state is PendingCreateAttemptState.FAILED
    return info, record


@pytest.mark.timeout(30)
def test_a_quota_refusal_reaches_the_attempt_and_its_record_as_a_kind_and_a_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """mngr's structured refusal survives the worker: the live status and the
    FAILED record both carry the kind and the limit, so the creation page can
    name the limit after a restart as well as live."""
    info, record = _fail_create_attempt_with_mngr_error_event(
        tmp_path,
        monkeypatch,
        {
            "event": "error",
            "error_class": "ImbueCloudQuotaExceededError",
            "message": "Quota exceeded: this account allows 3 total workspaces (running + stopped) and 3 are in use.",
            "details": {"entitlement": "max_total_workspaces", "limit": 3.0, "current": 3.0},
        },
        host_name="over-limit-77120",
    )

    expected_refusal = CreateAttemptQuotaRefusal(entitlement="max_total_workspaces", limit=3.0)
    assert info.error_kind is CreateAttemptErrorKind.QUOTA_EXCEEDED
    assert info.quota_refusal == expected_refusal
    assert record.error_kind == "QUOTA_EXCEEDED"
    assert record.quota_refusal == expected_refusal


@pytest.mark.timeout(30)
def test_an_unreachable_providers_named_fix_reaches_the_attempt_and_its_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fix the provider named for being unreachable survives the worker, so the creation page can say it
    live and after a restart."""
    info, record = _fail_create_attempt_with_mngr_error_event(
        tmp_path,
        monkeypatch,
        {
            "event": "error",
            "error_class": "ProviderUnavailableError",
            "message": "Provider 'docker' is not available: Cannot connect to Docker daemon.",
            "details": {"short_reason": "Cannot connect to Docker daemon", "short_remediation": "start Docker"},
        },
        host_name="docker-down-77121",
    )

    assert info.error_kind is CreateAttemptErrorKind.PROVIDER_UNAVAILABLE
    assert info.provider_remediation == "start Docker"
    assert record.provider_remediation == "start Docker"


_FAKE_VAULT_TOKEN = "tok-from-vault-40217"


def _install_fake_vault_and_recording_mngr(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Put a ``vault`` whose shared credential leaf holds ``_FAKE_VAULT_TOKEN`` and an ``mngr`` that
    records its create on PATH.

    The ``mngr`` writes three things to the returned file: the token it sees under the
    credential env var (``<unset>`` when none), its argv, and the content of the local
    file named by any ``--upload-file`` arg, read at call time since that file lives only
    as long as the create.
    """
    fake_bin_dir = tmp_path / "fake-bin"
    record = tmp_path / "recorded-create.txt"
    install_stub_on_path(
        fake_bin_dir, monkeypatch, "vault", vault_kv_stub_body([INTERNAL_GIT_TOKEN_VAULT_KEY], _FAKE_VAULT_TOKEN)
    )
    install_stub_mngr_on_path(
        fake_bin_dir,
        monkeypatch,
        f'printf \'%s\\n\' "${{{INTERNAL_GIT_TOKEN_ENV_VAR}:-<unset>}}" > "{record}"\n'
        f'printf \'%s\\n\' "$*" >> "{record}"\n'
        "while [ $# -gt 0 ]; do\n"
        f'  if [ "$1" = "--upload-file" ]; then cat "${{2%%:*}}" >> "{record}"; echo >> "{record}"; fi\n'
        "  shift\n"
        "done\n"
        f'echo \'{{"event": "created", "agent_id": "{AgentId.generate()}", "host_id": "{HostId.generate()}"}}\'',
    )
    return record


@pytest.mark.parametrize("repo_url", [INTERNAL_MNGR_REPO_URL, PUBLIC_MNGR_REPO_URL])
def test_run_mngr_create_hands_a_private_pin_credential_to_the_subprocess_and_a_public_pin_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repo_url: str
) -> None:
    """With no token in the ambient env, only the Vault fallback merged in by ``run_mngr_create``
    can put one in front of ``mngr``; an inherited env var would prove nothing."""
    monkeypatch.delenv(INTERNAL_GIT_TOKEN_ENV_VAR, raising=False)
    monkeypatch.setenv("MINDS_USE_LOCAL_WORKSPACE_DEFAULTS", "1")
    record = _install_fake_vault_and_recording_mngr(tmp_path, monkeypatch)
    template = tmp_path / "template-40217"
    template.mkdir()
    write_template_pyproject_pinning_mngr(template, repo_url)

    run_mngr_create(LaunchMode.LIMA, template, HostName("pin-40217"))

    token_seen, argv, *uploaded = record.read_text().splitlines()
    if repo_url == INTERNAL_MNGR_REPO_URL:
        assert token_seen == _FAKE_VAULT_TOKEN
        assert f":{INTERNAL_GIT_TOKEN_REMOTE_PATH}" in argv
        assert uploaded == [_FAKE_VAULT_TOKEN]
    else:
        assert token_seen == "<unset>"
        assert "--upload-file" not in argv
        assert uploaded == []


class _TerminalWriteFailingPendingCreateAttemptStore(PendingCreateAttemptStore):
    """Store where the initial IN_FLIGHT write succeeds but the terminal flips fail.

    Simulates the disk going bad mid-create: ``mark_done`` / ``mark_failed``
    both read the (present) record and then hit the failing write.
    """

    def write_record(self, record: PendingCreateAttemptRecord) -> None:
        if record.state is not PendingCreateAttemptState.IN_FLIGHT:
            raise PendingCreateAttemptStoreError(f"disk full while writing {record.create_attempt_id}")
        super().write_record(record)


def test_create_attempt_survives_pending_store_write_failure_on_terminal_flip(tmp_path: Path) -> None:
    """Store write errors are downgraded to warnings, never thread crashes.

    The record is the crash-safety net, not a precondition: a store that fails
    at the FAILED flip must not prevent the create attempt from reaching its terminal
    in-memory status (here FAILED for an unreachable repo).
    """
    store = _TerminalWriteFailingPendingCreateAttemptStore(records_dir=tmp_path / "pending")
    creator = _make_test_creator(tmp_path, pending_create_attempt_store=store)

    create_attempt_id = creator.start_create_attempt("file:///nonexistent-repo-18344", host_name="store-broken-18344")
    _wait_until_finished(creator, create_attempt_id)

    info = creator.get_create_attempt_info(create_attempt_id)
    assert info is not None and info.status is AgentCreateAttemptStatus.FAILED
    # The record survives, still IN_FLIGHT: only the terminal flip was lost.
    record = store.read_record(str(create_attempt_id))
    assert record is not None
    assert record.state is PendingCreateAttemptState.IN_FLIGHT
    creator.wait_for_all()


def test_mark_pending_create_attempt_done_downgrades_store_errors(tmp_path: Path) -> None:
    """A store failure while flipping DONE must not raise into the create attempt thread."""
    store = _TerminalWriteFailingPendingCreateAttemptStore(records_dir=tmp_path / "pending")
    creator = _make_parked_creator(tmp_path, pending_create_attempt_store=store)
    create_attempt_id = creator.start_create_attempt("https://example.com/repo.git", host_name="done-broken-73551")

    # Does not raise; the DONE flip is simply lost (warned, not fatal).
    creator._mark_pending_create_attempt_done(str(create_attempt_id), "agent-y", "host-z")

    record = store.read_record(str(create_attempt_id))
    assert record is not None
    assert record.state is PendingCreateAttemptState.IN_FLIGHT
    creator.release_all()
    creator.wait_for_all()


def _make_dead_record(
    create_attempt_id: str,
    *,
    provider_instance_name: str = "lima",
    host_name: str = "retry-name-90210",
    state: PendingCreateAttemptState = PendingCreateAttemptState.IN_FLIGHT,
) -> PendingCreateAttemptRecord:
    now = datetime.now(timezone.utc)
    return PendingCreateAttemptRecord(
        create_attempt_id=create_attempt_id,
        state=state,
        provider_instance_name=provider_instance_name,
        created_at=now,
        updated_at=now,
        request=PendingCreateAttemptRequest(
            repo_source="https://example.com/repo.git",
            host_name=host_name,
            launch_mode=LaunchMode.LIMA if provider_instance_name == "lima" else LaunchMode.DOCKER,
        ),
    )


def _write_fake_discard_mngr(
    tmp_path: Path,
    hosts_payload: dict[str, object],
    destroy_exit_code: int = 0,
) -> tuple[str, Path]:
    """Fake ``mngr`` for the implicit-discard tests.

    ``list`` prints the canned hosts payload; ``destroy`` exits with
    ``destroy_exit_code``. Every invocation's argv is appended to a calls log.
    """
    calls_path = tmp_path / "implicit-discard-calls.log"
    calls_path.write_text("")
    listing_path = tmp_path / "implicit-discard-hosts.json"
    listing_path.write_text(json.dumps(hosts_payload))
    script_path = tmp_path / "fake-implicit-discard-mngr"
    script_path.write_text(
        "#!/bin/bash\n"
        f'echo "$@" >> "{calls_path}"\n'
        'if [ "$1" = "list" ]; then\n'
        f'  cat "{listing_path}"\n'
        "  exit 0\n"
        "fi\n"
        'if [ "$1" = "destroy" ]; then\n'
        f"  exit {destroy_exit_code}\n"
        "fi\n"
        "exit 0\n"
    )
    script_path.chmod(0o755)
    return str(script_path), calls_path


def test_forget_create_attempt_drops_terminal_create_attempts_but_refuses_live_ones(tmp_path: Path) -> None:
    creator = _make_parked_creator(tmp_path)
    live_id = creator.start_create_attempt("https://example.com/repo.git", host_name="live-name-31337")

    # A live create attempt is never forgotten: its worker still publishes status.
    assert creator.forget_create_attempt(live_id) is False
    assert creator.get_create_attempt_info(live_id) is not None

    creator.release_all()
    creator.wait_for_all()

    failed_creator = _make_test_creator(tmp_path)
    failed_id = failed_creator.start_create_attempt("file:///nonexistent-repo-31337", host_name="dead-name-31337")
    _wait_until_finished(failed_creator, failed_id)

    assert failed_creator.forget_create_attempt(failed_id) is True
    assert failed_creator.get_create_attempt_info(failed_id) is None
    assert failed_creator.list_create_attempt_infos() == []
    assert failed_creator.get_log_sink(failed_id) is None
    failed_creator.wait_for_all()


def test_list_create_attempt_infos_snapshots_every_tracked_create_attempt(tmp_path: Path) -> None:
    creator = _make_parked_creator(tmp_path)
    lima_id = creator.start_create_attempt(
        "https://example.com/repo.git", host_name="snap-a-47", launch_mode=LaunchMode.LIMA
    )
    docker_id = creator.start_create_attempt(
        "https://example.com/repo.git", host_name="snap-b-47", launch_mode=LaunchMode.DOCKER
    )

    infos_by_id = {str(info.create_attempt_id): info for info in creator.list_create_attempt_infos()}
    assert set(infos_by_id) == {str(lima_id), str(docker_id)}
    assert infos_by_id[str(lima_id)].provider_instance_name == "lima"
    assert infos_by_id[str(docker_id)].provider_instance_name == "docker"

    creator.release_all()
    creator.wait_for_all()


def test_on_create_attempts_changed_fires_on_start_and_terminal_state(tmp_path: Path) -> None:
    fired = threading.Event()
    fire_count: list[int] = []

    def _on_changed() -> None:
        fire_count.append(1)
        fired.set()

    creator = _make_test_creator(tmp_path, on_create_attempts_changed=_on_changed)
    create_attempt_id = creator.start_create_attempt("file:///nonexistent-repo-61555", host_name="notify-name-61555")
    assert fire_count, "start_create_attempt must fire the change callback"
    _wait_until_finished(creator, create_attempt_id)
    # The FAILED flip fires it again (at least twice total).
    assert len(fire_count) >= 2
    creator.wait_for_all()


def test_implicit_discard_destroys_leftover_host_and_deletes_dead_record(tmp_path: Path) -> None:
    store = PendingCreateAttemptStore(records_dir=tmp_path / "pending")
    dead_record = _make_dead_record("create-attempt-" + "a" * 32, host_name="retry-name-90210")
    store.write_record(dead_record)
    mngr_binary, calls_path = _write_fake_discard_mngr(
        tmp_path,
        {
            "hosts": [
                {
                    "id": "host-leftover",
                    "name": "retry-name-90210",
                    "provider": "lima",
                    "state": "BUILDING",
                    "labels": {"create-attempt-id": dead_record.create_attempt_id},
                }
            ]
        },
    )
    creator = _make_test_creator(tmp_path, pending_create_attempt_store=store, mngr_binary=mngr_binary)

    creator._discard_dead_create_attempts_holding_name(
        current_create_attempt_id_str="create-attempt-" + "0" * 32,
        provider_instance_name="lima",
        # Case-insensitive name match, mirroring the live-name guard.
        host_name="RETRY-Name-90210",
        log_sink=CreateAttemptLogSink(),
    )

    calls = [line for line in calls_path.read_text().splitlines() if line]
    assert "destroy @host-leftover.lima --force" in calls
    assert store.read_record(dead_record.create_attempt_id) is None


# this tests: IF an earlier create under this name failed after ``mngr create`` had made its machine (its record
# names the machine), and the workspace it left was kept THEN: a new create under the name destroys nothing and
# leaves the attempt's record, although the workspace's host still carries the attempt's label
@pytest.mark.parametrize("provider_instance_name", ["lima", "docker"])
def test_implicit_discard_never_destroys_a_workspace_a_failed_create_made(
    tmp_path: Path, provider_instance_name: str
) -> None:
    store = PendingCreateAttemptStore(records_dir=tmp_path / "pending")
    kept = _make_dead_record(
        "create-attempt-" + "c" * 32, provider_instance_name=provider_instance_name, host_name="kept-name-90212"
    )
    store.write_record(kept)
    store.mark_done(kept.create_attempt_id, agent_id=str(AgentId.generate()), host_id="host-kept")
    store.mark_failed(
        kept.create_attempt_id,
        error="The new workspace did not take the settings it was created with.",
        error_kind=CreateAttemptErrorKind.SETTINGS_NOT_CONFIRMED.value,
        log_tail=(),
    )
    mngr_binary, calls_path = _write_fake_discard_mngr(
        tmp_path,
        {
            "hosts": [
                {
                    "id": "host-kept",
                    "name": "kept-name-90212",
                    "provider": provider_instance_name,
                    "state": "RUNNING",
                    "labels": {"create-attempt-id": kept.create_attempt_id},
                }
            ]
        },
    )
    creator = _make_test_creator(tmp_path, pending_create_attempt_store=store, mngr_binary=mngr_binary)

    creator._discard_dead_create_attempts_holding_name(
        current_create_attempt_id_str="create-attempt-" + "0" * 32,
        provider_instance_name=provider_instance_name,
        host_name="kept-name-90212",
        log_sink=CreateAttemptLogSink(),
    )

    assert not any(call.startswith("destroy") for call in calls_path.read_text().splitlines())
    still_there = store.read_record(kept.create_attempt_id)
    assert still_there is not None and still_there.host_id == "host-kept"


def test_implicit_discard_keeps_record_when_the_destroy_fails(tmp_path: Path) -> None:
    store = PendingCreateAttemptStore(records_dir=tmp_path / "pending")
    dead_record = _make_dead_record("create-attempt-" + "b" * 32, host_name="retry-name-90211")
    store.write_record(dead_record)
    mngr_binary, _calls_path = _write_fake_discard_mngr(
        tmp_path,
        {
            "hosts": [
                {
                    "id": "host-leftover",
                    "name": "retry-name-90211",
                    "provider": "lima",
                    "labels": {"create-attempt-id": dead_record.create_attempt_id},
                }
            ]
        },
        destroy_exit_code=1,
    )
    creator = _make_test_creator(tmp_path, pending_create_attempt_store=store, mngr_binary=mngr_binary)
    log_sink = CreateAttemptLogSink()

    creator._discard_dead_create_attempts_holding_name(
        current_create_attempt_id_str="create-attempt-" + "0" * 32,
        provider_instance_name="lima",
        host_name="retry-name-90211",
        log_sink=log_sink,
    )

    # The record stays (its row remains for a manual discard) and the create
    # log carries the warning.
    assert store.read_record(dead_record.create_attempt_id) is not None
    logged = list(log_sink.read_chunk(0, timeout_seconds=0.0).lines)
    assert any("could not remove" in line for line in logged)


def test_implicit_discard_is_provider_scoped_and_ignores_done_records(tmp_path: Path) -> None:
    store = PendingCreateAttemptStore(records_dir=tmp_path / "pending")
    other_provider_record = _make_dead_record(
        "create-attempt-" + "c" * 32, provider_instance_name="docker", host_name="scoped-name-90212"
    )
    store.write_record(other_provider_record)
    done_record = _make_dead_record(
        "create-attempt-" + "d" * 32, host_name="scoped-name-90212", state=PendingCreateAttemptState.DONE
    )
    store.write_record(done_record)
    mngr_binary, calls_path = _write_fake_discard_mngr(tmp_path, {"hosts": []})
    creator = _make_test_creator(tmp_path, pending_create_attempt_store=store, mngr_binary=mngr_binary)

    creator._discard_dead_create_attempts_holding_name(
        current_create_attempt_id_str="create-attempt-" + "0" * 32,
        provider_instance_name="lima",
        host_name="scoped-name-90212",
        log_sink=CreateAttemptLogSink(),
    )

    # No matching dead record on lima: nothing listed, nothing destroyed,
    # both records intact (the docker one is another provider's row; the DONE
    # one represents a real workspace).
    assert calls_path.read_text() == ""
    assert store.read_record(other_provider_record.create_attempt_id) is not None
    assert store.read_record(done_record.create_attempt_id) is not None


def test_implicit_discard_deletes_record_when_no_leftover_host_exists(tmp_path: Path) -> None:
    store = PendingCreateAttemptStore(records_dir=tmp_path / "pending")
    dead_record = _make_dead_record("create-attempt-" + "e" * 32, host_name="hostless-name-90213")
    store.write_record(dead_record)
    mngr_binary, calls_path = _write_fake_discard_mngr(tmp_path, {"hosts": []})
    creator = _make_test_creator(tmp_path, pending_create_attempt_store=store, mngr_binary=mngr_binary)

    creator._discard_dead_create_attempts_holding_name(
        current_create_attempt_id_str="create-attempt-" + "0" * 32,
        provider_instance_name="lima",
        host_name="hostless-name-90213",
        log_sink=CreateAttemptLogSink(),
    )

    calls = [line for line in calls_path.read_text().splitlines() if line]
    assert calls == ["list --hosts --provider lima --format json"]
    assert store.read_record(dead_record.create_attempt_id) is None


def test_canonical_agent_id_is_published_during_ready_wait(tmp_path: Path, monkeypatch) -> None:
    """The workspace-list handoff (``derive_create_attempt_rows``) suppresses the
    "Creating..." row by matching ``info.agent_id`` against discovered ids. The id
    must therefore be visible while the create attempt is still WAITING_FOR_READY:
    for build-in-VM Lima that wait spans the whole container build, and a None
    ``agent_id`` there shows the workspace row and the creating row side by side.
    """
    aid = AgentId.generate()
    install_stub_mngr_on_path(tmp_path / "fake-bin", monkeypatch, mngr_create_stub_body(aid, HostId.generate()))
    # The readiness probe never answers 200, so the create attempt sits in
    # WAITING_FOR_READY for the whole (short) ready window.
    with scripted_workspace_probe_server(ca_cert_path=_forward_ca_cert_path(tmp_path), not_ready_count=10**6) as port:
        creator = _make_test_creator(
            tmp_path,
            mngr_forward_port=port,
            preauth_cookie="any-preauth",
            timeout_seconds=2.0,
            poll_interval_seconds=0.02,
            probe_timeout_seconds=0.5,
        )
        create_attempt_id = creator.start_create_attempt(
            str(_make_fake_repo(tmp_path)), host_name="ready-wait-name-71001"
        )
        observed_waiting = False
        info = None
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline:
            info = creator.get_create_attempt_info(create_attempt_id)
            assert info is not None
            if info.status is AgentCreateAttemptStatus.WAITING_FOR_READY:
                observed_waiting = True
                assert info.agent_id == aid
            if info.status in (AgentCreateAttemptStatus.DONE, AgentCreateAttemptStatus.FAILED):
                break
            threading.Event().wait(0.005)
        assert observed_waiting, "the create attempt never reached WAITING_FOR_READY"
        assert info is not None and info.status is AgentCreateAttemptStatus.DONE
        creator.wait_for_all()


def test_create_attempts_change_after_canonical_ids_follows_the_host_permissions_link(
    tmp_path: Path, monkeypatch
) -> None:
    """Every notification that publishes the canonical agent id comes after the host permissions file landed.

    Latchkey auto-register defers an agent whose host permissions file is not
    there yet and retries only on a resolver change; an unchanged agents view
    is not one. This notification (wired to the resolver's ``notify_change``)
    is the first change after the link, so firing it before the link would
    leave a new workspace's own agent unregistered until the next discovery
    poll.
    """
    aid = AgentId.generate()
    hid = HostId.generate()
    install_stub_mngr_on_path(tmp_path / "fake-bin", monkeypatch, mngr_create_stub_body(aid, hid))
    latchkey = make_full_fake_latchkey(tmp_path / "latchkey")
    host_permissions_path = permissions_path_for_host(latchkey.plugin_data_dir, hid)
    create_attempt_ids: list[CreateAttemptId] = []
    is_host_file_present_by_canonical_notification: list[bool] = []

    def _on_changed() -> None:
        if not create_attempt_ids:
            return
        info = creator.get_create_attempt_info(create_attempt_ids[0])
        if info is not None and info.agent_id == aid:
            is_host_file_present_by_canonical_notification.append(host_permissions_path.is_file())

    with scripted_workspace_probe_server(ca_cert_path=_forward_ca_cert_path(tmp_path), not_ready_count=0) as port:
        creator = _make_test_creator(
            tmp_path,
            mngr_forward_port=port,
            preauth_cookie="any-preauth",
            timeout_seconds=5.0,
            poll_interval_seconds=0.02,
            probe_timeout_seconds=0.5,
            on_create_attempts_changed=_on_changed,
            latchkey=latchkey,
        )
        create_attempt_ids.append(
            creator.start_create_attempt(str(_make_fake_repo(tmp_path)), host_name="link-order-name-71003")
        )
        _wait_until_finished(creator, create_attempt_ids[0])
        info = creator.get_create_attempt_info(create_attempt_ids[0])
        assert info is not None and info.status is AgentCreateAttemptStatus.DONE
        creator.wait_for_all()

    assert is_host_file_present_by_canonical_notification
    assert all(is_host_file_present_by_canonical_notification), is_host_file_present_by_canonical_notification


def test_a_create_that_asks_for_the_doorway_has_mngr_create_mark_the_machine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The setting of a create reaches the ``mngr create`` it runs, as the command run on the new outer machine."""
    create_arguments_path = tmp_path / "mngr-create-arguments.txt"
    record_create_arguments = (
        f'if [ "$1" = "create" ]; then printf \'%s\\n\' "$@" > {shlex.quote(str(create_arguments_path))}; fi\n'
    )
    install_stub_mngr_on_path(
        tmp_path / "fake-bin",
        monkeypatch,
        record_create_arguments + mngr_create_stub_body(AgentId.generate(), HostId.generate()),
    )
    with scripted_workspace_probe_server(ca_cert_path=_forward_ca_cert_path(tmp_path), not_ready_count=0) as port:
        creator = _make_test_creator(tmp_path, mngr_forward_port=port, preauth_cookie="any-preauth")
        create_attempt_id = creator.start_create_attempt(
            str(_make_fake_repo(tmp_path)),
            host_name="doorway-create-71004",
            launch_mode=LaunchMode.VULTR,
            is_machine_on_doorway=True,
        )
        _wait_until_finished(creator, create_attempt_id)
        info = creator.get_create_attempt_info(create_attempt_id)
        assert info is not None and info.status is AgentCreateAttemptStatus.DONE, info
        creator.wait_for_all()

    create_arguments = create_arguments_path.read_text().splitlines()
    outer_command = create_arguments[create_arguments.index("--post-host-create-outer-command") + 1]
    assert outer_command == doorway_machine_marking_command()


_APP_SOURCE = AppSource(git_url="https://github.com/example/todo-app-71004", branch="v1.4.0")


class _RecordingAppInstaller(MutableModel):
    """An app installer that answers a canned outcome and records what the creator showed while it ran."""

    model_config = {"arbitrary_types_allowed": True}

    outcome: AppInstallOutcome = Field(description="What every install comes to")
    creator_box: list[AgentCreator] = Field(default_factory=list, description="The creator under test, once built")
    calls: list[tuple[AgentId, AppSource]] = Field(default_factory=list)
    statuses_while_installing: list[AgentCreateAttemptStatus] = Field(default_factory=list)
    running_step_ids_while_installing: list[str] = Field(default_factory=list)

    def __call__(self, agent_id: AgentId, app_source: AppSource) -> AppInstallOutcome:
        self.calls.append((agent_id, app_source))
        (info,) = self.creator_box[0].list_create_attempt_infos()
        assert info.progress is not None
        self.statuses_while_installing.append(info.status)
        self.running_step_ids_while_installing.extend(
            step.step_id for step in info.progress.steps if step.status is ProgressStepStatus.RUNNING
        )
        return self.outcome


def _run_create_to_done(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    host_name: str,
    installer: _RecordingAppInstaller | None,
    app_source: AppSource | None,
    store: PendingCreateAttemptStore | None = None,
) -> tuple[AgentCreator, CreateAttemptId, AgentId]:
    """Run one create against a stub ``mngr`` and a ready workspace until it is done; the creator, its attempt, its agent."""
    aid = AgentId.generate()
    install_stub_mngr_on_path(tmp_path / "fake-bin", monkeypatch, mngr_create_stub_body(aid, HostId.generate()))
    with scripted_workspace_probe_server(ca_cert_path=_forward_ca_cert_path(tmp_path), not_ready_count=0) as port:
        creator = _make_test_creator(
            tmp_path,
            mngr_forward_port=port,
            preauth_cookie="any-preauth",
            app_installer=installer,
            pending_create_attempt_store=store,
        )
        if installer is not None:
            installer.creator_box.append(creator)
        create_attempt_id = creator.start_create_attempt(
            str(_make_fake_repo(tmp_path)), host_name=host_name, app_source=app_source
        )
        _wait_until_finished(creator, create_attempt_id)
        creator.wait_for_all()
    return creator, create_attempt_id, aid


def test_a_create_with_an_app_installs_it_as_a_step_of_its_own_before_it_is_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    installer = _RecordingAppInstaller(outcome=AppInstallOutcome(result=AppInstallResult.INSTALLED, app_name="todo"))
    store = PendingCreateAttemptStore(records_dir=tmp_path / "pending")

    creator, create_attempt_id, aid = _run_create_to_done(
        tmp_path, monkeypatch, "app-step-71004", installer, _APP_SOURCE, store
    )

    assert installer.calls == [(aid, _APP_SOURCE)]
    assert installer.statuses_while_installing == [AgentCreateAttemptStatus.INSTALLING_APP]
    assert installer.running_step_ids_while_installing == ["install_app"]
    info = creator.get_create_attempt_info(create_attempt_id)
    assert info is not None and info.status is AgentCreateAttemptStatus.DONE
    assert info.app_install == AppInstallOutcome(result=AppInstallResult.INSTALLED, app_name="todo")
    assert info.progress is not None
    assert [step.step_id for step in info.progress.steps][-2:] == ["wait_for_ready", "install_app"]
    record = store.read_record(str(create_attempt_id))
    assert record is not None
    assert (record.request.app_git_url, record.request.app_branch) == (_APP_SOURCE.git_url, _APP_SOURCE.branch)
    log_sink = creator.get_log_sink(create_attempt_id)
    assert log_sink is not None
    assert "[Imbue Studio] todo is installed." in log_sink.tail_lines(50)


@pytest.mark.parametrize(
    "outcome",
    [
        AppInstallOutcome(result=AppInstallResult.NEEDS_GITHUB_ACCESS, detail="needs github-git-read"),
        AppInstallOutcome(result=AppInstallResult.INSTALLER_MISSING),
        AppInstallOutcome(result=AppInstallResult.COLLISION, detail="skill todo-triage"),
    ],
)
def test_an_app_install_that_falls_short_leaves_the_workspace_created(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: AppInstallOutcome
) -> None:
    """The workspace exists and is usable, so the attempt is done; what the install came to rides beside it."""
    installer = _RecordingAppInstaller(outcome=outcome)

    creator, create_attempt_id, _aid = _run_create_to_done(
        tmp_path, monkeypatch, "app-short-71005", installer, _APP_SOURCE
    )

    info = creator.get_create_attempt_info(create_attempt_id)
    assert info is not None and info.status is AgentCreateAttemptStatus.DONE
    assert info.redirect_url is not None
    assert info.error is None
    assert info.app_install == outcome


def test_a_create_without_an_app_plans_no_install_step_and_installs_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    installer = _RecordingAppInstaller(outcome=AppInstallOutcome(result=AppInstallResult.INSTALLED, app_name="todo"))

    creator, create_attempt_id, _aid = _run_create_to_done(tmp_path, monkeypatch, "no-app-71006", installer, None)

    assert installer.calls == []
    info = creator.get_create_attempt_info(create_attempt_id)
    assert info is not None and info.status is AgentCreateAttemptStatus.DONE
    assert info.app_install is None
    assert info.progress is not None
    assert "install_app" not in [step.step_id for step in info.progress.steps]


def test_a_creator_with_no_installer_reports_the_app_as_not_installed_rather_than_failing_the_create(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    creator, create_attempt_id, _aid = _run_create_to_done(
        tmp_path, monkeypatch, "no-installer-71007", None, _APP_SOURCE
    )

    info = creator.get_create_attempt_info(create_attempt_id)
    assert info is not None and info.status is AgentCreateAttemptStatus.DONE
    assert info.app_install is not None and info.app_install.result is AppInstallResult.FAILED


_CACHED_RELEASE_TAG = TemplateReleaseTag("minds-v7.3.1")


def _make_cached_template_origin(tmp_path: Path) -> Path:
    origin = tmp_path / "template-origin"
    _make_origin_repo_with_branch(origin, "release-branch")
    _git(origin, "tag", "-a", str(_CACHED_RELEASE_TAG), "release-branch", "-m", "release")
    return origin


def _record_mngr_create_cwd_body(record: Path, agent_id: AgentId, host_id: HostId) -> str:
    """A ``mngr`` stub that writes what ``mngr create`` would read from its cwd's repo, then reports the create."""
    quoted_record = shlex.quote(str(record))
    return (
        f'if [ "$1" = "create" ]; then\n'
        f"  git rev-parse --abbrev-ref HEAD > {quoted_record}\n"
        f"  git rev-parse HEAD >> {quoted_record}\n"
        f"  git remote get-url origin >> {quoted_record}\n"
        f"fi\n" + mngr_create_stub_body(agent_id, host_id)
    )


def _make_ready_template_cache(
    tmp_path: Path, origin_url: str, concurrency_group: ConcurrencyGroup
) -> WorkspaceTemplateCache:
    cache = make_test_workspace_template_cache(origin_url, _CACHED_RELEASE_TAG, tmp_path, concurrency_group)
    assert cache.prefetch_once() is WorkspaceTemplateCacheStatus.READY
    return cache


def _install_mngr_recording_create_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Put a ``mngr`` stub on PATH whose create records what it read from its cwd's repo; returns the record's path."""
    record = tmp_path / "mngr-create-cwd.txt"
    install_stub_mngr_on_path(
        tmp_path / "fake-bin",
        monkeypatch,
        _record_mngr_create_cwd_body(record, AgentId.generate(), HostId.generate()),
    )
    return record


def _run_create_of_cached_release(
    tmp_path: Path, origin_url: str, cache: WorkspaceTemplateCache
) -> tuple[AgentCreator, CreateAttemptId]:
    with scripted_workspace_probe_server(ca_cert_path=_forward_ca_cert_path(tmp_path), not_ready_count=0) as port:
        creator = _make_test_creator(
            tmp_path, mngr_forward_port=port, preauth_cookie="any-preauth", template_clone_cache=cache
        )
        create_attempt_id = creator.start_create_attempt(
            origin_url, host_name="cached-template-71003", branch=str(_CACHED_RELEASE_TAG)
        )
        _wait_until_finished(creator, create_attempt_id)
        creator.wait_for_all()
    return creator, create_attempt_id


def _create_log(creator: AgentCreator, create_attempt_id: CreateAttemptId) -> tuple[str, ...]:
    log_sink = creator.get_log_sink(create_attempt_id)
    assert log_sink is not None
    return log_sink.tail_lines(CREATE_ATTEMPT_LOG_REPLAY_MAX_LINES)


def test_a_create_of_the_cached_template_release_runs_mngr_create_in_a_copy_of_the_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_concurrency_group: ConcurrencyGroup
) -> None:
    origin = _make_cached_template_origin(tmp_path)
    origin_url = "file://{}".format(origin)
    release_commit = _git(origin, "rev-parse", f"{_CACHED_RELEASE_TAG}^{{commit}}")
    cache = _make_ready_template_cache(tmp_path, origin_url, root_concurrency_group)
    # From here a network clone fails, so a finished create can only have come from the cache.
    origin.rename(tmp_path / "template-origin-offline")
    record = _install_mngr_recording_create_cwd(tmp_path, monkeypatch)

    creator, create_attempt_id = _run_create_of_cached_release(tmp_path, origin_url, cache)

    info = creator.get_create_attempt_info(create_attempt_id)
    assert info is not None and info.status is AgentCreateAttemptStatus.DONE, info
    assert record.read_text().split() == [str(_CACHED_RELEASE_TAG), release_commit, origin_url]
    create_log = _create_log(creator, create_attempt_id)
    assert any("from this computer's cache" in line for line in create_log)
    assert not any(line.startswith("[Imbue Studio] Cloning") for line in create_log)


def test_a_create_clones_from_the_network_when_the_cached_copy_is_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_concurrency_group: ConcurrencyGroup
) -> None:
    origin = _make_cached_template_origin(tmp_path)
    origin_url = "file://{}".format(origin)
    release_commit = _git(origin, "rev-parse", f"{_CACHED_RELEASE_TAG}^{{commit}}")
    cache = _make_ready_template_cache(tmp_path, origin_url, root_concurrency_group)
    # The OS may empty the cache root at any time.
    shutil.rmtree(cache.entry_dir / ".git" / "objects")
    record = _install_mngr_recording_create_cwd(tmp_path, monkeypatch)

    creator, create_attempt_id = _run_create_of_cached_release(tmp_path, origin_url, cache)

    info = creator.get_create_attempt_info(create_attempt_id)
    assert info is not None and info.status is AgentCreateAttemptStatus.DONE, info
    assert record.read_text().split() == [str(_CACHED_RELEASE_TAG), release_commit, origin_url]
    assert any(line.startswith("[Imbue Studio] Cloning") for line in _create_log(creator, create_attempt_id))
    assert cache.status is WorkspaceTemplateCacheStatus.UNAVAILABLE


@pytest.mark.parametrize(
    ("error_class", "message"),
    [
        (QUOTA_EXCEEDED_ERROR_CLASS, "This account is on the waitlist."),
        (
            EMAIL_NOT_VERIFIED_ERROR_CLASS,
            "Creating a remote workspace requires a verified email address. We just emailed a verification link "
            "to alice@example.com -- check your inbox (and your spam folder), click the link, then retry.",
        ),
    ],
)
def test_an_account_refused_create_fails_the_attempt_without_an_error_log(
    tmp_path: Path, monkeypatch, error_class: str, message: str
) -> None:
    """A guest's or unverified account's refusal is a correct outcome shown on the creating page, not a fault.

    ERROR records become error-tracker events, so logging this one there filed an
    event for every guest who tried to create a workspace.
    """
    refusal = json.dumps({"event": "error", "error_class": error_class, "message": message})
    install_stub_mngr_on_path(
        tmp_path / "fake-bin", monkeypatch, f'if [ "$1" = "create" ]; then echo \'{refusal}\'; exit 1; fi\nexit 0'
    )
    creator = _make_test_creator(tmp_path)

    with capture_error_logs() as error_records:
        create_attempt_id = creator.start_create_attempt(str(_make_fake_repo(tmp_path)), host_name="waitlist-71003")
        _wait_until_finished(creator, create_attempt_id)
        creator.wait_for_all()

    info = creator.get_create_attempt_info(create_attempt_id)
    assert info is not None and info.status is AgentCreateAttemptStatus.FAILED
    assert info.error == message
    assert error_records == []


def test_a_create_failing_on_an_expired_session_asks_for_a_sign_in_without_an_error_log(
    tmp_path: Path, monkeypatch
) -> None:
    """The creating page asks for a fresh sign-in and retries, so an expired session is not a fault to report."""
    refusal = json.dumps(
        {
            "event": "error",
            "error_class": "ProviderDiscoveryError",
            "message": "Discovery failed: Refresh rejected by connector: Session missing in db or has expired",
            "cause_error_classes": ["ImbueCloudSessionExpiredError"],
        }
    )
    install_stub_mngr_on_path(
        tmp_path / "fake-bin", monkeypatch, f'if [ "$1" = "create" ]; then echo \'{refusal}\'; exit 1; fi\nexit 0'
    )
    creator = _make_test_creator(tmp_path)

    with capture_error_logs() as error_records:
        create_attempt_id = creator.start_create_attempt(str(_make_fake_repo(tmp_path)), host_name="expired-71005")
        _wait_until_finished(creator, create_attempt_id)
        creator.wait_for_all()

    info = creator.get_create_attempt_info(create_attempt_id)
    assert info is not None and info.status is AgentCreateAttemptStatus.FAILED
    assert info.error == IMBUE_CLOUD_SIGN_IN_REQUIRED_MESSAGE
    assert info.error_kind is CreateAttemptErrorKind.IMBUE_CLOUD_SIGN_IN_REQUIRED
    assert error_records == []


def test_a_create_failing_for_any_other_reason_still_logs_an_error(tmp_path: Path, monkeypatch) -> None:
    install_stub_mngr_on_path(tmp_path / "fake-bin", monkeypatch, 'if [ "$1" = "create" ]; then exit 1; fi\nexit 0')
    creator = _make_test_creator(tmp_path)

    with capture_error_logs() as error_records:
        create_attempt_id = creator.start_create_attempt(str(_make_fake_repo(tmp_path)), host_name="failing-71004")
        _wait_until_finished(creator, create_attempt_id)
        creator.wait_for_all()

    info = creator.get_create_attempt_info(create_attempt_id)
    assert info is not None and info.status is AgentCreateAttemptStatus.FAILED
    assert any("Failed to create agent for create attempt" in record for record in error_records)


def test_scratch_clone_roots_are_unique_per_create_attempt() -> None:
    """Two overlapping creates from one repo must not share a directory.

    The old path was ``<tmp>/minds-clone-<repo_name>``, keyed on the repo name
    alone and rmtree'd on the way in, so the second create deleted the directory
    the first was using as its ``mngr create`` cwd -- whatever launch modes the
    two had picked.
    """
    first = make_scratch_clone_root("default-workspace-template")
    second = make_scratch_clone_root("default-workspace-template")
    try:
        assert first != second
        assert first.is_dir()
        assert second.is_dir()
        assert first.name.startswith(SCRATCH_CLONE_DIR_PREFIX)
    finally:
        shutil.rmtree(first, ignore_errors=True)
        shutil.rmtree(second, ignore_errors=True)


def test_sweep_reclaims_stale_scratch_clones_but_spares_live_ones(tmp_path: Path) -> None:
    """Startup sweep collects what a force-quit leaked, and nothing else.

    Per-attempt directories are removed in the attempt's ``finally``, which a
    force-quit skips (the create worker is a daemon thread), and a full clone is
    ~240MB. The age guard is what keeps the sweep from deleting a clone belonging
    to a concurrently running second Imbue Studio instance -- i.e. from reintroducing the
    very race this change removes.
    """
    stale = make_scratch_clone_root("default-workspace-template", temp_dir=tmp_path)
    live = make_scratch_clone_root("default-workspace-template", temp_dir=tmp_path)
    unrelated = tmp_path / "some-other-tempdir"
    unrelated.mkdir()
    aged_out = time.time() - ORPHANED_SCRATCH_CLONE_AGE_SECONDS - 60
    os.utime(stale, (aged_out, aged_out))

    sweep_orphaned_scratch_clones(tmp_path)

    assert not stale.exists()
    assert live.is_dir()
    assert unrelated.is_dir()


# this tests: IF a create was killed while its initial data was on this computer, in this app's directory or in
# the one mngr stages an rsync upload in
# THEN: the startup sweep removes each such directory once it is a day old, and keeps a fresh one and any other
@pytest.mark.parametrize("prefix", [INITIAL_DATA_DIR_PREFIX, UPLOAD_STAGING_DIR_PREFIX])
def test_sweep_removes_stale_initial_data_copies_but_spares_live_ones(tmp_path: Path, prefix: str) -> None:
    stale = tmp_path / f"{prefix}left-by-a-killed-create"
    live = tmp_path / f"{prefix}of-a-running-create"
    unrelated = tmp_path / "some-other-tempdir"
    for directory in (stale, live, unrelated):
        directory.mkdir()
        (directory / INITIAL_DATA_FILE_NAME).write_text("{}")
    aged_out = time.time() - ORPHANED_SCRATCH_CLONE_AGE_SECONDS - 60
    os.utime(stale, (aged_out, aged_out))
    os.utime(unrelated, (aged_out, aged_out))

    sweep_orphaned_initial_data_copies(tmp_path)

    assert not stale.exists()
    assert (live / INITIAL_DATA_FILE_NAME).is_file()
    assert (unrelated / INITIAL_DATA_FILE_NAME).is_file()


def test_build_mngr_create_command_keeps_a_repo_path_with_spaces_whole_through_mngrs_build_arg_tokenizing() -> None:
    repo_path = "/Users/someone/Imbue Dropbox/src/default-workspace-template"
    command = _build_mngr_create_command(
        launch_mode=LaunchMode.IMBUE_CLOUD,
        host_name=HostName("hello"),
        imbue_cloud_user_id="11111111-1111-1111-1111-111111111111",
        imbue_cloud_repo_url=repo_path,
        imbue_cloud_branch_or_tag="it's-a-branch",
    )
    build_arg_values = [command[index + 1] for index, flag in enumerate(command) if flag == "-b"]
    # ``mngr create`` shell-tokenizes each ``-b`` value (``_split_cli_args``); each must come back as one token.
    tokens = [token for value in build_arg_values for token in shlex.split(value)]
    assert f"repo_url={repo_path}" in tokens
    assert "repo_branch_or_tag=it's-a-branch" in tokens


@contextmanager
def _bootstrap_tail(command: tuple[str, ...]) -> Generator[_BootstrapProgressTail, None, None]:
    """An unstarted tail of ``command`` under the ready step, with a fresh tracker, inside its own concurrency group."""
    tracker = OperationProgressTracker(expected_seconds_by_step_id={}, default_expected_seconds=10.0)
    with ConcurrencyGroup(name=f"bootstrap-tail-{uuid4().hex}") as cg:
        yield _BootstrapProgressTail(
            command=command, concurrency_group=cg, tracker=tracker, parent_step_id="wait_for_ready"
        )


def test_bootstrap_progress_tail_feeds_the_followed_events_into_the_tracker_until_stopped() -> None:
    """The tail runs one follow command for the whole wait and nests what it prints under the ready step."""
    line = (
        '{"timestamp": "2026-10-18T01:30:00.000000000Z", "type": "bootstrap_step_started", "event_id": "boot-1", '
        '"source": "bootstrap", "step": "sync_venv", "label": "Installing packages"}'
    )
    with _bootstrap_tail(("sh", "-c", f"echo '{line}'; sleep 130003")) as tail:
        tail.tracker.announce_plan([ProgressStep(step_id=ProgressStepId("wait_for_ready"), label="Waiting")], None)
        tail.tracker.start_step("wait_for_ready", "Waiting", None, None)
        tail.start()
        wait_for(
            lambda: tail.tracker.snapshot().current_label == "Installing packages",
            timeout=10.0,
            error_message="the followed event never reached the tracker",
        )
        tail.stop()
        assert tail.process is None


def test_bootstrap_progress_tail_stop_outlives_a_follow_that_ignores_sigterm() -> None:
    """Stopping the tail never raises out of the readiness wait: a follow deaf to SIGTERM is killed after its grace."""
    with _bootstrap_tail(("sh", "-c", "trap '' TERM; echo started; sleep 130005")) as tail:
        tail.start()
        process = tail.process
        assert process is not None
        # The shell prints "started" only after installing the trap; a stop sent
        # earlier would hit a shell that still dies on SIGTERM and skip the kill path.
        wait_for(lambda: "started" in process.read_stdout(), timeout=10.0, error_message="the follow never started")

        tail.stop()

        assert tail.process is None
        wait_for(process.is_finished, timeout=10.0, error_message="the follow outlived its stop")


def test_bootstrap_progress_tail_reports_a_follow_that_exited_on_its_own() -> None:
    """A follow that dies before the wait ends (mngr refused it) is said in the log, with its stderr, not lost."""
    with (
        capture_log_warnings() as warnings,
        _bootstrap_tail(("sh", "-c", "echo 'no such agent 48217' >&2; exit 3")) as tail,
    ):
        tail.start()
        process = tail.process
        assert process is not None
        wait_for(process.is_finished, timeout=10.0, error_message="the follow never exited")

        tail.stop()

    assert tail.process is None
    assert len(warnings) == 1
    assert "exited early with code 3" in warnings[0]
    assert "no such agent 48217" in warnings[0]


def test_bootstrap_progress_tail_tolerates_a_command_that_cannot_start() -> None:
    with _bootstrap_tail((f"/nonexistent/mngr-{uuid4().hex}", "event")) as tail:
        tail.start()
        tail.stop()
    assert tail.tracker.snapshot().current_label == ""


# The initial data a create hands its workspace, and what the create ends on

_INITIAL_DATA_UPLOAD_SUFFIX = f":{INITIAL_DATA_REMOTE_PATH}:0600"
_IMBUE_CLOUD_BACKUPS = BackupSetupRequest(
    backup_provider=BackupProvider.IMBUE_CLOUD, account_email="owner@example.com"
)


def _initial_data(backup_request: BackupSetupRequest | None) -> WorkspaceInitialData:
    return build_workspace_initial_data(
        profile_snapshot=build_profile_snapshot_document(
            "user-7c4d", "device-1", datetime(2026, 10, 28, tzinfo=timezone.utc), {}
        ),
        timezone_name="Europe/Berlin",
        update_settings=InitialDataUpdateSettings(
            channel="stable",
            feed_base_url="https://updates.example.com",
            is_auto_update_enabled=True,
            window_start_hour=2,
            window_end_hour=5,
        ),
        backup_request=backup_request,
    )


def _install_mngr_recording_its_calls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    agent_id: AgentId,
    host_id: HostId,
    is_exec_refused: bool = False,
    is_fast_path_unavailable: bool = False,
) -> Path:
    """Put a ``mngr`` stub on PATH whose create keeps its arguments and a copy of the initial data it was told to
    upload, and whose exec keeps its command (and then fails, when ``is_exec_refused``); returns the directory it
    records into. With ``is_fast_path_unavailable`` a create that requires the Imbue Cloud fast path fails as the
    provider fails one it has no matching pool host for."""
    record_dir = tmp_path / "mngr-record"
    record_dir.mkdir()
    quoted_record_dir = shlex.quote(str(record_dir))
    install_stub_mngr_on_path(
        tmp_path / "fake-bin",
        monkeypatch,
        f'if [ "$1" = "create" ]; then\n'
        f"  printf '%s\\n' \"$@\" > {quoted_record_dir}/create-argv\n"
        f'  for arg in "$@"; do\n'
        f'    case "$arg" in\n'
        f'      *{_INITIAL_DATA_UPLOAD_SUFFIX}) cp "${{arg%%:*}}" {quoted_record_dir}/uploaded.json ;;\n'
        f"    esac\n"
        f"  done\n"
        f"fi\n"
        f'if [ "$1" = "exec" ]; then printf \'%s\\n\' "$*" >> {quoted_record_dir}/exec-calls; fi\n'
        + (
            'if [ "$1" = "exec" ]; then echo "the machine refused the command" >&2; exit 1; fi\n'
            if is_exec_refused
            else ""
        )
        + (
            'if [ "$1" = "create" ]; then for arg in "$@"; do if [ "$arg" = "fast_mode=require" ]; then\n'
            '  echo \'{"event": "error", "error_class": "FastPathUnavailableError", "message": "no match"}\'\n'
            "  exit 1\n"
            "fi; done; fi\n"
            if is_fast_path_unavailable
            else ""
        )
        + mngr_create_stub_body(agent_id, host_id),
    )
    return record_dir


def _recorded_create_argv(record_dir: Path) -> list[str]:
    return (record_dir / "create-argv").read_text().splitlines()


def _recorded_exec_calls(record_dir: Path) -> list[str]:
    """Each ``mngr exec`` run so far, by its arguments."""
    exec_calls = record_dir / "exec-calls"
    return exec_calls.read_text().splitlines() if exec_calls.exists() else []


def _install_restic_that_initializes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point the app at a restic stand-in that answers its version and fails everything else, so that the older
    setup of a workspace's backups asks the connector for its repository and then gives up without the network."""
    stub = tmp_path / "restic-that-initializes-nothing"
    stub.write_text(
        '#!/bin/sh\nif [ "$1" = "version" ]; then echo "restic 0.18.0 compiled with go"; exit 0; fi\n'
        'echo "Fatal: this restic initializes nothing" >&2\nexit 1\n'
    )
    stub.chmod(0o755)
    monkeypatch.setenv("MINDS_RESTIC_BINARY", str(stub))


def _create_with_initial_data(
    tmp_path: Path,
    *,
    status: ForwardAnswer,
    answers_by_route: Mapping[tuple[str, str], ForwardAnswer] | None = None,
    backup_request: BackupSetupRequest | None = None,
    initial_data: WorkspaceInitialData | None = None,
    write_record: Callable[[AgentId, HostId], None] | None = None,
    imbue_cloud_cli: ImbueCloudCli | None = None,
    write_profile_of_older_template: Callable[[AgentId], None] | None = None,
    timeout_seconds: float = 5.0,
    launch_mode: LaunchMode = LaunchMode.DOCKER,
    account_id: str = "",
    report_backup_setup_failure: Callable[[AgentId, BackupSetupFailureKind], None] | None = None,
    # What the threads a finished create leaves running are waited on for, before they are stopped.
    is_settled: Callable[[], bool] | None = None,
) -> tuple[AgentCreateAttemptInfo, list[httpx2.Request]]:
    """Run one create to its end against a workspace whose status route answers ``status``; the attempt as it
    ended, and every request the workspace was sent."""
    requests, handler = routing_workspace_forward(answers_by_route or {}, status=status)
    creator = _make_test_creator(
        tmp_path,
        timeout_seconds=timeout_seconds,
        poll_interval_seconds=0.02,
        workspace_routes=make_fake_workspace_routes_client(handler),
        imbue_cloud_cli=imbue_cloud_cli,
        write_profile_of_older_template=write_profile_of_older_template,
        report_backup_setup_failure=report_backup_setup_failure,
    )
    create_attempt_id = creator.start_create_attempt(
        str(_make_fake_repo(tmp_path)),
        host_name="initial-data-71010",
        launch_mode=launch_mode,
        account_id=account_id,
        backup_request=backup_request,
        initial_data=initial_data if initial_data is not None else _initial_data(backup_request),
        write_record=write_record,
    )
    _wait_until_finished(creator, create_attempt_id)
    creator.wait_for_all()
    if is_settled is not None:
        wait_for(is_settled, timeout=10.0, error_message="what the create left running never settled")
    creator.root_concurrency_group.__exit__(None, None, None)
    info = creator.get_create_attempt_info(create_attempt_id)
    assert info is not None
    return info, requests


@pytest.mark.parametrize("launch_mode", [LaunchMode.DOCKER, LaunchMode.LIMA, LaunchMode.VULTR, LaunchMode.IMBUE_CLOUD])
def test_build_mngr_create_command_uploads_the_initial_data_to_the_machines_host_directory(
    launch_mode: LaunchMode,
) -> None:
    command = _build_mngr_create_command(
        launch_mode,
        HostName("workspace-1"),
        imbue_cloud_user_id="user-7c4d",
        initial_data_path=Path("/tmp/minds-initial-data-x/initial_data.json"),
    )

    upload = command[command.index("--upload-file") + 1]
    # The mode is named, so that a provider that provisions by upload writes the document, which can hold
    # storage credentials, readable by its owner alone.
    assert upload == "/tmp/minds-initial-data-x/initial_data.json:/home/user/.mngr/initial_data.json:0600"
    assert UploadFileSpec.from_string(upload) == UploadFileSpec(
        local_path=Path("/tmp/minds-initial-data-x/initial_data.json"),
        remote_path=Path(INITIAL_DATA_REMOTE_PATH),
        mode="0600",
    )
    assert INITIAL_DATA_REMOTE_PATH == f"{WORKSPACE_HOST_DIR}/initial_data.json"


def test_build_mngr_create_command_uploads_nothing_for_a_create_with_no_initial_data() -> None:
    command = _build_mngr_create_command(
        LaunchMode.IMBUE_CLOUD, HostName("workspace-1"), imbue_cloud_user_id="user-7c4d"
    )

    assert "--upload-file" not in command


# this tests: IF the workspace's status says the initial data was applied
# THEN: the create is DONE, and the document it uploaded was the one it was given, gone from this computer again
def test_a_create_is_done_once_the_workspace_says_it_applied_its_initial_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_id, host_id = AgentId.generate(), HostId.generate()
    record_dir = _install_mngr_recording_its_calls(tmp_path, monkeypatch, agent_id, host_id)
    backup_request = BackupSetupRequest(
        backup_provider=BackupProvider.API_KEY,
        api_key_env_text="RESTIC_REPOSITORY=s3:https://s3.example.com/bucket\nAWS_ACCESS_KEY_ID=access-key\n",
    )
    recorded: list[tuple[AgentId, HostId]] = []

    info, requests = _create_with_initial_data(
        tmp_path,
        status=workspace_status_response(initial_data=applied_initial_data_status()),
        backup_request=backup_request,
        write_record=lambda created_agent_id, created_host_id: recorded.append((created_agent_id, created_host_id)),
    )

    assert info.status is AgentCreateAttemptStatus.DONE, info.error
    assert json.loads((record_dir / "uploaded.json").read_text()) == initial_data_document(
        _initial_data(backup_request)
    )
    (upload,) = [arg for arg in _recorded_create_argv(record_dir) if arg.endswith(_INITIAL_DATA_UPLOAD_SUFFIX)]
    assert not Path(upload.removesuffix(_INITIAL_DATA_UPLOAD_SUFFIX)).exists()
    assert recorded == [(agent_id, host_id)]
    # Nothing was written into the workspace by this app, and nothing was run in it.
    assert workspace_route_requests(requests) == []
    assert not (record_dir / "exec-calls").exists()


# this tests: IF the workspace says it could not apply the document
# THEN: the workspace's record is written, as for a create that succeeded, and the create then fails with the
# workspace's own reason, so the machine that was made is a workspace like any other
def test_a_create_writes_the_record_and_then_fails_with_the_workspaces_reason_when_the_initial_data_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_id, host_id = AgentId.generate(), HostId.generate()
    _install_mngr_recording_its_calls(tmp_path, monkeypatch, agent_id, host_id)
    recorded: list[tuple[AgentId, HostId]] = []
    cli = make_fake_imbue_cloud_cli()

    info, requests = _create_with_initial_data(
        tmp_path,
        status=workspace_status_response(
            initial_data={
                "state": "FAILED",
                "detail": "backups: repository_url must be a rest: address",
                "applied_at": None,
            }
        ),
        backup_request=_IMBUE_CLOUD_BACKUPS,
        imbue_cloud_cli=cli,
        write_record=lambda created_agent_id, created_host_id: recorded.append((created_agent_id, created_host_id)),
    )

    assert info.status is AgentCreateAttemptStatus.FAILED
    assert info.error is not None and "backups: repository_url must be a rest: address" in info.error
    assert info.error_kind is CreateAttemptErrorKind.SETTINGS_NOT_CONFIRMED
    assert recorded == [(agent_id, host_id)]
    # The create's last step is for a workspace that applied its initial data: nothing is asked of Imbue Cloud
    # for this one, and nothing is written into it.
    assert cli.created_backup_repositories == []
    assert workspace_route_requests(requests) == []


# this tests: IF the workspace says it found no document (or names a state this build does not know)
# THEN: the record is written, and the create fails saying the workspace did not take what it was created with
@pytest.mark.parametrize("state", ["NONE", "SOMETHING_NEWER"])
def test_a_create_fails_when_the_workspace_did_not_take_its_initial_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    agent_id = AgentId.generate()
    _install_mngr_recording_its_calls(tmp_path, monkeypatch, agent_id, HostId.generate())
    recorded: list[AgentId] = []

    info, _requests = _create_with_initial_data(
        tmp_path,
        status=workspace_status_response(initial_data={"state": state, "detail": "", "applied_at": None}),
        write_record=lambda created_agent_id, _host_id: recorded.append(created_agent_id),
    )

    assert info.status is AgentCreateAttemptStatus.FAILED
    assert info.error is not None and "did not take the settings it was created with" in info.error
    assert info.error_kind is CreateAttemptErrorKind.SETTINGS_NOT_CONFIRMED
    assert recorded == [agent_id]


# this tests: IF the workspace's status never answers in the time the create allows for readiness
# THEN: the record is written, and the create fails for that: it does not pass for a workspace nobody confirmed
def test_a_create_fails_when_the_workspace_never_confirms_in_the_readiness_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_id = AgentId.generate()
    _install_mngr_recording_its_calls(tmp_path, monkeypatch, agent_id, HostId.generate())
    recorded: list[AgentId] = []

    info, requests = _create_with_initial_data(
        tmp_path,
        status=httpx2.ConnectError("the workspace is not listening"),
        timeout_seconds=0.3,
        write_record=lambda created_agent_id, _host_id: recorded.append(created_agent_id),
    )

    assert info.status is AgentCreateAttemptStatus.FAILED
    assert info.error is not None and "did not answer within" in info.error
    assert info.error_kind is CreateAttemptErrorKind.SETTINGS_NOT_CONFIRMED
    assert recorded == [agent_id]
    assert len(requests) > 1


# this tests: IF the record of a create that did not confirm its settings cannot be written
# THEN: the create fails as not confirmed all the same, with the workspace's reason and not the record's
def test_a_create_that_did_not_confirm_its_settings_fails_as_not_confirmed_when_its_record_cannot_be_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_mngr_recording_its_calls(tmp_path, monkeypatch, AgentId.generate(), HostId.generate())

    def refuse(_agent_id: AgentId, _host_id: HostId) -> None:
        raise ImbueCloudCliError("the connector could not be reached")

    info, _requests = _create_with_initial_data(
        tmp_path,
        status=workspace_status_response(initial_data={"state": "NONE", "detail": "", "applied_at": None}),
        write_record=refuse,
    )

    assert info.status is AgentCreateAttemptStatus.FAILED
    assert info.error_kind is CreateAttemptErrorKind.SETTINGS_NOT_CONFIRMED
    assert info.error is not None and "the connector could not be reached" not in info.error


# this tests: IF the record of a create whose workspace applied its initial data cannot be written on this computer
# THEN: the create is DONE all the same: the workspace is made and holds its settings, and a failed create
# would offer to make it again under a name it holds
def test_a_create_whose_settings_were_applied_is_done_when_its_record_cannot_be_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_mngr_recording_its_calls(tmp_path, monkeypatch, AgentId.generate(), HostId.generate())

    def refuse(_agent_id: AgentId, _host_id: HostId) -> None:
        raise OSError("No space left on device")

    info, _requests = _create_with_initial_data(
        tmp_path,
        status=workspace_status_response(initial_data=applied_initial_data_status()),
        write_record=refuse,
    )

    assert info.status is AgentCreateAttemptStatus.DONE, info.error
    assert info.error_kind is None


# this tests: IF the workspace's status carries no ``initial_data`` member, or the workspace has no status at all
# (a template from before the initial data, which ignored the document)
# THEN: the document is removed from the machine before the workspace's record is written, the create is DONE,
# and this app writes the profile by its command
@pytest.mark.parametrize("status", [workspace_status_response(), WORKSPACE_STATUS_NOT_FOUND])
def test_a_create_on_a_template_from_before_the_initial_data_runs_the_older_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: httpx2.Response
) -> None:
    agent_id, host_id = AgentId.generate(), HostId.generate()
    record_dir = _install_mngr_recording_its_calls(tmp_path, monkeypatch, agent_id, host_id)
    removal = f"exec {agent_id}@{host_id}.docker rm -f {INITIAL_DATA_REMOTE_PATH} --no-start"
    profile_written_for: list[AgentId] = []
    exec_calls_at_the_record: list[list[str]] = []

    info, requests = _create_with_initial_data(
        tmp_path,
        status=status,
        write_profile_of_older_template=profile_written_for.append,
        write_record=lambda _agent_id, _host_id: exec_calls_at_the_record.append(_recorded_exec_calls(record_dir)),
    )

    assert info.status is AgentCreateAttemptStatus.DONE, info.error
    assert profile_written_for == [agent_id]
    assert exec_calls_at_the_record == [[removal]]
    assert _recorded_exec_calls(record_dir) == [removal]
    assert workspace_route_requests(requests) == []


# this tests: IF the document a template from before the initial data ignored cannot be removed from the machine
# THEN: the create is DONE all the same, with its record written, and the failure is logged as a warning
def test_a_create_on_an_older_template_is_done_when_the_ignored_document_cannot_be_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_id, host_id = AgentId.generate(), HostId.generate()
    record_dir = _install_mngr_recording_its_calls(tmp_path, monkeypatch, agent_id, host_id, is_exec_refused=True)
    recorded: list[AgentId] = []

    with capture_loguru(level="WARNING") as log_output:
        info, _requests = _create_with_initial_data(
            tmp_path,
            status=workspace_status_response(),
            write_record=lambda created_agent_id, _host_id: recorded.append(created_agent_id),
        )

    assert info.status is AgentCreateAttemptStatus.DONE, info.error
    assert recorded == [agent_id]
    assert len(_recorded_exec_calls(record_dir)) == 1
    assert (
        f"Could not remove the initial data document that workspace {agent_id} ignored: "
        "the machine refused the command"
    ) in log_output.getvalue()


# this tests: IF a create on Imbue Cloud leases a machine on a template from before the initial data (its status
# has no ``initial_data`` member)
# THEN: the document is removed from that machine, named by its Imbue Cloud provider, before the workspace's
# record is written, the older setup of the backups is the one ask the connector gets for the workspace, and no
# workspace route is called
def test_an_imbue_cloud_create_on_an_older_template_asks_the_connector_once_by_the_older_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_id, host_id = AgentId.generate(), HostId.generate()
    record_dir = _install_mngr_recording_its_calls(tmp_path, monkeypatch, agent_id, host_id)
    _install_restic_that_initializes_nothing(tmp_path, monkeypatch)
    account_id = "user-7c4d"
    provider_instance_name = provider_instance_name_for_launch(LaunchMode.IMBUE_CLOUD, imbue_cloud_user_id=account_id)
    removal = f"exec {agent_id}@{host_id}.{provider_instance_name} rm -f {INITIAL_DATA_REMOTE_PATH} --no-start"
    events: list[tuple[str, list[str]]] = []
    given_up_on: list[AgentId] = []

    def note(event: str) -> None:
        events.append((event, _recorded_exec_calls(record_dir)))

    info, requests = _create_with_initial_data(
        tmp_path,
        status=workspace_status_response(),
        launch_mode=LaunchMode.IMBUE_CLOUD,
        account_id=account_id,
        backup_request=_IMBUE_CLOUD_BACKUPS,
        imbue_cloud_cli=_AskNotingCli(connector_url=FAKE_CONNECTOR_URL, note_ask=note),
        write_record=lambda _agent_id, _host_id: note("record written"),
        report_backup_setup_failure=lambda reported_agent_id, _kind: given_up_on.append(reported_agent_id),
        is_settled=lambda: bool(given_up_on),
    )

    assert info.status is AgentCreateAttemptStatus.DONE, info.error
    assert events == [
        ("record written", [removal]),
        (f"connector asked for {agent_id} as owner@example.com", [removal]),
    ]
    assert workspace_route_requests(requests) == []


# this tests: IF a create that chose Imbue Cloud backups lands on a template from before the initial data, whose
# workspace would say it awaits storage were it asked
# THEN: this app's older setup of the backups runs once, asking the connector once and telling the user when it
# gives up, and the create's last step, which is for a workspace that applied its initial data, does not run
def test_a_create_on_an_older_template_sets_the_backups_up_by_the_older_path_and_skips_the_last_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_id = AgentId.generate()
    _install_mngr_recording_its_calls(tmp_path, monkeypatch, agent_id, HostId.generate())
    _install_restic_that_initializes_nothing(tmp_path, monkeypatch)
    cli = make_fake_imbue_cloud_cli()
    reported: list[tuple[AgentId, BackupSetupFailureKind]] = []

    info, requests = _create_with_initial_data(
        tmp_path,
        status=workspace_status_response(),
        answers_by_route={
            READ_BACKUP_STATE_ROUTE: httpx2.Response(
                200, json=workspace_backup_state_body("IMBUE_CLOUD", "AWAITING_STORAGE")
            )
        },
        backup_request=_IMBUE_CLOUD_BACKUPS,
        imbue_cloud_cli=cli,
        report_backup_setup_failure=lambda reported_agent_id, kind: reported.append((reported_agent_id, kind)),
        is_settled=lambda: bool(reported),
    )

    assert info.status is AgentCreateAttemptStatus.DONE, info.error
    assert cli.created_backup_repositories == [str(agent_id)]
    assert reported == [(agent_id, BackupSetupFailureKind.OTHER)]
    assert workspace_route_requests(requests) == []


# this tests: IF the workspace is too new for this build
# THEN: its record is written, the create fails with the sentence that says so under a kind of its own, and
# neither the older paths nor the last step runs
def test_a_create_of_a_workspace_too_new_for_this_build_fails_and_runs_neither_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_id = AgentId.generate()
    record_dir = _install_mngr_recording_its_calls(tmp_path, monkeypatch, agent_id, HostId.generate())
    profile_written_for: list[AgentId] = []
    recorded: list[AgentId] = []
    cli = make_fake_imbue_cloud_cli()

    info, requests = _create_with_initial_data(
        tmp_path,
        status=too_new_workspace_status_response(),
        backup_request=_IMBUE_CLOUD_BACKUPS,
        imbue_cloud_cli=cli,
        write_profile_of_older_template=profile_written_for.append,
        write_record=lambda created_agent_id, _host_id: recorded.append(created_agent_id),
    )

    assert info.status is AgentCreateAttemptStatus.FAILED
    assert info.error == NEWER_WORKSPACE_SENTENCE
    assert info.error_kind is CreateAttemptErrorKind.WORKSPACE_TOO_NEW
    assert recorded == [agent_id]
    assert profile_written_for == []
    assert not (record_dir / "exec-calls").exists()
    assert cli.created_backup_repositories == []
    assert workspace_route_requests(requests) == []


class _AskNotingCli(FakeImbueCloudCli):
    """Tells the test of each ask for a backup repository, so the test can order it among its other events."""

    note_ask: Callable[[str], None] = Field(description="Called with a sentence about each ask")

    def create_backup_repository(self, *, account: str, workspace_id: str) -> BackupRepositoryCredentials:
        self.note_ask(f"connector asked for {workspace_id} as {account}")
        return super().create_backup_repository(account=account, workspace_id=workspace_id)


# this tests: IF a workspace on a provider other than Imbue Cloud chose Imbue Cloud backups, so that its initial
# data named them with no storage THEN: with no window involved, the backend writes the record, asks the connector
# and hands the workspace what it answered, in that order, and only then is the create done
def test_the_last_step_of_a_create_on_another_provider_supplies_the_backup_storage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_id, host_id = AgentId.generate(), HostId.generate()
    _install_mngr_recording_its_calls(tmp_path, monkeypatch, agent_id, host_id)
    events: list[str] = []
    cli = _AskNotingCli(connector_url=FAKE_CONNECTOR_URL, note_ask=events.append)
    requests, handler = routing_workspace_forward(
        {
            READ_BACKUP_STATE_ROUTE: httpx2.Response(
                200, json=workspace_backup_state_body("IMBUE_CLOUD", "AWAITING_STORAGE")
            ),
            WRITE_BACKUP_DESTINATION_ROUTE: httpx2.Response(
                202, json=workspace_backup_state_body("IMBUE_CLOUD", "INITIALIZING")
            ),
        },
        status=workspace_status_response(initial_data=applied_initial_data_status()),
    )
    create_attempt_ids: list[CreateAttemptId] = []

    def recording_handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path != WORKSPACE_STATUS_PATH:
            info = creator.get_create_attempt_info(create_attempt_ids[0])
            assert info is not None
            events.append(f"{request.method} {request.url.path} while {info.status.value}")
        return handler(request)

    creator = _make_test_creator(
        tmp_path, workspace_routes=make_fake_workspace_routes_client(recording_handler), imbue_cloud_cli=cli
    )
    create_attempt_ids.append(
        creator.start_create_attempt(
            str(_make_fake_repo(tmp_path)),
            host_name="last-step-71011",
            backup_request=_IMBUE_CLOUD_BACKUPS,
            initial_data=_initial_data(_IMBUE_CLOUD_BACKUPS),
            write_record=lambda _agent_id, _host_id: events.append("record written"),
            on_created=lambda _agent_id, _host_id: events.append("done"),
        )
    )
    _wait_until_finished(creator, create_attempt_ids[0])
    creator.wait_for_all()

    info = creator.get_create_attempt_info(create_attempt_ids[0])
    assert info is not None and info.status is AgentCreateAttemptStatus.DONE, info
    assert events == [
        "record written",
        "GET /api/workspace/backups while WAITING_FOR_READY",
        f"connector asked for {agent_id} as owner@example.com",
        "PUT /api/workspace/backups/destination while WAITING_FOR_READY",
        "done",
    ]
    assert json.loads(requests[-1].content)["imbue_cloud_storage"]["rest_username"] == str(agent_id)


# this tests: IF the backup store cannot be reached at the create's last step
# THEN: the create is done all the same, with the workspace left awaiting its storage
def test_a_store_that_cannot_be_reached_does_not_fail_the_create(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_id = AgentId.generate()
    _install_mngr_recording_its_calls(tmp_path, monkeypatch, agent_id, HostId.generate())
    cli = UnreachableBackupStoreCli(connector_url=FAKE_CONNECTOR_URL)

    info, requests = _create_with_initial_data(
        tmp_path,
        status=workspace_status_response(initial_data=applied_initial_data_status()),
        answers_by_route={
            READ_BACKUP_STATE_ROUTE: httpx2.Response(
                200, json=workspace_backup_state_body("IMBUE_CLOUD", "AWAITING_STORAGE")
            )
        },
        backup_request=_IMBUE_CLOUD_BACKUPS,
        imbue_cloud_cli=cli,
    )

    assert info.status is AgentCreateAttemptStatus.DONE, info.error
    assert cli.created_backup_repositories == [str(agent_id)]
    assert workspace_route_requests(requests) == [READ_BACKUP_STATE_ROUTE]


# this tests: IF a create on Imbue Cloud chose Imbue Cloud backups, on the provider's fast path and on the slow
# path it falls back to
# THEN: the document the create uploads names Imbue Cloud with no storage, and the create's last step asks the
# connector once and hands the workspace what it answered
@pytest.mark.parametrize(("is_fast_path_unavailable", "fast_mode"), [(False, "require"), (True, "prevent")])
def test_the_last_step_of_a_create_on_imbue_cloud_supplies_the_backup_storage_on_both_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, is_fast_path_unavailable: bool, fast_mode: str
) -> None:
    agent_id, host_id = AgentId.generate(), HostId.generate()
    record_dir = _install_mngr_recording_its_calls(
        tmp_path, monkeypatch, agent_id, host_id, is_fast_path_unavailable=is_fast_path_unavailable
    )
    cli = make_fake_imbue_cloud_cli()

    info, requests = _create_with_initial_data(
        tmp_path,
        status=workspace_status_response(initial_data=applied_initial_data_status()),
        answers_by_route={
            READ_BACKUP_STATE_ROUTE: httpx2.Response(
                200, json=workspace_backup_state_body("IMBUE_CLOUD", "AWAITING_STORAGE")
            ),
            WRITE_BACKUP_DESTINATION_ROUTE: httpx2.Response(
                202, json=workspace_backup_state_body("IMBUE_CLOUD", "INITIALIZING")
            ),
        },
        launch_mode=LaunchMode.IMBUE_CLOUD,
        account_id="user-7c4d",
        backup_request=_IMBUE_CLOUD_BACKUPS,
        imbue_cloud_cli=cli,
    )

    assert info.status is AgentCreateAttemptStatus.DONE, info.error
    assert f"fast_mode={fast_mode}" in _recorded_create_argv(record_dir)
    assert json.loads((record_dir / "uploaded.json").read_text())["backups"] == {"destination": "IMBUE_CLOUD"}
    assert cli.created_backup_repositories == [str(agent_id)]
    assert workspace_route_requests(requests) == [READ_BACKUP_STATE_ROUTE, WRITE_BACKUP_DESTINATION_ROUTE]
    assert json.loads(requests[-1].content)["imbue_cloud_storage"]["rest_username"] == str(agent_id)


# this tests: IF the workspace says it awaits no storage when the create's last step runs
# THEN: the connector is not asked, which would end the token of the repository the workspace holds
def test_the_last_step_asks_nothing_for_a_workspace_that_holds_its_storage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_mngr_recording_its_calls(tmp_path, monkeypatch, AgentId.generate(), HostId.generate())
    cli = make_fake_imbue_cloud_cli()

    info, requests = _create_with_initial_data(
        tmp_path,
        status=workspace_status_response(initial_data=applied_initial_data_status()),
        answers_by_route={
            READ_BACKUP_STATE_ROUTE: httpx2.Response(
                200, json=workspace_backup_state_body("IMBUE_CLOUD", "INITIALIZING")
            )
        },
        backup_request=_IMBUE_CLOUD_BACKUPS,
        imbue_cloud_cli=cli,
    )

    assert info.status is AgentCreateAttemptStatus.DONE, info.error
    assert cli.created_backup_repositories == []
    assert workspace_route_requests(requests) == [READ_BACKUP_STATE_ROUTE]


# this tests: IF this app gives up setting up the backups of a workspace on a template from before workspaces
# set up their own THEN: the user is told once, and the workspace's record is told of no credentials
def test_provision_backups_reports_a_setup_it_gave_up_on(tmp_path: Path) -> None:
    """Uses an API_KEY request with no RESTIC_REPOSITORY, which fails on every attempt without any network. With
    a zero-second budget the loop makes one attempt, and must not let the failure escape its detached thread."""
    reported: list[tuple[AgentId, BackupSetupFailureKind]] = []
    workspaces_told_of_credentials: list[AgentId] = []
    creator = _make_test_creator(
        tmp_path,
        report_backup_setup_failure=lambda agent_id, kind: reported.append((agent_id, kind)),
        note_backup_credentials_set=workspaces_told_of_credentials.append,
    )
    agent_id = AgentId.generate()

    creator._provision_backups(
        agent_id=agent_id,
        backup_request=BackupSetupRequest(backup_provider=BackupProvider.API_KEY, api_key_env_text=""),
    )

    assert reported == [(agent_id, BackupSetupFailureKind.OTHER)]
    assert workspaces_told_of_credentials == []
