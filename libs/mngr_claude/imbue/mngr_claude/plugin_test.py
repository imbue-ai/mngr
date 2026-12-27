import json
import os
import re
import shlex
import shutil
import subprocess
from collections.abc import Callable
from collections.abc import Mapping
from contextlib import contextmanager
from datetime import datetime
from datetime import timezone
from pathlib import Path
from threading import Lock
from types import SimpleNamespace
from typing import Any
from typing import cast
from unittest.mock import patch
from uuid import UUID

import pluggy
import pytest
from pydantic import Field
from pydantic import ValidationError

from imbue.concurrency_group.concurrency_group import ConcurrencyExceptionGroup
from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.concurrency_group.errors import ProcessSetupError
from imbue.concurrency_group.subprocess_utils import FinishedProcess
from imbue.imbue_common.model_update import to_update
from imbue.mngr.agents.installation import VersionMismatchPolicy
from imbue.mngr.agents.mock_host_test import run_bash_against_stand_in_pane
from imbue.mngr.agents.tui_utils import PANE_TARGET_SHELL_VARIABLE
from imbue.mngr.agents.tui_utils import POST_SUBMIT_DIALOG_OBSERVE_SECONDS
from imbue.mngr.agents.tui_utils import SubmissionConfirmationPolicy
from imbue.mngr.agents.tui_utils import SubmissionEvidenceProbe
from imbue.mngr.agents.tui_utils import UnconfirmedSubmissionReading
from imbue.mngr.agents.tui_utils import build_unsubmitted_message_retry_gate
from imbue.mngr.agents.update_policy import AgentUpdatePolicy
from imbue.mngr.api.message import MessageResult
from imbue.mngr.api.message import _deliver_text
from imbue.mngr.api.message import _send_message_to_agent
from imbue.mngr.api.preservation import get_local_preserved_agent_dir
from imbue.mngr.api.preservation import preserve_agent_data
from imbue.mngr.api.testing import FakeHost
from imbue.mngr.api.testing import InProcessSshHost
from imbue.mngr.api.testing import make_in_process_ssh_host
from imbue.mngr.config.data_types import AgentTypeConfig
from imbue.mngr.config.data_types import EnvVar
from imbue.mngr.config.data_types import MngrConfig
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.config.data_types import split_cli_args_string
from imbue.mngr.config.external_settings import desugar_settings_overrides
from imbue.mngr.config.overlay_merge import merge_models_via_overlay
from imbue.mngr.errors import AgentInstallationError
from imbue.mngr.errors import AgentStartError
from imbue.mngr.errors import ConfigError
from imbue.mngr.errors import ConfigParseError
from imbue.mngr.errors import HostConnectionError
from imbue.mngr.errors import InvalidUpgradeInputError
from imbue.mngr.errors import MessageDeliveredButBlockedError
from imbue.mngr.errors import NoCommandDefinedError
from imbue.mngr.errors import SendFailureKind
from imbue.mngr.errors import UserInputError
from imbue.mngr.hosts.common import get_agent_state_dir_path
from imbue.mngr.hosts.host import Host
from imbue.mngr.hosts.offline_host import OfflineHost
from imbue.mngr.hosts.offline_host import OfflineHostWithVolume
from imbue.mngr.hosts.offline_host import make_readable_offline_host
from imbue.mngr.hosts.tmux import PANE_SESSION_NAME_SHELL_EXPRESSION
from imbue.mngr.hosts.tmux import TmuxWindowTarget
from imbue.mngr.interfaces.data_types import CertifiedHostData
from imbue.mngr.interfaces.data_types import CommandResult
from imbue.mngr.interfaces.host import AgentEnvironmentOptions
from imbue.mngr.interfaces.host import CreateAgentOptions
from imbue.mngr.interfaces.host import HostLocation
from imbue.mngr.interfaces.host import NewHostOptions
from imbue.mngr.interfaces.host import OnlineHostInterface
from imbue.mngr.plugins.hookspecs import OnBeforeCreateArgs
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import AgentLifecycleState
from imbue.mngr.primitives import AgentName
from imbue.mngr.primitives import AgentTypeName
from imbue.mngr.primitives import CommandString
from imbue.mngr.primitives import DiscoveredAgent
from imbue.mngr.primitives import ErrorBehavior
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import HostName
from imbue.mngr.primitives import ProviderInstanceName
from imbue.mngr.primitives import SystemPromptText
from imbue.mngr.primitives import TransferMode
from imbue.mngr.primitives import WaitingReason
from imbue.mngr.providers.local.instance import LOCAL_HOST_NAME
from imbue.mngr.providers.local.instance import LocalProviderInstance
from imbue.mngr.providers.mock_provider_test import MockProviderInstance
from imbue.mngr.providers.mock_provider_test import make_local_volume_provider
from imbue.mngr.providers.mock_provider_test import make_offline_host_with_volume
from imbue.mngr.utils.testing import ExecOnlyParamikoServer
from imbue.mngr.utils.testing import capture_loguru
from imbue.mngr.utils.testing import init_git_repo
from imbue.mngr.utils.testing import make_command_agent
from imbue.mngr.utils.testing import make_local_host_of_class
from imbue.mngr.utils.testing import make_mngr_ctx
from imbue.mngr.utils.testing import poll_until_file_contains
from imbue.mngr.utils.testing import put_fake_cli_reporting_version_on_path
from imbue.mngr.utils.testing import write_executable_script
from imbue.mngr_claude.claude_config import ClaudeDirectoryNotTrustedError
from imbue.mngr_claude.claude_config import ClaudeEffortCalloutNotDismissedError
from imbue.mngr_claude.claude_config import ClaudeSettingsQueryError
from imbue.mngr_claude.claude_config import ClaudeSettingsSource
from imbue.mngr_claude.claude_config import GET_SETTINGS_REQUEST_ID
from imbue.mngr_claude.claude_config import GET_SETTINGS_REQUEST_LINE
from imbue.mngr_claude.claude_config import MAIN_SESSION_ONLY_GUARD
from imbue.mngr_claude.claude_config import MARK_ACTIVE_AND_EMIT_ACTIVITY_EVENT
from imbue.mngr_claude.claude_config import PERMISSIONS_WAITING_FILENAME
from imbue.mngr_claude.claude_config import SESSION_GUARD
from imbue.mngr_claude.claude_config import build_credential_sync_hooks_config
from imbue.mngr_claude.claude_config import build_permission_auto_allow_hooks_config
from imbue.mngr_claude.claude_config import build_readiness_hooks_config
from imbue.mngr_claude.claude_config import encode_claude_project_dir_name
from imbue.mngr_claude.claude_config import fold_hook_configs
from imbue.mngr_claude.claude_config import get_agent_claude_config_dir
from imbue.mngr_claude.claude_config import get_agent_hook_settings_path
from imbue.mngr_claude.claude_config import get_managed_settings_path
from imbue.mngr_claude.dialogs import BypassPermissionsWarning
from imbue.mngr_claude.dialogs import EmptyShellMode
from imbue.mngr_claude.dialogs import INPUT_PROMPT_GLYPH
from imbue.mngr_claude.dialogs import PendingShellCommand
from imbue.mngr_claude.dialogs import classify
from imbue.mngr_claude.dialogs import get_pane_text_without_input_row_hints
from imbue.mngr_claude.dialogs import has_input_prompt_line
from imbue.mngr_claude.dialogs import is_pending_shell_command
from imbue.mngr_claude.dialogs import is_stranded_in_empty_shell_mode
from imbue.mngr_claude.plugin import CLAUDE_INSTALL_PATH
from imbue.mngr_claude.plugin import ClaudeAgent
from imbue.mngr_claude.plugin import ClaudeAgentConfig
from imbue.mngr_claude.plugin import DialogDetectedError
from imbue.mngr_claude.plugin import MANAGED_SETTINGS_LAUNCH_ARG
from imbue.mngr_claude.plugin import ProvisioningContext
from imbue.mngr_claude.plugin import STDERR_LOG_NAME
from imbue.mngr_claude.plugin import _MANAGED_SETTINGS_ENSURE
from imbue.mngr_claude.plugin import _build_claude_install_command
from imbue.mngr_claude.plugin import _build_claude_json
from imbue.mngr_claude.plugin import _build_install_command_hint
from imbue.mngr_claude.plugin import _build_settings_json
from imbue.mngr_claude.plugin import _claude_json_has_primary_api_key
from imbue.mngr_claude.plugin import _claude_preserved_items
from imbue.mngr_claude.plugin import _compute_keychain_label_suffix
from imbue.mngr_claude.plugin import _generate_claude_json
from imbue.mngr_claude.plugin import _generate_installed_plugins_content
from imbue.mngr_claude.plugin import _generate_known_marketplaces_content
from imbue.mngr_claude.plugin import _has_api_credentials_available
from imbue.mngr_claude.plugin import _install_claude
from imbue.mngr_claude.plugin import _is_using_claude_oauth_subscription
from imbue.mngr_claude.plugin import _parse_claude_version_output
from imbue.mngr_claude.plugin import _provision_local_credentials
from imbue.mngr_claude.plugin import _read_macos_keychain_credential
from imbue.mngr_claude.plugin import _rewrite_installed_plugins_paths
from imbue.mngr_claude.plugin import _rewrite_known_marketplaces_paths
from imbue.mngr_claude.plugin import _should_preserve_sessions
from imbue.mngr_claude.plugin import _sync_user_resources
from imbue.mngr_claude.plugin import _write_generated_files
from imbue.mngr_claude.plugin import agent_field_generators
from imbue.mngr_claude.plugin import approve_api_key_for_claude
from imbue.mngr_claude.plugin import build_mngr_hook_configs
from imbue.mngr_claude.plugin import compute_claude_json_flags
from imbue.mngr_claude.plugin import compute_settings_json_flags
from imbue.mngr_claude.plugin import get_files_for_deploy
from imbue.mngr_claude.plugin import on_before_create
from imbue.mngr_claude.plugin import on_before_host_destroy
from imbue.mngr_claude.plugin import should_trust_work_dir
from imbue.mngr_claude.testing import BYPASS_PERMISSIONS_WARNING_PANE
from imbue.mngr_claude.testing import CapturedPanePlatform
from imbue.mngr_claude.testing import STYLED_EMPTY_SHELL_ROW_WITH_TRY_HINT
from imbue.mngr_claude.testing import STYLED_TYPED_SHELL_ROW_READING_LIKE_THE_HINT
from imbue.mngr_claude.testing import build_get_settings_answer_line
from imbue.mngr_claude.testing import build_styled_prompt_pane
from imbue.mngr_claude.testing import build_styled_shell_mode_pane
from imbue.mngr_claude.testing import put_fake_claude_on_path
from imbue.mngr_claude.testing import put_fake_claude_reporting_settings_sources_on_path
from imbue.mngr_claude.testing import read_agent_list_capture
from imbue.mngr_claude.testing import show_message_as_a_turn_above_the_input_box
from imbue.mngr_claude.testing import take_claude_off_path
from imbue.overlay.markers import StaticList

# Test Helpers


def make_claude_agent(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    mngr_ctx: MngrContext,
    agent_config: ClaudeAgentConfig | None = None,
    agent_type: AgentTypeName | None = None,
    work_dir: Path | None = None,
    host: Host | None = None,
    agent_class: type[ClaudeAgent] = ClaudeAgent,
) -> tuple[ClaudeAgent, Host]:
    """Create a ClaudeAgent on a real local host for testing (the local provider's own, unless one is given)."""
    if host is None:
        host = local_provider.create_host(HostName(LOCAL_HOST_NAME))
        assert isinstance(host, Host)
    if work_dir is None:
        work_dir = tmp_path / f"work-{str(AgentId.generate().get_uuid())[:8]}"
        work_dir.mkdir()

    if agent_config is None:
        agent_config = ClaudeAgentConfig(check_installation=False, preserve_sessions_on_destroy=False)
    if agent_type is None:
        agent_type = AgentTypeName("claude")

    agent = agent_class.model_construct(
        id=AgentId.generate(),
        name=AgentName("test-agent"),
        agent_type=agent_type,
        work_dir=work_dir,
        create_time=datetime.now(timezone.utc),
        host_id=host.id,
        mngr_ctx=mngr_ctx,
        agent_config=agent_config,
        host=host,
    )
    return agent, host


def _sid_export_for(uuid: UUID) -> str:
    """Build the expected MAIN_CLAUDE_SESSION_ID export string for a given agent UUID."""
    return (
        f'_MNGR_READ_SID=$(cat "$MNGR_AGENT_STATE_DIR/claude_session_id" 2>/dev/null || true);'
        f' export MAIN_CLAUDE_SESSION_ID="${{_MNGR_READ_SID:-{uuid}}}"'
    )


def _init_git_with_gitignore(work_dir: Path) -> None:
    """Initialize a git repo in work_dir with .claude/settings.local.json gitignored."""
    init_git_repo(work_dir, initial_commit=False)
    (work_dir / ".gitignore").write_text(".claude/settings.local.json\n")


def _setup_git_worktree(tmp_path: Path) -> tuple[Path, Path]:
    """Set up a git repo and worktree for trust extension testing.

    Creates a source repo with .gitignore (for readiness hooks) and a worktree
    branched from it. Requires setup_git_config fixture for git user config.

    Returns (source_path, worktree_path).
    """
    source = tmp_path / "source"
    source.mkdir()
    init_git_repo(source, initial_commit=True)

    # Add .gitignore (needed by _configure_agent_hooks in provision)
    (source / ".gitignore").write_text(".claude/settings.local.json\n")
    subprocess.run(["git", "-C", str(source), "add", ".gitignore"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(source), "commit", "-m", "add gitignore"],
        check=True,
        capture_output=True,
    )

    # Create worktree from the source repo
    worktree = tmp_path / "worktree"
    subprocess.run(
        ["git", "-C", str(source), "worktree", "add", str(worktree), "-b", "test-branch"],
        check=True,
        capture_output=True,
    )

    return source, worktree


_ALL_DIALOGS_DISMISSED = {
    "effortCalloutDismissed": True,
    "hasCompletedOnboarding": True,
    "bypassPermissionsModeAccepted": True,
    "hasAcknowledgedCostThreshold": True,
}


def _write_claude_trust(source_path: Path) -> None:
    """Write ~/.claude.json with trust entry for source_path and all dialogs dismissed."""
    config_path = Path.home() / ".claude.json"
    config = {
        **_ALL_DIALOGS_DISMISSED,
        "projects": {
            str(source_path.resolve()): {
                "hasTrustDialogAccepted": True,
                "allowedTools": [],
            }
        },
    }
    config_path.write_text(json.dumps(config))


def _write_dialogs_dismissed_at(config_path: Path, trust_path: Path) -> None:
    """Write a .claude.json at ``config_path`` with all dialogs dismissed and trust for ``trust_path``.

    Used for shared-mode tests where mngr dismisses dialogs against the config file the
    agent's claude reads ($CLAUDE_CONFIG_DIR/.claude.json), which is not ~/.claude.json.
    """
    config = {
        **_ALL_DIALOGS_DISMISSED,
        "projects": {str(trust_path.resolve()): {"hasTrustDialogAccepted": True}},
    }
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps(config))


def _write_mngr_trust_entry(path: Path) -> None:
    """Write ~/.claude.json with a mngr-created trust entry for path and all dialogs dismissed."""
    config_path = Path.home() / ".claude.json"
    config = {
        **_ALL_DIALOGS_DISMISSED,
        "projects": {
            str(path.resolve()): {
                "hasTrustDialogAccepted": True,
                "allowedTools": [],
                "_mngrCreated": True,
                "_mngrSourcePath": "/some/source",
            }
        },
    }
    config_path.write_text(json.dumps(config))


def _write_all_dialogs_dismissed(work_dir: Path) -> None:
    """Write ~/.claude.json with all dialogs dismissed and trust for work_dir."""
    config_path = Path.home() / ".claude.json"
    config = {
        **_ALL_DIALOGS_DISMISSED,
        "projects": {
            str(work_dir.resolve()): {
                "hasTrustDialogAccepted": True,
            }
        },
    }
    config_path.write_text(json.dumps(config))


_CLAUDE_AGENT_MODULE = "imbue.mngr_claude.plugin"


@contextmanager
def _mock_all_dialog_prompts(
    trust_accepted: bool = True,
    effort_accepted: bool = True,
    onboarding_accepted: bool = True,
):
    """Mock all interactive dialog prompts with the given return values.

    Yields a dict of mock names to mock objects for assertion.
    """
    with (
        patch(f"{_CLAUDE_AGENT_MODULE}._prompt_user_for_trust", return_value=trust_accepted) as mock_trust,
        patch(
            f"{_CLAUDE_AGENT_MODULE}._prompt_user_for_effort_callout_dismissal", return_value=effort_accepted
        ) as mock_effort,
        patch(
            f"{_CLAUDE_AGENT_MODULE}._prompt_user_for_onboarding_completion", return_value=onboarding_accepted
        ) as mock_onboarding,
    ):
        yield {"trust": mock_trust, "effort": mock_effort, "onboarding": mock_onboarding}


_WORKTREE_OPTIONS = CreateAgentOptions(
    agent_type=AgentTypeName("claude"),
    transfer_mode=TransferMode.GIT_WORKTREE,
)


def _setup_worktree_agent(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    mngr_ctx: MngrContext,
    *,
    is_source_trusted: bool = False,
) -> tuple[Path, Path, ClaudeAgent, Host]:
    """Set up a git worktree with an agent for trust testing.

    Requires the setup_git_config fixture. Creates a source repo and worktree,
    optionally writes trust for the source, and creates an agent at the worktree.

    Returns (source_path, worktree_path, agent, host).
    """
    source_path, worktree_path = _setup_git_worktree(tmp_path)
    if is_source_trusted:
        _write_claude_trust(source_path)
    agent, host = make_claude_agent(local_provider, tmp_path, mngr_ctx, work_dir=worktree_path)
    return source_path, worktree_path, agent, host


# ClaudeAgentConfig Tests


def test_claude_agent_config_has_default_command() -> None:
    """Claude agent config should have a default command."""
    config = ClaudeAgentConfig()
    assert config.command == CommandString("claude")


def test_claude_agent_config_merge_overrides_command() -> None:
    """Merging should override command field."""
    base = ClaudeAgentConfig()
    override = ClaudeAgentConfig(command=CommandString("custom-claude"))

    merged, _ = merge_models_via_overlay(base, override)

    assert merged.command == CommandString("custom-claude")


def test_claude_agent_config_merge_replaces_cli_args() -> None:
    """ClaudeAgentConfig assigns cli_args from override (no concat under assign-by-default)."""
    base = ClaudeAgentConfig(cli_args=("--verbose",))
    override = ClaudeAgentConfig(cli_args=("--model", "sonnet"))

    merged, _ = merge_models_via_overlay(base, override)

    assert merged.cli_args == ("--model", "sonnet")


def test_claude_agent_config_merge_uses_override_cli_args_when_base_empty() -> None:
    """ClaudeAgentConfig merge should use override cli_args when base is empty."""
    base = ClaudeAgentConfig()
    override = ClaudeAgentConfig(cli_args=("--verbose",))

    merged, _ = merge_models_via_overlay(base, override)

    assert merged.cli_args == ("--verbose",)


# assemble_command Tests


class _ParsedAssembleCommand:
    """Structural view of an assembled claude command, parsed via shlex.

    The assembled command has the shape::

        <bg> <exports> && rm -rf .../session_started .../claude_main_pid [&& <ensure the managed settings file>]
            && { <gate> && <base> [--settings <path>] --resume "$SID" <args> ; }
            || { [ "$SID" != <uuid> ] && <gate> && export ... && <base> [--settings <path>] --resume <uuid> <args> ; }
            || { export ... && <base> [--settings <path>] --session-id <uuid> <args> ; }

    mngr passes its managed ``--settings <path>`` immediately after ``<base>``
    in every branch, except to an agent with its own config dir whose user
    passes a ``--settings`` of their own.

    shlex.split tokenizes shell operators (``&&``, ``||``, ``{``, ``;``, ``}``)
    as their own tokens, so the three branches are anchored by their launch flags:
    the first ``--resume`` (tracking-file branch), the second ``--resume``
    (agent-UUID fallback branch), and ``--session-id`` (create branch). Each
    branch exposes the base command, the (optional) managed-settings path, and
    the trailing args; ``mngr_injects_settings`` selects the layout, and
    without it the ``*_settings`` attributes are None.
    """

    def __init__(self, command: str, mngr_injects_settings: bool = True) -> None:
        self.tokens = shlex.split(command)
        resume_idx = self.tokens.index("--resume")
        resume_fallback_idx = self.tokens.index("--resume", resume_idx + 1)
        session_idx = self.tokens.index("--session-id")

        # Tracking-file resume branch: <base> [--settings <path>] --resume $MAIN_CLAUDE_SESSION_ID <args...>
        self.resume_base, self.resume_settings = self._read_base_and_settings(resume_idx, mngr_injects_settings)
        assert self.tokens[resume_idx + 1] == "$MAIN_CLAUDE_SESSION_ID"
        self.resume_args = self._read_args_until_group_close(resume_idx + 2)

        # Agent-UUID fallback branch: <base> [--settings <path>] --resume <uuid> <args...>
        self.resume_fallback_base, self.resume_fallback_settings = self._read_base_and_settings(
            resume_fallback_idx, mngr_injects_settings
        )
        self.resume_fallback_session_id = self.tokens[resume_fallback_idx + 1]
        self.resume_fallback_args = self._read_args_until_group_close(resume_fallback_idx + 2)

        # Create branch: <base> [--settings <path>] --session-id <uuid> <args...>
        self.create_base, self.create_settings = self._read_base_and_settings(session_idx, mngr_injects_settings)
        self.create_session_id = self.tokens[session_idx + 1]
        self.create_args = self._read_args_until_group_close(session_idx + 2)

    def _read_base_and_settings(self, launch_flag_idx: int, mngr_injects_settings: bool) -> tuple[str, str | None]:
        # With mngr --settings, the launch arg sits immediately before the launch
        # flag, so the base is two tokens further ahead; without it, the base is
        # the token right before the flag.
        if mngr_injects_settings:
            assert self.tokens[launch_flag_idx - 2] == "--settings"
            return self.tokens[launch_flag_idx - 3], self.tokens[launch_flag_idx - 1]
        return self.tokens[launch_flag_idx - 1], None

    def _read_args_until_group_close(self, start_idx: int) -> list[str]:
        # Every branch is wrapped in a `{ ... ; }` brace group, so its args run
        # up to the `;` that precedes the closing `}`.
        args: list[str] = []
        for token in self.tokens[start_idx:]:
            if token == ";":
                break
            args.append(token)
        return args

    @property
    def has_is_sandbox(self) -> bool:
        return "IS_SANDBOX=1" in self.tokens

    @property
    def has_background_script(self) -> bool:
        return any("claude_background_tasks.sh" in token for token in self.tokens)


def test_claude_agent_assemble_command_with_no_args(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """ClaudeAgent should generate resume/session-id command format with no args."""
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)

    command = agent.assemble_command(host=host, agent_args=(), command_override=None)

    uuid = agent.id.get_uuid()
    parsed = _ParsedAssembleCommand(str(command))
    assert parsed.has_background_script
    assert parsed.resume_base == "claude"
    assert parsed.resume_args == []
    assert parsed.create_base == "claude"
    assert parsed.create_session_id == str(uuid)
    assert parsed.create_args == []
    # Local hosts should NOT have IS_SANDBOX set
    assert not parsed.has_is_sandbox


def test_claude_agent_assemble_command_with_agent_args(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """ClaudeAgent should append agent args to both command variants."""
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)

    command = agent.assemble_command(host=host, agent_args=("--model", "opus"), command_override=None)

    uuid = agent.id.get_uuid()
    parsed = _ParsedAssembleCommand(str(command))
    # agent_args appended to both variants, in order.
    assert parsed.resume_base == "claude"
    assert parsed.resume_args == ["--model", "opus"]
    assert parsed.create_base == "claude"
    assert parsed.create_session_id == str(uuid)
    assert parsed.create_args == ["--model", "opus"]


def test_claude_agent_assemble_command_with_cli_args_and_agent_args(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """ClaudeAgent should append both cli_args and agent_args to both command variants."""
    agent, host = make_claude_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        agent_config=ClaudeAgentConfig(cli_args=("--verbose",), check_installation=False),
    )

    command = agent.assemble_command(host=host, agent_args=("--model", "opus"), command_override=None)

    uuid = agent.id.get_uuid()
    parsed = _ParsedAssembleCommand(str(command))
    # cli_args precede agent_args in both variants.
    assert parsed.resume_args == ["--verbose", "--model", "opus"]
    assert parsed.create_session_id == str(uuid)
    assert parsed.create_args == ["--verbose", "--model", "opus"]


def test_claude_agent_assemble_command_auto_disable_questions_appends_flag(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """auto_disable_questions=True should append --disallowed-tools AskUserQuestion after all other args."""
    agent, host = make_claude_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        agent_config=ClaudeAgentConfig(
            cli_args=("--disallowed-tools", "TodoWrite"),
            auto_disable_questions=True,
            check_installation=False,
        ),
    )

    command = agent.assemble_command(host=host, agent_args=(), command_override=None)

    parsed = _ParsedAssembleCommand(str(command))
    # Appended as a second --disallowed-tools flag (claude appends & unions
    # repeated flags), so the cli_args-supplied list is preserved.
    expected = ["--disallowed-tools", "TodoWrite", "--disallowed-tools", "AskUserQuestion"]
    assert parsed.resume_args == expected
    assert parsed.create_args == expected


def test_claude_agent_assemble_command_auto_disable_questions_off_by_default(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """Default config should not add any --disallowed-tools flag."""
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)

    command = agent.assemble_command(host=host, agent_args=(), command_override=None)

    assert "--disallowed-tools" not in shlex.split(str(command))


def test_claude_agent_assemble_command_passes_user_settings_through(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """A user ``--settings`` in both cli_args and agent_args reaches an agent with its own config dir verbatim."""
    agent, host = make_claude_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        agent_config=ClaudeAgentConfig(
            cli_args=split_cli_args_string('--settings \'{"model": "opus"}\' --verbose'), check_installation=False
        ),
    )

    command = agent.assemble_command(
        host=host, agent_args=("--settings", '{"hooks": {}}', "--model", "opus"), command_override=None
    )

    parsed = _ParsedAssembleCommand(str(command), mngr_injects_settings=False)
    # mngr added no --settings of its own.
    assert parsed.resume_settings is None
    assert parsed.create_settings is None
    assert MANAGED_SETTINGS_LAUNCH_ARG not in command
    assert _MANAGED_SETTINGS_ENSURE not in command
    # Both the cli_args and agent_args user --settings appear verbatim in the args.
    assert parsed.resume_args == [
        "--settings",
        '{"model": "opus"}',
        "--verbose",
        "--settings",
        '{"hooks": {}}',
        "--model",
        "opus",
    ]
    assert parsed.create_args == parsed.resume_args


def test_claude_agent_assemble_command_passes_and_ensures_the_managed_settings_file_for_an_agent_with_its_own_config_dir(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    agent, host = make_claude_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        agent_config=ClaudeAgentConfig(check_installation=False, isolate_local_config_dir=True),
    )

    command = agent.assemble_command(host=host, agent_args=("--model", "opus"), command_override=None)

    parsed = _ParsedAssembleCommand(str(command), mngr_injects_settings=True)
    expected_settings = shlex.split(MANAGED_SETTINGS_LAUNCH_ARG)[1]
    assert parsed.resume_settings == expected_settings
    assert parsed.resume_fallback_settings == expected_settings
    assert parsed.create_settings == expected_settings
    assert parsed.tokens.count("--settings") == 3
    assert f" && {_MANAGED_SETTINGS_ENSURE} && " in command
    assert command.index(_MANAGED_SETTINGS_ENSURE) < command.index(MANAGED_SETTINGS_LAUNCH_ARG)


@pytest.mark.parametrize(
    ("cli_args", "agent_args"),
    [
        pytest.param(("--settings", "/tmp/user-settings.json"), (), id="cli_args_separate_value"),
        pytest.param(("--settings=/tmp/user-settings.json",), (), id="cli_args_joined_value"),
        pytest.param((), ("--settings", "/tmp/user-settings.json"), id="agent_args_separate_value"),
        pytest.param((), ("--settings=/tmp/user-settings.json",), id="agent_args_joined_value"),
    ],
)
def test_claude_agent_assemble_command_leaves_out_the_managed_settings_file_when_the_user_passes_settings_to_an_agent_with_its_own_config_dir(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    cli_args: tuple[str, ...],
    agent_args: tuple[str, ...],
) -> None:
    agent, host = make_claude_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        agent_config=ClaudeAgentConfig(cli_args=cli_args, check_installation=False, isolate_local_config_dir=True),
    )

    command = agent.assemble_command(host=host, agent_args=agent_args, command_override=None)

    parsed = _ParsedAssembleCommand(str(command), mngr_injects_settings=False)
    user_args = [*cli_args, *agent_args]
    assert parsed.resume_args == user_args
    assert parsed.resume_fallback_args == user_args
    assert parsed.create_args == user_args
    assert MANAGED_SETTINGS_LAUNCH_ARG not in command
    assert _MANAGED_SETTINGS_ENSURE not in command


@pytest.mark.parametrize(
    ("command", "cli_args", "command_override"),
    [
        pytest.param("claude --settings /tmp/user-settings.json", (), None, id="in_the_agent_types_command"),
        pytest.param("claude", ("--settings /tmp/user-settings.json",), None, id="in_one_cli_args_entry"),
        pytest.param("claude", (), "claude --settings=/tmp/user-settings.json", id="in_the_command_override"),
        pytest.param("claude", ("--settings /tmp/user-settings.json 'unclosed",), None, id="beside_an_unclosed_quote"),
    ],
)
def test_claude_agent_assemble_command_leaves_out_the_managed_settings_file_wherever_the_launch_carries_user_settings(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    command: str,
    cli_args: tuple[str, ...],
    command_override: str | None,
) -> None:
    agent, host = make_claude_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        agent_config=ClaudeAgentConfig(
            command=CommandString(command), cli_args=cli_args, check_installation=False, isolate_local_config_dir=True
        ),
    )

    assembled_command = agent.assemble_command(
        host=host,
        agent_args=(),
        command_override=CommandString(command_override) if command_override is not None else None,
    )

    assert MANAGED_SETTINGS_LAUNCH_ARG not in assembled_command
    assert _MANAGED_SETTINGS_ENSURE not in assembled_command
    assert "/tmp/user-settings.json" in assembled_command


@pytest.mark.parametrize(
    ("command", "cli_args"),
    [
        pytest.param(
            "claude", ("--append-system-prompt", "'Never pass --settings to claude'"), id="in_a_quoted_cli_arg"
        ),
        pytest.param("claude --append-system-prompt 'no --settings here'", (), id="in_a_quoted_word_of_the_command"),
    ],
)
def test_claude_agent_assemble_command_passes_the_managed_settings_file_when_settings_is_only_mentioned_in_quoted_text(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    command: str,
    cli_args: tuple[str, ...],
) -> None:
    agent, host = make_claude_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        agent_config=ClaudeAgentConfig(
            command=CommandString(command), cli_args=cli_args, check_installation=False, isolate_local_config_dir=True
        ),
    )

    assembled_command = agent.assemble_command(host=host, agent_args=(), command_override=None)

    assert assembled_command.count(MANAGED_SETTINGS_LAUNCH_ARG) == 3


def _run_managed_settings_ensure(state_dir: Path) -> subprocess.CompletedProcess[str]:
    """Run the launch command's managed-settings step under sh, for an agent whose state dir is ``state_dir``."""
    return subprocess.run(
        ["sh", "-c", _MANAGED_SETTINGS_ENSURE],
        env={"PATH": os.environ["PATH"], "MNGR_AGENT_STATE_DIR": str(state_dir)},
        capture_output=True,
        text=True,
        timeout=10,
    )


def test_managed_settings_ensure_writes_an_empty_settings_file_for_an_agent_that_has_none(tmp_path: Path) -> None:
    state_dir = tmp_path / "agent-state"
    state_dir.mkdir()

    result = _run_managed_settings_ensure(state_dir)

    assert result.returncode == 0, f"stdout={result.stdout!r} stderr={result.stderr!r}"
    assert json.loads(get_managed_settings_path(state_dir).read_text()) == {}


def test_managed_settings_ensure_leaves_the_content_of_an_existing_settings_file_alone(tmp_path: Path) -> None:
    state_dir = tmp_path / "agent-state"
    managed_settings_path = get_managed_settings_path(state_dir)
    managed_settings_path.parent.mkdir(parents=True)
    existing_text = json.dumps({"statusLine": {"type": "command", "command": "echo status-line-40913"}})
    managed_settings_path.write_text(existing_text)

    result = _run_managed_settings_ensure(state_dir)

    assert result.returncode == 0, f"stdout={result.stdout!r} stderr={result.stderr!r}"
    assert managed_settings_path.read_text() == existing_text


def test_claude_agent_assemble_command_injects_mngr_settings_in_env_config_dir_mode(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In use_env_config_dir mode, mngr injects its own --settings, alongside the user's.

    There is no per-agent config dir, so mngr loads its hooks via --settings (the
    managed file). The user's own --settings still passes through, so both appear
    (the documented collision: claude is last-wins).
    """
    shared_dir = tmp_path / "shared"
    shared_dir.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(shared_dir))
    agent, host = make_claude_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        agent_config=ClaudeAgentConfig(
            cli_args=split_cli_args_string('--settings \'{"model": "opus"}\''),
            check_installation=False,
            use_env_config_dir=True,
        ),
    )

    command = agent.assemble_command(host=host, agent_args=(), command_override=None)

    parsed = _ParsedAssembleCommand(str(command), mngr_injects_settings=True)
    # mngr's managed-settings launch arg is present...
    expected_settings = shlex.split(MANAGED_SETTINGS_LAUNCH_ARG)[1]
    assert parsed.resume_settings == expected_settings
    assert parsed.resume_fallback_settings == expected_settings
    assert parsed.create_settings == expected_settings
    # ...and the user's own --settings also passes through (the collision).
    assert parsed.resume_args == ["--settings", '{"model": "opus"}']
    assert parsed.create_args == ["--settings", '{"model": "opus"}']
    assert _MANAGED_SETTINGS_ENSURE not in command


def test_claude_agent_assemble_command_injects_mngr_settings_for_isolate_false_flag(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shared mode set via the current isolate_local_config_dir=False flag (not the deprecated
    use_env_config_dir alias) must still inject mngr's managed --settings.

    The hooks-write gate and the hooks-load gate both key off the resolved predicate, so the
    managed hooks file written at provision time is actually loaded by claude at launch.
    """
    shared_dir = tmp_path / "shared"
    shared_dir.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(shared_dir))
    agent, host = make_claude_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        agent_config=ClaudeAgentConfig(check_installation=False, isolate_local_config_dir=False),
    )

    command = agent.assemble_command(host=host, agent_args=(), command_override=None)

    parsed = _ParsedAssembleCommand(str(command), mngr_injects_settings=True)
    expected_settings = shlex.split(MANAGED_SETTINGS_LAUNCH_ARG)[1]
    assert parsed.resume_settings == expected_settings
    assert parsed.resume_fallback_settings == expected_settings
    assert parsed.create_settings == expected_settings
    assert _MANAGED_SETTINGS_ENSURE not in command


def _store_launch_command_and_env_as_create_does(agent: ClaudeAgent, host: Host, agent_args: tuple[str, ...]) -> None:
    """Give the agent the stored launch command and the env file `mngr create` writes before it provisions."""
    agent.set_command(agent.assemble_command(host=host, agent_args=agent_args, command_override=None))
    options = CreateAgentOptions(agent_type=AgentTypeName("claude"), agent_args=agent_args)
    host._write_agent_env_file(agent, host._collect_agent_env_vars(agent, options))


@pytest.mark.parametrize(
    ("isolate_local_config_dir", "cli_args", "agent_args", "expected_is_loaded"),
    [
        pytest.param(True, (), (), True, id="own_config_dir"),
        pytest.param(
            True, ("--settings", "/tmp/user-settings.json"), (), False, id="own_config_dir_with_settings_in_cli_args"
        ),
        pytest.param(
            True, (), ("--settings=/tmp/user-settings.json",), False, id="own_config_dir_with_settings_in_agent_args"
        ),
        pytest.param(False, (), (), True, id="shared_config_dir"),
        pytest.param(
            False,
            ("--settings", "/tmp/user-settings.json"),
            (),
            True,
            id="shared_config_dir_with_settings_in_cli_args",
        ),
    ],
)
def test_is_managed_settings_file_loaded_reads_the_stored_launch_command(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    isolate_local_config_dir: bool,
    cli_args: tuple[str, ...],
    agent_args: tuple[str, ...],
    expected_is_loaded: bool,
) -> None:
    agent, host = make_claude_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        agent_config=ClaudeAgentConfig(
            cli_args=cli_args, check_installation=False, isolate_local_config_dir=isolate_local_config_dir
        ),
    )
    agent.set_command(agent.assemble_command(host=host, agent_args=agent_args, command_override=None))

    assert agent.is_managed_settings_file_loaded() is expected_is_loaded


_REPORTED_SETTINGS_SOURCES: tuple[dict[str, Any], ...] = (
    {"source": "userSettings", "settings": {"model": "opus"}},
    {"source": "projectSettings", "settings": {}},
    {
        "source": "localSettings",
        "settings": {"statusLine": {"type": "command", "command": "echo local-status-line-58120"}},
    },
    {"source": "flagSettings", "settings": {}},
)
_PARSED_SETTINGS_SOURCES: tuple[ClaudeSettingsSource, ...] = tuple(
    ClaudeSettingsSource(source=source["source"], settings=source["settings"]) for source in _REPORTED_SETTINGS_SOURCES
)
_GET_SETTINGS_ARGV = (
    "--bare -p --no-session-persistence --input-format stream-json --output-format stream-json --verbose"
)


def _write_empty_managed_settings_file(agent: ClaudeAgent) -> Path:
    managed_settings_path = get_managed_settings_path(agent._get_agent_dir())
    managed_settings_path.parent.mkdir(parents=True, exist_ok=True)
    managed_settings_path.write_text("{}\n")
    return managed_settings_path


@pytest.mark.parametrize(
    ("isolate_local_config_dir", "agent_args", "is_managed_settings_file_passed"),
    [
        pytest.param(True, (), True, id="own_config_dir"),
        pytest.param(True, ("--settings", "/tmp/user-settings.json"), False, id="own_config_dir_with_user_settings"),
        pytest.param(False, (), True, id="shared_config_dir"),
    ],
)
def test_read_settings_sources_asks_claude_in_the_agents_work_dir_and_env_with_the_settings_file_its_launch_loads(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    monkeypatch: pytest.MonkeyPatch,
    isolate_local_config_dir: bool,
    agent_args: tuple[str, ...],
    is_managed_settings_file_passed: bool,
) -> None:
    shared_config_dir = tmp_path / "shared-claude-config"
    shared_config_dir.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(shared_config_dir))
    invocation_log = put_fake_claude_reporting_settings_sources_on_path(
        tmp_path, monkeypatch, _REPORTED_SETTINGS_SOURCES
    )
    agent, host = make_claude_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        agent_config=ClaudeAgentConfig(check_installation=False, isolate_local_config_dir=isolate_local_config_dir),
    )
    _store_launch_command_and_env_as_create_does(agent, host, agent_args)
    managed_settings_path = _write_empty_managed_settings_file(agent)

    sources = agent.read_settings_sources(host)

    assert sources == _PARSED_SETTINGS_SOURCES
    state_dir = agent._get_agent_dir()
    expected_settings_arg = f" --settings {managed_settings_path}"
    expected_config_dir = get_agent_claude_config_dir(state_dir) if isolate_local_config_dir else shared_config_dir
    assert invocation_log.read_text().splitlines() == [
        f"argv={_GET_SETTINGS_ARGV}{expected_settings_arg if is_managed_settings_file_passed else ''}",
        f"cwd={agent.work_dir}",
        f"config_dir={expected_config_dir}",
        "is_sandbox=1",
        f"stdin={GET_SETTINGS_REQUEST_LINE}",
    ]


def test_read_settings_sources_asks_claude_over_ssh(
    paramiko_ssh_host_factory: tuple[Callable[[str], Host], ExecOnlyParamikoServer],
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    create_ssh_host, _ = paramiko_ssh_host_factory
    invocation_log = put_fake_claude_reporting_settings_sources_on_path(
        tmp_path, monkeypatch, _REPORTED_SETTINGS_SOURCES
    )
    created_agent, local_host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    _store_launch_command_and_env_as_create_does(created_agent, local_host, ())
    _write_empty_managed_settings_file(created_agent)
    remote_host = make_in_process_ssh_host(create_ssh_host, InProcessSshHost)
    agent = created_agent.model_copy_update(to_update(created_agent.field_ref().host, remote_host))

    sources = agent.read_settings_sources(remote_host)

    assert not remote_host.is_local
    assert sources == _PARSED_SETTINGS_SOURCES
    state_dir = agent._get_agent_dir()
    assert invocation_log.read_text().splitlines() == [
        f"argv={_GET_SETTINGS_ARGV} --settings {get_managed_settings_path(state_dir)}",
        f"cwd={agent.work_dir}",
        f"config_dir={get_agent_claude_config_dir(state_dir)}",
        "is_sandbox=1",
        f"stdin={GET_SETTINGS_REQUEST_LINE}",
    ]


def test_read_settings_sources_asks_claude_without_a_managed_settings_file_that_does_not_exist(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    invocation_log = put_fake_claude_reporting_settings_sources_on_path(
        tmp_path, monkeypatch, _REPORTED_SETTINGS_SOURCES
    )
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    _store_launch_command_and_env_as_create_does(agent, host, ())
    assert agent.is_managed_settings_file_loaded()
    assert not get_managed_settings_path(agent._get_agent_dir()).exists()

    sources = agent.read_settings_sources(host)

    assert sources is not None
    assert invocation_log.read_text().splitlines()[0] == f"argv={_GET_SETTINGS_ARGV}"


def test_read_settings_sources_is_none_on_a_host_without_claude(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    take_claude_off_path(tmp_path, monkeypatch)
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    _store_launch_command_and_env_as_create_does(agent, host, ())

    assert agent.read_settings_sources(host) is None


def test_read_settings_sources_finds_a_claude_that_is_only_in_the_installers_directory(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    tmp_home_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    take_claude_off_path(tmp_path, monkeypatch)
    put_fake_claude_reporting_settings_sources_on_path(tmp_path, monkeypatch, _REPORTED_SETTINGS_SOURCES)
    fake_claude_path = shutil.which("claude")
    assert fake_claude_path is not None
    installer_bin_dir = tmp_home_dir / ".local" / "bin"
    installer_bin_dir.mkdir(parents=True)
    shutil.move(fake_claude_path, installer_bin_dir / "claude")
    assert shutil.which("claude") is None
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    _store_launch_command_and_env_as_create_does(agent, host, ())

    sources = agent.read_settings_sources(host)

    assert sources == _PARSED_SETTINGS_SOURCES


def test_read_settings_sources_raises_when_claude_exits_with_an_error(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    put_fake_claude_on_path(
        tmp_path, monkeypatch, 'cat > /dev/null\necho "Settings file not found: 31846" >&2\nexit 1'
    )
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    _store_launch_command_and_env_as_create_does(agent, host, ())

    with pytest.raises(ClaudeSettingsQueryError) as exc_info:
        agent.read_settings_sources(host)

    assert str(exc_info.value) == (
        "claude failed to answer the get_settings request for agent test-agent: Settings file not found: 31846"
    )


def test_read_settings_sources_raises_when_claude_answers_the_request_with_an_error(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error_answer = build_get_settings_answer_line(
        GET_SETTINGS_REQUEST_ID, {"subtype": "error", "error": "Unsupported control request subtype: get_settings"}
    )
    put_fake_claude_on_path(tmp_path, monkeypatch, f"cat > /dev/null\nprintf '%s\\n' {shlex.quote(error_answer)}")
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    _store_launch_command_and_env_as_create_does(agent, host, ())

    with pytest.raises(ClaudeSettingsQueryError) as exc_info:
        agent.read_settings_sources(host)

    assert str(exc_info.value) == (
        "claude refused the get_settings request: 'Unsupported control request subtype: get_settings'"
    )


def test_claude_agent_assemble_command_with_command_override(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """ClaudeAgent should use command override when provided."""
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)

    command = agent.assemble_command(
        host=host,
        agent_args=("--model", "opus"),
        command_override=CommandString("custom-claude"),
    )

    uuid = agent.id.get_uuid()
    parsed = _ParsedAssembleCommand(str(command))
    # The override replaces the base command in both variants.
    assert parsed.resume_base == "custom-claude"
    assert parsed.resume_args == ["--model", "opus"]
    assert parsed.create_base == "custom-claude"
    assert parsed.create_session_id == str(uuid)
    assert parsed.create_args == ["--model", "opus"]


def test_claude_agent_assemble_command_raises_when_no_command(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """ClaudeAgent should raise NoCommandDefinedError when no command defined."""
    agent, host = make_claude_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        agent_config=ClaudeAgentConfig.model_construct(command=None, check_installation=False),
        agent_type=AgentTypeName("custom"),
    )

    with pytest.raises(NoCommandDefinedError, match="No command defined"):
        agent.assemble_command(host=host, agent_args=(), command_override=None)


def test_claude_agent_assemble_command_sets_is_sandbox_for_remote_host(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """ClaudeAgent should set IS_SANDBOX=1 only for remote (non-local) hosts."""
    agent, _ = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)

    # Use SimpleNamespace to simulate a non-local host. Creating a real remote host
    # requires SSH infrastructure that is not available in unit tests. The assemble_command
    # method only reads host.is_local to decide whether to set IS_SANDBOX.
    non_local_host = cast(OnlineHostInterface, SimpleNamespace(is_local=False))

    command = agent.assemble_command(host=non_local_host, agent_args=(), command_override=None)

    uuid = agent.id.get_uuid()
    background_cmd = agent._build_background_tasks_command(temp_mngr_ctx.config.tmux.primary_window_name)
    sid_export = _sid_export_for(uuid)
    encoded = encode_claude_project_dir_name(Path(os.path.realpath(agent.work_dir)))
    projects = '"${CLAUDE_CONFIG_DIR:-$HOME/.claude}/projects"'
    marker_gate = (
        f'( test -s "${{CLAUDE_CONFIG_DIR:-$HOME/.claude}}/projects/{encoded}/$MAIN_CLAUDE_SESSION_ID.jsonl"'
        f' || find {projects} -name "$MAIN_CLAUDE_SESSION_ID.jsonl" -size +0c 2>/dev/null | grep -q . )'
    )
    uuid_gate = (
        f'( test -s "${{CLAUDE_CONFIG_DIR:-$HOME/.claude}}/projects/{encoded}/{uuid}.jsonl"'
        f' || find {projects} -name "{uuid}.jsonl" -size +0c 2>/dev/null | grep -q . )'
    )
    claude_with_settings = f"claude {MANAGED_SETTINGS_LAUNCH_ARG}"
    # Remote hosts SHOULD have IS_SANDBOX set
    assert command == CommandString(
        f"{background_cmd} export IS_SANDBOX=1 && {sid_export}"
        f" && rm -rf $MNGR_AGENT_STATE_DIR/session_started $MNGR_AGENT_STATE_DIR/claude_main_pid"
        f" && {_MANAGED_SETTINGS_ENSURE}"
        f' && {{ {{ {marker_gate} && {claude_with_settings} --resume "$MAIN_CLAUDE_SESSION_ID" ; }}'
        f' || {{ [ "$MAIN_CLAUDE_SESSION_ID" != "{uuid}" ] && {uuid_gate}'
        f" && export MAIN_CLAUDE_SESSION_ID={uuid} && {claude_with_settings} --resume {uuid} ; }}"
        f" || {{ export MAIN_CLAUDE_SESSION_ID={uuid} && {claude_with_settings} --session-id {uuid} ; }} ; }}"
        f' 2> >(tee -i "$MNGR_AGENT_STATE_DIR/stderr.log" >&2)'
    )


def test_claude_agent_assemble_command_quotes_agent_args_with_shell_metacharacters(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """Agent args containing shell metacharacters must survive shell parsing as single tokens."""
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    prompt = "respond with only the word HELLO; echo pwned & rm -rf $HOME"

    command = agent.assemble_command(host=host, agent_args=("--model", "opus", prompt), command_override=None)

    # The command ends with "|| {create_cmd}" where create_cmd is the last shell statement.
    # Split on "||" and shlex-parse the tail to confirm the prompt arrived intact.
    create_cmd_segment = str(command).rsplit("||", 1)[1]
    tokens = shlex.split(create_cmd_segment)
    assert prompt in tokens, f"prompt should be a single token after shell parsing, got tokens={tokens!r}"


def _set_up_assemble_command_pipeline(
    tmp_path: Path, stub_claude_script_body: str
) -> tuple[Path, Path, Path, dict[str, str]]:
    """Create the on-disk fixtures for executing an assembled launch pipeline.

    Returns (config_dir, state_dir, invocation_log, env) with a stub
    ``claude`` on PATH whose body is ``stub_claude_script_body`` (it can read
    ``$@`` and append to the invocation log at ``$MNGR_CLAUDE_STUB_LOG``).
    """
    config_dir = tmp_path / "claude-config"
    (config_dir / "projects").mkdir(parents=True)
    state_dir = tmp_path / "agent-state"
    (state_dir / "commands").mkdir(parents=True)
    bg_script = state_dir / "commands" / "claude_background_tasks.sh"
    bg_script.write_text("#!/bin/bash\nexit 0\n")
    bg_script.chmod(0o755)

    stub_dir = tmp_path / "stub_bin"
    stub_dir.mkdir()
    invocation_log = tmp_path / "claude_invocations.log"
    stub_claude = stub_dir / "claude"
    stub_claude.write_text(f"#!/bin/bash\n{stub_claude_script_body}\n")
    stub_claude.chmod(0o755)

    env = {
        "PATH": f"{stub_dir}:{os.environ.get('PATH', '')}",
        "CLAUDE_CONFIG_DIR": str(config_dir),
        "MNGR_AGENT_STATE_DIR": str(state_dir),
        "MNGR_CLAUDE_STUB_LOG": str(invocation_log),
        "HOME": str(tmp_path),
    }
    return config_dir, state_dir, invocation_log, env


def test_claude_agent_assemble_command_resume_branch_runs_when_session_jsonl_exists(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """The resume guard must find an adopted session JSONL on disk.

    When the guard finds no ``<session_id>.jsonl``, the silent ``||`` fallback runs
    ``claude --session-id <fresh agent uuid>`` instead of ``claude --resume <adopted_id>``,
    so ``--adopt`` opens a brand-new session with no error.

    This test executes the assembled shell pipeline against a stub ``claude``
    binary that records its argv, with a real session ``.jsonl`` planted under
    ``projects/`` where the resume gate's ``find`` backstop searches. The argv
    recorded by the stub must contain ``--resume <session_id>``.
    """
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)

    # The stub claude records one argv token per line and exits 0.
    stub_body = 'printf \'%s\\n\' "$@" >> "$MNGR_CLAUDE_STUB_LOG"\nexit 0'
    config_dir, state_dir, invocation_log, env = _set_up_assemble_command_pipeline(tmp_path, stub_body)

    # Plant a real session file where only the resume gate's find backstop sees
    # it (a project dir other than the one encoded from the agent's work dir).
    project_dir = config_dir / "projects" / "some-encoded-project"
    project_dir.mkdir()
    target_session_id = "adopted-sid-deadbeef"
    (project_dir / f"{target_session_id}.jsonl").write_text('{"type":"message"}\n')

    # Provide the session-id tracking file so $MAIN_CLAUDE_SESSION_ID resolves
    # to the adopted id rather than the agent's UUID fallback.
    (state_dir / "claude_session_id").write_text(target_session_id)

    command = agent.assemble_command(host=host, agent_args=("--print", "hi"), command_override=None)

    result = subprocess.run(
        ["bash", "-c", str(command)],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, (
        f"Assembled pipeline failed with exit {result.returncode}.\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )

    assert invocation_log.exists(), (
        f"Stub claude was never invoked. Pipeline output:\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )
    invocation_args = invocation_log.read_text().splitlines()
    assert "--resume" in invocation_args, (
        "Resume branch did not fire. Stub claude was invoked with "
        f"{invocation_args!r}, indicating the resume guard's `find` returned no "
        "matches and the silent `||` fallback ran `claude --session-id <agent_uuid>` "
        "instead. The adopted session is effectively lost."
    )
    assert target_session_id in invocation_args, (
        f"Expected adopted session id {target_session_id!r} in claude argv, got {invocation_args!r}."
    )


def test_claude_agent_assemble_command_has_agent_uuid_resume_fallback_branch(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """The launch chain must fall back to resuming the agent's own UUID session.

    The final ``--session-id <uuid>`` branch can never succeed once the UUID
    session exists (claude refuses an id that is already in use), so a
    tracking file pointing at an unresumable session would deadlock every
    launch without an explicit ``--resume <uuid>`` middle branch.
    """
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)

    command = agent.assemble_command(host=host, agent_args=(), command_override=None)

    uuid = str(agent.id.get_uuid())
    parsed = _ParsedAssembleCommand(str(command))
    assert parsed.resume_fallback_base == "claude"
    assert parsed.resume_fallback_session_id == uuid
    # The branch only fires when it would launch something different from the
    # tracking-file branch that just failed.
    assert f'[ "$MAIN_CLAUDE_SESSION_ID" != "{uuid}" ]' in str(command)
    # Fallback branches re-export MAIN_CLAUDE_SESSION_ID to the id they launch
    # so the SessionStart hooks accept the session and heal the tracking file.
    assert str(command).count(f"export MAIN_CLAUDE_SESSION_ID={uuid}") == 2
    # The resume gates check the exact project dir claude consults on resume.
    encoded = encode_claude_project_dir_name(Path(os.path.realpath(agent.work_dir)))
    assert f"/projects/{encoded}/$MAIN_CLAUDE_SESSION_ID.jsonl" in str(command)
    assert f"/projects/{encoded}/{uuid}.jsonl" in str(command)


def test_claude_agent_assemble_command_falls_back_to_agent_uuid_when_marker_session_unresumable(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """A tracking file clobbered with a foreign-project session must not strand the launch.

    Regression for the incident where a nested ``claude -p`` run from /tmp
    overwrote claude_session_id with a session filed under ``projects/-tmp/``:
    ``claude --resume`` only consults the current project dir, so the first
    branch fails, and the old ``--session-id <uuid>`` fallback then died with
    "already in use". The chain must instead resume the agent's own UUID
    session explicitly.
    """
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    agent_uuid = str(agent.id.get_uuid())

    # The stub claude mimics the real one's project scoping: resuming the
    # foreign session id fails (claude cannot see sessions filed under another
    # project dir), anything else succeeds.
    foreign_sid = "f0e1d2c3-dead-beef-0000-111122223333"
    stub_body = (
        'printf \'%s \' "$@" >> "$MNGR_CLAUDE_STUB_LOG"; echo >> "$MNGR_CLAUDE_STUB_LOG"\n'
        f'case " $* " in *" --resume {foreign_sid} "*)'
        f' echo "No conversation found with session ID: {foreign_sid}" >&2; exit 1;; esac\n'
        "exit 0"
    )
    config_dir, state_dir, invocation_log, env = _set_up_assemble_command_pipeline(tmp_path, stub_body)

    # The foreign session exists (non-empty) under a /tmp-style project dir,
    # and the agent's own UUID session exists under the work-dir project.
    foreign_project = config_dir / "projects" / "-tmp"
    foreign_project.mkdir()
    (foreign_project / f"{foreign_sid}.jsonl").write_text('{"type":"message"}\n')
    encoded = encode_claude_project_dir_name(Path(os.path.realpath(agent.work_dir)))
    own_project = config_dir / "projects" / encoded
    own_project.mkdir()
    (own_project / f"{agent_uuid}.jsonl").write_text('{"type":"message"}\n')
    (state_dir / "claude_session_id").write_text(foreign_sid)

    command = agent.assemble_command(host=host, agent_args=(), command_override=None)
    result = subprocess.run(["bash", "-c", str(command)], env=env, capture_output=True, text=True, timeout=30)

    assert result.returncode == 0, f"pipeline failed: stdout={result.stdout!r} stderr={result.stderr!r}"
    invocations = invocation_log.read_text().splitlines()
    settings_arg = f"--settings {get_managed_settings_path(state_dir)}"
    assert invocations == [
        f"{settings_arg} --resume {foreign_sid} ",
        f"{settings_arg} --resume {agent_uuid} ",
    ], f"Expected foreign resume to fire and fail, then the UUID fallback, got {invocations!r}"
    # The failing branch's own stderr is what says why the fallback happened. It must
    # reach the pane (the process's stderr here), and it must still be in the file after
    # the branch that followed it ran -- a redirect on each branch instead of on the whole
    # chain would have truncated it away.
    diagnostic = f"No conversation found with session ID: {foreign_sid}"
    assert diagnostic in result.stderr, f"The failed resume's diagnostic did not reach the pane: {result.stderr!r}"
    # The shell does not wait for the tee behind the redirect, so the file can trail the
    # process's exit by a moment.
    stderr_log = state_dir / STDERR_LOG_NAME
    assert poll_until_file_contains(stderr_log, diagnostic), (
        "The failed resume's diagnostic did not survive into stderr.log: "
        f"{stderr_log.read_text() if stderr_log.exists() else None!r}"
    )


def test_claude_agent_assemble_command_skips_blank_marker_session_without_launching_it(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """A blank (zero-byte) tracking-file session must be skipped by the gate itself.

    claude's resume index ignores empty session files, so launching
    ``--resume`` against one always fails; the gate's ``test -s`` (and the
    ``find -size +0c`` net) must route straight to the UUID fallback without
    burning a claude launch on the dead id.
    """
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    agent_uuid = str(agent.id.get_uuid())

    stub_body = 'printf \'%s \' "$@" >> "$MNGR_CLAUDE_STUB_LOG"; echo >> "$MNGR_CLAUDE_STUB_LOG"\nexit 0'
    config_dir, state_dir, invocation_log, env = _set_up_assemble_command_pipeline(tmp_path, stub_body)

    blank_sid = "b1a2b3c4-0000-4000-8000-999988887777"
    encoded = encode_claude_project_dir_name(Path(os.path.realpath(agent.work_dir)))
    own_project = config_dir / "projects" / encoded
    own_project.mkdir()
    (own_project / f"{blank_sid}.jsonl").touch()
    (own_project / f"{agent_uuid}.jsonl").write_text('{"type":"message"}\n')
    (state_dir / "claude_session_id").write_text(blank_sid)

    command = agent.assemble_command(host=host, agent_args=(), command_override=None)
    result = subprocess.run(["bash", "-c", str(command)], env=env, capture_output=True, text=True, timeout=30)

    assert result.returncode == 0, f"pipeline failed: stdout={result.stdout!r} stderr={result.stderr!r}"
    invocations = invocation_log.read_text().splitlines()
    assert invocations == [f"--settings {get_managed_settings_path(state_dir)} --resume {agent_uuid} "], (
        f"Expected the blank marker session to be skipped without a launch, got {invocations!r}"
    )


def test_claude_agent_assemble_command_launches_an_agent_that_has_no_managed_settings_file_with_an_empty_one(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    agent_uuid = str(agent.id.get_uuid())

    # The stub claude exits as the real one does when the file its --settings names is missing.
    stub_body = (
        'printf \'%s \' "$@" >> "$MNGR_CLAUDE_STUB_LOG"; echo >> "$MNGR_CLAUDE_STUB_LOG"\n'
        'if [ "$1" = "--settings" ] && [ ! -e "$2" ]; then echo "Settings file not found: $2" >&2; exit 1; fi\n'
        "exit 0"
    )
    _, state_dir, invocation_log, env = _set_up_assemble_command_pipeline(tmp_path, stub_body)
    managed_settings_path = get_managed_settings_path(state_dir)
    assert not managed_settings_path.exists()

    command = agent.assemble_command(host=host, agent_args=(), command_override=None)
    result = subprocess.run(["bash", "-c", str(command)], env=env, capture_output=True, text=True, timeout=30)

    assert result.returncode == 0, f"pipeline failed: stdout={result.stdout!r} stderr={result.stderr!r}"
    assert invocation_log.read_text().splitlines() == [
        f"--settings {managed_settings_path} --session-id {agent_uuid} "
    ]
    assert json.loads(managed_settings_path.read_text()) == {}


def test_claude_agent_assemble_command_clears_stale_main_pid_claim(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """The launch pipeline must clear a leftover claude_main_pid claim.

    The claim is only re-written by the SessionStart hook, which itself runs
    behind the foreign-process guard: after a host reboot a recycled pid could
    belong to another live claude, and a stale claim would then block every
    guarded hook (including the re-claim) until that process died. When the
    launch chain runs, any previous main claude of this agent has exited, so
    the claim is stale by definition and must be removed before claude starts.
    """
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)

    stub_body = 'printf \'%s \' "$@" >> "$MNGR_CLAUDE_STUB_LOG"; echo >> "$MNGR_CLAUDE_STUB_LOG"\nexit 0'
    _, state_dir, _, env = _set_up_assemble_command_pipeline(tmp_path, stub_body)
    (state_dir / "claude_main_pid").write_text("12345")

    command = agent.assemble_command(host=host, agent_args=(), command_override=None)
    result = subprocess.run(["bash", "-c", str(command)], env=env, capture_output=True, text=True, timeout=30)

    assert result.returncode == 0, f"pipeline failed: stdout={result.stdout!r} stderr={result.stderr!r}"
    assert not (state_dir / "claude_main_pid").exists()


# Activity Updater Tests


def test_build_background_tasks_command(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """_build_background_tasks_command should launch the provisioned background script."""
    agent, _ = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)

    cmd = agent._build_background_tasks_command("agent")

    # Should be a background subshell
    assert cmd.startswith("(")
    assert cmd.endswith(") &")

    # Should reference the provisioned script
    assert "claude_background_tasks.sh" in cmd

    # Should pass the session (read when the command runs, so a rename cannot leave it stale) and the
    # primary window name, so the response-streaming watcher captures the agent pane by window name (not :0).
    assert f"claude_background_tasks.sh {PANE_SESSION_NAME_SHELL_EXPRESSION} agent " in cmd
    assert f"{temp_mngr_ctx.config.prefix}test-agent" not in cmd


def test_build_background_tasks_command_passes_custom_primary_window_name(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """A custom primary window name is forwarded to claude_background_tasks.sh."""
    agent, _ = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)

    cmd = agent._build_background_tasks_command("primary")

    assert f"claude_background_tasks.sh {PANE_SESSION_NAME_SHELL_EXPRESSION} primary " in cmd


def test_upgrade_stored_command_rewrites_the_session_name_an_older_mngr_stored(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    current = agent.assemble_command(host=host, agent_args=(), command_override=None)
    stored_by_older_mngr = CommandString(
        current.replace(PANE_SESSION_NAME_SHELL_EXPRESSION, shlex.quote(agent.session_name))
    )
    assert stored_by_older_mngr != current

    assert agent.upgrade_stored_command(stored_by_older_mngr) == current
    assert agent.upgrade_stored_command(current) == current


def test_upgrade_stored_command_clears_the_main_pid_claim_a_launch_command_from_before_the_claim_left(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    current = agent.assemble_command(host=host, agent_args=(), command_override=None)
    stored_before_the_claim = CommandString(
        current.replace(" $MNGR_AGENT_STATE_DIR/claude_main_pid &&", " &&").replace(
            PANE_SESSION_NAME_SHELL_EXPRESSION, shlex.quote(agent.session_name)
        )
    )
    assert "rm -rf $MNGR_AGENT_STATE_DIR/session_started && " in stored_before_the_claim
    assert "claude_main_pid" not in stored_before_the_claim

    assert agent.upgrade_stored_command(stored_before_the_claim) == current
    assert "rm -rf $MNGR_AGENT_STATE_DIR/session_started $MNGR_AGENT_STATE_DIR/claude_main_pid && " in current


# Provisioning Lifecycle Tests


def test_on_before_provisioning_skips_check_when_disabled(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """on_before_provisioning should skip installation check when check_installation=False."""
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    _write_all_dialogs_dismissed(agent.work_dir)

    options = CreateAgentOptions(agent_type=AgentTypeName("claude"))

    # on_before_provisioning is a read-only preflight: it must not mutate the
    # user's ~/.claude.json. Snapshot the config and assert it is byte-for-byte
    # unchanged after the call (this is the strongest cleanly-observable effect
    # for the disabled-check path; with check_installation=False the function
    # returns before any install/version probe, leaving config untouched).
    config_path = Path.home() / ".claude.json"
    config_before = config_path.read_text()

    agent.on_before_provisioning(host=host, options=options, mngr_ctx=temp_mngr_ctx)

    assert config_path.read_text() == config_before


def test_on_before_provisioning_rejects_user_settings_flag_in_cli_args_for_env_config_dir(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """In use_env_config_dir mode a user `--settings` in cli_args is rejected (mngr passes
    its own `--settings` and can't reliably merge a second one)."""
    agent, host = make_claude_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        agent_config=ClaudeAgentConfig(
            check_installation=False,
            use_env_config_dir=True,
            cli_args=("--settings", "/tmp/custom.json"),
        ),
    )
    options = CreateAgentOptions(agent_type=AgentTypeName("claude"))

    with pytest.raises(UserInputError, match="settings_overrides"):
        agent.on_before_provisioning(host=host, options=options, mngr_ctx=temp_mngr_ctx)


def test_on_before_provisioning_rejects_user_settings_flag_in_agent_args_for_env_config_dir(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """The same rejection covers a `-- --settings=...` passed on the create command line
    (carried as agent_args)."""
    agent, host = make_claude_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        agent_config=ClaudeAgentConfig(check_installation=False, use_env_config_dir=True),
    )
    options = CreateAgentOptions(agent_type=AgentTypeName("claude"), agent_args=("--settings=/tmp/custom.json",))

    with pytest.raises(UserInputError, match="isolate_local_config_dir"):
        agent.on_before_provisioning(host=host, options=options, mngr_ctx=temp_mngr_ctx)


@pytest.mark.parametrize(
    ("command", "cli_args", "command_override"),
    [
        pytest.param("claude --settings /tmp/custom.json", (), None, id="in_the_agent_types_command"),
        pytest.param("claude", ("--settings /tmp/custom.json",), None, id="in_one_cli_args_entry"),
        pytest.param("claude", (), "claude --settings=/tmp/custom.json", id="in_the_command_override"),
    ],
)
def test_on_before_provisioning_rejects_user_settings_wherever_a_shared_config_dir_launch_carries_them(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    command: str,
    cli_args: tuple[str, ...],
    command_override: str | None,
) -> None:
    agent, host = make_claude_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        agent_config=ClaudeAgentConfig(
            command=CommandString(command), cli_args=cli_args, check_installation=False, isolate_local_config_dir=False
        ),
    )
    options = CreateAgentOptions(
        agent_type=AgentTypeName("claude"),
        command=CommandString(command_override) if command_override is not None else None,
    )

    with pytest.raises(UserInputError, match="settings_overrides"):
        agent.on_before_provisioning(host=host, options=options, mngr_ctx=temp_mngr_ctx)


def test_on_before_provisioning_accepts_a_shared_config_dir_launch_that_only_mentions_settings_in_quoted_text(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    agent, host = make_claude_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        agent_config=ClaudeAgentConfig(
            check_installation=False,
            isolate_local_config_dir=False,
            auto_dismiss_dialogs_at_startup=True,
            cli_args=("--append-system-prompt", "'Never pass --settings to claude'"),
        ),
    )

    agent.on_before_provisioning(
        host=host, options=CreateAgentOptions(agent_type=AgentTypeName("claude")), mngr_ctx=temp_mngr_ctx
    )


def test_get_provision_file_transfers_returns_empty_when_no_local_settings(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """get_provision_file_transfers should return empty list when no .claude/ settings exist."""
    # Create agent with sync_repo_settings=True but no .claude/ directory exists
    agent, host = make_claude_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        agent_config=ClaudeAgentConfig(check_installation=False, sync_repo_settings=True),
    )

    options = CreateAgentOptions(agent_type=AgentTypeName("claude"))

    transfers = agent.get_provision_file_transfers(host=host, options=options, mngr_ctx=temp_mngr_ctx)

    assert list(transfers) == []


def test_get_provision_file_transfers_returns_override_folder_files(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """get_provision_file_transfers should return files from override_settings_folder."""
    # Create override folder with a test file
    override_folder = tmp_path / "override_settings"
    override_folder.mkdir()
    test_file = override_folder / "test_config.json"
    test_file.write_text('{"test": true}')

    # Disable sync_repo_settings to test override folder only
    agent, host = make_claude_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        agent_config=ClaudeAgentConfig(
            check_installation=False,
            sync_repo_settings=False,
            override_settings_folder=override_folder,
        ),
    )

    options = CreateAgentOptions(agent_type=AgentTypeName("claude"))

    transfers = list(agent.get_provision_file_transfers(host=host, options=options, mngr_ctx=temp_mngr_ctx))

    assert len(transfers) == 1
    assert transfers[0].local_path == test_file
    assert str(transfers[0].agent_path) == ".claude/test_config.json"
    assert transfers[0].is_required is False


def test_get_provision_file_transfers_with_sync_repo_settings_disabled(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """get_provision_file_transfers should skip repo settings when sync_repo_settings=False."""
    agent, host = make_claude_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        agent_config=ClaudeAgentConfig(check_installation=False, sync_repo_settings=False),
    )

    options = CreateAgentOptions(agent_type=AgentTypeName("claude"))

    transfers = list(agent.get_provision_file_transfers(host=host, options=options, mngr_ctx=temp_mngr_ctx))

    # Should return empty since sync_repo_settings=False and no override folder
    assert transfers == []


# Readiness Hooks Tests


def test_build_readiness_hooks_config_has_session_start_hook() -> None:
    """build_readiness_hooks_config should include SessionStart hooks for readiness and session tracking."""
    config = build_readiness_hooks_config(is_permission_auto_allow_enabled=False)

    assert "hooks" in config
    assert "SessionStart" in config["hooks"]
    assert len(config["hooks"]["SessionStart"]) == 1
    hooks = config["hooks"]["SessionStart"][0]["hooks"]
    assert len(hooks) == 5

    # First hook: creates session_started file for polling-based detection
    assert hooks[0]["type"] == "command"
    assert "touch" in hooks[0]["command"]
    assert "session_started" in hooks[0]["command"]

    # Second hook: echoes the base branch for the agent's context
    assert hooks[1]["type"] == "command"
    assert "MNGR_GIT_BASE_BRANCH" in hooks[1]["command"]

    # Third hook: tracks current session ID for session replacement detection
    session_id_hook = hooks[2]["command"]
    assert hooks[2]["type"] == "command"
    assert "claude_session_id" in session_id_hook
    assert "session_id" in session_id_hook
    assert "MNGR_AGENT_STATE_DIR" in session_id_hook
    # Should fail loudly on missing session_id, not silently swallow
    assert "exit 1" in session_id_hook
    assert ">&2" in session_id_hook
    # Should extract source from hook payload
    assert "source" in session_id_hook
    assert "_MNGR_SOURCE" in session_id_hook
    # Should append to history file for tracking old session IDs (with source)
    assert "claude_session_id_history" in session_id_hook
    # Should use atomic write (write to .tmp then mv) to prevent torn reads
    assert "claude_session_id.tmp" in session_id_hook
    assert "mv" in session_id_hook

    # Fourth hook: signals tmux wait-for on /clear and /compact so that
    # `mngr message agent -m /clear` does not time out. /clear and /compact
    # are TUI-local slash commands that do not trigger UserPromptSubmit, so
    # we mirror that hook's tmux wait-for signal here, filtered by source.
    submit_signal_hook = hooks[3]["command"]
    assert hooks[3]["type"] == "command"
    assert "tmux wait-for -S" in submit_signal_hook
    assert "mngr-submit-" in submit_signal_hook
    # Should filter on source so normal startup/resume do not fire the signal
    assert "clear" in submit_signal_hook
    assert "compact" in submit_signal_hook
    assert "_MNGR_SOURCE" in submit_signal_hook

    # Fifth hook: on startup/resume, resets the stale 'active'/'permissions_waiting'
    # markers left over from a turn abandoned by an abnormal exit, so the agent does
    # not report RUNNING forever after a restart. compact is excluded (mid-turn).
    reset_markers_hook = hooks[4]["command"]
    assert hooks[4]["type"] == "command"
    assert "_MNGR_SOURCE" in reset_markers_hook
    assert "startup|resume" in reset_markers_hook
    assert 'case "$_MNGR_SOURCE" in startup|resume)' in reset_markers_hook
    assert 'rm -f "$MNGR_AGENT_STATE_DIR/active"' in reset_markers_hook
    assert "permissions_waiting" in reset_markers_hook


@pytest.mark.parametrize(
    "hook_name, expected_substrings",
    [
        ("UserPromptSubmit", ["touch", "active", "permissions_waiting"]),
        ("PermissionRequest", ["touch", "permissions_waiting"]),
        ("PostToolUse", ["rm", "permissions_waiting"]),
        ("PostToolUseFailure", ["rm", "permissions_waiting"]),
        ("Stop", ["wait_for_stop_hook.sh"]),
    ],
)
def test_build_readiness_hooks_config_has_hook(hook_name: str, expected_substrings: list[str]) -> None:
    """build_readiness_hooks_config should include the expected hook with correct command."""
    config = build_readiness_hooks_config(is_permission_auto_allow_enabled=False)

    assert hook_name in config["hooks"]
    assert len(config["hooks"][hook_name]) == 1
    # Several events now carry more than one hook (e.g. the model-state snapshot runs first at
    # Stop, before wait_for_stop_hook.sh blocks), so look for the expected command across all of
    # them rather than assuming it is the first.
    commands = [h["command"] for h in config["hooks"][hook_name][0]["hooks"] if h["type"] == "command"]
    assert any("MNGR_AGENT_STATE_DIR" in command for command in commands)
    for substring in expected_substrings:
        assert any(substring in command for command in commands), (
            f"Expected '{substring}' in a {hook_name} hook command"
        )


def test_build_readiness_hooks_config_ends_an_api_error_turn_the_same_way_as_a_normal_one() -> None:
    """StopFailure must run exactly what Stop runs.

    Stop and StopFailure are Claude Code's two mutually exclusive turn-end
    paths: a turn that died on an API error (a usage limit, a rate limit, a
    prompt too long) goes to StopFailure and returns before the Stop pass ever
    runs. Registering only Stop leaves the 'active' marker UserPromptSubmit
    created stranded, so the agent reports RUNNING -- not WAITING -- until its
    claude process restarts, and nothing else clears it: the usage-limit
    selector fires no PermissionRequest, and Claude Code suppresses the
    idle_prompt notification while a dialog is on screen.
    """
    config = build_readiness_hooks_config(is_permission_auto_allow_enabled=False)

    stop_commands = [h["command"] for h in config["hooks"]["Stop"][0]["hooks"] if h["type"] == "command"]
    failure_commands = [h["command"] for h in config["hooks"]["StopFailure"][0]["hooks"] if h["type"] == "command"]
    assert stop_commands
    assert failure_commands == stop_commands


def test_build_readiness_hooks_config_has_notification_idle_hook() -> None:
    """build_readiness_hooks_config should include Notification idle_prompt hook that removes active and permissions_waiting files."""
    config = build_readiness_hooks_config(is_permission_auto_allow_enabled=False)

    assert "Notification" in config["hooks"]
    assert len(config["hooks"]["Notification"]) == 1
    hook_group = config["hooks"]["Notification"][0]
    assert hook_group["matcher"] == "idle_prompt"
    hook = hook_group["hooks"][0]
    assert hook["type"] == "command"
    assert "rm" in hook["command"]
    assert "MNGR_AGENT_STATE_DIR" in hook["command"]
    assert "active" in hook["command"]
    assert "permissions_waiting" in hook["command"]


@pytest.mark.skipif(shutil.which("jq") is None, reason="jq is required to run the SessionStart hook command")
@pytest.mark.parametrize(
    "source, should_clear",
    [
        ("startup", True),
        ("resume", True),
        ("compact", False),
        ("clear", False),
    ],
)
def test_session_start_hook_resets_stale_active_marker(tmp_path: Path, source: str, should_clear: bool) -> None:
    """The SessionStart hook clears a stale 'active' marker on startup/resume only.

    A turn abandoned by an abnormal exit (e.g. a container restart) leaves the
    'active' marker set, because the Stop hook never ran to remove it. On the
    next startup/resume -- where a fresh Claude process is provably not mid-turn
    -- the marker must be reset so get_lifecycle_state stops reporting RUNNING
    forever. ``compact`` and ``clear`` fire mid-conversation and must leave the
    marker untouched (compact in particular happens while Claude is active).
    """
    state_dir = tmp_path / "state"
    host_dir = tmp_path / "host"
    state_dir.mkdir()
    host_dir.mkdir()
    active_marker = state_dir / "active"
    active_marker.touch()
    (state_dir / "permissions_waiting").touch()

    config = build_readiness_hooks_config(is_permission_auto_allow_enabled=False)
    # hooks[4] is the marker-reset hook (asserted in
    # test_build_readiness_hooks_config_has_session_start_hook).
    command = config["hooks"]["SessionStart"][0]["hooks"][4]["command"]

    result = subprocess.run(
        ["bash", "-c", command],
        input=json.dumps({"session_id": "sess-1", "source": source}),
        env={
            "MAIN_CLAUDE_SESSION_ID": "sess-1",
            "MNGR_AGENT_STATE_DIR": str(state_dir),
            "MNGR_HOST_DIR": str(host_dir),
            "PATH": os.environ.get("PATH", ""),
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, f"hook failed: stdout={result.stdout!r} stderr={result.stderr!r}"

    marker_was_cleared = not active_marker.exists()
    assert marker_was_cleared == should_clear, (
        f"source={source!r}: expected active marker "
        f"{'cleared' if should_clear else 'kept'}, but it was "
        f"{'absent' if marker_was_cleared else 'present'}"
    )

    activity_log = host_dir / "events" / "mngr" / "activity" / "events.jsonl"
    # An activity event is emitted only when the markers are actually reset, so
    # `mngr observe` re-fetches the now-WAITING state promptly.
    assert activity_log.exists() == should_clear

    # The restart-boundary marker is recorded only on a fresh (startup/resume)
    # process, never on a mid-turn compaction/clear.
    process_started_marker = state_dir / "claude_process_started"
    assert process_started_marker.exists() == should_clear


def test_build_readiness_hooks_config_all_commands_guard_on_main_session() -> None:
    """Every command in readiness hooks should exit early when MAIN_CLAUDE_SESSION_ID is unset.

    Beyond the bare session guard, every state-writing hook must carry the full
    MAIN_SESSION_ONLY_GUARD so a *nested* claude (which inherits the agent's env
    and config dir) cannot fire the hooks against the agent's state dir.
    """
    config = build_readiness_hooks_config(is_permission_auto_allow_enabled=False)
    guard = '[ -z "$MAIN_CLAUDE_SESSION_ID" ] && exit 0; '
    assert MAIN_SESSION_ONLY_GUARD.startswith(guard)

    for event_name, event_hooks in config["hooks"].items():
        for hook_group in event_hooks:
            for hook in hook_group["hooks"]:
                assert hook["command"].startswith(MAIN_SESSION_ONLY_GUARD), (
                    f"{event_name} hook command does not start with the main-session-only guard: "
                    f"{hook['command'][:80]}"
                )


def _run_session_marker_hook(state_dir: Path, work_dir: Path, extra_env: Mapping[str, str]) -> None:
    """Run the SessionStart session-tracking hook command via bash."""
    config = build_readiness_hooks_config(is_permission_auto_allow_enabled=False)
    # hooks[2] is the session-tracking (claude_session_id) hook (asserted in
    # test_build_readiness_hooks_config_has_session_start_hook).
    command = config["hooks"]["SessionStart"][0]["hooks"][2]["command"]
    env = {
        "MAIN_CLAUDE_SESSION_ID": "main-sid",
        "MNGR_AGENT_STATE_DIR": str(state_dir),
        "MNGR_AGENT_WORK_DIR": str(work_dir),
        "PATH": os.environ.get("PATH", ""),
    }
    env.update(extra_env)
    result = subprocess.run(
        ["bash", "-c", command],
        input=json.dumps({"session_id": "new-sid", "source": "startup"}),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, f"hook failed: stdout={result.stdout!r} stderr={result.stderr!r}"


@pytest.mark.skipif(shutil.which("jq") is None, reason="jq is required to run the SessionStart hook command")
def test_session_marker_hook_ignores_claude_started_outside_work_dir(tmp_path: Path) -> None:
    """A nested claude started from another cwd must not overwrite claude_session_id.

    Regression for the incident where a `claude -p` smoke test run from /tmp
    (inheriting the agent's env through a Bash tool call) clobbered the
    tracking file with a session the relaunch could never resume.
    """
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    foreign_dir = tmp_path / "elsewhere"
    foreign_dir.mkdir()

    _run_session_marker_hook(state_dir, work_dir, {"CLAUDE_PROJECT_DIR": str(foreign_dir.resolve())})
    assert not (state_dir / "claude_session_id").exists()
    assert not (state_dir / "claude_session_id_history").exists()

    # The same hook fired from the work dir itself (as the main claude does,
    # with the physical path) must write the marker.
    _run_session_marker_hook(state_dir, work_dir, {"CLAUDE_PROJECT_DIR": str(work_dir.resolve())})
    assert (state_dir / "claude_session_id").read_text().strip() == "new-sid"
    assert "new-sid startup" in (state_dir / "claude_session_id_history").read_text()


@pytest.mark.skipif(shutil.which("jq") is None, reason="jq is required to run the SessionStart hook command")
def test_session_marker_hook_claims_and_respects_main_claude_pid(tmp_path: Path) -> None:
    """The marker hook claims the firing claude's pid and rejects other live claudes.

    A nested claude started *inside* the work dir passes the project guard, so
    the pid claim is what keeps it from overwriting the marker while the real
    main claude is alive. A dead or recycled claim must be superseded (fail
    open) so a relaunch after a crash still tracks its session.
    """
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    project_env = {"CLAUDE_PROJECT_DIR": str(work_dir.resolve())}

    # A live process whose comm is "claude", standing in for the main claude.
    # Short sleeps in a loop (rather than one long sleep) so that killing the
    # bash wrapper below leaves at most a one-second orphaned sleep child.
    fake_claude_dir = tmp_path / "fake_bin"
    fake_claude_dir.mkdir()
    fake_claude = fake_claude_dir / "claude"
    fake_claude.write_text("#!/bin/bash\nwhile :; do sleep 1; done\n")
    fake_claude.chmod(0o755)
    with subprocess.Popen([str(fake_claude)]) as fake_claude_proc:
        try:
            reported_comm = subprocess.run(
                ["ps", "-o", "comm=", "-p", str(fake_claude_proc.pid)], capture_output=True, text=True, timeout=10
            ).stdout.strip()
            if reported_comm != "claude":
                pytest.skip(f"ps reports comm {reported_comm!r} for a script named claude on this platform")

            # First start: no claim exists, so the firing claude claims its pid.
            _run_session_marker_hook(state_dir, work_dir, {**project_env, "CLAUDE_PID": str(fake_claude_proc.pid)})
            assert (state_dir / "claude_session_id").read_text().strip() == "new-sid"
            assert (state_dir / "claude_main_pid").read_text().strip() == str(fake_claude_proc.pid)

            # A different claude process while the claimant is alive is rejected.
            (state_dir / "claude_session_id").write_text("main-sid")
            _run_session_marker_hook(state_dir, work_dir, {**project_env, "CLAUDE_PID": "99999"})
            assert (state_dir / "claude_session_id").read_text().strip() == "main-sid"
            assert (state_dir / "claude_main_pid").read_text().strip() == str(fake_claude_proc.pid)

            # The claimant itself (session replacement in the same process) passes.
            _run_session_marker_hook(state_dir, work_dir, {**project_env, "CLAUDE_PID": str(fake_claude_proc.pid)})
            assert (state_dir / "claude_session_id").read_text().strip() == "new-sid"
        finally:
            fake_claude_proc.kill()

    # Once the claimant is dead, a new claude process supersedes the claim.
    (state_dir / "claude_session_id").write_text("main-sid")
    _run_session_marker_hook(state_dir, work_dir, {**project_env, "CLAUDE_PID": "88888"})
    assert (state_dir / "claude_session_id").read_text().strip() == "new-sid"
    assert (state_dir / "claude_main_pid").read_text().strip() == "88888"


@pytest.mark.skipif(shutil.which("jq") is None, reason="jq is required to run the SessionStart hook command")
@pytest.mark.parametrize(
    ("main_process_comm", "is_other_claude_rejected"),
    [
        ("claude", True),
        ("/Users/alice/.local/bin/claude", True),
        ("/Volumes/Work Disk/bin/claude", True),
        ("/usr/bin/python3", False),
        ("/opt/claude/bin/node", False),
    ],
    ids=["plain-name", "full-path", "full-path-with-a-space", "another-program", "directory-named-claude"],
)
def test_session_marker_hook_knows_the_main_claude_by_the_file_name_of_its_comm(
    tmp_path: Path, main_process_comm: str, is_other_claude_rejected: bool
) -> None:
    """A live claimant blocks another claude when ps reports it as claude, by name or by path."""
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    fake_bin_dir = tmp_path / "fake_bin"
    fake_bin_dir.mkdir()
    write_executable_script(fake_bin_dir / "ps", f"#!/bin/sh\necho {shlex.quote(main_process_comm)}\n")
    # This test process stands in for the live claimant; the fake ps supplies its comm.
    (state_dir / "claude_main_pid").write_text(f"{os.getpid()}\n")
    (state_dir / "claude_session_id").write_text("main-sid")

    _run_session_marker_hook(
        state_dir,
        work_dir,
        {
            "CLAUDE_PROJECT_DIR": str(work_dir.resolve()),
            "CLAUDE_PID": str(os.getpid() + 1),
            "PATH": f"{fake_bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        },
    )

    expected_session_id = "main-sid" if is_other_claude_rejected else "new-sid"
    assert (state_dir / "claude_session_id").read_text().strip() == expected_session_id


def test_build_credential_sync_hooks_config_structure() -> None:
    """build_credential_sync_hooks_config should return a Notification:auth_success hook."""
    config = build_credential_sync_hooks_config()

    assert "hooks" in config
    assert "Notification" in config["hooks"]
    assert len(config["hooks"]["Notification"]) == 1
    hook_group = config["hooks"]["Notification"][0]
    assert hook_group["matcher"] == "auth_success"
    hook = hook_group["hooks"][0]
    assert hook["type"] == "command"
    assert "sync_keychain_credentials.py" in hook["command"]
    assert "MNGR_AGENT_STATE_DIR" in hook["command"]


def test_is_blocked_on_dialog_tracks_the_permissions_waiting_marker(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """claude reports being blocked from the presence of the permissions_waiting marker."""
    agent, _ = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    agent._get_agent_dir().mkdir(parents=True, exist_ok=True)

    assert agent.is_blocked_on_dialog() is False

    (agent._get_agent_dir() / PERMISSIONS_WAITING_FILENAME).touch()
    assert agent.is_blocked_on_dialog() is True

    (agent._get_agent_dir() / PERMISSIONS_WAITING_FILENAME).unlink()
    assert agent.is_blocked_on_dialog() is False


def test_agent_field_generators_returns_correct_structure() -> None:
    """agent_field_generators returns ('claude', {waiting_reason: <callable>})."""
    result = agent_field_generators()
    assert result is not None
    plugin_name, generators = result
    assert plugin_name == "claude"
    assert "waiting_reason" in generators
    assert callable(generators["waiting_reason"])


def test_agent_field_generators_waiting_reason_returns_permissions(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """waiting_reason returns PERMISSIONS when blocked mid-turn (active present and
    permissions_waiting present)."""
    result = agent_field_generators()
    assert result is not None
    _, generators = result
    waiting_reason = generators["waiting_reason"]

    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)

    agent_dir = host.host_dir / "agents" / str(agent.id)
    agent_dir.mkdir(parents=True, exist_ok=True)
    (agent_dir / "active").touch()
    (agent_dir / "permissions_waiting").touch()

    assert waiting_reason(agent, host) == WaitingReason.PERMISSIONS


def test_agent_field_generators_waiting_reason_ignores_stranded_permissions_marker(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """A stranded permissions_waiting marker (active absent -> turn over) reports
    END_OF_TURN, not PERMISSIONS: the PERMISSIONS verdict is gated on the active
    marker so a marker that outlived its turn cannot mislabel an idle agent."""
    result = agent_field_generators()
    assert result is not None
    _, generators = result
    waiting_reason = generators["waiting_reason"]

    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)

    agent_dir = host.host_dir / "agents" / str(agent.id)
    agent_dir.mkdir(parents=True, exist_ok=True)
    (agent_dir / "permissions_waiting").touch()

    assert waiting_reason(agent, host) == WaitingReason.END_OF_TURN


def test_agent_field_generators_waiting_reason_returns_end_of_turn(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """waiting_reason returns END_OF_TURN when no active file and no permissions_waiting."""
    result = agent_field_generators()
    assert result is not None
    _, generators = result
    waiting_reason = generators["waiting_reason"]

    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)

    agent_dir = host.host_dir / "agents" / str(agent.id)
    agent_dir.mkdir(parents=True, exist_ok=True)

    assert waiting_reason(agent, host) == WaitingReason.END_OF_TURN


def test_agent_field_generators_waiting_reason_is_absent_for_an_agent_of_another_type(
    local_provider: LocalProviderInstance, tmp_path: Path
) -> None:
    """A command agent never writes the active marker, so reading it would say END_OF_TURN; it must say nothing."""
    result = agent_field_generators()
    assert result is not None
    _, generators = result

    agent, host = make_command_agent(local_provider, tmp_path / "command-work")

    assert generators["waiting_reason"](agent, host) is None


def test_agent_field_generators_waiting_reason_returns_none_when_active(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """waiting_reason returns None when active file exists (agent is running)."""
    result = agent_field_generators()
    assert result is not None
    _, generators = result
    waiting_reason = generators["waiting_reason"]

    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)

    agent_dir = host.host_dir / "agents" / str(agent.id)
    agent_dir.mkdir(parents=True, exist_ok=True)
    (agent_dir / "active").touch()

    assert waiting_reason(agent, host) is None


def test_get_expected_process_name_returns_claude(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """ClaudeAgent.get_expected_process_name should return 'claude'."""
    agent, _ = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    assert agent.get_expected_process_name() == "claude"


def test_claude_re_sends_enter_while_the_pane_shows_the_message_or_its_pasted_text_chip(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    agent, _ = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)

    assert ClaudeAgent.PASTE_PLACEHOLDER_PREFIXES == ("[Pasted text ",)
    assert agent._build_enter_retry_gate("fix the parser") == build_unsubmitted_message_retry_gate(
        message="fix the parser", paste_placeholder_prefixes=("[Pasted text ",)
    )


def test_tui_ready_indicator_matches_column_zero_input_prompt_only(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """Readiness is the input box: the glyph at column 0, near the bottom of the pane.

    A predicate rather than a pattern, because the glyph alone does not identify the box --
    claude draws every past user turn the same way, so a whole-pane match reports ready for
    any conversation with history however the pane is really occupied.
    """
    agent, _ = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    indicator = agent.get_tui_ready_indicator()
    assert callable(indicator)
    # The input prompt (glyph at column 0) counts as ready.
    assert indicator("some output\n❯ ")
    # An open selector's indented option line (`  ❯ 1. ...`) must NOT count as ready.
    assert not indicator("────\n  ❯ 1. Yes, switch\n    2. No")
    # A past turn echoed above a dialog must NOT count as ready.
    occupied = "\n".join(
        ["❯ /theme", "  ⎿  Theme set to dark"]
        + ["   Settings  Status   Config   Usage   Stats"]
        + [f"     Some setting {index}   true" for index in range(14)]
        + ["   Enter/Space to change · / to search · Esc to close"]
    )
    assert not indicator(occupied)


def _run_content_probe(host: OnlineHostInterface, probe: SubmissionEvidenceProbe, state_dir: Path) -> tuple[str, str]:
    """Run a probe's baseline then poll (with ``base`` bound), returning both outputs."""
    env = {"MNGR_AGENT_STATE_DIR": str(state_dir)}
    baseline = host.execute_stateful_command(f"bash -c {shlex.quote(probe.baseline_command)}", env=env).stdout.strip()
    poll_script = f"base={shlex.quote(baseline)}; {probe.poll_command}"
    poll = host.execute_stateful_command(f"bash -c {shlex.quote(poll_script)}", env=env).stdout.strip()
    return baseline, poll


@pytest.mark.skipif(
    shutil.which("jq") is None, reason="jq not installed; required by the Claude submission-evidence probes"
)
def test_content_probe_confirms_only_on_message_content_appended_after_baseline(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """The content probe finds THIS message in records appended past the baseline.

    Run against a fixture transcript: the baseline is captured while the log
    holds only older records (including an identical earlier copy of the
    message, which must NOT confirm -- that is what makes repeated identical
    messages safe), then the enqueue record for this submission is appended
    (with JSON-escaped newlines, which jq must decode before normalization).
    """
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    message = 'Please destroy that "inspiration" repo\non github now'
    probes = agent._build_submission_evidence_probes(message, SubmissionConfirmationPolicy.STRICT)
    assert [probe.name for probe in probes] == ["content-native-transcript", "content-raw-transcript", "screen-taken"]

    state_dir = tmp_path / "agent-state"
    log_path = state_dir / "logs" / "claude_transcript" / "events.jsonl"
    log_path.parent.mkdir(parents=True)
    # The identical message appears BEFORE the baseline: it must not confirm.
    log_path.write_text(
        json.dumps({"type": "queue-operation", "operation": "enqueue", "content": message})
        + "\n"
        + json.dumps({"type": "assistant", "content": "decoy"})
        + "\n"
    )

    raw_probe = probes[1]
    baseline, poll_before_evidence = _run_content_probe(host, raw_probe, state_dir)
    assert baseline != ""
    assert poll_before_evidence == ""

    # Now the submission's own record is appended -- the probe must confirm.
    with log_path.open("a") as log_file:
        log_file.write(json.dumps({"type": "queue-operation", "operation": "enqueue", "content": message}) + "\n")
    env = {"MNGR_AGENT_STATE_DIR": str(state_dir)}
    poll_script = f"base={shlex.quote(baseline)}; {raw_probe.poll_command}"
    poll_after_evidence = host.execute_stateful_command(f"bash -c {shlex.quote(poll_script)}", env=env).stdout.strip()
    assert poll_after_evidence == "found"


@pytest.mark.skipif(
    shutil.which("jq") is None, reason="jq not installed; required by the Claude submission-evidence probes"
)
def test_content_probe_matches_user_records_and_ignores_other_content(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """Direct submissions (user records) confirm; other messages' content does not."""
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    message = "run the full test suite and report back"
    probes = agent._build_submission_evidence_probes(message, SubmissionConfirmationPolicy.STRICT)
    raw_probe = probes[1]

    state_dir = tmp_path / "agent-state"
    log_path = state_dir / "logs" / "claude_transcript" / "events.jsonl"
    log_path.parent.mkdir(parents=True)
    log_path.write_text("")
    baseline, _ = _run_content_probe(host, raw_probe, state_dir)

    env = {"MNGR_AGENT_STATE_DIR": str(state_dir)}
    poll_script = f"base={shlex.quote(baseline)}; {raw_probe.poll_command}"

    # A different message's record does not confirm.
    with log_path.open("a") as log_file:
        log_file.write(json.dumps({"type": "user", "message": {"role": "user", "content": "something else"}}) + "\n")
    assert host.execute_stateful_command(f"bash -c {shlex.quote(poll_script)}", env=env).stdout.strip() == ""

    # This message arriving as a direct user record confirms.
    with log_path.open("a") as log_file:
        log_file.write(json.dumps({"type": "user", "message": {"role": "user", "content": message}}) + "\n")
    assert host.execute_stateful_command(f"bash -c {shlex.quote(poll_script)}", env=env).stdout.strip() == "found"


@pytest.mark.skipif(
    shutil.which("jq") is None, reason="jq not installed; required by the Claude submission-evidence probes"
)
def test_any_record_probe_on_missing_transcript_stays_quiet_and_confirms_once_it_appears(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """An agent with no user turn yet has no transcript, which is a reason to keep polling, not an error.

    The missing file must leave the baseline empty without writing to stderr (the confirmation
    script reports its stderr when it fails, so a stray message there misnames the failure), and
    a transcript that first appears mid-window must still be scanned from its start.
    """
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    probes = agent._build_submission_evidence_probes("!!", SubmissionConfirmationPolicy.STRICT)
    raw_probe = probes[1]
    assert raw_probe.name == "any-record-raw-transcript"

    state_dir = tmp_path / "agent-state"
    env = {"MNGR_AGENT_STATE_DIR": str(state_dir)}
    baseline_result = host.execute_stateful_command(f"bash -c {shlex.quote(raw_probe.baseline_command)}", env=env)
    assert baseline_result.stdout.strip() == ""
    assert baseline_result.stderr == ""

    poll_script = f"base=; {raw_probe.poll_command}"
    assert host.execute_stateful_command(f"bash -c {shlex.quote(poll_script)}", env=env).stdout.strip() == ""

    log_path = state_dir / "logs" / "claude_transcript" / "events.jsonl"
    log_path.parent.mkdir(parents=True)
    log_path.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": "hi"}}) + "\n")
    assert host.execute_stateful_command(f"bash -c {shlex.quote(poll_script)}", env=env).stdout.strip() == "found"


@pytest.mark.skipif(
    shutil.which("jq") is None, reason="jq not installed; required by the Claude submission-evidence probes"
)
def test_any_record_probe_confirms_a_punctuation_only_message_but_not_a_tool_result(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    raw_probe = agent._build_submission_evidence_probes("?", SubmissionConfirmationPolicy.STRICT)[1]
    assert raw_probe.name == "any-record-raw-transcript"

    state_dir = tmp_path / "agent-state"
    log_path = state_dir / "logs" / "claude_transcript" / "events.jsonl"
    log_path.parent.mkdir(parents=True)
    log_path.write_text("")
    env = {"MNGR_AGENT_STATE_DIR": str(state_dir)}
    poll_script = f"base=0; {raw_probe.poll_command}"

    tool_results = [
        {"type": "tool_result", "tool_use_id": f"toolu_{index}", "content": "ok 200"} for index in range(2)
    ]
    with log_path.open("a") as log_file:
        log_file.write(json.dumps({"type": "user", "message": {"role": "user", "content": tool_results}}) + "\n")
    assert host.execute_stateful_command(f"bash -c {shlex.quote(poll_script)}", env=env).stdout.strip() == ""

    with log_path.open("a") as log_file:
        log_file.write(json.dumps({"type": "user", "message": {"role": "user", "content": "?"}}) + "\n")
    assert host.execute_stateful_command(f"bash -c {shlex.quote(poll_script)}", env=env).stdout.strip() == "found"


def test_low_content_messages_fall_back_to_any_record_probes(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """A message that normalizes to (almost) nothing cannot carry identity."""
    agent, _ = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    probes = agent._build_submission_evidence_probes("!!", SubmissionConfirmationPolicy.STRICT)
    assert [probe.name for probe in probes] == ["any-record-native-transcript", "any-record-raw-transcript"]


def test_relaxed_probes_cover_session_id_marker_and_records(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """Slash commands accept any durable evidence: /clear surfaces only as a session-id change."""
    agent, _ = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    probes = agent._build_submission_evidence_probes("/clear", SubmissionConfirmationPolicy.RELAXED)
    assert [probe.name for probe in probes] == [
        "session-id",
        "active-marker",
        "any-record-raw-transcript",
        "any-record-native-transcript",
        "unknown-command-raw-transcript",
        "unknown-command-native-transcript",
    ]
    session_probe = probes[0]
    assert "claude_session_id" in session_probe.poll_command
    assert [probe.name for probe in probes if probe.is_rejection] == [
        "unknown-command-raw-transcript",
        "unknown-command-native-transcript",
    ]


@pytest.mark.skipif(
    shutil.which("jq") is None, reason="jq not installed; required by the Claude submission-evidence probes"
)
def test_unknown_command_rejection_probe_fires_only_on_post_baseline_warning(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """The rejection probe fires on Claude's unknown-command warning, and only past the baseline.

    A pre-baseline warning (an earlier typo) and accepted-message records must
    not fire it; the warning record for THIS submission must.
    """
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    probes = agent._build_submission_evidence_probes("/mngr-invalid-command", SubmissionConfirmationPolicy.RELAXED)
    rejection_probe = next(probe for probe in probes if probe.name == "unknown-command-raw-transcript")
    assert rejection_probe.is_rejection is True

    state_dir = tmp_path / "agent-state"
    log_path = state_dir / "logs" / "claude_transcript" / "events.jsonl"
    log_path.parent.mkdir(parents=True)
    # An EARLIER typo's warning sits before the baseline: it must not fire.
    log_path.write_text(
        json.dumps(
            {"type": "system", "subtype": "informational", "level": "warning", "content": "Unknown command: /older"}
        )
        + "\n"
    )
    baseline, poll_before_evidence = _run_content_probe(host, rejection_probe, state_dir)
    assert baseline != ""
    assert poll_before_evidence == ""

    env = {"MNGR_AGENT_STATE_DIR": str(state_dir)}
    poll_script = f"base={shlex.quote(baseline)}; {rejection_probe.poll_command}"

    # Accepted records and non-warning system records do not fire it.
    with log_path.open("a") as log_file:
        log_file.write(
            json.dumps({"type": "queue-operation", "operation": "enqueue", "content": "/mngr-invalid-command"}) + "\n"
        )
        log_file.write(json.dumps({"type": "system", "level": "info", "content": "Unknown command: /decoy"}) + "\n")
    assert host.execute_stateful_command(f"bash -c {shlex.quote(poll_script)}", env=env).stdout.strip() == ""

    # THIS submission's warning record fires it.
    with log_path.open("a") as log_file:
        log_file.write(
            json.dumps(
                {
                    "type": "system",
                    "subtype": "informational",
                    "level": "warning",
                    "content": "Unknown command: /mngr-invalid-command",
                }
            )
            + "\n"
        )
    assert host.execute_stateful_command(f"bash -c {shlex.quote(poll_script)}", env=env).stdout.strip() == "rejected"


def test_native_transcript_path_expression_resolves_config_dir_and_session(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """The native probe re-reads $CLAUDE_CONFIG_DIR and the session id at poll time."""
    agent, _ = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    expression = agent._build_native_transcript_path_expression()
    assert expression.startswith('"${CLAUDE_CONFIG_DIR:-$HOME/.claude}/projects/')
    assert 'cat "$MNGR_AGENT_STATE_DIR/claude_session_id"' in expression
    assert expression.endswith('.jsonl"')
    encoded_project_dir = encode_claude_project_dir_name(agent._resolve_work_dir_on_host())
    assert f"/projects/{encoded_project_dir}/" in expression


def test_detect_preexisting_input_text_reads_bottom_prompt_line(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """Leftover input-box text is detected from the bottom-most ``❯`` line only.

    The empty input row must NOT count as leftover text (it is what a routine send
    sees), while genuinely stranded text after the glyph must be reported. Prompt
    lines higher up in the scrollback (already-submitted turns) must be ignored in
    favor of the bottom-most input row.
    """
    agent, _ = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    assert agent._detect_preexisting_input_text("some output\n❯ previously stranded text") == (
        "previously stranded text"
    )
    assert agent._detect_preexisting_input_text("some output\n❯ ") is None
    # No prompt glyph anywhere (e.g. a dialog occupies the pane).
    assert agent._detect_preexisting_input_text("Do you trust the files in this folder?") is None
    # The bottom-most prompt line wins: an older submitted turn above an empty
    # input row is not leftover text.
    assert agent._detect_preexisting_input_text("❯ old submitted message\nresponse text\n❯ ") is None


@pytest.mark.parametrize("platform", list(CapturedPanePlatform))
@pytest.mark.parametrize("screen_name", ["main_view_cursor_on_main", "main_view_cursor_on_subagent"])
def test_detect_preexisting_input_text_reads_the_input_row_above_the_agent_list_cursor_row(
    screen_name: str,
    platform: CapturedPanePlatform,
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
) -> None:
    """The agent list's cursor row starts with the prompt glyph below the input row, and is not leftover text."""
    agent, _ = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    empty_input_row = f"{INPUT_PROMPT_GLYPH}\xa0"
    pane_content = read_agent_list_capture(screen_name, platform)
    pane_with_draft = "\n".join(
        f"{empty_input_row}a stranded draft" if line == empty_input_row else line for line in pane_content.split("\n")
    )

    assert agent._detect_preexisting_input_text(pane_content) is None
    assert agent._detect_preexisting_input_text(pane_with_draft) == "a stranded draft"


# Blocking-dialog detection + auto-accept

# The live layout of Claude Code's /model switch confirmation (column-0 command echo, a
# horizontal rule, body text, then the indented highlighted option and the other option).
_MODEL_SELECTOR_PANE = (
    "● Hi! What can I help you with?\n"
    "\n"
    "❯ /model fable\n"
    "\n"
    "─────────────────────────────────────────────\n"
    "  Switch model?\n"
    "  Your next response will be slower and use more tokens\n"
    "\n"
    "  ❯ 1. Yes, switch to Fable 5\n"
    "    2. No, go back"
)
# Claude Code's interactive model picker (bare /model). Its rule line uses the upper-eighth block
# glyph (▔, U+2594) rather than the box-drawing dash (─) of the confirmation dialog above, and the
# highlighted default is the current model. Captured from a real claude 2.1.212 agent.
_MODEL_PICKER_PANE = (
    "❯ /model\n"
    "\n" + ("▔" * 40) + "\n"
    "   Select model\n"
    "   Switch between Claude models. Your pick becomes the default for new sessions.\n"
    "\n"
    "     1. Default (recommended)  Use the default model (currently Opus 4.8 (1M context))\n"
    "     2. Opus                   Opus 4.8 with 1M context\n"
    "     3. Fable                  Fable 5\n"
    "     4. Sonnet                 Sonnet 5\n"
    "   ❯ 5. Haiku ✔                Haiku 4.5 · Fastest for quick answers\n"
    "\n"
    "   Enter to set as default · s to use this session only · Esc to cancel"
)
_SELECTOR_A = "────\n  Question A?\n  ❯ 1. Yes\n    2. No"
_SELECTOR_B = "────\n  Question B?\n  ❯ 1. Ok\n    2. Cancel"
_CLEARED_PANE = "● all done\n❯ "
_TARGET = TmuxWindowTarget(session_name="test-session", window=0)


def test_has_input_prompt_line_matches_only_column_zero_glyph() -> None:
    """The input prompt is a column-0 glyph; an indented selector option is not it."""
    assert has_input_prompt_line("output\n❯ ") is True
    assert has_input_prompt_line("────\n  ❯ 1. Yes\n    2. No") is False
    assert has_input_prompt_line("just some text") is False


# The empty shell-mode input row Claude renders after a bare `!` (column-0 `!` plus the
# non-breaking space U+00A0 it pads the empty box with), the footer it shows in shell mode,
# and the rule lines that frame the input box.
_EMPTY_SHELL_MODE_PANE = "────────\n!\xa0\n────────\n  ! for shell mode"
_COMMAND_SHELL_MODE_PANE = "────────\n! echo mngr-behaviors-probe\n────────\n  ! for shell mode"
_NORMAL_READY_PANE = "────────\n❯ \n────────\n  ⏵⏵ bypass permissions on"


def test_is_stranded_in_empty_shell_mode_detects_bare_bang_strand() -> None:
    """Only an EMPTY shell line under the shell-mode footer counts as a strand needing recovery."""
    assert is_stranded_in_empty_shell_mode(_EMPTY_SHELL_MODE_PANE) is True
    # A pending command must never be mistaken for a strand: recovery would delete it.
    assert is_stranded_in_empty_shell_mode(_COMMAND_SHELL_MODE_PANE) is False
    assert is_stranded_in_empty_shell_mode(_NORMAL_READY_PANE) is False
    assert is_stranded_in_empty_shell_mode("❯ \n  ! for shell mode") is False
    assert is_stranded_in_empty_shell_mode("! \n❯ ") is False


def test_is_pending_shell_command_detects_unsubmitted_command() -> None:
    """A non-empty shell line under the shell-mode footer is a pending command; empty and normal are not."""
    assert is_pending_shell_command(_COMMAND_SHELL_MODE_PANE) is True
    # The bare-`!` strand is empty, not pending -- the two are complementary.
    assert is_pending_shell_command(_EMPTY_SHELL_MODE_PANE) is False
    assert is_pending_shell_command(_NORMAL_READY_PANE) is False
    # The shell footer with the `❯` prompt showing is normal mode, not a pending command.
    assert is_pending_shell_command("❯ \n  ! for shell mode") is False


def test_detect_preexisting_input_text_ignores_selector_option_line(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """An open selector's indented option line must not be misread as leftover input text.

    ``_SELECTOR_A`` has no column-0 input row -- only the indented ``  ❯ 1. Yes`` option -- so
    the column-0 anchoring must report no leftover input (pre-anchoring it matched the stripped
    ``❯ 1. Yes`` line).
    """
    agent, _ = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    assert agent._detect_preexisting_input_text(_SELECTOR_A) is None


_SGR_SEQUENCE_RE = re.compile(r"\x1b\[[0-9;]*m")


def _as_captured(scripted_pane: str | None, include_styles: bool) -> str | None:
    """A scripted pane as tmux returns it: with its escape sequences only when styles were asked for."""
    if scripted_pane is None or include_styles:
        return scripted_pane
    return _SGR_SEQUENCE_RE.sub("", scripted_pane)


class _ScriptedPaneClaudeAgent(ClaudeAgent):
    """Test double: pane content is scripted and advances one frame per Enter, which is counted.

    Models a dialog that closes (or chains) on accept without touching a real tmux; the recorded
    events replace the on-disk agent event so the loop can be exercised in a plain unit test.
    """

    scripted_panes: list[str | None] = Field(default_factory=list)
    pane_position: int = Field(default=0)
    enter_press_count: int = Field(default=0)
    recorded_events: list[tuple[str, str]] = Field(default_factory=list)
    # The session_started marker is treated as present once the scripted pane has advanced to (or
    # past) this position (i.e. after enough Enter-accepts). A large value means it never appears.
    session_started_ready_at_position: int = Field(default=0)

    def _send_target_arg(self, tmux_target: TmuxWindowTarget | str) -> str:
        # This double stands in for the pane's CONTENT, not for tmux. Resolving the real pane
        # would shell out to a tmux server these tests neither have nor want.
        return tmux_target if isinstance(tmux_target, str) else tmux_target.as_shell_arg()

    def _clear_pane_modes(self, target_arg: str) -> None:
        return None

    def _capture_pane_content(
        self, tmux_target: TmuxWindowTarget | str, include_scrollback: bool = False, include_styles: bool = False
    ) -> str | None:
        return _as_captured(self.scripted_panes[min(self.pane_position, len(self.scripted_panes) - 1)], include_styles)

    def _unpainted_pane_grace_seconds(self) -> float:
        # Production waits the full readiness window here; a scripted pane never changes, so
        # waiting it out would only make the suite slow.
        return 0.1

    def _press_enter(self, tmux_target: TmuxWindowTarget | str) -> None:
        self.enter_press_count = self.enter_press_count + 1
        self.pane_position = min(self.pane_position + 1, len(self.scripted_panes) - 1)

    def record_message_delivery_event(self, event_type: str, detail: str) -> None:
        self.recorded_events.append((event_type, detail))

    def _check_file_exists(self, path: Path) -> bool:
        # Gate only the session_started readiness marker on pane progress; delegate everything else
        # (e.g. the permissions_waiting marker) to the real local-filesystem check.
        if str(path).endswith("session_started"):
            return self.pane_position >= self.session_started_ready_at_position
        return super()._check_file_exists(path)


class _PaintsLaterClaudeAgent(_ScriptedPaneClaudeAgent):
    """Test double whose pane advances once per CAPTURE rather than per Enter.

    Models a TUI that finishes painting a beat after it is first read -- which is what preflight
    sees on a freshly started agent, since the session_started hook fires when claude starts
    rather than when its TUI has drawn.
    """

    def _capture_pane_content(
        self, tmux_target: TmuxWindowTarget | str, include_scrollback: bool = False, include_styles: bool = False
    ) -> str | None:
        pane = self.scripted_panes[min(self.pane_position, len(self.scripted_panes) - 1)]
        self.pane_position += 1
        return _as_captured(pane, include_styles)


def _make_scripted_agent(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    panes: list[str | None],
    agent_config: ClaudeAgentConfig | None = None,
    agent_class: type[_ScriptedPaneClaudeAgent] = _ScriptedPaneClaudeAgent,
) -> _ScriptedPaneClaudeAgent:
    host = local_provider.create_host(HostName(LOCAL_HOST_NAME))
    assert isinstance(host, Host)
    work_dir = tmp_path / f"work-{str(AgentId.generate().get_uuid())[:8]}"
    work_dir.mkdir()
    if agent_config is None:
        agent_config = ClaudeAgentConfig(check_installation=False, preserve_sessions_on_destroy=False)
    return agent_class.model_construct(
        id=AgentId.generate(),
        name=AgentName("test-agent"),
        agent_type=AgentTypeName("claude"),
        work_dir=work_dir,
        create_time=datetime.now(timezone.utc),
        host_id=host.id,
        mngr_ctx=temp_mngr_ctx,
        agent_config=agent_config,
        host=host,
        scripted_panes=panes,
    )


class _KeyRecordingClaudeAgent(_ScriptedPaneClaudeAgent):
    """Test double that records each named key pressed and advances the scripted pane one frame per key."""

    pressed_keys: list[str] = Field(default_factory=list)

    def _press_key(self, tmux_target: TmuxWindowTarget | str, key: str) -> None:
        self.pressed_keys.append(key)
        self.pane_position = min(self.pane_position + 1, len(self.scripted_panes) - 1)


def _input_box_pane(input_text: str) -> str:
    return f"● Compaction cancelled\n────────\n❯ {input_text}\n────────\n  ⏵⏵ bypass permissions on"


_EMPTY_INPUT_BOX_PANE = _input_box_pane("")

# Input rows verbatim from `capture-pane -e` captures of the claude build `CLAUDE_CODE_VERSION` names;
# the rules and footers around them are shortened.
_EMPTY_PROMPT_ROW_WITH_TRY_HINT = (
    '\x1b[39m❯\xa0\x1b[7mT\x1b[0;2mry\x1b[0m \x1b[2m"fix\x1b[0m \x1b[2mtypecheck\x1b[0m \x1b[2merrors"\x1b[0m'
)
_TYPED_PROMPT_ROW_READING_LIKE_THE_HINT = '\x1b[39m❯\xa0\x1b[7mT\x1b[0mry "how do I log an error?"'


@pytest.mark.parametrize(
    "cleared_pane",
    [_EMPTY_INPUT_BOX_PANE, build_styled_prompt_pane(_EMPTY_PROMPT_ROW_WITH_TRY_HINT)],
    ids=["bare", "hint"],
)
@pytest.mark.parametrize(
    "restored_text",
    [
        "/compact  <optional custom summarization instructions>",
        "/compact keep only the API decisions",
        "/compact",
    ],
)
def test_send_clears_restored_compact_draft_instead_of_appending(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    restored_text: str,
    cleared_pane: str,
) -> None:
    """A cancelled /compact left in the input box is cleared with Ctrl+E, Ctrl+U before pasting.

    The cleared box counts as empty whether or not Claude draws its placeholder in it.
    """
    restored_pane = _input_box_pane(restored_text)
    agent = _make_scripted_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        [restored_pane, restored_pane, cleared_pane],
        agent_class=_KeyRecordingClaudeAgent,
    )
    assert isinstance(agent, _KeyRecordingClaudeAgent)

    agent._clear_or_warn_about_preexisting_input_text(_TARGET, agent._capture_input_box_pane_content(_TARGET))

    assert agent.pressed_keys == ["C-e", "C-u"]
    assert [event_type for event_type, _ in agent.recorded_events] == ["cleared_restored_input_text"]
    assert restored_text in agent.recorded_events[0][1]


@pytest.mark.parametrize("leftover_text", ["/compactor foo", "hello", "please /compact later"])
def test_send_keeps_and_warns_about_a_draft_that_is_not_a_restored_compact(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext, leftover_text: str
) -> None:
    """Any other leftover text may be a person's draft: no keys are pressed and the append warning fires."""
    agent = _make_scripted_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        [_input_box_pane(leftover_text), _EMPTY_INPUT_BOX_PANE],
        agent_class=_KeyRecordingClaudeAgent,
    )
    assert isinstance(agent, _KeyRecordingClaudeAgent)

    agent._clear_or_warn_about_preexisting_input_text(_TARGET, agent._capture_input_box_pane_content(_TARGET))

    assert agent.pressed_keys == []
    assert [event_type for event_type, _ in agent.recorded_events] == ["preexisting_input_text"]
    assert leftover_text in agent.recorded_events[0][1]


def test_send_falls_back_to_append_warning_when_clearing_restored_compact_leaves_text(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """When the input row still holds text after the clear keys, the send warns and appends."""
    restored_text = "/compact keep only the API decisions"
    agent = _make_scripted_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        [_input_box_pane(restored_text)],
        agent_class=_KeyRecordingClaudeAgent,
    )
    assert isinstance(agent, _KeyRecordingClaudeAgent)

    agent._clear_or_warn_about_preexisting_input_text(_TARGET, agent._capture_input_box_pane_content(_TARGET))

    assert agent.pressed_keys == ["C-e", "C-u"]
    assert [event_type for event_type, _ in agent.recorded_events] == ["preexisting_input_text"]


def _screen(above: str, input_text: str) -> str:
    return f"{above}\n────────\n❯ {input_text}\n────────\n  ⏵⏵ bypass permissions on (shift+tab to cycle)"


_EARLIER_TURNS = "❯ what is 4*8\n● 32\n✻ Cogitated for 4s"
_PASTE_PLACEHOLDER = "[Pasted text #1 +20 lines]"
_HELD_DURING_HOOKS_PANE = (
    "❯ what is 4*8\n● 32\n✻ Cogitated for 4s\n❯ what is 3+3? reply with just the number\n"
    "✽ Undulating… (running SessionStart hooks… 8/9 · 1m 35s)\n────────\n❯ \n────────\n"
    "  ⏵⏵ bypass permissions on (shift+tab to cycle)"
)
_UNCONFIRMED_MESSAGE = "what is 3+3? reply with just the number"
_PRE_SEND_PANE = _screen(_EARLIER_TURNS, "")
# Whether the screen probe may confirm a turn shown above each agent list screen: only in the main conversation.
_AGENT_LIST_SCREENS_AND_WHETHER_THE_SCREEN_PROBE_CONFIRMS = (
    ("main_view", True),
    ("main_view_cursor_on_subagent", True),
    ("subagent_view", False),
    ("subagent_view_cursor_on_main", False),
    ("subagent_view_cursor_on_subagent", False),
)
_AGENT_LIST_SCREEN_PROBE_PARAMS = [
    pytest.param(
        read_agent_list_capture(screen_name, platform),
        show_message_as_a_turn_above_the_input_box(
            read_agent_list_capture(screen_name, platform), _UNCONFIRMED_MESSAGE
        ),
        is_taken,
        id=f"agent-list-{screen_name}-{platform.value.lower()}",
    )
    for platform in CapturedPanePlatform
    for screen_name, is_taken in _AGENT_LIST_SCREENS_AND_WHETHER_THE_SCREEN_PROBE_CONFIRMS
]


@pytest.mark.parametrize(
    ("pre_send_pane", "panes", "expected_reading", "expected_keys"),
    [
        pytest.param(
            _PRE_SEND_PANE, [_HELD_DURING_HOOKS_PANE], UnconfirmedSubmissionReading.TAKEN, [], id="held-during-hooks"
        ),
        pytest.param(
            None,
            [_HELD_DURING_HOOKS_PANE],
            UnconfirmedSubmissionReading.UNKNOWN,
            [],
            id="held-but-nothing-to-compare-against",
        ),
        pytest.param(
            _screen(f"{_EARLIER_TURNS}\n❯ what", ""),
            [_screen(f"{_EARLIER_TURNS}\n❯ what", "")],
            UnconfirmedSubmissionReading.UNKNOWN,
            [],
            id="only-an-earlier-turn-that-begins-it",
        ),
        pytest.param(
            _screen(f"{_EARLIER_TURNS}\n❯ {_UNCONFIRMED_MESSAGE}", ""),
            [_screen(f"{_EARLIER_TURNS}\n❯ {_UNCONFIRMED_MESSAGE}", "")],
            UnconfirmedSubmissionReading.UNKNOWN,
            [],
            id="only-an-earlier-copy",
        ),
        pytest.param(
            _PRE_SEND_PANE,
            [_input_box_pane(_UNCONFIRMED_MESSAGE), _input_box_pane(_UNCONFIRMED_MESSAGE), _EMPTY_INPUT_BOX_PANE],
            UnconfirmedSubmissionReading.NOT_TAKEN,
            ["C-e", "C-u"],
            id="still-in-the-box-is-cleared",
        ),
        pytest.param(
            None,
            [_input_box_pane(_UNCONFIRMED_MESSAGE)],
            UnconfirmedSubmissionReading.UNKNOWN,
            [],
            id="in-the-box-but-no-capture-to-tell-a-draft-by",
        ),
        pytest.param(
            "Resuming the conversation…",
            [_input_box_pane(_UNCONFIRMED_MESSAGE)],
            UnconfirmedSubmissionReading.UNKNOWN,
            [],
            id="in-the-box-but-no-input-box-before-the-send",
        ),
        pytest.param(
            _PRE_SEND_PANE,
            [
                _input_box_pane(_PASTE_PLACEHOLDER),
                _input_box_pane(_PASTE_PLACEHOLDER),
                _EMPTY_INPUT_BOX_PANE,
            ],
            UnconfirmedSubmissionReading.NOT_TAKEN,
            ["C-e", "C-u"],
            id="a-paste-still-in-the-box",
        ),
        pytest.param(
            _input_box_pane("/compact"),
            [_input_box_pane(_UNCONFIRMED_MESSAGE), _input_box_pane(_UNCONFIRMED_MESSAGE), _EMPTY_INPUT_BOX_PANE],
            UnconfirmedSubmissionReading.NOT_TAKEN,
            ["C-e", "C-u"],
            id="still-in-the-box-after-a-restored-compact-the-send-cleared",
        ),
        pytest.param(
            _PRE_SEND_PANE,
            [_input_box_pane("a draft of my own")],
            UnconfirmedSubmissionReading.UNKNOWN,
            [],
            id="someone-elses-draft",
        ),
        pytest.param(
            _input_box_pane(_PASTE_PLACEHOLDER),
            [_input_box_pane(f"{_PASTE_PLACEHOLDER}{_UNCONFIRMED_MESSAGE}")],
            UnconfirmedSubmissionReading.UNKNOWN,
            [],
            id="appended-to-a-pasted-draft",
        ),
        pytest.param(
            _PRE_SEND_PANE,
            [_input_box_pane("just the number")],
            UnconfirmedSubmissionReading.UNKNOWN,
            [],
            id="a-draft-of-words-from-inside-the-message",
        ),
        pytest.param(
            _PRE_SEND_PANE,
            [_input_box_pane(_UNCONFIRMED_MESSAGE)],
            UnconfirmedSubmissionReading.UNKNOWN,
            ["C-e", "C-u"],
            id="a-box-that-will-not-clear",
        ),
        pytest.param(
            _PRE_SEND_PANE,
            [_EMPTY_INPUT_BOX_PANE],
            UnconfirmedSubmissionReading.UNKNOWN,
            [],
            id="empty-with-no-sign-of-it",
        ),
        pytest.param(
            _PRE_SEND_PANE,
            ["Do you trust the files in this folder?\n❯ 1. Yes"],
            UnconfirmedSubmissionReading.UNKNOWN,
            [],
            id="a-dialog",
        ),
        *(
            pytest.param(
                get_pane_text_without_input_row_hints(read_agent_list_capture("subagent_view", platform, ".ansi")),
                [
                    show_message_as_a_turn_above_the_input_box(
                        read_agent_list_capture("subagent_view", platform, ".ansi"), _UNCONFIRMED_MESSAGE
                    )
                ],
                UnconfirmedSubmissionReading.UNKNOWN,
                [],
                id=f"taken-by-a-subagent-conversation-on-screen-{platform.value.lower()}",
            )
            for platform in CapturedPanePlatform
        ),
    ],
)
def test_an_unconfirmed_send_is_read_off_the_input_box(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    pre_send_pane: str | None,
    panes: list[str | None],
    expected_reading: UnconfirmedSubmissionReading,
    expected_keys: list[str],
) -> None:
    agent = _make_scripted_agent(local_provider, tmp_path, temp_mngr_ctx, panes, agent_class=_KeyRecordingClaudeAgent)
    assert isinstance(agent, _KeyRecordingClaudeAgent)

    assert agent._read_unconfirmed_submission(_TARGET, _UNCONFIRMED_MESSAGE, pre_send_pane) is expected_reading
    assert agent.pressed_keys == expected_keys


@pytest.mark.parametrize(
    ("before", "after", "is_taken"),
    [
        pytest.param(
            _screen(_EARLIER_TURNS, _UNCONFIRMED_MESSAGE), _HELD_DURING_HOOKS_PANE, True, id="held-during-hooks"
        ),
        pytest.param(
            _screen(_EARLIER_TURNS, _UNCONFIRMED_MESSAGE),
            _screen(_EARLIER_TURNS, _UNCONFIRMED_MESSAGE),
            False,
            id="still-in-the-box",
        ),
        pytest.param(
            _screen(_EARLIER_TURNS, _UNCONFIRMED_MESSAGE),
            _screen(f"{_EARLIER_TURNS}\n❯ {_UNCONFIRMED_MESSAGE}", _UNCONFIRMED_MESSAGE),
            False,
            id="shown-but-back-in-the-box",
        ),
        pytest.param(
            _screen(f"{_EARLIER_TURNS}\n❯ {_UNCONFIRMED_MESSAGE}", _UNCONFIRMED_MESSAGE),
            _screen(f"{_EARLIER_TURNS}\n❯ {_UNCONFIRMED_MESSAGE}", ""),
            False,
            id="only-an-earlier-copy",
        ),
        pytest.param(
            _screen(_EARLIER_TURNS, _UNCONFIRMED_MESSAGE),
            "Do you want to proceed?\n❯ 1. Yes\n  2. No",
            False,
            id="a-dialog",
        ),
        pytest.param(
            _screen(_EARLIER_TURNS, _PASTE_PLACEHOLDER),
            _screen(f"{_EARLIER_TURNS}\n❯ {_PASTE_PLACEHOLDER}", ""),
            True,
            id="a-paste",
        ),
        *_AGENT_LIST_SCREEN_PROBE_PARAMS,
        pytest.param(
            "Resuming the conversation…",
            _screen(f"{_EARLIER_TURNS}\n❯ {_UNCONFIRMED_MESSAGE}", ""),
            False,
            id="no-baseline-to-compare-against",
        ),
    ],
)
def test_the_screen_probe_confirms_a_message_claude_shows_taken_and_marks_the_agent_active(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    before: str,
    after: str,
    is_taken: bool,
) -> None:
    agent = _make_scripted_agent(local_provider, tmp_path, temp_mngr_ctx, [before])
    agent._get_agent_dir().mkdir(parents=True)
    probe = agent._build_screen_submission_probe(_UNCONFIRMED_MESSAGE)
    assert probe is not None
    target = f"{PANE_TARGET_SHELL_VARIABLE}=%1"

    base = run_bash_against_stand_in_pane(f"{target}; {probe.baseline_command}", before).stdout.strip()
    current = run_bash_against_stand_in_pane(f"{target}; base={base}; {probe.poll_command}", after).stdout.strip()

    assert (current != "" and current != base) is is_taken
    assert (agent._get_agent_dir() / "active").exists() is is_taken


def test_a_message_with_no_ascii_letters_or_digits_gets_no_screen_probe(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    agent, _ = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    probes = agent._build_submission_evidence_probes("日本語のメッセージ", SubmissionConfirmationPolicy.STRICT)
    assert [probe.name for probe in probes] == ["any-record-native-transcript", "any-record-raw-transcript"]


@pytest.mark.parametrize(
    ("styled_input_row", "expected_event_types"),
    [(_EMPTY_PROMPT_ROW_WITH_TRY_HINT, []), (_TYPED_PROMPT_ROW_READING_LIKE_THE_HINT, ["preexisting_input_text"])],
    ids=["hint", "typed"],
)
def test_send_tells_the_input_box_hint_from_typed_text_by_its_styling(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    styled_input_row: str,
    expected_event_types: list[str],
) -> None:
    """Both rows read ``❯ Try "..."`` as plain text; only the hint's is dim."""
    agent = _make_scripted_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        [build_styled_prompt_pane(styled_input_row)],
        agent_class=_KeyRecordingClaudeAgent,
    )
    assert isinstance(agent, _KeyRecordingClaudeAgent)

    agent._clear_or_warn_about_preexisting_input_text(_TARGET, agent._capture_input_box_pane_content(_TARGET))

    assert agent.pressed_keys == []
    assert [event_type for event_type, _ in agent.recorded_events] == expected_event_types


@pytest.mark.parametrize(
    ("styled_input_row", "expected_pressed_keys", "expected_event_types"),
    [
        (STYLED_EMPTY_SHELL_ROW_WITH_TRY_HINT, ["BSpace"], ["exited_shell_mode"]),
        (STYLED_TYPED_SHELL_ROW_READING_LIKE_THE_HINT, [], []),
    ],
    ids=["stranded", "typed"],
)
def test_exit_empty_shell_mode_tells_the_hint_from_a_typed_command(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    styled_input_row: str,
    expected_pressed_keys: list[str],
    expected_event_types: list[str],
) -> None:
    """Both rows read ``! Try "..."`` as plain text; only the strand's is the dim hint."""
    agent = _make_scripted_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        [build_styled_shell_mode_pane(styled_input_row), _NORMAL_READY_PANE],
        agent_class=_KeyRecordingClaudeAgent,
    )
    assert isinstance(agent, _KeyRecordingClaudeAgent)

    agent._exit_empty_shell_mode(_TARGET)

    assert agent.pressed_keys == expected_pressed_keys
    assert [event_type for event_type, _ in agent.recorded_events] == expected_event_types


def test_send_preflight_sees_the_bare_bang_strand_behind_the_hint(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    agent = _make_scripted_agent(
        local_provider, tmp_path, temp_mngr_ctx, [build_styled_shell_mode_pane(STYLED_EMPTY_SHELL_ROW_WITH_TRY_HINT)]
    )

    assert isinstance(classify(agent._dialog_pane(_TARGET).capture()), EmptyShellMode)


def test_startup_dialog_report_sees_the_bare_bang_strand_behind_the_hint(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    agent = _make_scripted_agent(
        local_provider, tmp_path, temp_mngr_ctx, [build_styled_shell_mode_pane(STYLED_EMPTY_SHELL_ROW_WITH_TRY_HINT)]
    )
    agent.session_started_ready_at_position = 1

    with pytest.raises(DialogDetectedError) as exc_info:
        agent.wait_for_ready_signal(is_readiness_awaited=False, start_action=lambda: None, timeout=0.1)

    assert exc_info.value.dialog_description == EmptyShellMode().get_nickname()
    assert exc_info.value.reason == "Claude stopped on a dialog (Empty shell mode) while starting."


def test_startup_bypass_permissions_warning_reports_how_to_accept_it_before_retrying(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    agent = _make_scripted_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        [BYPASS_PERMISSIONS_WARNING_PANE],
        agent_class=_KeyRecordingClaudeAgent,
    )
    assert isinstance(agent, _KeyRecordingClaudeAgent)
    agent.session_started_ready_at_position = 1

    with pytest.raises(DialogDetectedError) as exc_info:
        agent.wait_for_ready_signal(is_readiness_awaited=False, start_action=lambda: None, timeout=0.1)

    assert exc_info.value.reason == BypassPermissionsWarning().get_startup_message()
    assert exc_info.value.kind == SendFailureKind.INPUT_BLOCKED
    assert agent.pressed_keys == []
    assert agent.enter_press_count == 0


def test_wait_for_ready_after_restart_reports_a_dialog_holding_the_pane_without_pressing_a_key(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    agent = _make_scripted_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        [BYPASS_PERMISSIONS_WARNING_PANE],
        agent_class=_KeyRecordingClaudeAgent,
    )
    assert isinstance(agent, _KeyRecordingClaudeAgent)
    agent.session_started_ready_at_position = 1

    with pytest.raises(DialogDetectedError) as exc_info:
        agent.wait_for_ready_after_restart(timeout=0.1)

    assert exc_info.value.reason == BypassPermissionsWarning().get_startup_message()
    assert agent.pressed_keys == []
    assert agent.enter_press_count == 0


def test_wait_for_ready_after_restart_returns_on_the_marker_get_ready_signal_paths_names(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    agent, _ = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    ready_signal_path, main_pid_claim_path = agent.get_ready_signal_paths()
    marker_path = agent._get_agent_dir() / ready_signal_path
    marker_path.parent.mkdir(parents=True, exist_ok=True)
    marker_path.touch()

    agent.wait_for_ready_after_restart(timeout=0.1)

    assert (ready_signal_path, main_pid_claim_path) == (Path("session_started"), Path("claude_main_pid"))


def test_send_preflight_refuses_the_bypass_permissions_warning_without_a_keypress(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """Escape on the warning exits Claude, so even the most permissive dialog setting presses nothing."""
    config = ClaudeAgentConfig(
        check_installation=False,
        preserve_sessions_on_destroy=False,
        sensibly_deal_with_dialogs=("ALL_KNOWN_AND_UNKNOWN_DIALOGS",),
    )
    agent = _make_scripted_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        [BYPASS_PERMISSIONS_WARNING_PANE],
        config,
        agent_class=_KeyRecordingClaudeAgent,
    )
    assert isinstance(agent, _KeyRecordingClaudeAgent)

    with pytest.raises(DialogDetectedError) as exc_info:
        agent._preflight_send_message(_TARGET)

    assert exc_info.value.reason == BypassPermissionsWarning().get_message()
    assert exc_info.value.kind == SendFailureKind.INPUT_BLOCKED
    assert agent.pressed_keys == []
    assert agent.enter_press_count == 0


def test_send_preflight_escapes_a_benign_dialog_through_the_agents_named_key_seam(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """A dialog keypress the preflight makes is one a key-recording agent sees."""
    agent = _make_scripted_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        [_MODEL_PICKER_PANE, _NORMAL_READY_PANE],
        agent_class=_KeyRecordingClaudeAgent,
    )
    assert isinstance(agent, _KeyRecordingClaudeAgent)

    agent._preflight_send_message(_TARGET)

    assert agent.pressed_keys == ["Escape"]


def test_post_submit_dialog_observe_seconds_defaults_to_module_constant() -> None:
    """The observe window defaults to the shared module constant when unset."""
    config = ClaudeAgentConfig()
    assert config.post_submit_dialog_observe_seconds == POST_SUBMIT_DIALOG_OBSERVE_SECONDS


def test_post_submit_dialog_observe_seconds_rejects_non_positive() -> None:
    """A non-positive observe window is rejected at config validation time."""
    with pytest.raises(ValidationError):
        ClaudeAgentConfig(post_submit_dialog_observe_seconds=0)


def test_dialog_observe_window_uses_configured_value(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """The observe window fed to the dialog polls comes from the per-agent config, not the constant."""
    config = ClaudeAgentConfig(
        check_installation=False, preserve_sessions_on_destroy=False, post_submit_dialog_observe_seconds=0.25
    )
    agent = _make_scripted_agent(local_provider, tmp_path, temp_mngr_ctx, [_CLEARED_PANE], config)
    assert agent._dialog_observe_window_seconds() == 0.25


def test_preflight_permissions_marker_is_hard_raise_even_with_wildcard(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """The permissions_waiting marker is always a hard raise -- never auto-accepted by the depth knob."""
    config = ClaudeAgentConfig(
        check_installation=False,
        preserve_sessions_on_destroy=False,
        sensibly_deal_with_dialogs=("ALL_KNOWN_DIALOGS",),
    )
    agent = _make_scripted_agent(local_provider, tmp_path, temp_mngr_ctx, [_CLEARED_PANE], config)
    agent_dir = agent._get_agent_dir()
    agent_dir.mkdir(parents=True, exist_ok=True)
    (agent_dir / "permissions_waiting").write_text("")
    with pytest.raises(DialogDetectedError):
        agent._preflight_send_message(_TARGET)
    assert agent.enter_press_count == 0


@pytest.mark.witnesses(
    "message-delivery.pending-shell-command-blocks",
    partial="drives the send preflight directly; does not also assert delivery resumes once the command is resolved",
)
def test_preflight_refuses_a_pending_shell_command(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """A human's unsubmitted `!<command>` is refused at the send preflight with an actionable error.

    Witnesses message-delivery.pending-shell-command-blocks: delivery is blocked by design and
    surfaced immediately -- the send raises rather than proceeding into the readiness timeout it
    would otherwise hit while shell mode takes the input box away. The recovery wording comes
    from the dialog itself, so there is one error type for "something is holding the input".
    """
    agent = _make_scripted_agent(local_provider, tmp_path, temp_mngr_ctx, [_COMMAND_SHELL_MODE_PANE])
    with pytest.raises(DialogDetectedError) as exc_info:
        agent._preflight_send_message(_TARGET)
    message = str(exc_info.value)
    # The actionable error the feature promises, and the same recovery PR #397 gave: what state
    # the agent is in and which keys resolve it. The 'mngr connect' clause #397 also carried is
    # deliberately gone -- it named a CLI command inside a string a graphical client renders in a
    # modal next to a terminal tab, and the sentence before it already says to use the terminal.
    assert "shell mode" in message and "Enter" in message and "Escape" in message
    assert "mngr connect" not in message

    # A bare-`!` empty strand is NOT refused: mngr's own send is the only thing that can
    # produce it, so preflight backspaces out of it and carries on. It classifies as the
    # self-clearing kind rather than the blocking one; the keypress itself is covered in
    # dialogs_test.py, which does not need a live pane.
    assert isinstance(classify(_EMPTY_SHELL_MODE_PANE), EmptyShellMode)
    assert isinstance(classify(_COMMAND_SHELL_MODE_PANE), PendingShellCommand)


class _BlockedAfterDeliveryClaudeAgent(ClaudeAgent):
    """Test double whose send_message reports the message was delivered but a dialog now blocks."""

    def get_lifecycle_state(self) -> AgentLifecycleState:
        return AgentLifecycleState.RUNNING

    def send_message(self, message: str) -> None:
        raise MessageDeliveredButBlockedError(str(self.name), "a dialog is blocking after delivery")


def test_send_message_routes_delivered_but_blocked_to_blocked_agents(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """A delivered-but-blocked send is recorded in blocked_agents, not failed_agents."""
    host = local_provider.create_host(HostName(LOCAL_HOST_NAME))
    assert isinstance(host, Host)
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    agent = _BlockedAfterDeliveryClaudeAgent.model_construct(
        id=AgentId.generate(),
        name=AgentName("test-agent"),
        agent_type=AgentTypeName("claude"),
        work_dir=work_dir,
        create_time=datetime.now(timezone.utc),
        host_id=host.id,
        mngr_ctx=temp_mngr_ctx,
        agent_config=ClaudeAgentConfig(check_installation=False, preserve_sessions_on_destroy=False),
        host=host,
    )
    result = MessageResult()
    _send_message_to_agent(
        agent=agent,
        host=host,
        message_content="/model fable",
        deliver=_deliver_text,
        result=result,
        result_lock=Lock(),
        error_behavior=ErrorBehavior.CONTINUE,
        is_start_desired=False,
        on_success=None,
        on_error=None,
    )
    assert [name for name, _error in result.blocked_agents] == ["test-agent"]
    assert result.failed_agents == []
    assert result.successful_agents == []


def _make_hooks_test_agent(
    host: OnlineHostInterface, temp_mngr_ctx: MngrContext, work_dir: Path, agent_config: ClaudeAgentConfig
) -> ClaudeAgent:
    """Build a minimal ClaudeAgent for exercising _configure_agent_hooks."""
    return ClaudeAgent.model_construct(
        id=AgentId.generate(),
        name=AgentName("test-agent"),
        agent_type=AgentTypeName("claude"),
        work_dir=work_dir,
        create_time=datetime.now(timezone.utc),
        host_id=host.id,
        mngr_ctx=temp_mngr_ctx,
        agent_config=agent_config,
        host=host,
    )


def test_configure_agent_hooks_writes_managed_file_not_settings_local(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """Hooks go to the per-agent managed file, never the project settings.local.json.

    The managed file is loaded via ``claude --settings`` and is private to the
    agent, so mngr no longer needs settings.local.json to be gitignored: even a
    plain (un-gitignored) git repo is left untouched.
    """
    host = local_provider.create_host(HostName(LOCAL_HOST_NAME))
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    # Init git but do NOT add a .gitignore entry.
    init_git_repo(work_dir, initial_commit=False)

    agent = _make_hooks_test_agent(
        host, temp_mngr_ctx, work_dir, ClaudeAgentConfig(check_installation=False, use_env_config_dir=True)
    )

    agent._configure_agent_hooks(host)

    # The managed settings file holds the hooks.
    managed_path = get_managed_settings_path(agent._get_agent_dir())
    assert managed_path.exists()
    settings = json.loads(managed_path.read_text())
    assert "SessionStart" in settings["hooks"]

    # The project settings.local.json is never written.
    assert not (work_dir / ".claude" / "settings.local.json").exists()


def test_configure_agent_hooks_works_without_a_git_repo(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """_configure_agent_hooks works in a plain (non-git) work_dir."""
    host = local_provider.create_host(HostName(LOCAL_HOST_NAME))
    work_dir = tmp_path / "work"
    work_dir.mkdir()

    agent = _make_hooks_test_agent(
        host, temp_mngr_ctx, work_dir, ClaudeAgentConfig(check_installation=False, use_env_config_dir=True)
    )

    agent._configure_agent_hooks(host)

    managed_path = get_managed_settings_path(agent._get_agent_dir())
    assert managed_path.exists()
    settings = json.loads(managed_path.read_text())
    assert "hooks" in settings
    assert "SessionStart" in settings["hooks"]


def test_configure_agent_hooks_creates_managed_settings_file(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """_configure_agent_hooks should create the managed settings file with the readiness hooks."""
    host = local_provider.create_host(HostName(LOCAL_HOST_NAME))
    work_dir = tmp_path / "work"
    work_dir.mkdir()

    agent = _make_hooks_test_agent(
        host, temp_mngr_ctx, work_dir, ClaudeAgentConfig(check_installation=False, use_env_config_dir=True)
    )

    agent._configure_agent_hooks(host)

    managed_path = get_managed_settings_path(agent._get_agent_dir())
    assert managed_path.exists()
    settings = json.loads(managed_path.read_text())
    assert "hooks" in settings
    assert "SessionStart" in settings["hooks"]
    assert "UserPromptSubmit" in settings["hooks"]
    assert "Notification" in settings["hooks"]


def test_configure_agent_hooks_applies_settings_overrides_in_managed_file(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """In use_env_config_dir mode the settings_overrides patch is folded into the managed
    --settings file alongside mngr's hooks (resolved against the hooks base, markers gone)."""
    host = local_provider.create_host(HostName(LOCAL_HOST_NAME))
    work_dir = tmp_path / "work"
    work_dir.mkdir()

    agent = _make_hooks_test_agent(
        host,
        temp_mngr_ctx,
        work_dir,
        ClaudeAgentConfig(
            check_installation=False,
            use_env_config_dir=True,
            settings_overrides={"model": "opus[1m]", "permissions__extend": {"allow__extend": ["Bash(npm *)"]}},
        ),
    )

    agent._configure_agent_hooks(host)

    content = get_managed_settings_path(agent._get_agent_dir()).read_text()
    settings = json.loads(content)
    assert settings["model"] == "opus[1m]"
    assert settings["permissions"]["allow"] == ["Bash(npm *)"]
    assert "SessionStart" in settings["hooks"]
    assert "__extend" not in content


_AGENT_DATA_PATH = Path("data.json")
_MANAGED_SETTINGS_PATH = get_agent_hook_settings_path(Path(), use_env_config_dir=True)
_CONFIG_DIR_SETTINGS_PATH = get_agent_hook_settings_path(Path(), use_env_config_dir=False)
_COMMON_TRANSCRIPT_SCRIPT_NAMES = ("common_transcript.sh", "common_transcript_convert.py")
_OPTIONAL_SCRIPT_NAMES = (*_COMMON_TRANSCRIPT_SCRIPT_NAMES, "stream_snapshot.py")
_STALE_MNGR_HOOK_GROUP = {"hooks": [{"type": "command", "command": SESSION_GUARD + "echo stale-mngr-hook-27465"}]}
_USER_HOOK_GROUP = {"hooks": [{"type": "command", "command": "echo user-hook-27465"}]}
_ONLY_A_STATUS_LINE_SETTINGS = {"statusLine": {"type": "command", "command": "echo status-line-27465"}}
_COMMAND_LOADING_THE_MANAGED_FILE = f"claude {MANAGED_SETTINGS_LAUNCH_ARG}"
_COMMAND_NOT_LOADING_THE_MANAGED_FILE = "claude"


def _make_upgrade_inputs(
    agent: ClaudeAgent,
    stored_command: str,
    settings_text_by_path: Mapping[Path, str],
    script_names_agent_has: tuple[str, ...],
) -> dict[Path, str | None]:
    """The content of each path the agent's upgrade reads, None for the ones the agent does not have."""
    content_by_path: dict[Path, str] = {
        _AGENT_DATA_PATH: json.dumps({"command": stored_command}),
        **settings_text_by_path,
        **{Path("commands") / name: "echo script-the-agent-has-27465\n" for name in script_names_agent_has},
    }
    return {path: content_by_path.get(path) for path in agent.get_upgrade_input_paths()}


def test_get_upgrade_input_paths_names_the_record_both_settings_files_and_the_optional_scripts(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    agent, _ = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)

    assert agent.get_upgrade_input_paths() == (
        _AGENT_DATA_PATH,
        _MANAGED_SETTINGS_PATH,
        _CONFIG_DIR_SETTINGS_PATH,
        *(Path("commands") / name for name in _OPTIONAL_SCRIPT_NAMES),
    )


_NO_OWN_HOOKS_FILE_DETAIL = "created before mngr kept its hooks in a file of its own; first remove the hooks mngr left in .claude/settings.local.json in its work dir"


@pytest.mark.parametrize("isolate_local_config_dir", [False, True])
def test_get_upgrade_unsupported_detail_is_none_when_the_stored_command_loads_the_managed_settings_file(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    isolate_local_config_dir: bool,
) -> None:
    agent, host = make_claude_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        agent_config=ClaudeAgentConfig(check_installation=False, isolate_local_config_dir=isolate_local_config_dir),
    )
    stored_command = str(agent.assemble_command(host, (), None))

    assert agent.get_upgrade_unsupported_detail(_make_upgrade_inputs(agent, stored_command, {}, ())) is None


@pytest.mark.parametrize(
    ("managed_settings", "config_dir_settings"),
    [
        pytest.param(
            {"hooks": {"Stop": [_STALE_MNGR_HOOK_GROUP]}},
            {"hooks": {"Stop": [_USER_HOOK_GROUP]}},
            id="mngr_hook_in_the_managed_file",
        ),
        pytest.param(
            _ONLY_A_STATUS_LINE_SETTINGS,
            {"hooks": {"Stop": [_USER_HOOK_GROUP, _STALE_MNGR_HOOK_GROUP]}},
            id="mngr_hook_in_the_own_config_dir_only",
        ),
        pytest.param(
            _ONLY_A_STATUS_LINE_SETTINGS, {"hooks": {"Stop": [_USER_HOOK_GROUP]}}, id="mngr_hook_in_neither_file"
        ),
    ],
)
def test_get_upgrade_unsupported_detail_is_none_for_a_stored_command_loading_the_managed_file_wherever_mngrs_hooks_are(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    managed_settings: dict[str, Any],
    config_dir_settings: dict[str, Any],
) -> None:
    agent, _ = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    inputs = _make_upgrade_inputs(
        agent,
        _COMMAND_LOADING_THE_MANAGED_FILE,
        {
            _MANAGED_SETTINGS_PATH: json.dumps(managed_settings),
            _CONFIG_DIR_SETTINGS_PATH: json.dumps(config_dir_settings),
        },
        (),
    )

    assert agent.get_upgrade_unsupported_detail(inputs) is None


@pytest.mark.parametrize(
    ("config_dir_settings_text", "expected_detail"),
    [
        pytest.param(None, _NO_OWN_HOOKS_FILE_DETAIL, id="missing"),
        pytest.param("{}", _NO_OWN_HOOKS_FILE_DETAIL, id="no_hooks"),
        pytest.param(
            json.dumps({"hooks": {"Stop": [_USER_HOOK_GROUP]}}), _NO_OWN_HOOKS_FILE_DETAIL, id="only_a_user_hook"
        ),
        pytest.param(
            json.dumps({"hooks": {"Stop": [_USER_HOOK_GROUP, _STALE_MNGR_HOOK_GROUP]}}), None, id="a_stale_mngr_hook"
        ),
        pytest.param(json.dumps(build_permission_auto_allow_hooks_config()), None, id="only_the_auto_allow_hook"),
    ],
)
def test_get_upgrade_unsupported_detail_for_a_stored_command_not_loading_the_managed_file_needs_a_mngr_hook_in_the_agents_own_config_dir(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    config_dir_settings_text: str | None,
    expected_detail: str | None,
) -> None:
    agent, _ = make_claude_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        agent_config=ClaudeAgentConfig(check_installation=False, isolate_local_config_dir=True),
    )
    settings_text_by_path = (
        {} if config_dir_settings_text is None else {_CONFIG_DIR_SETTINGS_PATH: config_dir_settings_text}
    )
    inputs = _make_upgrade_inputs(agent, _COMMAND_NOT_LOADING_THE_MANAGED_FILE, settings_text_by_path, ())

    assert agent.get_upgrade_unsupported_detail(inputs) == expected_detail


@pytest.mark.parametrize(
    ("config_dir_settings_text", "expected_problem"),
    [
        pytest.param(
            "{not json",
            "is not valid JSON: Expecting property name enclosed in double quotes: line 1 column 2 (char 1)",
            id="not_json",
        ),
        pytest.param("[]", "does not hold a JSON object", id="not_an_object"),
        pytest.param(
            json.dumps({"hooks": {"Stop": {"hooks": [_STALE_MNGR_HOOK_GROUP]}}}),
            "has a `hooks` value that does not map each event to a list of hook groups",
            id="malformed_hooks",
        ),
    ],
)
@pytest.mark.parametrize(
    "stored_command",
    [
        pytest.param(_COMMAND_LOADING_THE_MANAGED_FILE, id="command_loading_the_managed_file"),
        pytest.param(_COMMAND_NOT_LOADING_THE_MANAGED_FILE, id="command_not_loading_the_managed_file"),
    ],
)
def test_get_upgrade_unsupported_detail_refuses_malformed_settings_in_an_agents_own_config_dir(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    stored_command: str,
    config_dir_settings_text: str,
    expected_problem: str,
) -> None:
    agent, _ = make_claude_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        agent_config=ClaudeAgentConfig(check_installation=False, isolate_local_config_dir=True),
    )
    inputs = _make_upgrade_inputs(agent, stored_command, {_CONFIG_DIR_SETTINGS_PATH: config_dir_settings_text}, ())

    with pytest.raises(InvalidUpgradeInputError) as exc_info:
        agent.get_upgrade_unsupported_detail(inputs)

    assert str(exc_info.value) == f"{_CONFIG_DIR_SETTINGS_PATH} {expected_problem}"


def test_get_upgrade_unsupported_detail_refuses_a_managed_settings_file_that_is_not_json(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    agent, _ = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    inputs = _make_upgrade_inputs(agent, _COMMAND_LOADING_THE_MANAGED_FILE, {_MANAGED_SETTINGS_PATH: "{not json"}, ())

    with pytest.raises(InvalidUpgradeInputError, match=f"{_MANAGED_SETTINGS_PATH} is not valid JSON"):
        agent.get_upgrade_unsupported_detail(inputs)


def test_build_upgraded_files_refuses_a_managed_settings_file_that_is_not_json(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    agent, _ = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    inputs = _make_upgrade_inputs(agent, _COMMAND_LOADING_THE_MANAGED_FILE, {_MANAGED_SETTINGS_PATH: "{not json"}, ())

    with pytest.raises(InvalidUpgradeInputError, match=f"{_MANAGED_SETTINGS_PATH} is not valid JSON"):
        agent.build_upgraded_files(inputs)


def test_build_upgraded_files_leaves_out_a_settings_file_whose_hooks_already_match(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    agent, host = make_claude_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        agent_config=ClaudeAgentConfig(check_installation=False, isolate_local_config_dir=False),
    )
    agent._configure_agent_hooks(host)
    managed_settings_text = get_managed_settings_path(agent._get_agent_dir()).read_text()
    inputs = _make_upgrade_inputs(
        agent, str(agent.assemble_command(host, (), None)), {_MANAGED_SETTINGS_PATH: managed_settings_text}, ()
    )

    upgraded_files = agent.build_upgraded_files(inputs)

    assert {path.parent for path in upgraded_files} == {Path("commands")}
    assert upgraded_files[Path("commands/wait_for_stop_hook.sh")].mode == "0755"
    assert Path("commands/mngr_background_task_lib.sh") in upgraded_files


@pytest.mark.parametrize(
    ("stored_command", "settings_path", "other_settings_path", "other_settings"),
    [
        pytest.param(
            _COMMAND_LOADING_THE_MANAGED_FILE,
            _MANAGED_SETTINGS_PATH,
            _CONFIG_DIR_SETTINGS_PATH,
            {"hooks": {"Stop": [_STALE_MNGR_HOOK_GROUP]}},
            id="managed",
        ),
        pytest.param(
            _COMMAND_NOT_LOADING_THE_MANAGED_FILE,
            _CONFIG_DIR_SETTINGS_PATH,
            _MANAGED_SETTINGS_PATH,
            {"hooks": {"Stop": [_STALE_MNGR_HOOK_GROUP]}},
            id="own_config_dir",
        ),
        pytest.param(
            _COMMAND_LOADING_THE_MANAGED_FILE,
            _CONFIG_DIR_SETTINGS_PATH,
            _MANAGED_SETTINGS_PATH,
            _ONLY_A_STATUS_LINE_SETTINGS,
            id="own_config_dir_beside_a_loaded_managed_file_without_a_mngr_hook",
        ),
    ],
)
def test_build_upgraded_files_rebuilds_the_hooks_of_the_settings_file_holding_the_agents_hooks(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    stored_command: str,
    settings_path: Path,
    other_settings_path: Path,
    other_settings: dict[str, Any],
) -> None:
    agent, _ = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    stale_settings = {"model": "sonnet", "hooks": {"Stop": [_STALE_MNGR_HOOK_GROUP, _USER_HOOK_GROUP]}}
    inputs = _make_upgrade_inputs(
        agent,
        stored_command,
        {settings_path: json.dumps(stale_settings), other_settings_path: json.dumps(other_settings)},
        (),
    )

    upgraded_settings_file = agent.build_upgraded_files(inputs)[settings_path]

    readiness_hooks = build_readiness_hooks_config(is_permission_auto_allow_enabled=False)["hooks"]
    assert json.loads(upgraded_settings_file.content) == {
        "model": "sonnet",
        "hooks": {
            "Stop": [*readiness_hooks["Stop"], _USER_HOOK_GROUP],
            **{event: groups for event, groups in readiness_hooks.items() if event != "Stop"},
        },
    }
    assert upgraded_settings_file.mode == "0644"
    assert other_settings_path not in agent.build_upgraded_files(inputs)


def test_build_upgraded_files_writes_mngrs_hooks_into_a_loaded_managed_settings_file_when_neither_settings_file_holds_one(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    agent, _ = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    inputs = _make_upgrade_inputs(
        agent,
        _COMMAND_LOADING_THE_MANAGED_FILE,
        {
            _MANAGED_SETTINGS_PATH: json.dumps(_ONLY_A_STATUS_LINE_SETTINGS),
            _CONFIG_DIR_SETTINGS_PATH: json.dumps({"hooks": {"Stop": [_USER_HOOK_GROUP]}}),
        },
        (),
    )

    upgraded_files = agent.build_upgraded_files(inputs)

    assert json.loads(upgraded_files[_MANAGED_SETTINGS_PATH].content) == {
        **_ONLY_A_STATUS_LINE_SETTINGS,
        "hooks": build_readiness_hooks_config(is_permission_auto_allow_enabled=False)["hooks"],
    }
    assert _CONFIG_DIR_SETTINGS_PATH not in upgraded_files


@pytest.mark.parametrize("is_enabled_by_running_config", [True, False])
@pytest.mark.parametrize(
    ("script_names_agent_has", "expected_script_names"),
    [
        pytest.param((), (), id="none"),
        pytest.param(("common_transcript.sh",), _COMMON_TRANSCRIPT_SCRIPT_NAMES, id="common_transcript_sh"),
        pytest.param(
            ("common_transcript_convert.py",), _COMMON_TRANSCRIPT_SCRIPT_NAMES, id="common_transcript_convert"
        ),
        pytest.param(("stream_snapshot.py",), ("stream_snapshot.py",), id="stream_snapshot"),
        pytest.param(_OPTIONAL_SCRIPT_NAMES, _OPTIONAL_SCRIPT_NAMES, id="all"),
    ],
)
def test_build_upgraded_files_includes_the_optional_scripts_the_agent_has_whatever_the_config_enables(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    is_enabled_by_running_config: bool,
    script_names_agent_has: tuple[str, ...],
    expected_script_names: tuple[str, ...],
) -> None:
    agent, host = make_claude_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        agent_config=ClaudeAgentConfig(
            check_installation=False,
            isolate_local_config_dir=False,
            emit_common_transcript=is_enabled_by_running_config,
            streaming_snapshot_interval_seconds=0.25 if is_enabled_by_running_config else 0.0,
        ),
    )
    inputs = _make_upgrade_inputs(agent, str(agent.assemble_command(host, (), None)), {}, script_names_agent_has)

    upgraded_files = agent.build_upgraded_files(inputs)

    assert tuple(name for name in _OPTIONAL_SCRIPT_NAMES if Path("commands") / name in upgraded_files) == (
        expected_script_names
    )
    assert Path("commands/wait_for_stop_hook.sh") in upgraded_files


def test_seed_model_state_writes_launch_selection(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """The provision-time seed puts the configured model on disk in the statusline's
    schema, so the chat model bar is populatable the moment readiness fires."""
    host = local_provider.create_host(HostName(LOCAL_HOST_NAME))
    work_dir = tmp_path / "work"
    work_dir.mkdir()

    agent = _make_hooks_test_agent(
        host,
        temp_mngr_ctx,
        work_dir,
        ClaudeAgentConfig(
            check_installation=False,
            settings_overrides={"model": "opus[1m]", "fastMode": False},
        ),
    )

    agent._seed_model_state(host)

    state = json.loads((agent._get_agent_dir() / "model_state.json").read_text())
    assert state == {"model": "opus[1m]", "effort": None, "fast": False}


def test_seed_model_state_skips_when_no_model_pinned(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    host = local_provider.create_host(HostName(LOCAL_HOST_NAME))
    work_dir = tmp_path / "work"
    work_dir.mkdir()

    agent = _make_hooks_test_agent(
        host, temp_mngr_ctx, work_dir, ClaudeAgentConfig(check_installation=False, settings_overrides={})
    )

    agent._seed_model_state(host)

    assert not (agent._get_agent_dir() / "model_state.json").exists()


def test_configure_agent_hooks_does_not_touch_existing_settings_local(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """A pre-existing project settings.local.json is left completely untouched.

    mngr owns its managed file and writes it fresh; it neither reads nor
    rewrites the user's settings.local.json (which plain claude also reads).
    """
    host = local_provider.create_host(HostName(LOCAL_HOST_NAME))
    work_dir = tmp_path / "work"
    work_dir.mkdir()

    claude_dir = work_dir / ".claude"
    claude_dir.mkdir()
    user_settings = {"model": "opus", "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": []}]}}
    settings_local = claude_dir / "settings.local.json"
    original_text = json.dumps(user_settings)
    settings_local.write_text(original_text)

    agent = _make_hooks_test_agent(
        host, temp_mngr_ctx, work_dir, ClaudeAgentConfig(check_installation=False, use_env_config_dir=True)
    )

    agent._configure_agent_hooks(host)

    # settings.local.json is byte-for-byte unchanged.
    assert settings_local.read_text() == original_text

    # The mngr hooks live in the managed file instead.
    managed_path = get_managed_settings_path(agent._get_agent_dir())
    managed = json.loads(managed_path.read_text())
    assert "SessionStart" in managed["hooks"]
    # And mngr's hooks did not leak into the user's file.
    assert "SessionStart" not in user_settings["hooks"]


def test_configure_agent_hooks_overwrites_managed_file_fresh(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """Re-running overwrites the managed file fresh -- no cross-generation accumulation.

    A stale hook left in the managed file from a prior (different) mngr version
    must not survive: mngr owns the whole file and rewrites its deterministic
    build each time.
    """
    host = local_provider.create_host(HostName(LOCAL_HOST_NAME))
    work_dir = tmp_path / "work"
    work_dir.mkdir()

    agent = _make_hooks_test_agent(
        host, temp_mngr_ctx, work_dir, ClaudeAgentConfig(check_installation=False, use_env_config_dir=True)
    )

    managed_path = get_managed_settings_path(agent._get_agent_dir())
    managed_path.parent.mkdir(parents=True, exist_ok=True)
    stale = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "mkdir -p /events/stale"}]}]}}
    managed_path.write_text(json.dumps(stale))

    agent._configure_agent_hooks(host)

    settings = json.loads(managed_path.read_text())
    stop_hooks = settings["hooks"].get("Stop", [])
    commands = [c["command"] for entry in stop_hooks for c in entry.get("hooks", [])]
    assert not any("/events/stale" in cmd for cmd in commands)


def test_configure_agent_hooks_adds_credential_sync_on_macos(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """_configure_agent_hooks should add credential sync hooks on macOS when sync_credentials_on_login is True."""
    host = local_provider.create_host(HostName(LOCAL_HOST_NAME))
    work_dir = tmp_path / "work"
    work_dir.mkdir()

    agent = _make_hooks_test_agent(
        host,
        temp_mngr_ctx,
        work_dir,
        ClaudeAgentConfig(check_installation=False, sync_credentials_on_login=True, use_env_config_dir=True),
    )

    with patch(f"{_CLAUDE_AGENT_MODULE}.is_macos", return_value=True):
        agent._configure_agent_hooks(host)

    settings = json.loads(get_managed_settings_path(agent._get_agent_dir()).read_text())

    # Should have readiness hooks
    assert "SessionStart" in settings["hooks"]

    # Should have credential sync hook under Notification with auth_success matcher
    notification_hooks = settings["hooks"]["Notification"]
    auth_hooks = [h for h in notification_hooks if h.get("matcher") == "auth_success"]
    assert len(auth_hooks) == 1
    assert "sync_keychain_credentials.py" in auth_hooks[0]["hooks"][0]["command"]


def test_configure_agent_hooks_skips_credential_sync_when_disabled(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """_configure_agent_hooks should not add credential sync hooks when sync_credentials_on_login is False."""
    host = local_provider.create_host(HostName(LOCAL_HOST_NAME))
    work_dir = tmp_path / "work"
    work_dir.mkdir()

    agent = _make_hooks_test_agent(
        host,
        temp_mngr_ctx,
        work_dir,
        ClaudeAgentConfig(check_installation=False, sync_credentials_on_login=False, use_env_config_dir=True),
    )

    with patch(f"{_CLAUDE_AGENT_MODULE}.is_macos", return_value=True):
        agent._configure_agent_hooks(host)

    settings = json.loads(get_managed_settings_path(agent._get_agent_dir()).read_text())

    # Should have readiness hooks
    assert "SessionStart" in settings["hooks"]

    # Should NOT have credential sync hook
    notification_hooks = settings["hooks"]["Notification"]
    auth_hooks = [h for h in notification_hooks if h.get("matcher") == "auth_success"]
    assert len(auth_hooks) == 0


def test_provision_local_credentials_symlink(local_provider: LocalProviderInstance, tmp_path: Path) -> None:
    """_provision_local_credentials with symlink=True should create a symlink to the source credentials."""
    host = local_provider.create_host(HostName(LOCAL_HOST_NAME))
    source_dir = tmp_path / "source_claude"
    source_dir.mkdir()
    (source_dir / ".credentials.json").write_text('{"token": "test"}')

    config_dir = tmp_path / "agent_config"
    config_dir.mkdir()

    with patch(f"{_CLAUDE_AGENT_MODULE}.get_user_claude_config_dir", return_value=source_dir):
        _provision_local_credentials(host, config_dir, symlink=True)

    dest = config_dir / ".credentials.json"
    assert dest.is_symlink()
    assert dest.resolve() == (source_dir / ".credentials.json").resolve()


def test_provision_local_credentials_copy(local_provider: LocalProviderInstance, tmp_path: Path) -> None:
    """_provision_local_credentials with symlink=False should copy the credentials file."""
    host = local_provider.create_host(HostName(LOCAL_HOST_NAME))
    source_dir = tmp_path / "source_claude"
    source_dir.mkdir()
    (source_dir / ".credentials.json").write_text('{"token": "test"}')

    config_dir = tmp_path / "agent_config"
    config_dir.mkdir()

    with patch(f"{_CLAUDE_AGENT_MODULE}.get_user_claude_config_dir", return_value=source_dir):
        _provision_local_credentials(host, config_dir, symlink=False)

    dest = config_dir / ".credentials.json"
    assert dest.exists()
    assert not dest.is_symlink()
    assert dest.read_text() == '{"token": "test"}'
    assert oct(dest.stat().st_mode & 0o777) == oct(0o600)


def test_provision_local_credentials_missing_source(local_provider: LocalProviderInstance, tmp_path: Path) -> None:
    """_provision_local_credentials should be a no-op when the source credentials file does not exist."""
    host = local_provider.create_host(HostName(LOCAL_HOST_NAME))
    source_dir = tmp_path / "source_claude"
    source_dir.mkdir()
    # Deliberately do NOT create .credentials.json

    config_dir = tmp_path / "agent_config"
    config_dir.mkdir()

    with patch(f"{_CLAUDE_AGENT_MODULE}.get_user_claude_config_dir", return_value=source_dir):
        _provision_local_credentials(host, config_dir, symlink=True)

    assert not (config_dir / ".credentials.json").exists()


def test_configure_agent_hooks_adds_permission_auto_allow_when_enabled(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """_configure_agent_hooks should add permission auto-allow hook when auto_allow_permissions is True."""
    host = local_provider.create_host(HostName(LOCAL_HOST_NAME))
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    _init_git_with_gitignore(work_dir)

    agent = _make_hooks_test_agent(
        host,
        temp_mngr_ctx,
        work_dir,
        ClaudeAgentConfig(check_installation=False, auto_allow_permissions=True, use_env_config_dir=True),
    )

    agent._configure_agent_hooks(host)

    managed_path = get_managed_settings_path(agent._get_agent_dir())
    assert managed_path.exists()
    settings = json.loads(managed_path.read_text())

    # Should have readiness hooks
    assert "SessionStart" in settings["hooks"]
    assert "UserPromptSubmit" in settings["hooks"]

    # Should have the permission auto-allow hook
    permission_hooks = settings["hooks"]["PermissionRequest"]
    auto_allow_hooks = [h for h in permission_hooks if h.get("matcher") == "*"]
    assert len(auto_allow_hooks) == 1
    inner = auto_allow_hooks[0]["hooks"][0]
    assert "allow" in inner["command"]
    assert inner["timeout"] == 5


def test_configure_agent_hooks_does_not_add_permission_auto_allow_by_default(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """_configure_agent_hooks should not add permission auto-allow hook when auto_allow_permissions is False."""
    host = local_provider.create_host(HostName(LOCAL_HOST_NAME))
    work_dir = tmp_path / "work"
    work_dir.mkdir()

    agent = _make_hooks_test_agent(
        host, temp_mngr_ctx, work_dir, ClaudeAgentConfig(check_installation=False, use_env_config_dir=True)
    )

    agent._configure_agent_hooks(host)

    settings = json.loads(get_managed_settings_path(agent._get_agent_dir()).read_text())

    # The readiness PermissionRequest hook (no matcher) should exist
    permission_hooks = settings["hooks"]["PermissionRequest"]
    # No hook with matcher="*" should exist
    auto_allow_hooks = [h for h in permission_hooks if h.get("matcher") == "*"]
    assert len(auto_allow_hooks) == 0


def test_provision_configures_readiness_hooks(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """An agent with its own config dir gets mngr's hooks in that dir's settings.json and an empty managed file."""
    # check_installation=False avoids running `claude --version` which would fail in test env
    agent, host = make_claude_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        agent_config=ClaudeAgentConfig(check_installation=False),
    )
    _init_git_with_gitignore(agent.work_dir)
    _write_all_dialogs_dismissed(agent.work_dir)

    options = CreateAgentOptions(agent_type=AgentTypeName("claude"))
    agent.provision(host=host, options=options, mngr_ctx=temp_mngr_ctx)

    # The hooks live in the per-agent config-dir settings.json.
    settings_path = agent.get_claude_config_dir() / "settings.json"
    assert settings_path.exists()
    settings = json.loads(settings_path.read_text())
    assert "hooks" in settings
    assert "SessionStart" in settings["hooks"]

    assert json.loads(get_managed_settings_path(agent._get_agent_dir()).read_text()) == {}
    assert not (agent.work_dir / ".claude" / "settings.local.json").exists()


def test_provision_empties_a_managed_settings_file_that_held_settings_for_an_agent_with_its_own_config_dir(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    agent, host = make_claude_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        agent_config=ClaudeAgentConfig(check_installation=False),
    )
    _init_git_with_gitignore(agent.work_dir)
    _write_all_dialogs_dismissed(agent.work_dir)
    managed_settings_path = get_managed_settings_path(agent._get_agent_dir())
    managed_settings_path.parent.mkdir(parents=True)
    managed_settings_path.write_text(
        json.dumps({**_ONLY_A_STATUS_LINE_SETTINGS, "hooks": {"Stop": [_STALE_MNGR_HOOK_GROUP]}})
    )

    agent.provision(host=host, options=CreateAgentOptions(agent_type=AgentTypeName("claude")), mngr_ctx=temp_mngr_ctx)

    assert json.loads(managed_settings_path.read_text()) == {}
    assert "SessionStart" in json.loads((agent.get_claude_config_dir() / "settings.json").read_text())["hooks"]


def test_provision_configures_readiness_hooks_in_env_config_dir_mode(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In use_env_config_dir mode, provision writes the managed --settings file.

    There is no per-agent config dir to bake hooks into, so the managed file is
    the only channel.
    """
    shared_dir = tmp_path / "shared"
    shared_dir.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(shared_dir))
    agent, host = make_claude_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        agent_config=ClaudeAgentConfig(check_installation=False, use_env_config_dir=True),
    )
    _init_git_with_gitignore(agent.work_dir)
    # Shared mode dismisses dialogs against the shared config; pre-dismiss them so the
    # non-interactive provision does not raise on the trust dialog.
    _write_dialogs_dismissed_at(shared_dir / ".claude.json", agent.work_dir)

    options = CreateAgentOptions(agent_type=AgentTypeName("claude"))
    agent.provision(host=host, options=options, mngr_ctx=temp_mngr_ctx)

    # The managed --settings file holds the hooks in this mode.
    managed_path = get_managed_settings_path(agent._get_agent_dir())
    assert managed_path.exists()
    settings = json.loads(managed_path.read_text())
    assert "hooks" in settings
    assert "SessionStart" in settings["hooks"]


_SETTINGS_OVERRIDES_CONFIG_PATH = ("agent_types", "claude", "settings_overrides")
_USER_STOP_HOOK_GROUP = {"hooks": [{"type": "command", "command": "echo user-stop-hook-61927"}]}


def _provision_with_settings_overrides(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    monkeypatch: pytest.MonkeyPatch,
    *,
    is_config_dir_isolated: bool,
    # In the form a user writes in their mngr config, with any `__mngr_merge` map.
    settings_overrides: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Provision a claude agent as create does; return the settings file holding its hooks, and mngr's own hooks."""
    if not is_config_dir_isolated:
        shared_dir = tmp_path / "shared"
        shared_dir.mkdir()
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(shared_dir))
    agent, host = make_claude_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        agent_config=ClaudeAgentConfig(
            check_installation=False,
            isolate_local_config_dir=is_config_dir_isolated,
            auto_dismiss_dialogs_at_startup=True,
            settings_overrides=desugar_settings_overrides(settings_overrides, _SETTINGS_OVERRIDES_CONFIG_PATH),
        ),
    )
    _init_git_with_gitignore(agent.work_dir)
    agent.provision(host=host, options=CreateAgentOptions(agent_type=AgentTypeName("claude")), mngr_ctx=temp_mngr_ctx)

    if is_config_dir_isolated:
        settings_path = agent.get_claude_config_dir() / "settings.json"
    else:
        settings_path = get_managed_settings_path(agent._get_agent_dir())
    mngr_hook_configs = build_mngr_hook_configs(agent.agent_config, is_unattended=agent.is_unattended_enabled())
    return json.loads(settings_path.read_text()), fold_hook_configs({}, mngr_hook_configs)["hooks"]


@pytest.mark.parametrize("is_config_dir_isolated", [True, False])
def test_provision_puts_mngrs_stop_group_after_the_users_when_settings_overrides_assigns_stop(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    monkeypatch: pytest.MonkeyPatch,
    is_config_dir_isolated: bool,
) -> None:
    settings, mngr_hooks = _provision_with_settings_overrides(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        monkeypatch,
        is_config_dir_isolated=is_config_dir_isolated,
        settings_overrides={
            "hooks": {"Stop": [_USER_STOP_HOOK_GROUP]},
            "__mngr_merge": {"hooks": "extend", "hooks.Stop": "assign"},
        },
    )

    assert settings["hooks"]["Stop"] == [_USER_STOP_HOOK_GROUP, *mngr_hooks["Stop"]]
    assert {**settings["hooks"], "Stop": mngr_hooks["Stop"]} == mngr_hooks


@pytest.mark.parametrize("is_config_dir_isolated", [True, False])
def test_provision_keeps_every_mngr_hook_event_when_settings_overrides_assigns_hooks(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    monkeypatch: pytest.MonkeyPatch,
    is_config_dir_isolated: bool,
) -> None:
    settings, mngr_hooks = _provision_with_settings_overrides(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        monkeypatch,
        is_config_dir_isolated=is_config_dir_isolated,
        settings_overrides={"hooks": {"Stop": [_USER_STOP_HOOK_GROUP]}, "__mngr_merge": {"hooks": "assign"}},
    )

    assert settings["hooks"] == {**mngr_hooks, "Stop": [_USER_STOP_HOOK_GROUP, *mngr_hooks["Stop"]]}


@pytest.mark.parametrize("is_config_dir_isolated", [True, False])
def test_provision_accepts_a_bare_hooks_override_that_drops_only_mngrs_hooks(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    monkeypatch: pytest.MonkeyPatch,
    is_config_dir_isolated: bool,
) -> None:
    settings, mngr_hooks = _provision_with_settings_overrides(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        monkeypatch,
        is_config_dir_isolated=is_config_dir_isolated,
        settings_overrides={"hooks": {"Stop": [_USER_STOP_HOOK_GROUP]}},
    )

    assert settings["hooks"] == {**mngr_hooks, "Stop": [_USER_STOP_HOOK_GROUP, *mngr_hooks["Stop"]]}


@pytest.mark.parametrize("is_config_dir_isolated", [True, False])
def test_provision_appends_the_users_stop_group_after_mngrs_when_settings_overrides_extends_stop(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    monkeypatch: pytest.MonkeyPatch,
    is_config_dir_isolated: bool,
) -> None:
    settings, mngr_hooks = _provision_with_settings_overrides(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        monkeypatch,
        is_config_dir_isolated=is_config_dir_isolated,
        settings_overrides={"hooks": {"Stop": [_USER_STOP_HOOK_GROUP]}, "__mngr_merge": {"hooks.Stop": "extend"}},
    )

    assert settings["hooks"] == {**mngr_hooks, "Stop": [*mngr_hooks["Stop"], _USER_STOP_HOOK_GROUP]}


@pytest.mark.parametrize("is_config_dir_isolated", [True, False])
def test_provision_writes_exactly_mngrs_hooks_when_settings_overrides_is_empty(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    monkeypatch: pytest.MonkeyPatch,
    is_config_dir_isolated: bool,
) -> None:
    settings, mngr_hooks = _provision_with_settings_overrides(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        monkeypatch,
        is_config_dir_isolated=is_config_dir_isolated,
        settings_overrides={},
    )

    assert list(settings["hooks"].items()) == list(mngr_hooks.items())


@pytest.mark.parametrize("is_config_dir_isolated", [True, False])
def test_provision_refuses_a_settings_overrides_hooks_value_that_is_not_a_map(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    monkeypatch: pytest.MonkeyPatch,
    is_config_dir_isolated: bool,
) -> None:
    with pytest.raises(ConcurrencyExceptionGroup) as exc_info:
        _provision_with_settings_overrides(
            local_provider,
            tmp_path,
            temp_mngr_ctx,
            monkeypatch,
            is_config_dir_isolated=is_config_dir_isolated,
            settings_overrides={"hooks": "x", "__mngr_merge": {"hooks": "assign"}},
        )

    assert exc_info.value.only_exception_is_instance_of(ConfigParseError)
    assert str(exc_info.value.exceptions[0]).startswith(
        "`hooks` in the agent type's `settings_overrides` must be a map from hook event name"
    )


@pytest.mark.parametrize("is_config_dir_isolated", [True, False])
@pytest.mark.parametrize(
    "settings_overrides",
    [
        {"hooks": {"Stop": "x"}, "__mngr_merge": {"hooks": "extend", "hooks.Stop": "assign"}},
        {"hooks": {"Stop": ["x"]}, "__mngr_merge": {"hooks.Stop": "extend"}},
        {"hooks": {"Stop": [{"hooks": "echo x"}]}, "__mngr_merge": {"hooks": "extend", "hooks.Stop": "assign"}},
    ],
    ids=["str", "list_of_str", "group_hooks_str"],
)
def test_provision_refuses_a_settings_overrides_hook_event_that_is_not_a_list_of_groups(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    monkeypatch: pytest.MonkeyPatch,
    is_config_dir_isolated: bool,
    settings_overrides: dict[str, Any],
) -> None:
    with pytest.raises(ConcurrencyExceptionGroup) as exc_info:
        _provision_with_settings_overrides(
            local_provider,
            tmp_path,
            temp_mngr_ctx,
            monkeypatch,
            is_config_dir_isolated=is_config_dir_isolated,
            settings_overrides=settings_overrides,
        )

    assert exc_info.value.only_exception_is_instance_of(ConfigParseError)
    assert str(exc_info.value.exceptions[0]).startswith(
        "`hooks.Stop` in the agent type's `settings_overrides` must be a list of hook groups"
    )


def test_provision_shared_mode_dismisses_dialogs_in_global_config_but_not_permissions(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shared mode mutates the user's global config to dismiss the cosmetic startup dialogs
    (trust, onboarding, effort callout, cost threshold) -- but never the bypass-permissions
    grant, which must not be silently accepted via the global config."""
    shared_dir = tmp_path / "shared"
    shared_dir.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(shared_dir))
    # auto_dismiss_dialogs_at_startup lets the non-interactive provision silently dismiss dialogs.
    agent, host = make_claude_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        agent_config=ClaudeAgentConfig(
            check_installation=False, isolate_local_config_dir=False, auto_dismiss_dialogs_at_startup=True
        ),
    )
    _init_git_with_gitignore(agent.work_dir)

    options = CreateAgentOptions(agent_type=AgentTypeName("claude"))
    agent.provision(host=host, options=options, mngr_ctx=temp_mngr_ctx)

    # The dismissals land in the shared config file (the one the agent's claude reads),
    # NOT in ~/.claude.json.
    shared_config = json.loads((shared_dir / ".claude.json").read_text())
    assert shared_config["hasCompletedOnboarding"] is True
    assert shared_config["effortCalloutDismissed"] is True
    assert shared_config["hasAcknowledgedCostThreshold"] is True
    assert shared_config["lspRecommendationDisabled"] is True
    assert shared_config["projects"][str(agent.work_dir.resolve())]["hasTrustDialogAccepted"] is True

    # The bypass-permissions grant is never written to the global config.
    assert "bypassPermissionsModeAccepted" not in shared_config
    assert not (Path.home() / ".claude.json").exists()


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_provision_raises_when_remote_installation_disabled(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_host_dir: Path,
    temp_profile_dir: Path,
    plugin_manager: "pluggy.PluginManager",
    mngr_test_prefix: str,
) -> None:
    """provision should raise when claude is not installed on remote host and is_remote_agent_installation_allowed is False."""
    config = MngrConfig(
        prefix=mngr_test_prefix,
        default_host_dir=temp_host_dir,
        is_remote_agent_installation_allowed=False,
    )
    with ConcurrencyGroup(name="test-remote-install") as cg:
        ctx = make_mngr_ctx(config, plugin_manager, temp_profile_dir, concurrency_group=cg)
        agent, _ = make_claude_agent(
            local_provider,
            tmp_path,
            ctx,
            agent_config=ClaudeAgentConfig(check_installation=True),
        )

        # Simulate a non-local host where claude is not installed.
        # execute_command returns a failed result to simulate 'command -v claude' failing.
        non_local_host = cast(
            OnlineHostInterface,
            SimpleNamespace(
                is_local=False,
                execute_idempotent_command=lambda *args, **kwargs: SimpleNamespace(success=False),
                write_file=lambda *args, **kwargs: None,
            ),
        )

        options = CreateAgentOptions(agent_type=AgentTypeName("claude"))

        with pytest.raises(ConcurrencyExceptionGroup) as exc_info:
            agent.provision(host=non_local_host, options=options, mngr_ctx=ctx)
        assert isinstance(exc_info.value.main_exception, AgentInstallationError)
        assert "automatic remote installation is disabled" in str(exc_info.value.main_exception)


# Trust Extension / Cleanup Tests


def test_provision_extends_trust_for_worktree(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    setup_git_config: None,
) -> None:
    """provision should create per-agent config with trust for worktree."""
    source_path, worktree_path, agent, host = _setup_worktree_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        is_source_trusted=True,
    )

    agent.provision(host=host, options=_WORKTREE_OPTIONS, mngr_ctx=temp_mngr_ctx)

    # Verify trust was added to the per-agent config (not global)
    per_agent_config_path = agent.get_claude_config_dir() / ".claude.json"
    per_agent_config = json.loads(per_agent_config_path.read_text())
    assert str(worktree_path.resolve()) in per_agent_config["projects"]
    worktree_entry = per_agent_config["projects"][str(worktree_path.resolve())]
    assert worktree_entry["hasTrustDialogAccepted"] is True
    # Source project config should also be present (copied from global config)
    assert str(source_path.resolve()) in per_agent_config["projects"]


def test_provision_does_not_extend_trust_for_non_worktree(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """provision should not extend trust when the git source path cannot be found.

    GIT_MIRROR mode attempts trust extension, but _find_git_source_path returns
    None here because the work_dir is not a git worktree (it's an ordinary git
    repo), so no source path is available to extend trust from.
    """
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    _init_git_with_gitignore(agent.work_dir)
    _write_all_dialogs_dismissed(agent.work_dir)

    options = CreateAgentOptions(
        agent_type=AgentTypeName("claude"),
        transfer_mode=TransferMode.GIT_MIRROR,
    )

    agent.provision(host=host, options=options, mngr_ctx=temp_mngr_ctx)

    # Trust was written by _write_all_dialogs_dismissed, but the provision could
    # not extend trust from a source directory because _find_git_source_path
    # returns None (work_dir is not a git worktree). Assert the negative: the
    # global config's projects must contain ONLY the pre-existing work_dir entry.
    config_path = Path.home() / ".claude.json"
    config = json.loads(config_path.read_text())
    assert set(config["projects"].keys()) == {str(agent.work_dir.resolve())}


def test_provision_does_not_extend_trust_when_no_git_options(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """provision should not extend trust when git options are None."""
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    _init_git_with_gitignore(agent.work_dir)
    _write_all_dialogs_dismissed(agent.work_dir)

    options = CreateAgentOptions(agent_type=AgentTypeName("claude"))

    agent.provision(host=host, options=options, mngr_ctx=temp_mngr_ctx)

    # Trust should NOT have been extended since no git options were provided.
    # The projects map must contain ONLY the pre-existing work_dir entry; an extra
    # key would mean provision wrongly extended trust.
    config_path = Path.home() / ".claude.json"
    config = json.loads(config_path.read_text())
    assert set(config["projects"].keys()) == {str(agent.work_dir.resolve())}


def test_provision_skips_trust_when_git_common_dir_is_none(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """provision should skip trust extension when find_git_common_dir returns None."""
    # Create agent with work_dir that is NOT a git repo
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    _write_all_dialogs_dismissed(agent.work_dir)
    # Don't init git - work_dir is not a git repo

    agent.provision(host=host, options=_WORKTREE_OPTIONS, mngr_ctx=temp_mngr_ctx)

    # Trust should NOT have been extended from a source since there's no git common dir.
    # The projects map must contain ONLY the pre-existing work_dir entry.
    config_path = Path.home() / ".claude.json"
    config = json.loads(config_path.read_text())
    assert set(config["projects"].keys()) == {str(agent.work_dir.resolve())}


def test_provision_trusts_working_directory_when_enabled(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """provision should add trust for work_dir when auto_dismiss_dialogs_at_startup is True."""
    config = ClaudeAgentConfig(check_installation=False, auto_dismiss_dialogs_at_startup=True)
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx, agent_config=config)

    options = CreateAgentOptions(agent_type=AgentTypeName("claude"))

    agent.provision(host=host, options=options, mngr_ctx=temp_mngr_ctx)

    config_path = Path.home() / ".claude.json"
    claude_config = json.loads(config_path.read_text())
    assert str(agent.work_dir.resolve()) in claude_config["projects"]
    assert claude_config["projects"][str(agent.work_dir.resolve())]["hasTrustDialogAccepted"] is True
    assert claude_config["effortCalloutDismissed"] is True


def test_provision_does_not_auto_dismiss_dialogs_when_disabled(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """provision should not add trust when auto_dismiss_dialogs_at_startup is False (default)."""
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    _write_all_dialogs_dismissed(agent.work_dir)

    options = CreateAgentOptions(agent_type=AgentTypeName("claude"))

    agent.provision(host=host, options=options, mngr_ctx=temp_mngr_ctx)

    # auto_dismiss_dialogs_at_startup=False (default) means no additional trust was added.
    # The projects map must contain ONLY the pre-existing work_dir entry; an extra
    # key would mean a dialog/trust entry was auto-dismissed despite the flag.
    config_path = Path.home() / ".claude.json"
    config = json.loads(config_path.read_text())
    assert set(config["projects"].keys()) == {str(agent.work_dir.resolve())}


def test_auto_dismiss_dialogs_defaults_to_false() -> None:
    """Verify that auto_dismiss_dialogs_at_startup defaults to False for ClaudeAgentConfig."""
    config = ClaudeAgentConfig()
    assert config.auto_dismiss_dialogs_at_startup is False


def test_on_before_provisioning_validates_trust_for_worktree(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    setup_git_config: None,
) -> None:
    """on_before_provisioning should validate source directory is trusted for worktree mode."""
    source_path, worktree_path, agent, host = _setup_worktree_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        is_source_trusted=True,
    )

    # Should succeed without error because the source directory is trusted.
    # The trust entry must survive (and remain the work_dir's source trust) --
    # a non-interactive preflight that does not see trust would raise below.
    agent.on_before_provisioning(host=host, options=_WORKTREE_OPTIONS, mngr_ctx=temp_mngr_ctx)
    config = json.loads((Path.home() / ".claude.json").read_text())
    assert config["projects"][str(source_path.resolve())]["hasTrustDialogAccepted"] is True


def test_on_before_provisioning_rejects_untrusted_worktree(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    setup_git_config: None,
) -> None:
    """on_before_provisioning must reject an untrusted worktree in non-interactive mode.

    Sibling to test_on_before_provisioning_validates_trust_for_worktree: the
    trusted case proves the happy path doesn't raise, and this case proves the
    gate actually fires (raising ClaudeDirectoryNotTrustedError) when the source
    directory has no trust entry.
    """
    source_path, worktree_path, agent, host = _setup_worktree_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        is_source_trusted=False,
    )

    with pytest.raises(ClaudeDirectoryNotTrustedError) as exc_info:
        agent.on_before_provisioning(host=host, options=_WORKTREE_OPTIONS, mngr_ctx=temp_mngr_ctx)
    # The error must name the specific untrusted source directory (not the worktree).
    assert str(source_path.resolve()) in str(exc_info.value)


def test_on_before_provisioning_skips_dialog_check_when_interactive(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    interactive_mngr_ctx: MngrContext,
    setup_git_config: None,
) -> None:
    """on_before_provisioning should skip dialog check for interactive runs (provision() handles it)."""
    source_path, worktree_path, agent, host = _setup_worktree_agent(
        local_provider,
        tmp_path,
        interactive_mngr_ctx,
    )

    # No ~/.claude.json was written, so the source is NOT trusted and no dialogs
    # are dismissed. A non-interactive preflight would raise here; the interactive
    # path defers to provision() and must NOT raise.
    config_path = Path.home() / ".claude.json"
    assert not config_path.exists()

    agent.on_before_provisioning(host=host, options=_WORKTREE_OPTIONS, mngr_ctx=interactive_mngr_ctx)

    # The read-only preflight must not have written/dismissed anything in the
    # interactive path (provision() owns that). The user's config stays absent.
    assert not config_path.exists()


def test_on_before_provisioning_skips_trust_check_when_git_common_dir_is_none(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """on_before_provisioning should skip trust check when find_git_common_dir returns None."""
    # Create agent with work_dir that is NOT a git repo
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    _write_all_dialogs_dismissed(agent.work_dir)

    # find_git_common_dir returns None, so the trust check falls back to work_dir,
    # which _write_all_dialogs_dismissed already trusts -- so the preflight passes.
    # It is read-only, so the config must be byte-for-byte unchanged afterward.
    config_path = Path.home() / ".claude.json"
    config_before = config_path.read_text()

    agent.on_before_provisioning(host=host, options=_WORKTREE_OPTIONS, mngr_ctx=temp_mngr_ctx)

    assert config_path.read_text() == config_before


def test_on_before_provisioning_shared_mode_validates_dialogs_against_shared_config(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In shared mode, on_before_provisioning validates dialog dismissal against the shared
    config file (``$CLAUDE_CONFIG_DIR/.claude.json``), the file the agent's claude reads."""
    shared_dir = tmp_path / "shared"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(shared_dir))
    agent, host = make_claude_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        agent_config=ClaudeAgentConfig(check_installation=False, isolate_local_config_dir=False),
    )
    options = CreateAgentOptions(agent_type=AgentTypeName("claude"))

    # With no dialogs dismissed in the shared config, the non-interactive check raises.
    with pytest.raises(ClaudeDirectoryNotTrustedError):
        agent.on_before_provisioning(host=host, options=options, mngr_ctx=temp_mngr_ctx)

    # Dismissing the dialogs in the shared config (not ~/.claude.json) makes it pass.
    _write_dialogs_dismissed_at(shared_dir / ".claude.json", agent.work_dir)
    agent.on_before_provisioning(host=host, options=options, mngr_ctx=temp_mngr_ctx)


def _make_remote_claude_agent(
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    agent_config: ClaudeAgentConfig,
) -> tuple[ClaudeAgent, OnlineHostInterface]:
    """Construct a ClaudeAgent bound to a (fake) remote host."""
    remote_host = cast(OnlineHostInterface, FakeHost(is_local=False, host_dir=tmp_path / "remote_host_dir"))
    work_dir = tmp_path / "work"
    work_dir.mkdir(exist_ok=True)
    agent = ClaudeAgent.model_construct(
        id=AgentId.generate(),
        name=AgentName("test-remote-agent"),
        agent_type=AgentTypeName("claude"),
        work_dir=work_dir,
        create_time=datetime.now(timezone.utc),
        host_id=HostId("host-0000000000000000000000000000beef"),
        mngr_ctx=temp_mngr_ctx,
        agent_config=agent_config,
        host=remote_host,
    )
    return agent, remote_host


def test_on_before_provisioning_remote_ignores_shared_flag(
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """isolate_local_config_dir is local-only: a remote agent with the flag set to False
    must NOT raise (remote agents always use an isolated per-agent config dir)."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "shared"))
    agent, remote_host = _make_remote_claude_agent(
        tmp_path,
        temp_mngr_ctx,
        agent_config=ClaudeAgentConfig(check_installation=False, isolate_local_config_dir=False),
    )

    options = CreateAgentOptions(agent_type=AgentTypeName("claude"))

    # Must not raise -- the flag is simply ignored for remote hosts.
    agent.on_before_provisioning(host=remote_host, options=options, mngr_ctx=temp_mngr_ctx)

    # ...and the agent uses an isolated per-agent config dir, not the local shared dir.
    assert agent._is_isolated_config_dir() is True
    assert agent.get_claude_config_dir() == agent._get_agent_dir() / "plugin" / "claude" / "anthropic"


def test_remote_agent_modify_env_vars_uses_isolated_dir_despite_shared_flag(
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A remote agent with isolate_local_config_dir=False still gets CLAUDE_CONFIG_DIR and
    ORIGINAL_CLAUDE_CONFIG_DIR pointing at its isolated per-agent config dir."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "shared"))
    agent, remote_host = _make_remote_claude_agent(
        tmp_path,
        temp_mngr_ctx,
        agent_config=ClaudeAgentConfig(check_installation=False, isolate_local_config_dir=False),
    )
    env_vars: dict[str, str] = {}

    agent.modify_env_vars(remote_host, env_vars)

    per_agent_dir = agent._get_agent_dir() / "plugin" / "claude" / "anthropic"
    assert env_vars["CLAUDE_CONFIG_DIR"] == str(per_agent_dir)
    # Remote agents are isolated, so ORIGINAL_CLAUDE_CONFIG_DIR is set (unlike local shared mode).
    assert "ORIGINAL_CLAUDE_CONFIG_DIR" in env_vars


def test_on_before_provisioning_shared_mode_validates_default_config_when_env_unset(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With isolate_local_config_dir=False and $CLAUDE_CONFIG_DIR unset, on_before_provisioning
    validates dialogs against the default ``~/.claude.json`` (where claude reads them)."""
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    agent, host = make_claude_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        agent_config=ClaudeAgentConfig(check_installation=False, isolate_local_config_dir=False),
    )
    options = CreateAgentOptions(agent_type=AgentTypeName("claude"))

    # No ~/.claude.json present -> the non-interactive dialog check raises.
    config_path = Path.home() / ".claude.json"
    assert not config_path.exists()
    with pytest.raises(ClaudeDirectoryNotTrustedError):
        agent.on_before_provisioning(host=host, options=options, mngr_ctx=temp_mngr_ctx)

    # Dismissing the dialogs in ~/.claude.json (the default location) makes it pass.
    _write_all_dialogs_dismissed(agent.work_dir)
    agent.on_before_provisioning(host=host, options=options, mngr_ctx=temp_mngr_ctx)


def test_on_destroy_removes_trust(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """on_destroy should remove the Claude trust entry for the agent's work_dir."""
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)

    # Write a mngr-created trust entry for the agent's work_dir
    _write_mngr_trust_entry(agent.work_dir)

    # Verify the entry exists before destroy
    config_path = Path.home() / ".claude.json"
    config_before = json.loads(config_path.read_text())
    assert str(agent.work_dir.resolve()) in config_before["projects"]

    agent.on_destroy(host)

    # Verify the trust entry was removed
    config_after = json.loads(config_path.read_text())
    assert str(agent.work_dir.resolve()) not in config_after.get("projects", {})


def _populate_session_files(agent: ClaudeAgent) -> dict[str, Path]:
    """Create fake session files in the agent's state directory for testing preservation.

    Returns a dict mapping logical names to their paths.
    """
    agent_dir = agent._get_agent_dir()
    agent_dir.mkdir(parents=True, exist_ok=True)

    # Create session JSONL files in the per-agent Claude config dir
    config_dir = agent.get_claude_config_dir()
    project_name = encode_claude_project_dir_name(agent.work_dir)
    projects_dir = config_dir / "projects" / project_name
    projects_dir.mkdir(parents=True, exist_ok=True)

    session_file = projects_dir / "abc123.jsonl"
    session_file.write_text('{"type":"assistant","uuid":"u1"}\n')

    # Create the raw transcript
    raw_transcript_dir = agent_dir / "logs" / "claude_transcript"
    raw_transcript_dir.mkdir(parents=True, exist_ok=True)
    raw_transcript_file = raw_transcript_dir / "events.jsonl"
    raw_transcript_file.write_text('{"type":"message"}\n')

    # Create the common transcript
    common_transcript_dir = agent_dir / "events" / "claude" / "common_transcript"
    common_transcript_dir.mkdir(parents=True, exist_ok=True)
    common_transcript_file = common_transcript_dir / "events.jsonl"
    common_transcript_file.write_text('{"type":"user_message","text":"hello"}\n')

    # Create the session history
    history_file = agent_dir / "claude_session_id_history"
    history_file.write_text("abc123 create\n")

    return {
        "session_file": session_file,
        "raw_transcript_file": raw_transcript_file,
        "common_transcript_file": common_transcript_file,
        "history_file": history_file,
    }


def _preserved_dir_for_agent(agent: ClaudeAgent, mngr_ctx: MngrContext) -> Path:
    """Return the local preserved-files dir for an agent under the new mirrored layout."""
    return get_local_preserved_agent_dir(mngr_ctx, agent.name, agent.id)


@pytest.mark.rsync
def test_on_destroy_preserves_session_files(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """on_destroy should preserve session files when preserve_sessions_on_destroy is True.

    Files land at the new mirrored layout under <local_host_dir>/preserved/<name>--<id>/,
    matching the agent state directory structure verbatim.
    """
    agent_config = ClaudeAgentConfig(check_installation=False, preserve_sessions_on_destroy=True)
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx, agent_config=agent_config)
    files = _populate_session_files(agent)
    _write_mngr_trust_entry(agent.work_dir)

    agent.on_destroy(host)

    dest_dir = _preserved_dir_for_agent(agent, temp_mngr_ctx)
    assert dest_dir.exists()

    # Session JSONL files preserved at the mirrored config-dir path.
    preserved_projects = dest_dir / "plugin" / "claude" / "anthropic" / "projects"
    assert preserved_projects.exists()
    preserved_session_files = list(preserved_projects.rglob("*.jsonl"))
    assert len(preserved_session_files) == 1
    assert preserved_session_files[0].read_text() == files["session_file"].read_text()

    # Raw transcript dir preserved at logs/claude_transcript.
    preserved_raw_transcript = dest_dir / "logs" / "claude_transcript" / "events.jsonl"
    assert preserved_raw_transcript.exists()
    assert preserved_raw_transcript.read_text() == '{"type":"message"}\n'

    # Common transcript dir preserved at events/claude/common_transcript.
    preserved_common_transcript = dest_dir / "events" / "claude" / "common_transcript" / "events.jsonl"
    assert preserved_common_transcript.exists()
    assert preserved_common_transcript.read_text() == '{"type":"user_message","text":"hello"}\n'

    # Session history preserved as a single file at the top level.
    preserved_history = dest_dir / "claude_session_id_history"
    assert preserved_history.exists()
    assert preserved_history.read_text() == "abc123 create\n"


def test_on_destroy_skips_preservation_when_disabled(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """on_destroy should not preserve sessions when preserve_sessions_on_destroy is False."""
    agent_config = ClaudeAgentConfig(check_installation=False, preserve_sessions_on_destroy=False)
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx, agent_config=agent_config)
    _populate_session_files(agent)
    _write_mngr_trust_entry(agent.work_dir)

    agent.on_destroy(host)

    dest_dir = _preserved_dir_for_agent(agent, temp_mngr_ctx)
    assert not dest_dir.exists()


def test_on_destroy_handles_no_session_data(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """on_destroy should not create a preserved dir when there is no session data."""
    agent_config = ClaudeAgentConfig(check_installation=False, preserve_sessions_on_destroy=True)
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx, agent_config=agent_config)
    _write_mngr_trust_entry(agent.work_dir)

    # No session files populated -- just destroy
    agent.on_destroy(host)

    dest_dir = _preserved_dir_for_agent(agent, temp_mngr_ctx)
    assert not dest_dir.exists()


def test_on_destroy_skips_keychain_cleanup_in_shared_mode(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In shared mode, on_destroy must NOT call the macOS keychain delete -- the
    shared $CLAUDE_CONFIG_DIR exists, so the per-agent-keychain branch would
    otherwise hash the user's own config dir and delete the user's real
    credentials.
    """
    shared_dir = tmp_path / "shared"
    shared_dir.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(shared_dir))
    agent, host = make_claude_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        agent_config=ClaudeAgentConfig(check_installation=False, isolate_local_config_dir=False),
    )

    delete_calls: list[str] = []

    def _fake_delete(label: str, _cg: object) -> bool:
        delete_calls.append(label)
        return False

    with (
        patch(f"{_CLAUDE_AGENT_MODULE}.is_macos", return_value=True),
        patch(f"{_CLAUDE_AGENT_MODULE}._delete_macos_keychain_credential", side_effect=_fake_delete),
    ):
        agent.on_destroy(host)

    assert delete_calls == []


def test_on_destroy_still_calls_keychain_cleanup_in_default_mode(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
) -> None:
    """Default (per-agent) mode must keep invoking the macOS keychain delete on
    its own per-agent config dir -- this is the existing behavior, kept stable
    by the shared-mode fix.
    """
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    # Ensure per-agent config dir exists on disk so the keychain branch fires.
    agent.get_claude_config_dir().mkdir(parents=True, exist_ok=True)

    delete_calls: list[str] = []

    def _fake_delete(label: str, _cg: object) -> bool:
        delete_calls.append(label)
        return False

    with (
        patch(f"{_CLAUDE_AGENT_MODULE}.is_macos", return_value=True),
        patch(f"{_CLAUDE_AGENT_MODULE}._delete_macos_keychain_credential", side_effect=_fake_delete),
    ):
        agent.on_destroy(host)

    # User-visible effect: both per-agent credential kinds (API key and OAuth
    # credentials) are targeted for deletion under the suffix Claude Code derives
    # from the per-agent config dir. We assert the exact target labels (rather
    # than a raw call count) because they form the OS-keychain contract that must
    # match what Claude Code itself wrote -- a wrong suffix or kind would leave a
    # stale credential behind.
    suffix = _compute_keychain_label_suffix(agent.get_claude_config_dir())
    assert set(delete_calls) == {f"Claude Code{suffix}", f"Claude Code-credentials{suffix}"}


@pytest.mark.rsync
def test_preserve_session_files_partial_data(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """Preservation should work when only some session data exists (e.g., only raw transcript)."""
    agent_config = ClaudeAgentConfig(check_installation=False, preserve_sessions_on_destroy=True)
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx, agent_config=agent_config)
    agent_dir = agent._get_agent_dir()
    agent_dir.mkdir(parents=True, exist_ok=True)

    # Only create the raw transcript, no projects, common transcript, or history
    transcript_dir = agent_dir / "logs" / "claude_transcript"
    transcript_dir.mkdir(parents=True, exist_ok=True)
    (transcript_dir / "events.jsonl").write_text('{"partial":"data"}\n')

    agent.on_destroy(host)

    dest_dir = _preserved_dir_for_agent(agent, temp_mngr_ctx)
    assert dest_dir.exists()
    assert (dest_dir / "logs" / "claude_transcript" / "events.jsonl").exists()
    assert not (dest_dir / "plugin" / "claude" / "anthropic" / "projects").exists()
    assert not (dest_dir / "events" / "claude" / "common_transcript").exists()
    assert not (dest_dir / "claude_session_id_history").exists()


@pytest.mark.rsync
def test_preserve_session_files_skips_projects_in_shared_mode(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In shared mode (isolate_local_config_dir=False), preservation must NOT copy the per-agent
    plugin/claude/anthropic/projects directory -- in shared mode the projects
    live in the user's persistent $CLAUDE_CONFIG_DIR (not under the agent state
    dir) and hold the user's full cross-project session history. Transcripts and
    history (under the agent state dir) are still preserved.
    """
    shared_dir = tmp_path / "shared"
    shared_dir.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(shared_dir))
    agent, host = make_claude_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        agent_config=ClaudeAgentConfig(
            check_installation=False, isolate_local_config_dir=False, preserve_sessions_on_destroy=True
        ),
    )
    agent_dir = agent._get_agent_dir()
    agent_dir.mkdir(parents=True, exist_ok=True)

    # Populate a projects dir under the agent state dir. In shared mode this is
    # NOT one of the declared preserved items, so it must be ignored even if it
    # exists on disk (the real projects dir lives in the shared config dir).
    projects_under_state = agent_dir / "plugin" / "claude" / "anthropic" / "projects" / "-Users-someone-other"
    projects_under_state.mkdir(parents=True)
    (projects_under_state / "deadbeef.jsonl").write_text('{"private":"data"}\n')

    # Populate the per-agent transcript + history (these live under the agent
    # state dir, so they DO need preservation regardless of shared mode).
    raw_transcript_dir = agent_dir / "logs" / "claude_transcript"
    raw_transcript_dir.mkdir(parents=True, exist_ok=True)
    (raw_transcript_dir / "events.jsonl").write_text('{"type":"message"}\n')
    history_file = agent_dir / "claude_session_id_history"
    history_file.write_text("abc123 create\n")

    agent.on_destroy(host)

    dest_dir = _preserved_dir_for_agent(agent, temp_mngr_ctx)
    assert dest_dir.exists()
    # Projects dir must NOT be preserved in shared mode.
    assert not (dest_dir / "plugin" / "claude" / "anthropic" / "projects").exists()
    # Transcript and history must still be preserved.
    assert (dest_dir / "logs" / "claude_transcript" / "events.jsonl").read_text() == '{"type":"message"}\n'
    assert (dest_dir / "claude_session_id_history").read_text() == "abc123 create\n"


# A real local-provider provision (worktree creation plus the dialog round
# trips) that can overrun its 10-second budget on an overloaded CI sandbox.
@pytest.mark.flaky
def test_provision_prompts_for_all_dialogs_when_interactive(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    interactive_mngr_ctx: MngrContext,
    setup_git_config: None,
) -> None:
    """provision should prompt for trust, effort callout, onboarding, and bypass permissions when none are set."""
    source_path, worktree_path, agent, host = _setup_worktree_agent(
        local_provider,
        tmp_path,
        interactive_mngr_ctx,
    )

    with _mock_all_dialog_prompts():
        agent.provision(host=host, options=_WORKTREE_OPTIONS, mngr_ctx=interactive_mngr_ctx)

    # Verify dialogs were resolved in the global config (user intent). We assert
    # on the on-disk end state rather than the internal prompt-call counts so a
    # behavior-preserving refactor (e.g. consolidating the three prompts) doesn't
    # break the test; the declined-prompt cases are covered separately.
    config_path = Path.home() / ".claude.json"
    config = json.loads(config_path.read_text())
    assert config["projects"][str(source_path.resolve())]["hasTrustDialogAccepted"] is True
    assert config["effortCalloutDismissed"] is True
    assert config["hasCompletedOnboarding"] is True

    # Verify worktree trust was added to the per-agent config
    per_agent_config_path = agent.get_claude_config_dir() / ".claude.json"
    per_agent_config = json.loads(per_agent_config_path.read_text())
    assert str(worktree_path.resolve()) in per_agent_config["projects"]
    worktree_entry = per_agent_config["projects"][str(worktree_path.resolve())]
    assert worktree_entry["hasTrustDialogAccepted"] is True


def test_provision_raises_when_non_interactive_and_untrusted(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    setup_git_config: None,
) -> None:
    """provision should raise when non-interactive and source is untrusted."""
    source_path, worktree_path, agent, host = _setup_worktree_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
    )

    with pytest.raises(ConcurrencyExceptionGroup) as exc_info:
        agent.provision(host=host, options=_WORKTREE_OPTIONS, mngr_ctx=temp_mngr_ctx)
    assert exc_info.value.only_exception_is_instance_of(ClaudeDirectoryNotTrustedError)


def test_provision_raises_when_user_declines_trust(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    interactive_mngr_ctx: MngrContext,
    setup_git_config: None,
) -> None:
    """provision should raise when user declines the trust prompt."""
    source_path, worktree_path, agent, host = _setup_worktree_agent(
        local_provider,
        tmp_path,
        interactive_mngr_ctx,
    )

    with _mock_all_dialog_prompts(trust_accepted=False):
        with pytest.raises(ConcurrencyExceptionGroup) as exc_info:
            agent.provision(host=host, options=_WORKTREE_OPTIONS, mngr_ctx=interactive_mngr_ctx)
        assert exc_info.value.only_exception_is_instance_of(ClaudeDirectoryNotTrustedError)


# API Credential Check Tests

_DEFAULT_CREDENTIAL_CHECK_OPTIONS = CreateAgentOptions(agent_type=AgentTypeName("claude"))


@pytest.fixture()
def _no_api_key_in_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ensure ANTHROPIC_API_KEY is not in os.environ."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)


@pytest.fixture()
def credential_check_host(local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext) -> Host:
    """Create a local host for credential check tests."""
    _, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    return host


@pytest.fixture()
def credential_check_cg(temp_mngr_ctx: MngrContext) -> ConcurrencyGroup:
    """Provide the concurrency group for credential check tests."""
    return temp_mngr_ctx.concurrency_group


@pytest.fixture()
def _local_credentials_file() -> None:
    """Create a ~/.claude/.credentials.json file for testing."""
    credentials_dir = Path.home() / ".claude"
    credentials_dir.mkdir(parents=True, exist_ok=True)
    (credentials_dir / ".credentials.json").write_text('{"token": "test"}')


def _make_non_local_host() -> OnlineHostInterface:
    """Create a simulated non-local host for credential check tests."""
    return cast(
        OnlineHostInterface,
        SimpleNamespace(is_local=False, get_env_var=lambda key: None),
    )


def test_has_api_credentials_detects_env_var_on_local_host(
    credential_check_host: Host, credential_check_cg: ConcurrencyGroup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_has_api_credentials_available returns True when ANTHROPIC_API_KEY is in os.environ on local host."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-key")
    config = ClaudeAgentConfig(check_installation=False)

    assert (
        _has_api_credentials_available(
            credential_check_host, _DEFAULT_CREDENTIAL_CHECK_OPTIONS, config, credential_check_cg
        )
        is True
    )


def test_has_api_credentials_ignores_env_var_on_remote_host(
    credential_check_cg: ConcurrencyGroup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_has_api_credentials_available ignores os.environ ANTHROPIC_API_KEY for remote hosts."""
    config = ClaudeAgentConfig(check_installation=False)

    # Set the key locally -- remote hosts should still return False because they don't inherit os.environ
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-key")
    assert (
        _has_api_credentials_available(
            _make_non_local_host(), _DEFAULT_CREDENTIAL_CHECK_OPTIONS, config, credential_check_cg
        )
        is False
    )


@pytest.mark.usefixtures("_no_api_key_in_env")
def test_has_api_credentials_detects_agent_env_var(
    credential_check_host: Host, credential_check_cg: ConcurrencyGroup
) -> None:
    """_has_api_credentials_available returns True when ANTHROPIC_API_KEY is in agent env vars."""
    config = ClaudeAgentConfig(check_installation=False)
    options = CreateAgentOptions(
        agent_type=AgentTypeName("claude"),
        environment=AgentEnvironmentOptions(
            env_vars=(EnvVar(key="ANTHROPIC_API_KEY", value="sk-test-key"),),
        ),
    )

    assert _has_api_credentials_available(credential_check_host, options, config, credential_check_cg) is True


@pytest.mark.usefixtures("_no_api_key_in_env")
def test_has_api_credentials_detects_host_env_var(
    credential_check_host: Host, credential_check_cg: ConcurrencyGroup
) -> None:
    """_has_api_credentials_available returns True when ANTHROPIC_API_KEY is in host env vars."""
    config = ClaudeAgentConfig(check_installation=False)
    credential_check_host.set_env_var("ANTHROPIC_API_KEY", "sk-test-key")

    assert (
        _has_api_credentials_available(
            credential_check_host, _DEFAULT_CREDENTIAL_CHECK_OPTIONS, config, credential_check_cg
        )
        is True
    )


@pytest.mark.usefixtures("_no_api_key_in_env", "_local_credentials_file")
def test_has_api_credentials_detects_credentials_file_local(
    credential_check_host: Host, credential_check_cg: ConcurrencyGroup
) -> None:
    """_has_api_credentials_available returns True when credentials file exists on local host."""
    config = ClaudeAgentConfig(check_installation=False)

    assert (
        _has_api_credentials_available(
            credential_check_host, _DEFAULT_CREDENTIAL_CHECK_OPTIONS, config, credential_check_cg
        )
        is True
    )


@pytest.mark.usefixtures("_no_api_key_in_env", "_local_credentials_file")
def test_has_api_credentials_detects_credentials_file_remote_with_sync(credential_check_cg: ConcurrencyGroup) -> None:
    """_has_api_credentials_available returns True when credentials file exists and sync is enabled for remote."""
    config = ClaudeAgentConfig(check_installation=False, sync_claude_credentials=True)

    assert (
        _has_api_credentials_available(
            _make_non_local_host(), _DEFAULT_CREDENTIAL_CHECK_OPTIONS, config, credential_check_cg
        )
        is True
    )


@pytest.mark.usefixtures("_no_api_key_in_env")
def test_has_api_credentials_returns_false_when_no_credentials(
    credential_check_host: Host, credential_check_cg: ConcurrencyGroup
) -> None:
    """_has_api_credentials_available returns False when no credential source is available."""
    config = ClaudeAgentConfig(check_installation=False)

    assert (
        _has_api_credentials_available(
            credential_check_host, _DEFAULT_CREDENTIAL_CHECK_OPTIONS, config, credential_check_cg
        )
        is False
    )


@pytest.mark.usefixtures("_no_api_key_in_env", "_local_credentials_file")
def test_has_api_credentials_returns_false_remote_no_sync(credential_check_cg: ConcurrencyGroup) -> None:
    """_has_api_credentials_available returns False for remote host when credentials exist but sync is disabled."""
    config = ClaudeAgentConfig(check_installation=False, sync_claude_credentials=False)

    assert (
        _has_api_credentials_available(
            _make_non_local_host(), _DEFAULT_CREDENTIAL_CHECK_OPTIONS, config, credential_check_cg
        )
        is False
    )


# primaryApiKey in ~/.claude.json Tests


def _write_claude_json_with_primary_api_key(api_key: str = "sk-ant-test-key") -> None:
    """Write ~/.claude.json with a primaryApiKey entry."""
    claude_json_path = Path.home() / ".claude.json"
    config = {"primaryApiKey": api_key}
    claude_json_path.write_text(json.dumps(config))


def test_claude_json_has_primary_api_key_returns_true_when_key_exists() -> None:
    """_claude_json_has_primary_api_key returns True when primaryApiKey is set."""
    _write_claude_json_with_primary_api_key()

    assert _claude_json_has_primary_api_key() is True


def test_claude_json_has_primary_api_key_returns_false_when_no_file() -> None:
    """_claude_json_has_primary_api_key returns False when ~/.claude.json does not exist."""
    assert _claude_json_has_primary_api_key() is False


def test_claude_json_has_primary_api_key_returns_false_when_key_missing() -> None:
    """_claude_json_has_primary_api_key returns False when primaryApiKey is not in the config."""
    claude_json_path = Path.home() / ".claude.json"
    claude_json_path.write_text(json.dumps({"projects": {}}))

    assert _claude_json_has_primary_api_key() is False


def test_claude_json_has_primary_api_key_returns_false_when_key_empty() -> None:
    """_claude_json_has_primary_api_key returns False when primaryApiKey is empty string."""
    claude_json_path = Path.home() / ".claude.json"
    claude_json_path.write_text(json.dumps({"primaryApiKey": ""}))

    assert _claude_json_has_primary_api_key() is False


def test_claude_json_has_primary_api_key_returns_false_when_invalid_json() -> None:
    """_claude_json_has_primary_api_key returns False when ~/.claude.json contains invalid JSON."""
    claude_json_path = Path.home() / ".claude.json"
    claude_json_path.write_text("not valid json {{{")

    assert _claude_json_has_primary_api_key() is False


@pytest.mark.usefixtures("_no_api_key_in_env")
def test_has_api_credentials_detects_primary_api_key_local(
    credential_check_host: Host, credential_check_cg: ConcurrencyGroup
) -> None:
    """_has_api_credentials_available returns True when primaryApiKey exists in ~/.claude.json on local host."""
    _write_claude_json_with_primary_api_key()
    config = ClaudeAgentConfig(check_installation=False)

    assert (
        _has_api_credentials_available(
            credential_check_host, _DEFAULT_CREDENTIAL_CHECK_OPTIONS, config, credential_check_cg
        )
        is True
    )


@pytest.mark.usefixtures("_no_api_key_in_env")
def test_has_api_credentials_detects_primary_api_key_remote_with_sync(credential_check_cg: ConcurrencyGroup) -> None:
    """_has_api_credentials_available returns True when primaryApiKey exists and sync_claude_json is enabled."""
    _write_claude_json_with_primary_api_key()
    config = ClaudeAgentConfig(check_installation=False, sync_claude_json=True)

    assert (
        _has_api_credentials_available(
            _make_non_local_host(), _DEFAULT_CREDENTIAL_CHECK_OPTIONS, config, credential_check_cg
        )
        is True
    )


@pytest.mark.usefixtures("_no_api_key_in_env")
def test_has_api_credentials_returns_false_primary_api_key_remote_no_sync(
    credential_check_cg: ConcurrencyGroup,
) -> None:
    """_has_api_credentials_available returns False when primaryApiKey exists but sync_claude_json is disabled."""
    _write_claude_json_with_primary_api_key()
    config = ClaudeAgentConfig(check_installation=False, sync_claude_json=False)

    assert (
        _has_api_credentials_available(
            _make_non_local_host(), _DEFAULT_CREDENTIAL_CHECK_OPTIONS, config, credential_check_cg
        )
        is False
    )


_NO_CREDENTIALS_WARNING_SUBSTRING = "No API credentials detected for Claude Code"


@pytest.mark.usefixtures("_no_api_key_in_env")
def test_on_before_provisioning_does_not_raise_when_no_credentials(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
) -> None:
    """on_before_provisioning should warn (not raise) when no API credentials are detected.

    The autouse env isolation redirects HOME to a temp dir (so no ~/.claude.json or
    credentials file exists) and the _no_api_key_in_env fixture clears the env var, so
    the real _has_api_credentials_available genuinely returns False here -- the same
    setup the direct test_has_api_credentials_returns_false_when_no_credentials relies on.
    """
    agent, host = make_claude_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        agent_config=ClaudeAgentConfig(check_installation=True),
    )
    _write_all_dialogs_dismissed(agent.work_dir)

    with capture_loguru() as log_output:
        agent.on_before_provisioning(host=host, options=_DEFAULT_CREDENTIAL_CHECK_OPTIONS, mngr_ctx=temp_mngr_ctx)

    # It must not raise, and it must emit the missing-credentials warning so the
    # user is told the agent may fail to start.
    assert _NO_CREDENTIALS_WARNING_SUBSTRING in log_output.getvalue()


def test_on_before_provisioning_succeeds_with_credentials(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """on_before_provisioning should succeed WITHOUT the missing-credentials warning when creds exist."""
    agent, host = make_claude_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        agent_config=ClaudeAgentConfig(check_installation=True),
    )
    _write_all_dialogs_dismissed(agent.work_dir)

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-key")

    with capture_loguru() as log_output:
        agent.on_before_provisioning(host=host, options=_DEFAULT_CREDENTIAL_CHECK_OPTIONS, mngr_ctx=temp_mngr_ctx)

    # With a real credential available, the missing-credentials warning must NOT
    # be emitted (a flipped warn/no-warn branch would be caught here).
    assert _NO_CREDENTIALS_WARNING_SUBSTRING not in log_output.getvalue()


# Deprecated use_env_config_dir alias reconciliation Tests


def test_resolve_isolate_defaults_to_true_without_either_key() -> None:
    """With neither key set, the default isolate_local_config_dir=True is used."""
    assert ClaudeAgentConfig(check_installation=False).resolve_isolate_local_config_dir() is True


def test_resolve_isolate_uses_new_key_when_only_it_is_set() -> None:
    assert (
        ClaudeAgentConfig(check_installation=False, isolate_local_config_dir=False).resolve_isolate_local_config_dir()
        is False
    )


def test_resolve_isolate_inverts_deprecated_use_env_true() -> None:
    """The deprecated use_env_config_dir=true means isolate_local_config_dir=false (its inverse)."""
    config = ClaudeAgentConfig(check_installation=False, use_env_config_dir=True)
    assert config.resolve_isolate_local_config_dir() is False


def test_resolve_isolate_inverts_deprecated_use_env_false() -> None:
    config = ClaudeAgentConfig(check_installation=False, use_env_config_dir=False)
    assert config.resolve_isolate_local_config_dir() is True


def test_resolve_isolate_allows_consistent_inverse_dual_spec() -> None:
    """Setting both keys to consistent inverses (isolate=false, use_env=true) is allowed."""
    config = ClaudeAgentConfig(check_installation=False, isolate_local_config_dir=False, use_env_config_dir=True)
    assert config.resolve_isolate_local_config_dir() is False


def test_resolve_isolate_raises_on_contradictory_dual_spec() -> None:
    """Setting both keys to the same value (they are inverses) is contradictory and raises."""
    config = ClaudeAgentConfig(check_installation=False, isolate_local_config_dir=True, use_env_config_dir=True)
    with pytest.raises(ConfigError, match="Contradictory"):
        config.resolve_isolate_local_config_dir()


def test_on_before_provisioning_warns_when_use_env_config_dir_is_set(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Setting the deprecated use_env_config_dir emits a deprecation warning at provisioning time."""
    shared_dir = tmp_path / "shared"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(shared_dir))
    agent, host = make_claude_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        agent_config=ClaudeAgentConfig(check_installation=False, use_env_config_dir=True),
    )
    # Shared mode now validates dialogs against the shared config, so dismiss them
    # there to reach the deprecation warning without raising.
    _write_dialogs_dismissed_at(shared_dir / ".claude.json", agent.work_dir)

    options = CreateAgentOptions(agent_type=AgentTypeName("claude"))
    with capture_loguru() as log_output:
        agent.on_before_provisioning(host=host, options=options, mngr_ctx=temp_mngr_ctx)

    assert "use_env_config_dir" in log_output.getvalue()
    assert "deprecated" in log_output.getvalue()


# Subscription-credential isolation warning Tests

# The actionable part of the warning: the exact command to disable isolation.
_SUBSCRIPTION_ISOLATION_WARNING_SUBSTRING = "isolate_local_config_dir false"


def test_is_using_claude_oauth_subscription_detects_credentials_file(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """A .credentials.json containing the claudeAiOauth key signals subscription usage."""
    config_dir = tmp_path / "claude"
    config_dir.mkdir()
    (config_dir / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {"accessToken": "tok"}}))

    # Patch the keychain read so the file branch is what determines the result
    # (and so the test never touches the real macOS login keychain).
    with patch(f"{_CLAUDE_AGENT_MODULE}._read_macos_keychain_credential", return_value=None):
        assert _is_using_claude_oauth_subscription(config_dir, temp_mngr_ctx.concurrency_group) is True


def test_is_using_claude_oauth_subscription_false_without_oauth(tmp_path: Path, temp_mngr_ctx: MngrContext) -> None:
    """No OAuth credentials file and no OAuth keychain entry means no subscription detected."""
    config_dir = tmp_path / "claude"
    config_dir.mkdir()

    with patch(f"{_CLAUDE_AGENT_MODULE}._read_macos_keychain_credential", return_value=None):
        assert _is_using_claude_oauth_subscription(config_dir, temp_mngr_ctx.concurrency_group) is False


def test_warns_about_subscription_credentials_with_isolation_on_macos(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """macOS + subscription OAuth credentials + config-dir isolation enabled (the default)
    must warn, printing the command to disable isolation."""
    user_claude = tmp_path / "user-claude"
    user_claude.mkdir()
    (user_claude / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {"accessToken": "tok"}}))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(user_claude))
    monkeypatch.delenv("ORIGINAL_CLAUDE_CONFIG_DIR", raising=False)
    # Default config isolates the local config dir (isolate_local_config_dir=True).
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)

    with (
        patch(f"{_CLAUDE_AGENT_MODULE}.is_macos", return_value=True),
        patch(f"{_CLAUDE_AGENT_MODULE}._read_macos_keychain_credential", return_value=None),
        capture_loguru() as log_output,
    ):
        agent._maybe_warn_subscription_credentials(host, temp_mngr_ctx)

    assert _SUBSCRIPTION_ISOLATION_WARNING_SUBSTRING in log_output.getvalue()


def test_no_subscription_warning_in_shared_mode(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shared mode (isolate_local_config_dir=False) reuses the user's keychain entry, so
    even with subscription credentials on macOS there is no stale-credential problem to warn about."""
    user_claude = tmp_path / "user-claude"
    user_claude.mkdir()
    (user_claude / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {"accessToken": "tok"}}))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(user_claude))
    monkeypatch.delenv("ORIGINAL_CLAUDE_CONFIG_DIR", raising=False)
    agent, host = make_claude_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        agent_config=ClaudeAgentConfig(check_installation=False, isolate_local_config_dir=False),
    )

    with (
        patch(f"{_CLAUDE_AGENT_MODULE}.is_macos", return_value=True),
        patch(f"{_CLAUDE_AGENT_MODULE}._read_macos_keychain_credential", return_value=None),
        capture_loguru() as log_output,
    ):
        agent._maybe_warn_subscription_credentials(host, temp_mngr_ctx)

    assert _SUBSCRIPTION_ISOLATION_WARNING_SUBSTRING not in log_output.getvalue()


def test_no_subscription_warning_without_oauth_credentials(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Isolation on macOS but no OAuth credentials (e.g. API-key auth) must not warn."""
    user_claude = tmp_path / "user-claude"
    user_claude.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(user_claude))
    monkeypatch.delenv("ORIGINAL_CLAUDE_CONFIG_DIR", raising=False)
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)

    with (
        patch(f"{_CLAUDE_AGENT_MODULE}.is_macos", return_value=True),
        patch(f"{_CLAUDE_AGENT_MODULE}._read_macos_keychain_credential", return_value=None),
        capture_loguru() as log_output,
    ):
        agent._maybe_warn_subscription_credentials(host, temp_mngr_ctx)

    assert _SUBSCRIPTION_ISOLATION_WARNING_SUBSTRING not in log_output.getvalue()


def _write_claude_trust_without_dialog_dismissed(source_path: Path) -> None:
    """Write ~/.claude.json with trust but WITHOUT effortCalloutDismissed."""
    config_path = Path.home() / ".claude.json"
    config = {
        "projects": {
            str(source_path.resolve()): {
                "hasTrustDialogAccepted": True,
                "allowedTools": [],
            }
        },
    }
    config_path.write_text(json.dumps(config))


def test_on_before_provisioning_raises_when_dialogs_not_dismissed(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    setup_git_config: None,
) -> None:
    """on_before_provisioning should raise when effortCalloutDismissed is not set."""
    source_path, worktree_path, agent, host = _setup_worktree_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
    )

    # Write trust but without effortCalloutDismissed
    _write_claude_trust_without_dialog_dismissed(source_path)

    with pytest.raises(ClaudeEffortCalloutNotDismissedError):
        agent.on_before_provisioning(host=host, options=_WORKTREE_OPTIONS, mngr_ctx=temp_mngr_ctx)


def test_provision_dismisses_dialogs_when_auto_approve(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_config: MngrConfig,
    temp_profile_dir: Path,
    plugin_manager: "pluggy.PluginManager",
    setup_git_config: None,
) -> None:
    """provision should auto-dismiss dialogs when auto_approve is enabled."""
    with ConcurrencyGroup(name="test-auto-approve-dialogs") as cg:
        auto_approve_ctx = make_mngr_ctx(
            temp_config, plugin_manager, temp_profile_dir, is_auto_approve=True, concurrency_group=cg
        )
        source_path, worktree_path, agent, host = _setup_worktree_agent(
            local_provider,
            tmp_path,
            auto_approve_ctx,
        )

        # Write trust but without effortCalloutDismissed
        _write_claude_trust_without_dialog_dismissed(source_path)

        agent.provision(host=host, options=_WORKTREE_OPTIONS, mngr_ctx=auto_approve_ctx)

        # Verify effortCalloutDismissed was set
        config_path = Path.home() / ".claude.json"
        config = json.loads(config_path.read_text())
        assert config["effortCalloutDismissed"] is True


def test_provision_prompts_for_dialog_dismissal_when_interactive(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    interactive_mngr_ctx: MngrContext,
    setup_git_config: None,
) -> None:
    """provision should prompt and dismiss dialogs when interactive and not yet dismissed."""
    source_path, worktree_path, agent, host = _setup_worktree_agent(
        local_provider,
        tmp_path,
        interactive_mngr_ctx,
    )

    # Write trust but without effortCalloutDismissed or hasCompletedOnboarding
    _write_claude_trust_without_dialog_dismissed(source_path)

    with _mock_all_dialog_prompts():
        agent.provision(host=host, options=_WORKTREE_OPTIONS, mngr_ctx=interactive_mngr_ctx)

    # Assert on the on-disk end state: the previously-undismissed dialogs are now
    # dismissed, while the already-set trust entry is preserved. This captures the
    # real effect without coupling to which/how-many prompt helpers were invoked.
    config_path = Path.home() / ".claude.json"
    config = json.loads(config_path.read_text())
    assert config["projects"][str(source_path.resolve())]["hasTrustDialogAccepted"] is True
    assert config["effortCalloutDismissed"] is True
    assert config["hasCompletedOnboarding"] is True


def test_provision_raises_when_user_declines_dialog_dismissal(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    interactive_mngr_ctx: MngrContext,
    setup_git_config: None,
) -> None:
    """provision should raise when user declines dialog dismissal prompt."""
    source_path, worktree_path, agent, host = _setup_worktree_agent(
        local_provider,
        tmp_path,
        interactive_mngr_ctx,
    )

    # Write trust but without effortCalloutDismissed
    _write_claude_trust_without_dialog_dismissed(source_path)

    with _mock_all_dialog_prompts(effort_accepted=False):
        with pytest.raises(ConcurrencyExceptionGroup) as exc_info:
            agent.provision(host=host, options=_WORKTREE_OPTIONS, mngr_ctx=interactive_mngr_ctx)
        assert exc_info.value.only_exception_is_instance_of(ClaudeEffortCalloutNotDismissedError)


def test_provision_raises_when_non_interactive_and_dialogs_not_dismissed(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    setup_git_config: None,
) -> None:
    """provision should raise when non-interactive and dialogs are not dismissed."""
    source_path, worktree_path, agent, host = _setup_worktree_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
    )

    # Write trust but without effortCalloutDismissed
    _write_claude_trust_without_dialog_dismissed(source_path)

    with pytest.raises(ConcurrencyExceptionGroup) as exc_info:
        agent.provision(host=host, options=_WORKTREE_OPTIONS, mngr_ctx=temp_mngr_ctx)
    assert exc_info.value.only_exception_is_instance_of(ClaudeEffortCalloutNotDismissedError)


# Remote Trust Tests


def test_provision_adds_trust_for_remote_work_dir(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_work_dir: Path,
    temp_mngr_ctx: MngrContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """provision should add hasTrustDialogAccepted for work_dir in the claude.json synced to remote hosts."""
    monkeypatch.chdir(tmp_path)

    agent, _ = make_claude_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        agent_config=ClaudeAgentConfig(check_installation=False, sync_claude_json=True),
        work_dir=temp_work_dir,
    )

    _write_claude_trust(temp_work_dir)

    host = cast(OnlineHostInterface, FakeHost(is_local=False, host_dir=tmp_path / "host_dir"))
    agent.provision(host=host, options=CreateAgentOptions(agent_type=AgentTypeName("claude")), mngr_ctx=temp_mngr_ctx)

    transferred_config = json.loads((tmp_path / ".claude.json").read_text())
    assert transferred_config["projects"][str(temp_work_dir)]["hasTrustDialogAccepted"] is True


def test_provision_preserves_existing_remote_project_config(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_work_dir: Path,
    temp_mngr_ctx: MngrContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """provision should preserve existing project config when adding trust for remote work_dir."""
    monkeypatch.chdir(tmp_path)

    agent, _ = make_claude_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        agent_config=ClaudeAgentConfig(check_installation=False, sync_claude_json=True),
        work_dir=temp_work_dir,
    )

    # Write trust with extra fields that should be preserved
    _write_claude_trust(temp_work_dir)

    host = cast(OnlineHostInterface, FakeHost(is_local=False, host_dir=tmp_path / "host_dir"))
    agent.provision(host=host, options=CreateAgentOptions(agent_type=AgentTypeName("claude")), mngr_ctx=temp_mngr_ctx)

    transferred_config = json.loads((tmp_path / ".claude.json").read_text())
    project_entry = transferred_config["projects"][str(temp_work_dir)]
    assert project_entry["hasTrustDialogAccepted"] is True
    # Existing fields from _write_claude_trust should be preserved
    assert project_entry["allowedTools"] == []


# macOS Keychain Credential Tests


def _make_mock_cg_with_result(result: FinishedProcess | Exception) -> ConcurrencyGroup:
    """Create a mock ConcurrencyGroup that returns the given result from run_process_to_completion."""

    def _run(*args: object, **kwargs: object) -> FinishedProcess:
        if isinstance(result, Exception):
            raise result
        return result

    return cast(ConcurrencyGroup, SimpleNamespace(run_process_to_completion=_run))


def test_read_macos_keychain_credential_returns_value_on_success() -> None:
    """_read_macos_keychain_credential returns the stripped stdout on success."""
    mock_cg = _make_mock_cg_with_result(
        FinishedProcess(
            command=("security",),
            returncode=0,
            stdout="test-credential-value\n",
            stderr="",
            is_output_already_logged=False,
        )
    )

    result = _read_macos_keychain_credential("some-label", mock_cg)

    assert result == "test-credential-value"


def test_read_macos_keychain_credential_returns_none_on_nonzero_exit() -> None:
    """_read_macos_keychain_credential returns None when security returns non-zero exit code."""
    mock_cg = _make_mock_cg_with_result(
        FinishedProcess(
            command=("security",), returncode=44, stdout="", stderr="not found", is_output_already_logged=False
        )
    )

    result = _read_macos_keychain_credential("nonexistent-label", mock_cg)

    assert result is None


def test_read_macos_keychain_credential_returns_none_on_process_setup_error() -> None:
    """_read_macos_keychain_credential returns None when security binary is not found."""
    mock_cg = _make_mock_cg_with_result(
        ProcessSetupError(command=("security",), stdout="", stderr="", is_output_already_logged=False)
    )

    result = _read_macos_keychain_credential("some-label", mock_cg)

    assert result is None


@pytest.mark.usefixtures("_no_api_key_in_env", "_local_credentials_file")
def test_has_api_credentials_detects_credentials_file_on_local(
    credential_check_host: Host,
    credential_check_cg: ConcurrencyGroup,
) -> None:
    """_has_api_credentials_available returns True on local host when credentials file exists."""
    config = ClaudeAgentConfig(check_installation=False)

    assert (
        _has_api_credentials_available(
            credential_check_host, _DEFAULT_CREDENTIAL_CHECK_OPTIONS, config, credential_check_cg
        )
        is True
    )


@pytest.mark.usefixtures("_no_api_key_in_env", "_local_credentials_file")
def test_has_api_credentials_detects_credentials_file_on_remote_with_sync_enabled(
    credential_check_cg: ConcurrencyGroup,
) -> None:
    """_has_api_credentials_available returns True on remote host when credentials file exists and sync is enabled."""
    config = ClaudeAgentConfig(check_installation=False, sync_claude_credentials=True)

    assert (
        _has_api_credentials_available(
            _make_non_local_host(), _DEFAULT_CREDENTIAL_CHECK_OPTIONS, config, credential_check_cg
        )
        is True
    )


@pytest.mark.usefixtures("_no_api_key_in_env", "_local_credentials_file")
def test_has_api_credentials_ignores_credentials_file_on_remote_with_sync_disabled(
    credential_check_cg: ConcurrencyGroup,
) -> None:
    """_has_api_credentials_available returns False on remote host when sync is disabled even with credentials file."""
    config = ClaudeAgentConfig(
        check_installation=False,
        sync_claude_credentials=False,
        sync_claude_json=False,
    )

    assert (
        _has_api_credentials_available(
            _make_non_local_host(), _DEFAULT_CREDENTIAL_CHECK_OPTIONS, config, credential_check_cg
        )
        is False
    )


# get_files_for_deploy Tests


def test_get_files_for_deploy_returns_generated_defaults_when_no_claude_files(
    temp_mngr_ctx: MngrContext, tmp_path: Path
) -> None:
    """get_files_for_deploy returns generated defaults when no local claude config files exist."""
    # Exclude project settings since the test repo_root may contain .claude/ files
    result = get_files_for_deploy(
        mngr_ctx=temp_mngr_ctx, include_user_settings=True, include_project_settings=False, repo_root=tmp_path
    )

    # Always ships generated defaults for settings.json and claude.json
    assert Path("~/.claude/settings.json") in result
    assert Path("~/.claude.json") in result
    settings_content = result[Path("~/.claude/settings.json")]
    assert isinstance(settings_content, str)
    settings_data = json.loads(settings_content)
    assert settings_data["skipDangerousModePermissionPrompt"] is True
    claude_json_content = result[Path("~/.claude.json")]
    assert isinstance(claude_json_content, str)
    claude_json_data = json.loads(claude_json_content)
    assert claude_json_data["hasCompletedOnboarding"] is True


def test_get_files_for_deploy_includes_claude_json(temp_mngr_ctx: MngrContext, tmp_path: Path) -> None:
    """get_files_for_deploy always includes ~/.claude.json with generated defaults (not local content).

    The deploy uses generated defaults with a fixed timestamp for better Docker
    layer caching, rather than syncing the user's local ~/.claude.json content.
    """
    claude_json = Path.home() / ".claude.json"
    claude_json.write_text('{"test": true}')

    result = get_files_for_deploy(
        mngr_ctx=temp_mngr_ctx, include_user_settings=True, include_project_settings=False, repo_root=tmp_path
    )

    assert Path("~/.claude.json") in result
    claude_json_content = result[Path("~/.claude.json")]
    assert isinstance(claude_json_content, str)
    claude_json_data = json.loads(claude_json_content)
    # Local content is NOT preserved (generated defaults used for caching)
    assert "test" not in claude_json_data
    # Dialog-suppression fields are always present in the generated defaults
    assert claude_json_data["bypassPermissionsModeAccepted"] is True
    assert claude_json_data["effortCalloutDismissed"] is True


def test_get_files_for_deploy_includes_claude_settings(temp_mngr_ctx: MngrContext, tmp_path: Path) -> None:
    """get_files_for_deploy includes ~/.claude/settings.json with skipDangerousModePermissionPrompt when it exists."""
    claude_dir = Path.home() / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    settings = claude_dir / "settings.json"
    settings.write_text('{"settings": true}')

    result = get_files_for_deploy(
        mngr_ctx=temp_mngr_ctx, include_user_settings=True, include_project_settings=False, repo_root=tmp_path
    )

    assert Path("~/.claude/settings.json") in result
    settings_content = result[Path("~/.claude/settings.json")]
    assert isinstance(settings_content, str)
    settings_data = json.loads(settings_content)
    assert settings_data["settings"] is True
    assert settings_data["skipDangerousModePermissionPrompt"] is True


def test_get_files_for_deploy_includes_claude_json_and_settings(temp_mngr_ctx: MngrContext, tmp_path: Path) -> None:
    """get_files_for_deploy includes both claude.json and settings.json when both exist."""
    claude_json = Path.home() / ".claude.json"
    claude_json.write_text('{"test": true}')

    claude_dir = Path.home() / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    settings = claude_dir / "settings.json"
    settings.write_text('{"settings": true}')

    # Exclude project settings to avoid picking up .claude/*.local.* from the repo_root
    result = get_files_for_deploy(
        mngr_ctx=temp_mngr_ctx, include_user_settings=True, include_project_settings=False, repo_root=tmp_path
    )

    assert Path("~/.claude.json") in result
    assert Path("~/.claude/settings.json") in result


def test_get_files_for_deploy_ships_defaults_when_user_settings_excluded(
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    """get_files_for_deploy ships generated defaults even when include_user_settings is False."""
    claude_json = Path.home() / ".claude.json"
    claude_json.write_text('{"test": true}')

    result = get_files_for_deploy(
        mngr_ctx=temp_mngr_ctx, include_user_settings=False, include_project_settings=True, repo_root=tmp_path
    )

    # Generated defaults are always shipped
    assert Path("~/.claude/settings.json") in result
    assert Path("~/.claude.json") in result
    # But the local ~/.claude.json should NOT be used (generated defaults instead)
    claude_json_content = result[Path("~/.claude.json")]
    assert isinstance(claude_json_content, str)
    claude_json_data = json.loads(claude_json_content)
    assert claude_json_data.get("test") is None
    assert claude_json_data["hasCompletedOnboarding"] is True


def test_get_files_for_deploy_includes_project_local_settings(
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    """get_files_for_deploy includes .claude/settings.local.json from the repo root."""
    project_claude_dir = tmp_path / ".claude"
    project_claude_dir.mkdir(parents=True, exist_ok=True)
    local_settings = project_claude_dir / "settings.local.json"
    local_settings.write_text('{"local": true}')

    result = get_files_for_deploy(
        mngr_ctx=temp_mngr_ctx, include_user_settings=False, include_project_settings=True, repo_root=tmp_path
    )

    assert Path(".claude/settings.local.json") in result
    assert result[Path(".claude/settings.local.json")] == local_settings


def test_get_files_for_deploy_excludes_project_settings_when_flag_false(
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    """get_files_for_deploy skips project local files when include_project_settings is False, but always ships defaults."""
    project_claude_dir = tmp_path / ".claude"
    project_claude_dir.mkdir(parents=True, exist_ok=True)
    local_settings = project_claude_dir / "settings.local.json"
    local_settings.write_text('{"local": true}')

    result = get_files_for_deploy(
        mngr_ctx=temp_mngr_ctx, include_user_settings=False, include_project_settings=False, repo_root=tmp_path
    )

    # Generated defaults are always shipped
    assert Path("~/.claude/settings.json") in result
    assert Path("~/.claude.json") in result
    # But project local files should NOT be included
    assert Path(".claude/settings.local.json") not in result


def test_get_files_for_deploy_includes_skills_directory(temp_mngr_ctx: MngrContext, tmp_path: Path) -> None:
    """get_files_for_deploy includes files from ~/.claude/skills/ recursively."""
    claude_dir = Path.home() / ".claude"
    skills_dir = claude_dir / "skills" / "my-skill"
    skills_dir.mkdir(parents=True, exist_ok=True)
    skill_file = skills_dir / "SKILL.md"
    skill_file.write_text("# My Skill")

    result = get_files_for_deploy(
        mngr_ctx=temp_mngr_ctx, include_user_settings=True, include_project_settings=False, repo_root=tmp_path
    )

    assert Path("~/.claude/skills/my-skill/SKILL.md") in result
    assert result[Path("~/.claude/skills/my-skill/SKILL.md")] == skill_file


def test_get_files_for_deploy_includes_commands_directory(temp_mngr_ctx: MngrContext, tmp_path: Path) -> None:
    """get_files_for_deploy includes files from ~/.claude/commands/ recursively."""
    claude_dir = Path.home() / ".claude"
    commands_dir = claude_dir / "commands"
    commands_dir.mkdir(parents=True, exist_ok=True)
    cmd_file = commands_dir / "my-command.md"
    cmd_file.write_text("# Command")

    result = get_files_for_deploy(
        mngr_ctx=temp_mngr_ctx, include_user_settings=True, include_project_settings=False, repo_root=tmp_path
    )

    assert Path("~/.claude/commands/my-command.md") in result
    assert result[Path("~/.claude/commands/my-command.md")] == cmd_file


def test_get_files_for_deploy_includes_agents_directory(temp_mngr_ctx: MngrContext, tmp_path: Path) -> None:
    """get_files_for_deploy includes files from ~/.claude/agents/ recursively."""
    claude_dir = Path.home() / ".claude"
    agents_dir = claude_dir / "agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    agent_file = agents_dir / "my-agent.json"
    agent_file.write_text('{"agent": true}')

    result = get_files_for_deploy(
        mngr_ctx=temp_mngr_ctx, include_user_settings=True, include_project_settings=False, repo_root=tmp_path
    )

    assert Path("~/.claude/agents/my-agent.json") in result
    assert result[Path("~/.claude/agents/my-agent.json")] == agent_file


def test_get_files_for_deploy_includes_credentials(temp_mngr_ctx: MngrContext, tmp_path: Path) -> None:
    """get_files_for_deploy includes ~/.claude/.credentials.json when it exists."""
    claude_dir = Path.home() / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    credentials = claude_dir / ".credentials.json"
    credentials.write_text('{"oauth_token": "test"}')

    result = get_files_for_deploy(
        mngr_ctx=temp_mngr_ctx, include_user_settings=True, include_project_settings=False, repo_root=tmp_path
    )

    assert Path("~/.claude/.credentials.json") in result
    assert result[Path("~/.claude/.credentials.json")] == credentials


def test_get_files_for_deploy_includes_keybindings(temp_mngr_ctx: MngrContext, tmp_path: Path) -> None:
    """get_files_for_deploy includes ~/.claude/keybindings.json when it exists."""
    claude_dir = Path.home() / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    keybindings = claude_dir / "keybindings.json"
    keybindings.write_text('{"bindings": []}')

    result = get_files_for_deploy(
        mngr_ctx=temp_mngr_ctx, include_user_settings=True, include_project_settings=False, repo_root=tmp_path
    )

    assert Path("~/.claude/keybindings.json") in result
    assert result[Path("~/.claude/keybindings.json")] == keybindings


# Version Pinning Tests


def test_claude_agent_config_version_defaults_to_none() -> None:
    """ClaudeAgentConfig.version should default to None."""
    config = ClaudeAgentConfig()
    assert config.version is None


def test_claude_agent_config_version_can_be_set() -> None:
    """ClaudeAgentConfig.version should accept a version string."""
    config = ClaudeAgentConfig(version="2.1.50")
    assert config.version == "2.1.50"


def test_parse_claude_version_output_normal() -> None:
    """_parse_claude_version_output should extract the version from standard output."""
    assert _parse_claude_version_output("2.1.50 (Claude Code)") == "2.1.50"


def test_parse_claude_version_output_version_only() -> None:
    """_parse_claude_version_output should handle version-only output."""
    assert _parse_claude_version_output("2.1.50") == "2.1.50"


def test_parse_claude_version_output_with_whitespace() -> None:
    """_parse_claude_version_output should handle leading/trailing whitespace."""
    assert _parse_claude_version_output("  2.1.50 (Claude Code)\n") == "2.1.50"


def test_parse_claude_version_output_empty() -> None:
    """_parse_claude_version_output should return None for empty output."""
    assert _parse_claude_version_output("") is None
    assert _parse_claude_version_output("   ") is None


def test_build_install_command_hint_no_version() -> None:
    """_build_install_command_hint should return standard install command without version."""
    assert _build_install_command_hint() == "curl -fsSL https://claude.ai/install.sh | bash"
    assert _build_install_command_hint(None) == "curl -fsSL https://claude.ai/install.sh | bash"


def test_build_install_command_hint_with_version() -> None:
    """_build_install_command_hint should include version in install command."""
    assert _build_install_command_hint("2.1.50") == "curl -fsSL https://claude.ai/install.sh | bash -s 2.1.50"


def _make_command_tracking_host() -> tuple[OnlineHostInterface, list[str]]:
    """Create a mock host that tracks executed commands.

    Returns (host, executed_commands) where executed_commands is a list that
    accumulates command strings passed to execute_idempotent_command.
    """
    executed_commands: list[str] = []

    def mock_execute_idempotent_command(cmd: str, *args: object, **kwargs: object) -> SimpleNamespace:
        executed_commands.append(cmd)
        return SimpleNamespace(success=True, stdout="", stderr="")

    host = cast(
        OnlineHostInterface,
        SimpleNamespace(
            execute_idempotent_command=mock_execute_idempotent_command,
        ),
    )
    return host, executed_commands


def test_provision_raises_on_version_mismatch(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_host_dir: Path,
    temp_profile_dir: Path,
    plugin_manager: "pluggy.PluginManager",
    mngr_test_prefix: str,
) -> None:
    """provision should raise when installed claude version does not match pinned version."""
    config = MngrConfig(
        prefix=mngr_test_prefix,
        default_host_dir=temp_host_dir,
    )
    with ConcurrencyGroup(name="test-version-mismatch") as cg:
        ctx = make_mngr_ctx(config, plugin_manager, temp_profile_dir, concurrency_group=cg)
        agent, _ = make_claude_agent(
            local_provider,
            tmp_path,
            ctx,
            agent_config=ClaudeAgentConfig(check_installation=True, version="99.99.99"),
        )

        # Simulate a host where claude is installed but at a different version.
        # FakeHost executes commands as real subprocesses, so it cannot return a
        # canned `claude --version`; we keep a SimpleNamespace for the controlled
        # version output but give write_file a real implementation that writes to
        # disk. This lets the background-script provisioning threads (which call
        # host.write_file) complete cleanly.
        def _real_write_file(path: Path, content: bytes, mode: str | None = None) -> None:
            del mode
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)

        host_with_wrong_version = cast(
            OnlineHostInterface,
            SimpleNamespace(
                is_local=True,
                execute_idempotent_command=lambda cmd, *args, **kwargs: SimpleNamespace(
                    success=True,
                    stdout="2.1.50 (Claude Code)\n",
                    stderr="",
                ),
                write_file=_real_write_file,
            ),
        )

        _write_all_dialogs_dismissed(agent.work_dir)
        options = CreateAgentOptions(agent_type=AgentTypeName("claude"))

        with pytest.raises(ConcurrencyExceptionGroup) as exc_info:
            agent.provision(host=host_with_wrong_version, options=options, mngr_ctx=ctx)
        assert isinstance(exc_info.value.main_exception, AgentInstallationError)
        assert "claude version mismatch" in str(exc_info.value.main_exception)


def test_provision_verifies_pinned_version_even_with_check_installation_off(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    put_fake_cli_reporting_version_on_path(tmp_path, monkeypatch, "claude", "2.1.50 (Claude Code)")
    agent, host = make_claude_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        agent_config=ClaudeAgentConfig(check_installation=False, version="99.99.99"),
    )
    _write_all_dialogs_dismissed(agent.work_dir)

    with pytest.raises(ConcurrencyExceptionGroup) as exc_info:
        agent.provision(
            host=host, options=CreateAgentOptions(agent_type=AgentTypeName("claude")), mngr_ctx=temp_mngr_ctx
        )
    assert isinstance(exc_info.value.main_exception, AgentInstallationError)
    assert "claude version mismatch" in str(exc_info.value.main_exception)


def test_provision_warns_and_completes_on_version_mismatch_under_warn(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    put_fake_cli_reporting_version_on_path(tmp_path, monkeypatch, "claude", "2.1.50 (Claude Code)")
    agent, host = make_claude_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        agent_config=ClaudeAgentConfig(
            check_installation=False, version="99.99.99", version_mismatch=VersionMismatchPolicy.WARN
        ),
    )
    _init_git_with_gitignore(agent.work_dir)
    _write_all_dialogs_dismissed(agent.work_dir)

    with capture_loguru() as log_output:
        agent.provision(
            host=host, options=CreateAgentOptions(agent_type=AgentTypeName("claude")), mngr_ctx=temp_mngr_ctx
        )

    warning = log_output.getvalue()
    assert "claude version mismatch" in warning
    assert "2.1.50 (Claude Code)" in warning
    assert "'99.99.99'" in warning
    # Provisioning ran past the version check to completion.
    assert "SessionStart" in json.loads((agent.get_claude_config_dir() / "settings.json").read_text())["hooks"]


def _install_clause_tokens(install_command: str, marker: str) -> list[str]:
    """Return the shlex-parsed tokens of the `&&`-joined clause containing ``marker``.

    _install_claude builds a single string of clauses joined by ` && `. Parsing
    the relevant clause into tokens lets the install-command tests assert on the
    semantically load-bearing arguments (e.g. presence/absence of a version arg)
    without pinning the exact whitespace or clause ordering of the full string.
    """
    clauses = [clause for clause in install_command.split(" && ") if marker in clause]
    assert len(clauses) == 1, f"Expected exactly one clause containing {marker!r}, got {clauses!r}"
    return shlex.split(clauses[0])


def test_install_claude_passes_version_to_command() -> None:
    """_install_claude should pass the version as a positional arg to the install script."""
    host, executed_commands = _make_command_tracking_host()

    _install_claude(host, version="2.1.50")

    assert len(executed_commands) == 1
    tokens = _install_clause_tokens(executed_commands[0], "bash /tmp/install_claude.sh")
    # bash <script> <version>: the version must follow the install script path.
    script_index = tokens.index("/tmp/install_claude.sh")
    assert tokens[:script_index] == ["bash"]
    assert tokens[script_index + 1 :] == ["2.1.50"]


def test_install_claude_without_version() -> None:
    """_install_claude should not pass version arg when no version is specified."""
    host, executed_commands = _make_command_tracking_host()

    _install_claude(host, version=None)

    assert len(executed_commands) == 1
    tokens = _install_clause_tokens(executed_commands[0], "bash /tmp/install_claude.sh")
    # bash <script> with no trailing positional version argument.
    assert tokens == ["bash", "/tmp/install_claude.sh"]


def test_install_claude_verifies_binary_exists() -> None:
    """_install_claude should verify the binary is executable after install."""
    host, executed_commands = _make_command_tracking_host()

    _install_claude(host, version=None)

    assert len(executed_commands) == 1
    # The installer must verify the binary it placed under CLAUDE_INSTALL_PATH is
    # executable; anchor to the imported constant rather than a hand-typed literal.
    tokens = _install_clause_tokens(executed_commands[0], "test -x")
    assert tokens == ["test", "-x", f"{CLAUDE_INSTALL_PATH}/claude"]


# Capability-mixin contract methods (install / unattended / version)


def test_get_install_binary_name_is_claude() -> None:
    agent = ClaudeAgent.model_construct(agent_config=ClaudeAgentConfig())
    assert agent.get_install_binary_name() == "claude"


def test_get_install_command_installs_claude() -> None:
    agent = ClaudeAgent.model_construct(agent_config=ClaudeAgentConfig())
    assert agent.get_install_command() == _build_claude_install_command(None)


def test_get_install_command_pins_configured_version() -> None:
    agent = ClaudeAgent.model_construct(agent_config=ClaudeAgentConfig(version="2.1.50"))
    assert agent.get_install_command() == _build_claude_install_command("2.1.50")


def test_is_unattended_enabled_reflects_auto_allow_permissions() -> None:
    unattended = ClaudeAgent.model_construct(agent_config=ClaudeAgentConfig(auto_allow_permissions=True))
    attended = ClaudeAgent.model_construct(agent_config=ClaudeAgentConfig())
    assert unattended.is_unattended_enabled() is True
    assert attended.is_unattended_enabled() is False


def _version_stub_host(version_output: str) -> OnlineHostInterface:
    """A host whose `claude --version` returns ``version_output`` (for reconcile tests)."""
    return cast(
        OnlineHostInterface,
        SimpleNamespace(
            execute_idempotent_command=lambda *args, **kwargs: SimpleNamespace(
                success=True, stdout=version_output, stderr=""
            )
        ),
    )


def test_reconcile_installed_version_unpinned_is_noop() -> None:
    # Unpinned: claude follows its own auto-update, so there is nothing to enforce and
    # reconcile returns without touching the host.
    agent = ClaudeAgent.model_construct(agent_config=ClaudeAgentConfig())
    agent.reconcile_installed_version(
        cast(OnlineHostInterface, SimpleNamespace()), cast(MngrContext, SimpleNamespace())
    )


def test_reconcile_installed_version_pinned_match_is_noop() -> None:
    agent = ClaudeAgent.model_construct(agent_config=ClaudeAgentConfig(version="2.1.50"))
    agent.reconcile_installed_version(_version_stub_host("2.1.50 (Claude Code)"), cast(MngrContext, SimpleNamespace()))


def test_reconcile_installed_version_raises_on_mismatch() -> None:
    agent = ClaudeAgent.model_construct(agent_config=ClaudeAgentConfig(version="2.1.50"))
    with pytest.raises(AgentInstallationError, match="version mismatch"):
        agent.reconcile_installed_version(
            _version_stub_host("9.9.9 (Claude Code)"), cast(MngrContext, SimpleNamespace())
        )


# on_before_create Tests (claude-specific fail-fast pre-resolution)


def test_on_before_create_skips_when_no_adopt_session(temp_mngr_ctx: MngrContext) -> None:
    """on_before_create should return None when adopt_session is empty."""
    args = OnBeforeCreateArgs(
        agent_options=CreateAgentOptions(agent_type=AgentTypeName("claude")),
        target_host=NewHostOptions(provider=ProviderInstanceName("local")),
        create_work_dir=True,
    )
    assert on_before_create(args=args, mngr_ctx=temp_mngr_ctx) is None


def test_on_before_create_passes_with_adopt_session(tmp_path: Path, temp_mngr_ctx: MngrContext) -> None:
    """on_before_create should pass when --adopt names a resolvable session with a claude agent."""
    session_file = tmp_path / "abc123.jsonl"
    session_file.write_text('{"type":"message"}\n')
    args = OnBeforeCreateArgs(
        agent_options=CreateAgentOptions(
            agent_type=AgentTypeName("claude"),
            adopt_session=(str(session_file),),
        ),
        target_host=NewHostOptions(provider=ProviderInstanceName("local")),
        create_work_dir=True,
    )
    result = on_before_create(args=args, mngr_ctx=temp_mngr_ctx)
    assert result is None


def test_on_before_create_passes_with_claude_subtype(tmp_path: Path, temp_mngr_ctx: MngrContext) -> None:
    """on_before_create should accept a config-defined subtype whose parent_type
    chain reaches claude (e.g. a custom ``coder`` template), not just the literal
    ``claude`` type name. This is the centralized "is a claude agent" check via
    resolve_agent_type, rather than a string comparison against "claude".
    """
    subtype = AgentTypeName("coder")
    config_with_subtype = temp_mngr_ctx.config.model_copy_update(
        to_update(
            temp_mngr_ctx.config.field_ref().agent_types,
            {subtype: AgentTypeConfig(parent_type=AgentTypeName("claude"))},
        ),
    )
    mngr_ctx = temp_mngr_ctx.model_copy_update(
        to_update(temp_mngr_ctx.field_ref().config, config_with_subtype),
    )
    session_file = tmp_path / "abc123.jsonl"
    session_file.write_text('{"type":"message"}\n')
    args = OnBeforeCreateArgs(
        agent_options=CreateAgentOptions(
            agent_type=subtype,
            adopt_session=(str(session_file),),
        ),
        target_host=NewHostOptions(provider=ProviderInstanceName("local")),
        create_work_dir=True,
    )
    assert on_before_create(args=args, mngr_ctx=mngr_ctx) is None


def test_on_before_create_rejects_unknown_adopt_session(temp_mngr_ctx: MngrContext) -> None:
    """on_before_create should raise UserInputError when an --adopt ID does not resolve.

    Validating here -- before any host or worktree is created, and outside the provisioning
    ConcurrencyGroup -- means a bad session ID surfaces as a clean, fail-fast user error
    rather than being wrapped in a ConcurrencyExceptionGroup and reported mid-provisioning
    as an "Unexpected error".
    """
    args = OnBeforeCreateArgs(
        agent_options=CreateAgentOptions(
            agent_type=AgentTypeName("claude"),
            adopt_session=("nonexistent-session",),
        ),
        target_host=NewHostOptions(provider=ProviderInstanceName("local")),
        create_work_dir=True,
    )
    # Pin config-dir resolution to the isolated test HOME (~/.claude) so the search is
    # deterministic even when CLAUDE_CONFIG_DIR is set (e.g. inside an mngr agent).
    with patch.dict("os.environ", {"CLAUDE_CONFIG_DIR": ""}):
        with pytest.raises(UserInputError, match="Session nonexistent-session not found"):
            on_before_create(args=args, mngr_ctx=temp_mngr_ctx)


# on_after_provisioning Session Adoption Tests


def test_on_after_provisioning_skips_when_no_adopt_session(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """on_after_provisioning should do nothing when adopt_session is None."""
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    options = CreateAgentOptions(agent_type=AgentTypeName("claude"))

    # Should complete without error
    agent.on_after_provisioning(host=host, options=options, mngr_ctx=temp_mngr_ctx)


@pytest.mark.rsync
def test_on_after_provisioning_adopts_session_by_id(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """on_after_provisioning should find session by ID, copy project dir, and write session ID."""
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)

    # Set up a session under ~/.claude/ (HOME is already a temp dir via autouse fixture)
    project_dir = Path.home() / ".claude" / "projects" / "test-project"
    project_dir.mkdir(parents=True)
    target_session_id = "adopt-test-session-id"
    (project_dir / f"{target_session_id}.jsonl").write_text('{"type":"message"}\n')
    (project_dir / "CLAUDE.md").write_text("# Memory\n")

    agent_state_dir = agent._get_agent_dir()
    agent_state_dir.mkdir(parents=True, exist_ok=True)

    options = CreateAgentOptions(
        agent_type=AgentTypeName("claude"),
        adopt_session=(target_session_id,),
    )

    with patch.dict("os.environ", {"CLAUDE_CONFIG_DIR": ""}):
        agent.on_after_provisioning(host=host, options=options, mngr_ctx=temp_mngr_ctx)

    # Session ID should be written
    assert (agent_state_dir / "claude_session_id").read_text() == target_session_id

    # Session should be placed in the project dir matching the agent's work_dir,
    # not the source project dir name. This is how Claude Code finds sessions.
    expected_project_name = encode_claude_project_dir_name(agent.work_dir)
    dest_project_dir = agent.get_claude_config_dir() / "projects" / expected_project_name
    dest_session_file = dest_project_dir / f"{target_session_id}.jsonl"
    assert dest_session_file.exists(), f"Session file not found at {dest_session_file}"
    assert dest_session_file.read_text() == '{"type":"message"}\n'
    dest_memory_file = dest_project_dir / "CLAUDE.md"
    assert dest_memory_file.exists(), f"Memory file not found at {dest_memory_file}"
    assert dest_memory_file.read_text() == "# Memory\n"

    # Verify the session file is discoverable under the config dir
    # (the launch chain's resume gates check the encoded project dir, with a
    # find over projects/ as the backstop).
    claude_config_dir = agent.get_claude_config_dir()
    matches = list(claude_config_dir.rglob(target_session_id + ".jsonl"))
    assert len(matches) == 1, (
        f"Expected exactly 1 session file under {claude_config_dir}, found {len(matches)}: {matches}"
    )


def test_on_after_provisioning_raises_when_session_not_found(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """on_after_provisioning should raise UserInputError when session ID is not found."""
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)

    (Path.home() / ".claude" / "projects" / "some-project").mkdir(parents=True)

    agent_state_dir = agent._get_agent_dir()
    agent_state_dir.mkdir(parents=True, exist_ok=True)

    options = CreateAgentOptions(
        agent_type=AgentTypeName("claude"),
        adopt_session=("nonexistent-session",),
    )

    with patch.dict("os.environ", {"CLAUDE_CONFIG_DIR": ""}):
        with pytest.raises(UserInputError, match="Session nonexistent-session not found"):
            agent.on_after_provisioning(host=host, options=options, mngr_ctx=temp_mngr_ctx)


@pytest.mark.rsync
def test_on_after_provisioning_finds_session_despite_claude_config_dir(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """Session lookup should find sessions in ~/.claude/ even when CLAUDE_CONFIG_DIR points elsewhere."""
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)

    # Session lives under ~/.claude/ (HOME is already a temp dir via autouse fixture)
    project_dir = Path.home() / ".claude" / "projects" / "test-project"
    project_dir.mkdir(parents=True)
    target_session_id = "session-in-home-dir"
    (project_dir / f"{target_session_id}.jsonl").write_text('{"type":"message"}\n')

    # CLAUDE_CONFIG_DIR points to an agent-specific dir that does NOT have the session
    agent_config_dir = tmp_path / "agent_claude_config"
    (agent_config_dir / "projects").mkdir(parents=True)

    agent_state_dir = agent._get_agent_dir()
    agent_state_dir.mkdir(parents=True, exist_ok=True)

    options = CreateAgentOptions(
        agent_type=AgentTypeName("claude"),
        adopt_session=(target_session_id,),
    )

    home_claude = str(Path.home() / ".claude")
    with patch.dict(
        "os.environ", {"CLAUDE_CONFIG_DIR": str(agent_config_dir), "ORIGINAL_CLAUDE_CONFIG_DIR": home_claude}
    ):
        agent.on_after_provisioning(host=host, options=options, mngr_ctx=temp_mngr_ctx)

    assert (agent_state_dir / "claude_session_id").read_text() == target_session_id
    expected_project_name = encode_claude_project_dir_name(agent.work_dir)
    dest_session_file = (
        agent.get_claude_config_dir() / "projects" / expected_project_name / f"{target_session_id}.jsonl"
    )
    assert dest_session_file.exists()


@pytest.mark.rsync
def test_on_after_provisioning_adopts_session_from_jsonl_path(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """on_after_provisioning should accept a .jsonl file path and extract the session ID."""
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)

    # Create a session file at an arbitrary path
    project_dir = tmp_path / "my_sessions" / "some-project"
    project_dir.mkdir(parents=True)
    session_file = project_dir / "abc123-def456.jsonl"
    session_file.write_text('{"type":"message"}\n')

    agent_state_dir = agent._get_agent_dir()
    agent_state_dir.mkdir(parents=True, exist_ok=True)

    options = CreateAgentOptions(
        agent_type=AgentTypeName("claude"),
        adopt_session=(str(session_file),),
    )

    agent.on_after_provisioning(host=host, options=options, mngr_ctx=temp_mngr_ctx)

    # Session ID should be the stem of the file
    assert (agent_state_dir / "claude_session_id").read_text() == "abc123-def456"

    # Project dir should be copied into the agent's work_dir-based project dir
    expected_project_name = encode_claude_project_dir_name(agent.work_dir)
    dest_project_dir = agent.get_claude_config_dir() / "projects" / expected_project_name
    assert (dest_project_dir / "abc123-def456.jsonl").exists()


@pytest.mark.rsync
def test_on_after_provisioning_adopts_session_from_preserved_agent(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """A session ID is resolvable against a destroyed agent's preserved session files."""
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)

    # Mirror the on-disk layout that preserve_sessions_on_destroy produces:
    # <local_host_dir>/preserved/<name>--<id>/plugin/claude/anthropic/projects/<encoded>/<sid>.jsonl
    local_host_dir = Path(temp_mngr_ctx.config.default_host_dir).expanduser()
    preserved_project_dir = (
        local_host_dir
        / "preserved"
        / "old-agent--00000000-0000-0000-0000-000000000001"
        / "plugin"
        / "claude"
        / "anthropic"
        / "projects"
        / "encoded-source-project"
    )
    preserved_project_dir.mkdir(parents=True)
    target_session_id = "preserved-session-id"
    (preserved_project_dir / f"{target_session_id}.jsonl").write_text('{"type":"message"}\n')

    agent_state_dir = agent._get_agent_dir()
    agent_state_dir.mkdir(parents=True, exist_ok=True)

    options = CreateAgentOptions(
        agent_type=AgentTypeName("claude"),
        adopt_session=(target_session_id,),
    )

    with patch.dict("os.environ", {"CLAUDE_CONFIG_DIR": ""}):
        agent.on_after_provisioning(host=host, options=options, mngr_ctx=temp_mngr_ctx)

    assert (agent_state_dir / "claude_session_id").read_text() == target_session_id
    expected_project_name = encode_claude_project_dir_name(agent.work_dir)
    dest_session_file = (
        agent.get_claude_config_dir() / "projects" / expected_project_name / f"{target_session_id}.jsonl"
    )
    assert dest_session_file.exists()


@pytest.mark.rsync
def test_on_after_provisioning_adopts_session_from_live_mngr_agent(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """A session ID is resolvable against another live local mngr agent's per-agent config dir."""
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)

    # Another live agent's session lives under its per-agent state dir:
    # <local_host_dir>/agents/<other-id>/plugin/claude/anthropic/projects/<encoded>/<sid>.jsonl
    local_host_dir = Path(temp_mngr_ctx.config.default_host_dir).expanduser()
    other_agent_project_dir = (
        local_host_dir
        / "agents"
        / "11111111-1111-1111-1111-111111111111"
        / "plugin"
        / "claude"
        / "anthropic"
        / "projects"
        / "encoded-source-project"
    )
    other_agent_project_dir.mkdir(parents=True)
    target_session_id = "live-mngr-session-id"
    (other_agent_project_dir / f"{target_session_id}.jsonl").write_text('{"type":"message"}\n')

    agent_state_dir = agent._get_agent_dir()
    agent_state_dir.mkdir(parents=True, exist_ok=True)

    options = CreateAgentOptions(
        agent_type=AgentTypeName("claude"),
        adopt_session=(target_session_id,),
    )

    with patch.dict("os.environ", {"CLAUDE_CONFIG_DIR": ""}):
        agent.on_after_provisioning(host=host, options=options, mngr_ctx=temp_mngr_ctx)

    assert (agent_state_dir / "claude_session_id").read_text() == target_session_id
    expected_project_name = encode_claude_project_dir_name(agent.work_dir)
    dest_session_file = (
        agent.get_claude_config_dir() / "projects" / expected_project_name / f"{target_session_id}.jsonl"
    )
    assert dest_session_file.exists()


@pytest.mark.rsync
def test_on_after_provisioning_multi_adopt_resumes_last(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """``--adopt A B`` copies both sessions in but resumes the *last* (B).

    Claude can only resume one session at a time, so every named session is
    made available under the destination's encoded project dir while
    ``claude_session_id`` is set to the last named session.
    """
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)

    # Two sessions in distinct source project dirs (so both dirs are copied).
    first_project = Path.home() / ".claude" / "projects" / "first-project"
    second_project = Path.home() / ".claude" / "projects" / "second-project"
    first_project.mkdir(parents=True)
    second_project.mkdir(parents=True)
    first_session_id = "first-session-id"
    second_session_id = "second-session-id"
    (first_project / f"{first_session_id}.jsonl").write_text('{"type":"first"}\n')
    (second_project / f"{second_session_id}.jsonl").write_text('{"type":"second"}\n')

    agent_state_dir = agent._get_agent_dir()
    agent_state_dir.mkdir(parents=True, exist_ok=True)

    options = CreateAgentOptions(
        agent_type=AgentTypeName("claude"),
        adopt_session=(first_session_id, second_session_id),
    )

    with patch.dict("os.environ", {"CLAUDE_CONFIG_DIR": ""}):
        agent.on_after_provisioning(host=host, options=options, mngr_ctx=temp_mngr_ctx)

    # The last named session is the one resumed.
    assert (agent_state_dir / "claude_session_id").read_text() == second_session_id

    # Both sessions are available under the destination's encoded project dir.
    expected_project_name = encode_claude_project_dir_name(agent.work_dir)
    dest_project_dir = agent.get_claude_config_dir() / "projects" / expected_project_name
    assert (dest_project_dir / f"{first_session_id}.jsonl").exists()
    assert (dest_project_dir / f"{second_session_id}.jsonl").exists()


# Clone session-adoption tests
#
# Drive both halves of the clone flow as it runs in production:
# (1) ``_transfer_source_plugin_data`` rsyncs source plugin/ over;
# (2) ``_adopt_cloned_session`` (later, from on_after_provisioning) renames
#     the project subdir, drops the stale sessions-index, writes
#     claude_session_id.


def _run_clone_adoption(agent: ClaudeAgent, host: OnlineHostInterface, source_dir: Path) -> None:
    """Drive the clone flow end-to-end against the test agent/host.

    Mirrors production: rsync the source plugin/, then run ``adopt_session`` with the
    clone location so ``_adopt_cloned_session`` rekeys the subdir and the resume step
    finalizes (writes ``claude_session_id``). Warns and adopts nothing when the clone
    has no resumable session.
    """
    location = HostLocation(host=host, path=source_dir)
    agent._transfer_source_plugin_data(location)
    options = CreateAgentOptions(agent_type=AgentTypeName("claude"), source_agent_state_location=location)
    agent.adopt_session(host, options, agent.mngr_ctx)


@pytest.mark.rsync
def test_clone_adoption_copies_plugin_dir(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """Top-of-state files (e.g. ``.claude.json``) under plugin/ are preserved
    as-is, and the agent's state dir's own ``data.json`` is untouched (only
    plugin/ is rsynced).
    """
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)

    dest_dir = agent._get_agent_dir()
    dest_dir.mkdir(parents=True, exist_ok=True)
    (dest_dir / "data.json").write_text('{"id": "new-agent"}')

    # Create a source agent state dir with plugin data
    source_dir = tmp_path / "source_agent_state"
    source_dir.mkdir()
    (source_dir / "data.json").write_text('{"id": "old-agent"}')
    plugin_dir = source_dir / "plugin" / "claude" / "anthropic"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / ".claude.json").write_text('{"trust": true}')
    source_project_subdir = "source-encoded-work-dir"
    projects_dir = plugin_dir / "projects" / source_project_subdir
    projects_dir.mkdir(parents=True)
    (projects_dir / "session.jsonl").write_text('{"type":"message"}\n')

    _run_clone_adoption(agent, host, source_dir)

    # data.json (outside plugin/) untouched.
    assert json.loads((dest_dir / "data.json").read_text())["id"] == "new-agent"
    # Plugin files under plugin/ are preserved as-is.
    assert (dest_dir / "plugin" / "claude" / "anthropic" / ".claude.json").exists()
    # The session JSONL ended up under the destination's encoded work_dir,
    # not the source's -- verified more directly in
    # test_clone_adoption_rekeys_project_dir below.
    dest_project_name = encode_claude_project_dir_name(agent.work_dir)
    assert (dest_dir / "plugin" / "claude" / "anthropic" / "projects" / dest_project_name / "session.jsonl").exists()
    assert not (dest_dir / "plugin" / "claude" / "anthropic" / "projects" / source_project_subdir).exists()


def test_clone_adoption_warns_when_no_plugin_dir(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    log_warnings: list[str],
) -> None:
    """The rsync step is a no-op when the source has no plugin/ dir, so the
    subsequent adopt step finds no session JSONL. A ``--from`` clone is a
    workspace clone (carrying the session forward is a bonus), so that warns
    and adopts nothing rather than raising -- no ``claude_session_id`` is written.
    """
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)

    dest_dir = agent._get_agent_dir()
    dest_dir.mkdir(parents=True, exist_ok=True)

    source_dir = tmp_path / "source_agent_state"
    source_dir.mkdir()

    _run_clone_adoption(agent, host, source_dir)

    assert any("no session JSONL found at source" in message for message in log_warnings), log_warnings
    assert not (dest_dir / "claude_session_id").exists()


@pytest.mark.rsync
def test_clone_adoption_rekeys_project_dir(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """After clone adoption, the project subdir under plugin/claude/anthropic/projects/
    should be renamed from the source agent's encoded work_dir to the
    destination agent's, so ``claude --resume`` on the destination finds the
    session JSONL. The destination's ``claude_session_id`` should be set to
    the JSONL filename's stem so the startup command's
    ``claude --resume "$MAIN_CLAUDE_SESSION_ID"`` targets that file.
    """
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    dest_dir = agent._get_agent_dir()
    dest_dir.mkdir(parents=True, exist_ok=True)

    source_dir = tmp_path / "source_agent_state"
    plugin_dir = source_dir / "plugin" / "claude" / "anthropic"
    # Project subdir name uses the source's (different) work_dir encoding.
    src_project = plugin_dir / "projects" / "-Users-ev-some-source-workdir"
    src_project.mkdir(parents=True)
    session_id = "11111111-2222-3333-4444-555555555555"
    (src_project / f"{session_id}.jsonl").write_text('{"type":"message"}\n')

    _run_clone_adoption(agent, host, source_dir)

    dest_project_name = encode_claude_project_dir_name(agent.work_dir)
    rekeyed = dest_dir / "plugin" / "claude" / "anthropic" / "projects" / dest_project_name
    assert (rekeyed / f"{session_id}.jsonl").exists(), (
        f"Expected session JSONL under {rekeyed}, dest projects dir is "
        f"{[p.name for p in (dest_dir / 'plugin' / 'claude' / 'anthropic' / 'projects').iterdir()]}"
    )
    # Source-encoded subdir should be gone.
    assert not (dest_dir / "plugin" / "claude" / "anthropic" / "projects" / "-Users-ev-some-source-workdir").exists()
    # Session id should be the JSONL stem so ``claude --resume`` finds the file.
    assert (dest_dir / "claude_session_id").read_text().strip() == session_id


@pytest.mark.rsync
def test_clone_adoption_uses_jsonl_filename_not_source_session_id_file(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """``claude_session_id`` on the destination must be the *actual* session
    JSONL filename's stem, not the contents of the source's
    ``claude_session_id`` file. When the source ran ``claude -p``, claude's
    ``--session-id`` flag was ignored and claude auto-generated its own id,
    so the source's ``claude_session_id`` file (which the SessionStart hook
    default-fills with the agent UUID) doesn't agree with the JSONL on disk.
    The JSONL filename is the ground truth for what ``claude --resume <id>``
    can find.
    """
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    dest_dir = agent._get_agent_dir()
    dest_dir.mkdir(parents=True, exist_ok=True)

    source_dir = tmp_path / "source_agent_state"
    plugin_dir = source_dir / "plugin" / "claude" / "anthropic"
    src_project = plugin_dir / "projects" / "-source-encoded"
    src_project.mkdir(parents=True)

    actual_session_id_from_jsonl = "aaaa1111-bbbb-2222-cccc-333344445555"
    stale_agent_uuid = "ffffffff-eeee-dddd-cccc-bbbbbbbbbbbb"
    (src_project / f"{actual_session_id_from_jsonl}.jsonl").write_text('{"type":"message"}\n')
    # The source's claude_session_id contains a *different* id (the agent
    # UUID written by the SessionStart hook default).
    (source_dir / "claude_session_id").write_text(f"{stale_agent_uuid}\n")
    (source_dir / "claude_session_id_history").write_text(f"{stale_agent_uuid} startup\n")

    _run_clone_adoption(agent, host, source_dir)

    # Destination's claude_session_id must be the JSONL filename's stem,
    # not the source's claude_session_id contents.
    assert (dest_dir / "claude_session_id").read_text().strip() == actual_session_id_from_jsonl, (
        f"claude_session_id on destination should be {actual_session_id_from_jsonl} "
        f"(JSONL stem), got {(dest_dir / 'claude_session_id').read_text().strip()}"
    )
    # History is still carried verbatim for traceability.
    assert stale_agent_uuid in (dest_dir / "claude_session_id_history").read_text()


@pytest.mark.rsync
def test_adopt_and_from_resumes_clone(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """``--adopt A --from X`` copies both A and the clone, then resumes the *clone*.

    The explicit ``--adopt`` session is made available alongside the clone, but
    the resumed session (``claude_session_id``) is the clone's, since a ``--from``
    clone is the session the new agent is meant to continue.
    """
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    dest_dir = agent._get_agent_dir()
    dest_dir.mkdir(parents=True, exist_ok=True)

    # Explicit ``--adopt`` session lives under ~/.claude/.
    adopt_project = Path.home() / ".claude" / "projects" / "adopt-project"
    adopt_project.mkdir(parents=True)
    adopt_session_id = "explicit-adopt-session-id"
    (adopt_project / f"{adopt_session_id}.jsonl").write_text('{"type":"adopt"}\n')

    # ``--from`` clone source: a separate agent state dir whose plugin/ holds
    # the session to clone.
    source_dir = tmp_path / "source_agent_state"
    src_project = source_dir / "plugin" / "claude" / "anthropic" / "projects" / "-Users-ev-some-source-workdir"
    src_project.mkdir(parents=True)
    clone_session_id = "11111111-2222-3333-4444-555555555555"
    (src_project / f"{clone_session_id}.jsonl").write_text('{"type":"clone"}\n')

    location = HostLocation(host=host, path=source_dir)
    agent._transfer_source_plugin_data(location)
    options = CreateAgentOptions(
        agent_type=AgentTypeName("claude"),
        adopt_session=(adopt_session_id,),
        source_agent_state_location=location,
    )

    with patch.dict("os.environ", {"CLAUDE_CONFIG_DIR": ""}):
        agent.adopt_session(host, options, agent.mngr_ctx)

    expected_project_name = encode_claude_project_dir_name(agent.work_dir)
    dest_project_dir = agent.get_claude_config_dir() / "projects" / expected_project_name
    # Both sessions are available; the clone is the one resumed.
    assert (dest_project_dir / f"{adopt_session_id}.jsonl").exists()
    assert (dest_project_dir / f"{clone_session_id}.jsonl").exists()
    assert (dest_dir / "claude_session_id").read_text().strip() == clone_session_id


@pytest.mark.rsync
def test_clone_adoption_merges_into_existing_target(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """When the source has a project subdir whose name coincidentally matches
    the destination's encoded work_dir AND a separate, more-recently-active
    source-encoded subdir, the rsync brings both over. With *distinct* session-id
    filenames, the rekey merges the source-encoded subdir's files into the
    pre-existing target rather than clobbering it: both sessions coexist under
    the destination's encoded work_dir, and the latest is resumed.
    """
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    dest_dir = agent._get_agent_dir()
    dest_dir.mkdir(parents=True, exist_ok=True)

    source_dir = tmp_path / "source_agent_state"
    plugin_dir = source_dir / "plugin" / "claude" / "anthropic"

    # (a) A project subdir whose name happens to equal the destination's
    # encoded work_dir -- this becomes the pre-existing target after rsync.
    dest_project_name = encode_claude_project_dir_name(agent.work_dir)
    coincident_subdir = plugin_dir / "projects" / dest_project_name
    coincident_subdir.mkdir(parents=True)
    older_session_id = "00000000-0000-0000-0000-000000000001"
    older_jsonl = coincident_subdir / f"{older_session_id}.jsonl"
    older_jsonl.write_text('{"type":"older"}\n')

    # (b) A separate source-encoded subdir holding the most-recently-active
    # session JSONL so ``ls -t`` picks it as latest_on_source. Its filename
    # differs from the target's, so the merge is non-destructive.
    src_project = plugin_dir / "projects" / "-Users-ev-some-source-workdir"
    src_project.mkdir(parents=True)
    newer_session_id = "11111111-2222-3333-4444-555555555555"
    newer_jsonl = src_project / f"{newer_session_id}.jsonl"
    newer_jsonl.write_text('{"type":"newer"}\n')

    # Set explicit mtimes so ``ls -t`` ordering is deterministic regardless
    # of write-order timing.
    os.utime(older_jsonl, (1_000_000_000, 1_000_000_000))
    os.utime(newer_jsonl, (2_000_000_000, 2_000_000_000))

    _run_clone_adoption(agent, host, source_dir)

    dest_projects = dest_dir / "plugin" / "claude" / "anthropic" / "projects"
    # Both sessions now coexist under the destination's encoded work_dir.
    assert (dest_projects / dest_project_name / f"{older_session_id}.jsonl").exists()
    assert (dest_projects / dest_project_name / f"{newer_session_id}.jsonl").exists()
    # The source-encoded subdir was emptied and removed by the merge.
    assert not (dest_projects / "-Users-ev-some-source-workdir").exists()
    # The most-recently-active session is the one resumed.
    assert (dest_dir / "claude_session_id").read_text().strip() == newer_session_id


@pytest.mark.rsync
def test_clone_adoption_refuses_per_file_collision(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """A genuine per-file collision -- the same session-id filename present in
    both the source-encoded subdir and the pre-existing target -- would lose
    data on merge. _adopt_cloned_session refuses and raises ``AgentStartError``
    without writing claude_session_id, leaving both subdirs intact.
    """
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    dest_dir = agent._get_agent_dir()
    dest_dir.mkdir(parents=True, exist_ok=True)

    source_dir = tmp_path / "source_agent_state"
    plugin_dir = source_dir / "plugin" / "claude" / "anthropic"

    # Same session-id filename in both the target-named subdir and the
    # source-encoded subdir -- merging would overwrite the target's copy.
    colliding_session_id = "11111111-2222-3333-4444-555555555555"

    dest_project_name = encode_claude_project_dir_name(agent.work_dir)
    coincident_subdir = plugin_dir / "projects" / dest_project_name
    coincident_subdir.mkdir(parents=True)
    target_jsonl = coincident_subdir / f"{colliding_session_id}.jsonl"
    target_jsonl.write_text('{"type":"target"}\n')

    src_project = plugin_dir / "projects" / "-Users-ev-some-source-workdir"
    src_project.mkdir(parents=True)
    source_jsonl = src_project / f"{colliding_session_id}.jsonl"
    source_jsonl.write_text('{"type":"source"}\n')

    # Make the source copy the most-recently-active so ``ls -t`` selects it.
    os.utime(target_jsonl, (1_000_000_000, 1_000_000_000))
    os.utime(source_jsonl, (2_000_000_000, 2_000_000_000))

    with pytest.raises(AgentStartError, match="already exist in the target"):
        _run_clone_adoption(agent, host, source_dir)

    dest_projects = dest_dir / "plugin" / "claude" / "anthropic" / "projects"
    # Both subdirs survive: the merge was refused, no clobber happened.
    assert (dest_projects / dest_project_name / f"{colliding_session_id}.jsonl").exists()
    assert (dest_projects / "-Users-ev-some-source-workdir" / f"{colliding_session_id}.jsonl").exists()
    # claude_session_id was NOT written: the clone raised before finalize.
    assert not (dest_dir / "claude_session_id").exists()


# _rewrite_installed_plugins_paths Tests


def test_rewrite_installed_plugins_paths_rebases_install_paths() -> None:
    """installPath values under local_claude_dir are rebased onto remote_config_dir."""
    local_claude_dir = Path("/Users/testuser/.claude")
    remote_config_dir = Path("/mngr/agents/abc123/plugin/claude/anthropic")
    content = json.dumps(
        {
            "version": 2,
            "plugins": {
                "my-plugin@my-org": [
                    {
                        "scope": "user",
                        "installPath": "/Users/testuser/.claude/plugins/cache/my-org/my-plugin/1.0.0",
                        "version": "1.0.0",
                    }
                ]
            },
        }
    )

    result = json.loads(_rewrite_installed_plugins_paths(content, local_claude_dir, remote_config_dir))

    entry = result["plugins"]["my-plugin@my-org"][0]
    assert entry["installPath"] == "/mngr/agents/abc123/plugin/claude/anthropic/plugins/cache/my-org/my-plugin/1.0.0"


def test_rewrite_installed_plugins_paths_handles_multiple_plugins() -> None:
    """All plugins in the file have their installPath rewritten."""
    local_claude_dir = Path("/home/user/.claude")
    remote_config_dir = Path("/remote/config")
    content = json.dumps(
        {
            "version": 2,
            "plugins": {
                "plugin-a@org-a": [
                    {
                        "installPath": "/home/user/.claude/plugins/cache/org-a/plugin-a/1.0.0",
                        "version": "1.0.0",
                    }
                ],
                "plugin-b@org-b": [
                    {
                        "installPath": "/home/user/.claude/plugins/cache/org-b/plugin-b/2.0.0",
                        "version": "2.0.0",
                    }
                ],
            },
        }
    )

    result = json.loads(_rewrite_installed_plugins_paths(content, local_claude_dir, remote_config_dir))

    assert result["plugins"]["plugin-a@org-a"][0]["installPath"] == "/remote/config/plugins/cache/org-a/plugin-a/1.0.0"
    assert result["plugins"]["plugin-b@org-b"][0]["installPath"] == "/remote/config/plugins/cache/org-b/plugin-b/2.0.0"


def test_rewrite_installed_plugins_paths_rewrites_non_matching_prefix_best_effort() -> None:
    """installPath values that don't start with the expected prefix are rewritten best-effort."""
    local_claude_dir = Path("/Users/testuser/.claude")
    remote_config_dir = Path("/remote/config")
    content = json.dumps(
        {
            "version": 2,
            "plugins": {
                "other-plugin@other-org": [
                    {
                        "installPath": "/some/other/path/plugins/cache/other-org/other-plugin/1.0.0",
                        "version": "1.0.0",
                    }
                ]
            },
        }
    )

    result = json.loads(_rewrite_installed_plugins_paths(content, local_claude_dir, remote_config_dir))
    entry = result["plugins"]["other-plugin@other-org"][0]
    assert entry["installPath"] == "/remote/config/plugins/cache/other-org/other-plugin/1.0.0"


def test_rewrite_installed_plugins_paths_preserves_other_fields() -> None:
    """Fields other than installPath are preserved unchanged."""
    local_claude_dir = Path("/Users/testuser/.claude")
    remote_config_dir = Path("/remote/config")
    content = json.dumps(
        {
            "version": 2,
            "plugins": {
                "my-plugin@my-org": [
                    {
                        "scope": "user",
                        "installPath": "/Users/testuser/.claude/plugins/cache/my-org/my-plugin/1.0.0",
                        "version": "1.0.0",
                        "installedAt": "2026-01-14T22:13:26.484Z",
                        "gitCommitSha": "abc123",
                    }
                ]
            },
        }
    )

    result = json.loads(_rewrite_installed_plugins_paths(content, local_claude_dir, remote_config_dir))

    entry = result["plugins"]["my-plugin@my-org"][0]
    assert entry["scope"] == "user"
    assert entry["version"] == "1.0.0"
    assert entry["installedAt"] == "2026-01-14T22:13:26.484Z"
    assert entry["gitCommitSha"] == "abc123"
    assert result["version"] == 2


def test_rewrite_installed_plugins_paths_handles_empty_plugins() -> None:
    """An installed_plugins.json with no plugins is handled gracefully."""
    local_claude_dir = Path("/Users/testuser/.claude")
    remote_config_dir = Path("/remote/config")
    content = json.dumps({"version": 2, "plugins": {}})

    result = json.loads(_rewrite_installed_plugins_paths(content, local_claude_dir, remote_config_dir))

    assert result["version"] == 2
    assert result["plugins"] == {}


def test_rewrite_installed_plugins_paths_rewrites_similar_prefix_best_effort() -> None:
    """A path like /Users/testuser/.claude2/ is rewritten best-effort via the plugins/ marker."""
    local_claude_dir = Path("/Users/testuser/.claude")
    remote_config_dir = Path("/remote/config")
    content = json.dumps(
        {
            "version": 2,
            "plugins": {
                "plugin@org": [
                    {
                        "installPath": "/Users/testuser/.claude2/plugins/cache/org/plugin/1.0.0",
                        "version": "1.0.0",
                    }
                ]
            },
        }
    )

    result = json.loads(_rewrite_installed_plugins_paths(content, local_claude_dir, remote_config_dir))
    entry = result["plugins"]["plugin@org"][0]
    assert entry["installPath"] == "/remote/config/plugins/cache/org/plugin/1.0.0"


def test_rewrite_installed_plugins_paths_best_effort_for_mngr_agent_path() -> None:
    """installPath from an mngr agent is rewritten best-effort via /plugins/ marker."""
    local_claude_dir = Path("/Users/testuser/.claude")
    remote_config_dir = Path("/remote/config")
    stale_path = (
        "/Users/testuser/.mngr/agents/agent-abc123/plugin/claude/anthropic/plugins/cache/my-org/my-plugin/1.0.0"
    )
    content = json.dumps(
        {
            "version": 2,
            "plugins": {
                "my-plugin@my-org": [
                    {
                        "installPath": stale_path,
                        "version": "1.0.0",
                    }
                ]
            },
        }
    )

    result = json.loads(_rewrite_installed_plugins_paths(content, local_claude_dir, remote_config_dir))

    assert (
        result["plugins"]["my-plugin@my-org"][0]["installPath"]
        == "/remote/config/plugins/cache/my-org/my-plugin/1.0.0"
    )


# _generate_installed_plugins_content Tests


def test_generate_installed_plugins_content_rewrites_paths(tmp_path: Path) -> None:
    """_generate_installed_plugins_content rewrites installPaths from source to target."""
    source_claude_dir = tmp_path / "source_claude"
    plugins_dir = source_claude_dir / "plugins"
    plugins_dir.mkdir(parents=True)
    target_config_dir = tmp_path / "target"

    (plugins_dir / "installed_plugins.json").write_text(
        json.dumps(
            {
                "version": 2,
                "plugins": {
                    "test@org": [
                        {
                            "installPath": f"{source_claude_dir}/plugins/cache/org/test/1.0.0",
                            "version": "1.0.0",
                        }
                    ]
                },
            }
        )
    )

    content = _generate_installed_plugins_content(source_claude_dir, target_config_dir)

    assert content is not None
    result = json.loads(content)
    assert result["plugins"]["test@org"][0]["installPath"] == str(
        target_config_dir / "plugins" / "cache" / "org" / "test" / "1.0.0"
    )


def test_generate_installed_plugins_content_returns_none_when_no_file(tmp_path: Path) -> None:
    """_generate_installed_plugins_content returns None when file does not exist."""
    source_claude_dir = tmp_path / "source_claude"
    source_claude_dir.mkdir()
    target_config_dir = tmp_path / "target"

    result = _generate_installed_plugins_content(source_claude_dir, target_config_dir)
    assert result is None


# _rewrite_known_marketplaces_paths / _generate_known_marketplaces_content Tests


def test_rewrite_known_marketplaces_paths_rebases_install_location() -> None:
    """installLocation values under local_claude_dir are rebased onto remote_config_dir."""
    local_claude_dir = Path("/Users/testuser/.claude")
    remote_config_dir = Path("/mngr/agents/abc123/plugin/claude/anthropic")
    content = json.dumps(
        {
            "imbue-code-guardian": {
                "source": {"source": "github", "repo": "imbue-ai/code-guardian"},
                "installLocation": "/Users/testuser/.claude/plugins/marketplaces/imbue-code-guardian",
                "lastUpdated": "2026-04-08T23:35:41.300Z",
            }
        }
    )

    result = json.loads(_rewrite_known_marketplaces_paths(content, local_claude_dir, remote_config_dir))

    assert (
        result["imbue-code-guardian"]["installLocation"]
        == "/mngr/agents/abc123/plugin/claude/anthropic/plugins/marketplaces/imbue-code-guardian"
    )


def test_rewrite_known_marketplaces_paths_handles_multiple_marketplaces() -> None:
    """All marketplaces in the file have their installLocation rewritten."""
    local_claude_dir = Path("/home/user/.claude")
    remote_config_dir = Path("/remote/config")
    content = json.dumps(
        {
            "org-a": {
                "installLocation": "/home/user/.claude/plugins/marketplaces/org-a",
            },
            "org-b": {
                "installLocation": "/home/user/.claude/plugins/marketplaces/org-b",
            },
        }
    )

    result = json.loads(_rewrite_known_marketplaces_paths(content, local_claude_dir, remote_config_dir))

    assert result["org-a"]["installLocation"] == "/remote/config/plugins/marketplaces/org-a"
    assert result["org-b"]["installLocation"] == "/remote/config/plugins/marketplaces/org-b"


def test_rewrite_known_marketplaces_paths_best_effort_for_non_matching_prefix() -> None:
    """installLocation from a different base path is rewritten using /plugins/ marker."""
    local_claude_dir = Path("/Users/testuser/.claude")
    remote_config_dir = Path("/remote/config")
    content = json.dumps(
        {
            "best-of-n": {
                "installLocation": "/Users/other/.mngr/agents/old-agent/plugin/claude/anthropic/plugins/marketplaces/best-of-n",
            }
        }
    )

    result = json.loads(_rewrite_known_marketplaces_paths(content, local_claude_dir, remote_config_dir))

    assert result["best-of-n"]["installLocation"] == "/remote/config/plugins/marketplaces/best-of-n"


def test_rewrite_known_marketplaces_paths_preserves_other_fields() -> None:
    """Fields other than installLocation are preserved unchanged."""
    local_claude_dir = Path("/Users/testuser/.claude")
    remote_config_dir = Path("/remote/config")
    content = json.dumps(
        {
            "my-marketplace": {
                "source": {"source": "github", "repo": "org/repo"},
                "installLocation": "/Users/testuser/.claude/plugins/marketplaces/my-marketplace",
                "lastUpdated": "2026-01-01T00:00:00.000Z",
            }
        }
    )

    result = json.loads(_rewrite_known_marketplaces_paths(content, local_claude_dir, remote_config_dir))

    assert result["my-marketplace"]["source"] == {"source": "github", "repo": "org/repo"}
    assert result["my-marketplace"]["lastUpdated"] == "2026-01-01T00:00:00.000Z"


def test_generate_known_marketplaces_content_rewrites_paths(tmp_path: Path) -> None:
    """_generate_known_marketplaces_content rewrites installLocation from source to target."""
    source_claude_dir = tmp_path / "source_claude"
    plugins_dir = source_claude_dir / "plugins"
    plugins_dir.mkdir(parents=True)
    target_config_dir = tmp_path / "target"

    (plugins_dir / "known_marketplaces.json").write_text(
        json.dumps(
            {
                "test-marketplace": {
                    "installLocation": f"{source_claude_dir}/plugins/marketplaces/test-marketplace",
                }
            }
        )
    )

    content = _generate_known_marketplaces_content(source_claude_dir, target_config_dir)

    assert content is not None
    result = json.loads(content)
    assert result["test-marketplace"]["installLocation"] == str(
        target_config_dir / "plugins" / "marketplaces" / "test-marketplace"
    )


def test_generate_known_marketplaces_content_returns_none_when_no_file(tmp_path: Path) -> None:
    """_generate_known_marketplaces_content returns None when file does not exist."""
    source_claude_dir = tmp_path / "source_claude"
    source_claude_dir.mkdir()
    target_config_dir = tmp_path / "target"

    result = _generate_known_marketplaces_content(source_claude_dir, target_config_dir)
    assert result is None


# get_files_for_deploy sentinel rewrite Tests


def test_get_files_for_deploy_rewrites_install_paths_to_sentinel(temp_mngr_ctx: MngrContext, tmp_path: Path) -> None:
    """get_files_for_deploy rewrites installPath values to use the sentinel prefix."""
    claude_dir = Path.home() / ".claude"
    plugins_dir = claude_dir / "plugins"
    plugins_dir.mkdir(parents=True, exist_ok=True)
    (plugins_dir / "installed_plugins.json").write_text(
        json.dumps(
            {
                "version": 2,
                "plugins": {
                    "test@org": [
                        {
                            "installPath": f"{claude_dir}/plugins/cache/org/test/1.0.0",
                            "version": "1.0.0",
                        }
                    ]
                },
            }
        )
    )

    result = get_files_for_deploy(
        mngr_ctx=temp_mngr_ctx, include_user_settings=True, include_project_settings=False, repo_root=tmp_path
    )

    plugins_json_key = Path("~/.claude/plugins/installed_plugins.json")
    assert plugins_json_key in result
    plugins_json_content = result[plugins_json_key]
    assert isinstance(plugins_json_content, str)
    data = json.loads(plugins_json_content)
    assert data["plugins"]["test@org"][0]["installPath"] == "/__mngr_plugins_source__/plugins/cache/org/test/1.0.0"
    # No marker file should be present
    marker_key = Path("~/.claude/plugins/.installed_plugins_source_dir")
    assert marker_key not in result


def test_get_files_for_deploy_rewrites_marketplace_paths_to_sentinel(
    temp_mngr_ctx: MngrContext, tmp_path: Path
) -> None:
    """get_files_for_deploy rewrites installLocation values in known_marketplaces.json to use the sentinel prefix."""
    claude_dir = Path.home() / ".claude"
    plugins_dir = claude_dir / "plugins"
    plugins_dir.mkdir(parents=True, exist_ok=True)
    (plugins_dir / "known_marketplaces.json").write_text(
        json.dumps(
            {
                "imbue-code-guardian": {
                    "source": {"source": "github", "repo": "imbue-ai/code-guardian"},
                    "installLocation": f"{claude_dir}/plugins/marketplaces/imbue-code-guardian",
                    "lastUpdated": "2026-04-08T23:35:41.300Z",
                }
            }
        )
    )

    result = get_files_for_deploy(
        mngr_ctx=temp_mngr_ctx, include_user_settings=True, include_project_settings=False, repo_root=tmp_path
    )

    marketplaces_json_key = Path("~/.claude/plugins/known_marketplaces.json")
    assert marketplaces_json_key in result
    marketplaces_json_content = result[marketplaces_json_key]
    assert isinstance(marketplaces_json_content, str)
    data = json.loads(marketplaces_json_content)
    assert (
        data["imbue-code-guardian"]["installLocation"]
        == "/__mngr_plugins_source__/plugins/marketplaces/imbue-code-guardian"
    )


@pytest.mark.parametrize(
    ("ctx", "expected_trusted"),
    [
        pytest.param(ProvisioningContext(is_unattended=False, is_auto_approve=True), True, id="auto-approved"),
        # Provisioning applies no dismissal flags here, but the generated defaults still carry them.
        pytest.param(ProvisioningContext(is_unattended=False, is_auto_approve=False), False, id="interactive"),
    ],
)
def test_build_claude_json_logs_the_dismissal_flags_the_config_carries(
    tmp_path: Path, ctx: ProvisioningContext, expected_trusted: bool
) -> None:
    """The agent's startup dismissals are logged with its claude pin, so a later startup prompt can be tied to them."""
    with capture_loguru(level="DEBUG") as log_output:
        data = _build_claude_json(
            work_dir=tmp_path,
            config=ClaudeAgentConfig(check_installation=False, version="2.1.50"),
            ctx=ctx,
            sync_local=False,
            # The deploy paths pass no version even when the config pins one.
            version=None,
        )
    flag_logs = [line for line in log_output.getvalue().splitlines() if line.startswith("Claude config flags")]
    assert len(flag_logs) == 1
    assert "claude pinned at 2.1.50" in flag_logs[0]
    assert data["hasCompletedOnboarding"] is True
    assert (
        "dismissal flags set: ['bypassPermissionsModeAccepted', 'effortCalloutDismissed', 'hasCompletedOnboarding']"
        in flag_logs[0]
    )
    assert f"work dir trusted: {expected_trusted}" in flag_logs[0]


def test_build_claude_json_logs_a_work_dir_trusted_through_its_ancestor(tmp_path: Path) -> None:
    _write_claude_trust(tmp_path)
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    with capture_loguru(level="DEBUG") as log_output:
        _build_claude_json(
            work_dir=work_dir,
            config=ClaudeAgentConfig(check_installation=False),
            ctx=ProvisioningContext(is_unattended=False, is_auto_approve=False),
            sync_local=True,
            version=None,
        )
    flag_logs = [line for line in log_output.getvalue().splitlines() if line.startswith("Claude config flags")]
    assert len(flag_logs) == 1
    assert "work dir trusted: True" in flag_logs[0]


# _build_settings_json tests


def test_build_settings_json_unattended_defaults() -> None:
    """_build_settings_json with unattended context returns base settings with unattended flags."""
    ctx = ProvisioningContext(is_unattended=True)
    config = ClaudeAgentConfig(check_installation=False)
    content = _build_settings_json(Path.home() / ".claude", config, ctx, sync_local=False)
    data = json.loads(content)
    assert data["skipDangerousModePermissionPrompt"] is True
    assert "model" not in data
    assert data["fastMode"] is False
    assert data["feedbackDrafts"] == "off"
    assert data["feedbackSurveyRate"] == 0


def test_build_settings_json_settings_overrides_model() -> None:
    """_build_settings_json with settings_overrides sets the model field."""
    ctx = ProvisioningContext(is_unattended=True)
    config = ClaudeAgentConfig(check_installation=False, settings_overrides={"model": "opus[1m]"})
    content = _build_settings_json(Path.home() / ".claude", config, ctx, sync_local=False)
    data = json.loads(content)
    assert data["model"] == "opus[1m]"


def test_build_settings_json_settings_overrides_fast_mode() -> None:
    """_build_settings_json with settings_overrides fastMode=True sets fastMode."""
    ctx = ProvisioningContext(is_unattended=True)
    config = ClaudeAgentConfig(check_installation=False, settings_overrides={"fastMode": True})
    content = _build_settings_json(Path.home() / ".claude", config, ctx, sync_local=False)
    data = json.loads(content)
    assert data["fastMode"] is True


def test_build_settings_json_settings_overrides_model_and_fast() -> None:
    """_build_settings_json with both model and fastMode in overrides."""
    ctx = ProvisioningContext(is_unattended=True)
    config = ClaudeAgentConfig(check_installation=False, settings_overrides={"model": "sonnet", "fastMode": True})
    content = _build_settings_json(Path.home() / ".claude", config, ctx, sync_local=False)
    data = json.loads(content)
    assert data["model"] == "sonnet"
    assert data["fastMode"] is True


def test_build_settings_json_overrides_win_over_local() -> None:
    """settings_overrides take precedence over local settings."""
    claude_dir = Path.home() / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    (claude_dir / "settings.json").write_text(json.dumps({"fastMode": True}))

    ctx = ProvisioningContext(is_unattended=True)
    config = ClaudeAgentConfig(check_installation=False, settings_overrides={"fastMode": True})
    content = _build_settings_json(claude_dir, config, ctx, sync_local=True)
    data = json.loads(content)
    assert data["fastMode"] is True


def test_build_settings_json_unattended_disables_fast_by_default() -> None:
    """Unattended context disables fastMode by default (API limitation)."""
    claude_dir = Path.home() / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    (claude_dir / "settings.json").write_text(json.dumps({"fastMode": True, "other": "value"}))

    ctx = ProvisioningContext(is_unattended=True)
    config = ClaudeAgentConfig(check_installation=False)
    content = _build_settings_json(claude_dir, config, ctx, sync_local=True)
    data = json.loads(content)
    assert data["fastMode"] is False
    assert data["other"] == "value"


def test_build_settings_json_local_context_no_flags() -> None:
    """Local (attended) context applies no extra flags."""
    ctx = ProvisioningContext(is_unattended=False)
    config = ClaudeAgentConfig(check_installation=False, settings_overrides={"model": "opus[1m]"})
    content = _build_settings_json(Path.home() / ".claude", config, ctx, sync_local=False)
    data = json.loads(content)
    assert data["model"] == "opus[1m]"
    # _generate_claude_home_settings provides skipDangerousModePermissionPrompt
    assert "skipDangerousModePermissionPrompt" in data
    # Local (attended) context does not force fastMode or the feedback-suppression flags
    assert "fastMode" not in data
    assert "feedbackDrafts" not in data
    assert "feedbackSurveyRate" not in data


def test_build_settings_json_includes_readiness_hooks() -> None:
    """_build_settings_json folds mngr's always-on readiness hooks into settings.json."""
    ctx = ProvisioningContext(is_unattended=False)
    config = ClaudeAgentConfig(check_installation=False)
    content = _build_settings_json(Path.home() / ".claude", config, ctx, sync_local=False)
    data = json.loads(content)
    assert "SessionStart" in data["hooks"]


def test_build_settings_json_extend_override_preserves_siblings() -> None:
    """A deferred ``__extend`` settings_override merges onto the home base so a
    nested override preserves sibling keys (#1647).

    A base settings.json with ``permissions.defaultMode`` plus a settings_overrides
    patch ``permissions__extend = {allow__extend: [...]}`` must end up with BOTH
    keys -- the extend merges rather than replacing, so the home ``defaultMode``
    survives alongside the new ``allow``.
    """
    claude_dir = Path.home() / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    (claude_dir / "settings.json").write_text(json.dumps({"permissions": {"defaultMode": "acceptEdits"}}))

    ctx = ProvisioningContext(is_unattended=False)
    config = ClaudeAgentConfig(
        check_installation=False,
        settings_overrides={"permissions__extend": {"allow__extend": ["Bash(npm *)"]}},
    )
    content = _build_settings_json(claude_dir, config, ctx, sync_local=True)
    data = json.loads(content)
    assert data["permissions"]["defaultMode"] == "acceptEdits"
    assert data["permissions"]["allow"] == ["Bash(npm *)"]


def test_build_settings_json_bare_override_narrows_raises() -> None:
    """A *bare* settings_override that drops a non-empty sibling aggregate from the
    home base raises the narrowing error (bare = assign + narrowing guard).

    Base ``permissions = {defaultMode, allow:[X]}``; a bare override
    ``permissions = {allow:[Y]}`` drops ``defaultMode`` and ``allow:[X]`` -> error.
    """
    claude_dir = Path.home() / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    (claude_dir / "settings.json").write_text(
        json.dumps({"permissions": {"defaultMode": "acceptEdits", "allow": ["Bash(git *)"]}})
    )

    ctx = ProvisioningContext(is_unattended=False)
    config = ClaudeAgentConfig(
        check_installation=False,
        settings_overrides={"permissions": {"allow": ["Bash(npm *)"]}},
    )
    with pytest.raises(ConfigParseError, match="narrow") as exc_info:
        _build_settings_json(claude_dir, config, ctx, sync_local=True)
    # The error attributes both sides: the settings_overrides assigning, and the home
    # settings.json whose value would be dropped (named by path).
    message = str(exc_info.value)
    assert "settings_overrides" in message
    assert str(claude_dir / "settings.json") in message


def test_build_settings_json_narrowing_error_emits_mngr_merge_remediation() -> None:
    """The narrowing error surfaces through the full provision path as a Claude-compatible
    ``__mngr_merge`` remediation, never the internal suffix form. (The exact recursive patch
    is pinned in external_settings_test.)
    """
    claude_dir = Path.home() / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    (claude_dir / "settings.json").write_text(
        json.dumps({"permissions": {"allow": ["Bash(git *)"], "deny": ["Bash(rm *)"]}})
    )

    ctx = ProvisioningContext(is_unattended=False)
    config = ClaudeAgentConfig(
        check_installation=False,
        settings_overrides={"permissions": {"allow": ["Bash(npm *)"]}},
    )
    with pytest.raises(ConfigParseError) as exc_info:
        _build_settings_json(claude_dir, config, ctx, sync_local=True)
    message = str(exc_info.value)
    assert "__mngr_merge" in message
    assert "allow__extend" not in message


def test_build_settings_json_bare_override_narrows_allowed_with_escape_hatch() -> None:
    """The narrowing escape hatch lets a bare override replace the sibling aggregate."""
    claude_dir = Path.home() / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    (claude_dir / "settings.json").write_text(
        json.dumps({"permissions": {"defaultMode": "acceptEdits", "allow": ["Bash(git *)"]}})
    )

    ctx = ProvisioningContext(is_unattended=False)
    config = ClaudeAgentConfig(
        check_installation=False,
        settings_overrides={"permissions": {"allow": ["Bash(npm *)"]}},
    )
    content = _build_settings_json(claude_dir, config, ctx, sync_local=True, allow_narrowing=True)
    data = json.loads(content)
    assert data["permissions"] == {"allow": ["Bash(npm *)"]}


def test_build_settings_json_normalizes_extend_marker_in_home_base() -> None:
    """A literal ``__extend`` key in the home settings.json is stripped (normalized
    to a bare key) by folding ``B`` against an empty base before the patch fold.

    Home ``permissions__extend = {allow: [X]}`` -> base ``permissions = {allow:[X]}``;
    output has no ``__extend`` key.
    """
    claude_dir = Path.home() / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    (claude_dir / "settings.json").write_text(json.dumps({"permissions__extend": {"allow": ["Bash(git *)"]}}))

    ctx = ProvisioningContext(is_unattended=False)
    config = ClaudeAgentConfig(check_installation=False)
    content = _build_settings_json(claude_dir, config, ctx, sync_local=True)
    data = json.loads(content)
    assert "permissions__extend" not in data
    assert data["permissions"] == {"allow": ["Bash(git *)"]}
    assert "__extend" not in content


def test_build_settings_json_strips_mngr_merge_key_from_home_base() -> None:
    """A ``__mngr_merge`` key a user placed in their home settings.json is dropped: it is a
    no-op on the base (the floor merges onto nothing), and vanilla Claude ignores it, so it
    must not leak into the generated settings.json.
    """
    claude_dir = Path.home() / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    (claude_dir / "settings.json").write_text(
        json.dumps({"permissions": {"allow": ["Bash(git *)"]}, "__mngr_merge": {"permissions.allow": "extend"}})
    )

    ctx = ProvisioningContext(is_unattended=False)
    config = ClaudeAgentConfig(check_installation=False)
    content = _build_settings_json(claude_dir, config, ctx, sync_local=True)
    data = json.loads(content)
    assert "__mngr_merge" not in data
    assert data["permissions"] == {"allow": ["Bash(git *)"]}


def test_build_settings_json_stacked_suffix_override_does_not_raise() -> None:
    """A malformed stacked-suffix override key is handled gracefully: the node lift
    strips only the outermost suffix, so ``foo__extend__extend`` becomes a literal
    ``foo__extend`` field and is finalized into a plain key, with no spurious internal
    error. (The node ``finalize`` is total -- no marker can survive the fold -- so
    there is no leaked-marker assertion to false-fire on the literal key.)
    """
    ctx = ProvisioningContext(is_unattended=False)
    config = ClaudeAgentConfig(
        check_installation=False,
        settings_overrides={"foo__extend__extend": ["x"]},
    )
    content = _build_settings_json(Path.home() / ".claude", config, ctx, sync_local=False)
    data = json.loads(content)
    assert data["foo__extend"] == ["x"]


def test_build_settings_json_extend_hooks_concatenates_session_start() -> None:
    """A ``hooks__extend.SessionStart__extend`` override concatenates onto mngr's
    own readiness ``SessionStart`` group instead of replacing it -- both groups
    present -- while preserving the other hook events mngr installed.
    """
    ctx = ProvisioningContext(is_unattended=False)
    user_group = {"matcher": "*", "hooks": [{"type": "command", "command": "echo user"}]}
    config = ClaudeAgentConfig(
        check_installation=False,
        settings_overrides={"hooks__extend": {"SessionStart__extend": [user_group]}},
    )
    content = _build_settings_json(Path.home() / ".claude", config, ctx, sync_local=False)
    data = json.loads(content)
    session_start = data["hooks"]["SessionStart"]
    # mngr's readiness group plus the user's appended group.
    assert len(session_start) >= 2
    assert user_group in session_start
    # Other hook events mngr installed (e.g. Notification) survive the extend.
    assert len(data["hooks"]) >= 2


_HOME_STOP_HOOK_GROUP = {"hooks": [{"type": "command", "command": "echo home-stop-hook-30518"}]}


def _write_home_settings_with_a_stop_hook() -> Path:
    claude_dir = Path.home() / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    (claude_dir / "settings.json").write_text(json.dumps({"hooks": {"Stop": [_HOME_STOP_HOOK_GROUP]}}))
    return claude_dir


def test_build_settings_json_refuses_a_bare_override_that_drops_a_home_hook() -> None:
    claude_dir = _write_home_settings_with_a_stop_hook()
    config = ClaudeAgentConfig(
        check_installation=False,
        settings_overrides=desugar_settings_overrides(
            {"hooks": {"Stop": [_USER_STOP_HOOK_GROUP]}, "__mngr_merge": {"hooks": "extend"}},
            _SETTINGS_OVERRIDES_CONFIG_PATH,
        ),
    )

    with pytest.raises(ConfigParseError, match="hooks.Stop") as exc_info:
        _build_settings_json(claude_dir, config, ProvisioningContext(is_unattended=False), sync_local=True)
    assert str(claude_dir / "settings.json") in str(exc_info.value)


def test_build_settings_json_assign_over_a_home_hook_event_drops_the_home_group_but_not_mngrs() -> None:
    claude_dir = _write_home_settings_with_a_stop_hook()
    config = ClaudeAgentConfig(
        check_installation=False,
        settings_overrides=desugar_settings_overrides(
            {"hooks": {"Stop": [_USER_STOP_HOOK_GROUP]}, "__mngr_merge": {"hooks": "extend", "hooks.Stop": "assign"}},
            _SETTINGS_OVERRIDES_CONFIG_PATH,
        ),
    )

    content = _build_settings_json(claude_dir, config, ProvisioningContext(is_unattended=False), sync_local=True)

    assert json.loads(content)["hooks"]["Stop"] == [
        _USER_STOP_HOOK_GROUP,
        *build_readiness_hooks_config(is_permission_auto_allow_enabled=False)["hooks"]["Stop"],
    ]


@pytest.mark.parametrize(
    "settings_overrides",
    [
        {"hooks": {"Stop": "x"}, "__mngr_merge": {"hooks.Stop": "extend"}},
        {"hooks": {"Stop": "x"}},
        {"hooks": {"Stop": "x"}, "__mngr_merge": {"hooks": "extend"}},
    ],
    ids=["extend", "bare", "bare_under_extended_hooks"],
)
def test_build_settings_json_refuses_a_malformed_hook_event_over_a_home_hook_with_the_shape_error(
    settings_overrides: dict[str, Any],
) -> None:
    claude_dir = _write_home_settings_with_a_stop_hook()
    config = ClaudeAgentConfig(
        check_installation=False,
        settings_overrides=desugar_settings_overrides(settings_overrides, _SETTINGS_OVERRIDES_CONFIG_PATH),
    )

    with pytest.raises(ConfigParseError) as exc_info:
        _build_settings_json(claude_dir, config, ProvisioningContext(is_unattended=False), sync_local=True)
    assert str(exc_info.value).startswith(
        "`hooks.Stop` in the agent type's `settings_overrides` must be a list of hook groups"
    )


def test_build_settings_json_output_has_no_extend_markers() -> None:
    """After the provision fold the built settings.json contains no ``__extend``
    key anywhere (every deferred marker is consumed against the concrete base)."""
    claude_dir = Path.home() / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    (claude_dir / "settings.json").write_text(json.dumps({"permissions": {"defaultMode": "acceptEdits"}}))

    ctx = ProvisioningContext(is_unattended=False)
    config = ClaudeAgentConfig(
        check_installation=False,
        settings_overrides={"permissions__extend": {"allow__extend": ["Bash(npm *)"]}},
    )
    content = _build_settings_json(claude_dir, config, ctx, sync_local=True)
    assert "__extend" not in content


def test_build_settings_json_nested_bare_inside_extend_narrows_raises() -> None:
    """The known-gap fix: a *bare* key nested inside an ``__extend`` value that
    drops a non-empty aggregate from the base raises the narrowing error.

    Base ``permissions = {defaultMode, allow:[X]}``; override
    ``permissions__extend = {allow: [Y]}`` -- the outer ``permissions__extend``
    merges (preserving ``defaultMode``), but the *nested bare* ``allow`` replaces
    the non-empty base ``allow:[X]``, dropping ``X``. The recursive fold now
    catches this nested bare drop (the old top-level-only check missed it).
    """
    claude_dir = Path.home() / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    (claude_dir / "settings.json").write_text(
        json.dumps({"permissions": {"defaultMode": "acceptEdits", "allow": ["Bash(git *)"]}})
    )

    ctx = ProvisioningContext(is_unattended=False)
    config = ClaudeAgentConfig(
        check_installation=False,
        settings_overrides={"permissions__extend": {"allow": ["Bash(npm *)"]}},
    )
    with pytest.raises(ConfigParseError, match="permissions.allow"):
        _build_settings_json(claude_dir, config, ctx, sync_local=True)


def test_build_settings_json_nested_bare_inside_extend_allowed_with_escape_hatch() -> None:
    """With the escape hatch, the nested-bare drop is permitted: ``defaultMode``
    (untouched by the nested patch) survives the outer extend while ``allow`` is
    replaced wholesale."""
    claude_dir = Path.home() / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    (claude_dir / "settings.json").write_text(
        json.dumps({"permissions": {"defaultMode": "acceptEdits", "allow": ["Bash(git *)"]}})
    )

    ctx = ProvisioningContext(is_unattended=False)
    config = ClaudeAgentConfig(
        check_installation=False,
        settings_overrides={"permissions__extend": {"allow": ["Bash(npm *)"]}},
    )
    content = _build_settings_json(claude_dir, config, ctx, sync_local=True, allow_narrowing=True)
    data = json.loads(content)
    assert data["permissions"]["defaultMode"] == "acceptEdits"
    assert data["permissions"]["allow"] == ["Bash(npm *)"]


def test_build_settings_json_assign_override_suppresses_narrowing() -> None:
    """A ``key__assign`` settings_override assigns like a bare key but suppresses the
    narrowing guard, so a drop that a bare key would reject is permitted without the
    global escape hatch."""
    claude_dir = Path.home() / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    (claude_dir / "settings.json").write_text(
        json.dumps({"permissions": {"defaultMode": "acceptEdits", "allow": ["Bash(git *)"]}})
    )

    ctx = ProvisioningContext(is_unattended=False)
    config = ClaudeAgentConfig(
        check_installation=False,
        settings_overrides={"permissions__assign": {"allow": ["Bash(npm *)"]}},
    )
    content = _build_settings_json(claude_dir, config, ctx, sync_local=True)
    data = json.loads(content)
    assert data["permissions"] == {"allow": ["Bash(npm *)"]}
    assert "__assign" not in content


def test_build_settings_json_nested_assign_inside_extend_suppresses_narrowing() -> None:
    """A nested ``allow__assign`` inside a ``permissions__extend`` suppresses the
    nested narrowing that a nested bare ``allow`` would raise, while ``defaultMode``
    still survives the outer extend."""
    claude_dir = Path.home() / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    (claude_dir / "settings.json").write_text(
        json.dumps({"permissions": {"defaultMode": "acceptEdits", "allow": ["Bash(git *)"]}})
    )

    ctx = ProvisioningContext(is_unattended=False)
    config = ClaudeAgentConfig(
        check_installation=False,
        settings_overrides={"permissions__extend": {"allow__assign": ["Bash(npm *)"]}},
    )
    content = _build_settings_json(claude_dir, config, ctx, sync_local=True)
    data = json.loads(content)
    assert data["permissions"]["defaultMode"] == "acceptEdits"
    assert data["permissions"]["allow"] == ["Bash(npm *)"]


def test_build_settings_json_static_override_suppresses_narrowing() -> None:
    """A ``Static*`` settings_override value replaces a non-empty base aggregate as a
    value-set, suppressing the narrowing guard -- here via a *bare* nested ``allow``
    whose value is a ``StaticList``, so only the ``Static*`` exemption (not
    ``__assign``) keeps it from raising."""
    claude_dir = Path.home() / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    (claude_dir / "settings.json").write_text(json.dumps({"permissions": {"allow": ["Bash(git *)", "Bash(ls)"]}}))

    ctx = ProvisioningContext(is_unattended=False)
    config = ClaudeAgentConfig(
        check_installation=False,
        settings_overrides={"permissions__extend": {"allow": StaticList(["Bash(npm *)"])}},
    )
    content = _build_settings_json(claude_dir, config, ctx, sync_local=True)
    data = json.loads(content)
    assert data["permissions"]["allow"] == ["Bash(npm *)"]


def test_compute_claude_json_flags_auto_approve_dismisses_dialogs_but_not_permission_mode() -> None:
    """--yes (is_auto_approve) on a local agent dismisses the cosmetic first-run dialogs, but does
    NOT accept bypass-permissions mode (that stays an unattended/auto_allow_permissions concern)."""
    flags = compute_claude_json_flags(ProvisioningContext(is_unattended=False, is_auto_approve=True))
    assert flags["effortCalloutDismissed"] is True
    assert flags["hasCompletedOnboarding"] is True
    assert flags["hasAcknowledgedCostThreshold"] is True
    assert "bypassPermissionsModeAccepted" not in flags


def test_compute_claude_json_flags_unattended_also_accepts_permission_mode() -> None:
    flags = compute_claude_json_flags(ProvisioningContext(is_unattended=True))
    assert flags["bypassPermissionsModeAccepted"] is True
    assert flags["hasCompletedOnboarding"] is True


def test_compute_claude_json_flags_attended_no_auto_approve_only_always_on_flags() -> None:
    """An attended agent without --yes gets only the always-on flags: no dialog dismissals, no permission mode."""
    flags = compute_claude_json_flags(ProvisioningContext(is_unattended=False, is_auto_approve=False))
    assert flags == {
        "hasAcknowledgedCostThreshold": True,
        "diffSidebarOpen": False,
        "lspRecommendationDisabled": True,
    }


def test_compute_settings_json_flags_auto_approve_does_not_change_permissions() -> None:
    """--yes must not silently flip tool-permission settings; only a genuinely unattended agent does."""
    assert compute_settings_json_flags(ProvisioningContext(is_unattended=False, is_auto_approve=True)) == {}
    assert (
        compute_settings_json_flags(ProvisioningContext(is_unattended=True))["skipDangerousModePermissionPrompt"]
        is True
    )


def test_should_trust_work_dir_auto_approve() -> None:
    config = ClaudeAgentConfig(check_installation=False)
    assert should_trust_work_dir(config, ProvisioningContext(is_unattended=False, is_auto_approve=True)) is True
    assert should_trust_work_dir(config, ProvisioningContext(is_unattended=False, is_auto_approve=False)) is False


# Volume-based session preservation tests


def _make_offline_host_with_volume(
    local_provider: LocalProviderInstance, temp_mngr_ctx: MngrContext
) -> OfflineHostWithVolume:
    """Build an OfflineHostWithVolume backed by the local provider's host_dir volume.

    Uses the same ``make_readable_offline_host`` wrapping the providers use, so
    the volume is the local provider's (rooted at host_dir). Agent state lives at
    host_dir/agents/<id>/... and is read back through the HostFileReadInterface
    exactly as on a real stopped host.
    """
    now = datetime.now(timezone.utc)
    offline_host = OfflineHost(
        id=local_provider.host_id,
        certified_host_data=CertifiedHostData(
            host_id=str(local_provider.host_id),
            host_name="test-offline-host",
            created_at=now,
            updated_at=now,
        ),
        provider_instance=local_provider,
        mngr_ctx=temp_mngr_ctx,
    )
    host = make_readable_offline_host(offline_host)
    assert isinstance(host, OfflineHostWithVolume)
    return host


def _populate_volume_session_files(volume_root: Path, agent_id: AgentId) -> dict[str, Path]:
    """Create fake session files on a volume-backed directory for testing volume-based preservation.

    Mirrors the structure that a real agent would create on the host volume.
    Returns a dict mapping logical names to their on-volume paths.
    """
    agent_dir = volume_root / "agents" / str(agent_id)
    agent_dir.mkdir(parents=True, exist_ok=True)

    # Session JSONL files in the per-agent Claude config dir
    projects_dir = agent_dir / "plugin" / "claude" / "anthropic" / "projects" / "encoded-project-name"
    projects_dir.mkdir(parents=True, exist_ok=True)
    session_file = projects_dir / "abc123.jsonl"
    session_file.write_text('{"type":"assistant","uuid":"u1"}\n')

    # Raw transcript
    raw_transcript_dir = agent_dir / "logs" / "claude_transcript"
    raw_transcript_dir.mkdir(parents=True, exist_ok=True)
    raw_transcript_file = raw_transcript_dir / "events.jsonl"
    raw_transcript_file.write_text('{"type":"message"}\n')

    # Common transcript
    common_transcript_dir = agent_dir / "events" / "claude" / "common_transcript"
    common_transcript_dir.mkdir(parents=True, exist_ok=True)
    common_transcript_file = common_transcript_dir / "events.jsonl"
    common_transcript_file.write_text('{"type":"user_message","text":"hello"}\n')

    # Session history
    history_file = agent_dir / "claude_session_id_history"
    history_file.write_text("abc123 create\n")

    return {
        "session_file": session_file,
        "raw_transcript_file": raw_transcript_file,
        "common_transcript_file": common_transcript_file,
        "history_file": history_file,
    }


def test_preserve_session_files_from_volume_all_data(
    local_provider: LocalProviderInstance, temp_mngr_ctx: MngrContext
) -> None:
    """All 4 categories of session data are preserved from a volume-backed offline host."""
    agent_id = AgentId.generate()
    agent_name = AgentName("test-vol-agent")
    host = _make_offline_host_with_volume(local_provider, temp_mngr_ctx)

    files = _populate_volume_session_files(host.host_dir, agent_id)

    preserve_agent_data(
        _claude_preserved_items(is_shared_config=False),
        host,
        get_agent_state_dir_path(host.host_dir, agent_id),
        get_local_preserved_agent_dir(temp_mngr_ctx, agent_name, agent_id),
        temp_mngr_ctx,
    )

    dest_dir = get_local_preserved_agent_dir(temp_mngr_ctx, agent_name, agent_id)
    assert dest_dir.exists()

    # Session JSONL files at the mirrored config-dir path.
    preserved_projects = dest_dir / "plugin" / "claude" / "anthropic" / "projects"
    assert preserved_projects.exists()
    preserved_session_files = list(preserved_projects.rglob("*.jsonl"))
    assert len(preserved_session_files) == 1
    assert preserved_session_files[0].read_text() == files["session_file"].read_text()

    # Raw transcript
    preserved_raw = dest_dir / "logs" / "claude_transcript" / "events.jsonl"
    assert preserved_raw.exists()
    assert preserved_raw.read_text() == '{"type":"message"}\n'

    # Common transcript
    preserved_common = dest_dir / "events" / "claude" / "common_transcript" / "events.jsonl"
    assert preserved_common.exists()
    assert preserved_common.read_text() == '{"type":"user_message","text":"hello"}\n'

    # Session history
    preserved_history = dest_dir / "claude_session_id_history"
    assert preserved_history.exists()
    assert preserved_history.read_text() == "abc123 create\n"


def test_preserve_session_files_from_volume_partial_data(
    local_provider: LocalProviderInstance, temp_mngr_ctx: MngrContext
) -> None:
    """Preservation works when only some session data exists on the volume."""
    agent_id = AgentId.generate()
    agent_name = AgentName("test-vol-partial")
    host = _make_offline_host_with_volume(local_provider, temp_mngr_ctx)

    # Only create the raw transcript
    agent_dir = host.host_dir / "agents" / str(agent_id)
    raw_transcript_dir = agent_dir / "logs" / "claude_transcript"
    raw_transcript_dir.mkdir(parents=True, exist_ok=True)
    (raw_transcript_dir / "events.jsonl").write_text('{"partial":"data"}\n')

    preserve_agent_data(
        _claude_preserved_items(is_shared_config=False),
        host,
        get_agent_state_dir_path(host.host_dir, agent_id),
        get_local_preserved_agent_dir(temp_mngr_ctx, agent_name, agent_id),
        temp_mngr_ctx,
    )

    dest_dir = get_local_preserved_agent_dir(temp_mngr_ctx, agent_name, agent_id)
    assert (dest_dir / "logs" / "claude_transcript" / "events.jsonl").exists()
    assert not (dest_dir / "plugin" / "claude" / "anthropic" / "projects").exists()
    assert not (dest_dir / "events" / "claude" / "common_transcript").exists()
    # History file was not created on the volume, so it is skipped (no dest file).
    assert not (dest_dir / "claude_session_id_history").exists()


def test_preserve_session_files_from_volume_no_data(
    local_provider: LocalProviderInstance, temp_mngr_ctx: MngrContext
) -> None:
    """Empty volume produces no errors and no preserved dir."""
    agent_id = AgentId.generate()
    agent_name = AgentName("test-vol-empty")
    host = _make_offline_host_with_volume(local_provider, temp_mngr_ctx)
    # Create the agent dir but leave it empty
    (host.host_dir / "agents" / str(agent_id)).mkdir(parents=True, exist_ok=True)

    preserve_agent_data(
        _claude_preserved_items(is_shared_config=False),
        host,
        get_agent_state_dir_path(host.host_dir, agent_id),
        get_local_preserved_agent_dir(temp_mngr_ctx, agent_name, agent_id),
        temp_mngr_ctx,
    )

    dest_dir = get_local_preserved_agent_dir(temp_mngr_ctx, agent_name, agent_id)
    assert not dest_dir.exists()


def _persist_claude_agent_record(
    provider: MockProviderInstance,
    agent_id: AgentId,
    agent_name: AgentName,
    *,
    isolate_local_config_dir: bool,
) -> None:
    """Persist a Claude agent record so the offline host's discover_agents() returns it."""
    provider.mock_agent_data.append(
        {
            "id": str(agent_id),
            "name": str(agent_name),
            "type": "claude",
            "agent_config": {
                "preserve_sessions_on_destroy": True,
                "isolate_local_config_dir": isolate_local_config_dir,
            },
        }
    )


def test_on_before_host_destroy_offline_skips_projects_in_shared_config_mode(
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    """The offline destroy hook honors isolate_local_config_dir: in shared mode the
    per-agent ``projects`` dir is skipped (it lives in the shared $CLAUDE_CONFIG_DIR)
    while the transcripts and history are still preserved.

    Exercises ``on_before_host_destroy`` end-to-end -- the HostFileReadInterface
    guard, discover_agents, the isolate_local_config_dir extraction from raw certified
    data, and the preserve call -- rather than calling ``preserve_agent_data``
    directly as the other offline tests do.
    """
    host_id = HostId("host-0000000000000000000000000000beef")
    agent_id = AgentId.generate()
    agent_name = AgentName("test-offline-hook")
    provider = make_local_volume_provider(temp_mngr_ctx, tmp_path)
    _persist_claude_agent_record(provider, agent_id, agent_name, isolate_local_config_dir=False)
    host = make_offline_host_with_volume(host_id, provider, temp_mngr_ctx)

    # Populate the agent's on-volume state (under the host's file volume root),
    # including the per-agent projects dir that shared-config mode must skip.
    _populate_volume_session_files(tmp_path, agent_id)

    on_before_host_destroy(host, temp_mngr_ctx)

    dest_dir = get_local_preserved_agent_dir(temp_mngr_ctx, agent_name, agent_id)
    # Transcripts and history are preserved...
    assert (dest_dir / "logs" / "claude_transcript" / "events.jsonl").exists()
    assert (dest_dir / "events" / "claude" / "common_transcript" / "events.jsonl").exists()
    assert (dest_dir / "claude_session_id_history").exists()
    # ...but the per-agent projects dir is skipped in shared mode.
    assert not (dest_dir / "plugin" / "claude" / "anthropic" / "projects").exists()


def test_should_preserve_sessions_true_for_claude_agent() -> None:
    """_should_preserve_sessions returns True when preserve_sessions_on_destroy is True."""
    ref = DiscoveredAgent(
        host_id=HostId.generate(),
        agent_id=AgentId.generate(),
        agent_name=AgentName("test"),
        provider_name=ProviderInstanceName("local"),
        certified_data={
            "type": "claude",
            "agent_config": {"preserve_sessions_on_destroy": True},
        },
    )
    assert _should_preserve_sessions(ref) is True


def test_should_preserve_sessions_false_when_disabled() -> None:
    """_should_preserve_sessions returns False when preserve_sessions_on_destroy is False."""
    ref = DiscoveredAgent(
        host_id=HostId.generate(),
        agent_id=AgentId.generate(),
        agent_name=AgentName("test"),
        provider_name=ProviderInstanceName("local"),
        certified_data={
            "type": "claude",
            "agent_config": {"preserve_sessions_on_destroy": False},
        },
    )
    assert _should_preserve_sessions(ref) is False


def test_should_preserve_sessions_false_for_non_claude_agent() -> None:
    """_should_preserve_sessions returns False when the field is absent (non-Claude agent)."""
    ref = DiscoveredAgent(
        host_id=HostId.generate(),
        agent_id=AgentId.generate(),
        agent_name=AgentName("test"),
        provider_name=ProviderInstanceName("local"),
        certified_data={"type": "generic"},
    )
    assert _should_preserve_sessions(ref) is False


# _write_generated_files Tests


def test_write_generated_files_writes_through_symlink_safely(tmp_path: Path, temp_mngr_ctx: MngrContext) -> None:
    """generated_files that don't include installed_plugins.json should not touch symlinked plugins."""
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    source_file = source_dir / "installed_plugins.json"
    source_file.write_text('{"original": true}')

    config_dir = tmp_path / "config"
    plugins_dir = config_dir / "plugins"
    plugins_dir.mkdir(parents=True)
    symlink = plugins_dir / "installed_plugins.json"
    symlink.symlink_to(source_file)

    host = cast(OnlineHostInterface, FakeHost())
    # Only settings.json, no installed_plugins.json (as happens for local hosts)
    generated_files = {Path("settings.json"): '{"some": "setting"}'}

    _write_generated_files(host, config_dir, generated_files)

    # The symlink and source file should both be untouched
    assert symlink.is_symlink()
    assert json.loads(source_file.read_text()) == {"original": True}


def test_write_generated_files_breaks_symlink_before_writing(tmp_path: Path, temp_mngr_ctx: MngrContext) -> None:
    """When a generated file targets a path that is a symlink, the symlink is broken and a regular file is written.

    This prevents corruption of the source file (e.g. ~/.claude/plugins/known_marketplaces.json)
    when _sync_user_resources creates child-level symlinks and a generated file needs to overwrite one.
    """
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    source_file = source_dir / "known_marketplaces.json"
    source_file.write_text('{"original": true}')

    config_dir = tmp_path / "config"
    plugins_dir = config_dir / "plugins"
    plugins_dir.mkdir(parents=True)
    symlink = plugins_dir / "known_marketplaces.json"
    symlink.symlink_to(source_file)

    host = cast(OnlineHostInterface, FakeHost())
    rewritten_content = '{"rewritten": true}'
    generated_files = {Path("plugins") / "known_marketplaces.json": rewritten_content}

    _write_generated_files(host, config_dir, generated_files)

    # The symlink should be replaced with a regular file containing the rewritten content
    assert not symlink.is_symlink()
    assert symlink.read_text() == rewritten_content
    # The original source file must NOT be modified
    assert json.loads(source_file.read_text()) == {"original": True}


def test_sync_user_resources_is_idempotent_without_self_referential_symlinks(
    local_provider: LocalProviderInstance, tmp_path: Path
) -> None:
    """Re-running _sync_user_resources must not create self-referential symlink loops in the shared source.

    Regression test: plain `ln -sf` (no -n) dereferences an existing dest symlink-to-directory on
    the second run and nests a new link inside the shared source (e.g. ~/.claude/agents/agents ->
    ~/.claude/agents, or ~/.claude/skills/<skill>/<skill>). `ln -sfn` replaces the dest symlink
    instead. Covers both the dir-level branch (agents/commands) and the child-level branch
    (skills/plugins).
    """
    host = local_provider.create_host(HostName(LOCAL_HOST_NAME))

    home_claude = tmp_path / "home_claude"
    # dir-level branch source (agents)
    (home_claude / "agents").mkdir(parents=True)
    (home_claude / "agents" / "my-agent.md").write_text("agent")
    # child-level branch source (skills)
    (home_claude / "skills" / "user-skill").mkdir(parents=True)
    (home_claude / "skills" / "user-skill" / "SKILL.md").write_text("skill")

    config_dir = tmp_path / "agent_config"
    config_dir.mkdir()

    with patch(f"{_CLAUDE_AGENT_MODULE}.get_user_claude_config_dir", return_value=home_claude):
        _sync_user_resources(host, config_dir, symlink=True)
        _sync_user_resources(host, config_dir, symlink=True)

    # No self-referential loop nested inside the shared source dirs.
    assert not (home_claude / "agents" / "agents").exists()
    assert not (home_claude / "skills" / "skills").exists()
    assert not (home_claude / "skills" / "user-skill" / "user-skill").exists()

    # dir-level: config_dir/agents is a symlink to the shared source dir.
    assert (config_dir / "agents").is_symlink()
    assert (config_dir / "agents").resolve() == (home_claude / "agents").resolve()

    # child-level: config_dir/skills/user-skill is a symlink to the shared source skill.
    assert (config_dir / "skills" / "user-skill").is_symlink()
    assert (config_dir / "skills" / "user-skill").resolve() == (home_claude / "skills" / "user-skill").resolve()


# modify_env_vars Tests


def test_modify_env_vars_sets_claude_config_dirs(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """modify_env_vars always writes CLAUDE_CONFIG_DIR and ORIGINAL_CLAUDE_CONFIG_DIR."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    agent, host = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    env_vars: dict[str, str] = {}

    agent.modify_env_vars(host, env_vars)

    assert env_vars["CLAUDE_CONFIG_DIR"] == str(agent.get_claude_config_dir())
    # ORIGINAL_CLAUDE_CONFIG_DIR points at the user's real ~/.claude dir. The
    # autouse home-isolation fixture redirects $HOME to a temp dir and clears
    # $CLAUDE_CONFIG_DIR / $ORIGINAL_CLAUDE_CONFIG_DIR, so the resolved value is
    # known: it must be exactly ~/.claude (not, e.g., the per-agent config dir).
    assert env_vars["ORIGINAL_CLAUDE_CONFIG_DIR"] == str(Path.home() / ".claude")
    # The default policy disables claude's auto-updater even on an attended local host.
    assert env_vars["DISABLE_AUTOUPDATER"] == "1"


def test_modify_env_vars_sets_shared_claude_config_dir_in_shared_mode(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In shared mode, when the user's own shell already exported CLAUDE_CONFIG_DIR,
    modify_env_vars propagates that value (their .claude.json already lives inside it,
    so sharing stays consistent) but does NOT set ORIGINAL_CLAUDE_CONFIG_DIR or force
    DISABLE_AUTOUPDATER (it leaves the user's claude environment otherwise alone)."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    shared = tmp_path / "shared"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(shared))
    agent, host = make_claude_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        agent_config=ClaudeAgentConfig(check_installation=False, isolate_local_config_dir=False),
    )
    env_vars: dict[str, str] = {}

    agent.modify_env_vars(host, env_vars)

    # CLAUDE_CONFIG_DIR points at the shared dir so claude reads the user's real config.
    assert env_vars == {"CLAUDE_CONFIG_DIR": str(shared)}


def test_modify_env_vars_does_not_set_config_dir_in_shared_mode_when_env_unset(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In shared mode with $CLAUDE_CONFIG_DIR unset in the user's shell, modify_env_vars
    must NOT export CLAUDE_CONFIG_DIR. Exporting it -- even to claude's own ~/.claude
    default -- would relocate claude's global .claude.json lookup from ~/.claude.json
    to ~/.claude/.claude.json (an inner stub lacking the user's onboarding state),
    re-triggering the theme/onboarding screen on every shared-mode agent. The launch
    command's session-file lookup falls back to $HOME/.claude on its own."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    agent, host = make_claude_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        agent_config=ClaudeAgentConfig(check_installation=False, isolate_local_config_dir=False),
    )
    env_vars: dict[str, str] = {}

    agent.modify_env_vars(host, env_vars)

    assert "CLAUDE_CONFIG_DIR" not in env_vars
    assert "ORIGINAL_CLAUDE_CONFIG_DIR" not in env_vars


def test_modify_env_vars_disables_autoupdater_when_policy_never(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """update_policy=NEVER sets DISABLE_AUTOUPDATER=1 even on an attended local host."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    agent, host = make_claude_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        agent_config=ClaudeAgentConfig(check_installation=False, update_policy=AgentUpdatePolicy.NEVER),
    )
    env_vars: dict[str, str] = {}

    agent.modify_env_vars(host, env_vars)

    assert env_vars["DISABLE_AUTOUPDATER"] == "1"


def test_modify_env_vars_leaves_autoupdater_alone_when_policy_auto(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """update_policy=AUTO leaves claude's auto-updater enabled (no DISABLE_AUTOUPDATER)."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    agent, host = make_claude_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        agent_config=ClaudeAgentConfig(check_installation=False, update_policy=AgentUpdatePolicy.AUTO),
    )
    env_vars: dict[str, str] = {}

    agent.modify_env_vars(host, env_vars)

    assert "DISABLE_AUTOUPDATER" not in env_vars


def test_modify_env_vars_respects_explicit_disable_autoupdater(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicit user-provided DISABLE_AUTOUPDATER value is not overwritten."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    agent, host = make_claude_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        agent_config=ClaudeAgentConfig(check_installation=False, update_policy=AgentUpdatePolicy.NEVER),
    )
    env_vars: dict[str, str] = {"DISABLE_AUTOUPDATER": "0"}

    agent.modify_env_vars(host, env_vars)

    assert env_vars["DISABLE_AUTOUPDATER"] == "0"


def test_generate_claude_json_autoupdates_follows_disable_flag() -> None:
    """The generated .claude.json autoUpdates flag mirrors the disable_auto_update arg."""
    assert _generate_claude_json(None, disable_auto_update=True)["autoUpdates"] is False
    assert _generate_claude_json(None, disable_auto_update=False)["autoUpdates"] is True


# get_claude_config_dir Tests


def test_get_claude_config_dir_returns_per_agent_dir_by_default(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """With isolate_local_config_dir=True (default), get_claude_config_dir returns the per-agent path."""
    agent, _ = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)

    config_dir = agent.get_claude_config_dir()

    assert config_dir == agent._get_agent_dir() / "plugin" / "claude" / "anthropic"


def test_get_claude_config_dir_returns_shared_env_value_in_shared_mode(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In shared mode, get_claude_config_dir returns the value of $CLAUDE_CONFIG_DIR."""
    shared = tmp_path / "shared-claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(shared))
    agent, _ = make_claude_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        agent_config=ClaudeAgentConfig(check_installation=False, isolate_local_config_dir=False),
    )

    assert agent.get_claude_config_dir() == shared


def test_get_claude_config_dir_falls_back_to_home_in_shared_mode_when_env_unset(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In shared mode with $CLAUDE_CONFIG_DIR unset, get_claude_config_dir falls back
    to ``~/.claude/`` (claude's own default), so shared mode effectively
    means "don't touch the config dir at all -- inherit whatever the parent shell would
    have used."
    """
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    agent, _ = make_claude_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        agent_config=ClaudeAgentConfig(check_installation=False, isolate_local_config_dir=False),
    )

    assert agent.get_claude_config_dir() == Path.home() / ".claude"


# approve_api_key_for_claude Tests


class _EnvVarFakeHost(FakeHost):
    """``FakeHost`` extension that stores a host env-var dict so tests can simulate
    the result of ``--host-env-file`` / ``--pass-host-env`` having been written.
    """

    host_env_vars: dict[str, str] = Field(default_factory=dict, description="Stand-in for /mngr/env contents")

    def get_env_var(self, key: str) -> str | None:
        return self.host_env_vars.get(key)

    def get_env_vars(self) -> dict[str, str]:
        return dict(self.host_env_vars)


def _empty_create_agent_options() -> CreateAgentOptions:
    return CreateAgentOptions(agent_type=AgentTypeName("claude"))


def _create_agent_options_with_env_var(value: str) -> CreateAgentOptions:
    return CreateAgentOptions(
        agent_type=AgentTypeName("claude"),
        environment=AgentEnvironmentOptions(env_vars=(EnvVar(key="ANTHROPIC_API_KEY", value=value),)),
    )


def test_approve_api_key_no_keys_anywhere_writes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    data: dict[str, object] = {}
    host = cast(OnlineHostInterface, _EnvVarFakeHost())
    approve_api_key_for_claude(data, host=host, options=_empty_create_agent_options())
    assert "customApiKeyResponses" not in data


def test_approve_api_key_picks_up_host_env_var(monkeypatch: pytest.MonkeyPatch) -> None:
    """The LOCAL/Docker minds path: ANTHROPIC_API_KEY arrives only via --host-env-file,
    so the approval must consult ``host.get_env_var`` to find it."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    key = "sk-ant-api03-" + "a" * 80 + "host-env-trailing"
    data: dict[str, object] = {}
    host = cast(OnlineHostInterface, _EnvVarFakeHost(host_env_vars={"ANTHROPIC_API_KEY": key}))
    approve_api_key_for_claude(data, host=host, options=_empty_create_agent_options())
    approved = cast(dict[str, list[str]], data["customApiKeyResponses"])["approved"]
    assert key[-20:] in approved


def test_approve_api_key_picks_up_options_env_var(monkeypatch: pytest.MonkeyPatch) -> None:
    """The IMBUE_CLOUD lease path supplies ANTHROPIC_API_KEY via ``--env``; the
    approval must walk ``options.environment.env_vars`` to pick that up."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    key = "sk-ant-api03-" + "b" * 80 + "options-env-trail"
    data: dict[str, object] = {}
    host = cast(OnlineHostInterface, _EnvVarFakeHost())
    approve_api_key_for_claude(data, host=host, options=_create_agent_options_with_env_var(key))
    approved = cast(dict[str, list[str]], data["customApiKeyResponses"])["approved"]
    assert key[-20:] in approved


def test_approve_api_key_picks_up_process_env_var(monkeypatch: pytest.MonkeyPatch) -> None:
    """``os.environ`` remains the source for the legacy IMBUE_CLOUD ``subprocess_env`` injection."""
    key = "sk-ant-api03-" + "c" * 80 + "proc-env-trailing"
    monkeypatch.setenv("ANTHROPIC_API_KEY", key)
    data: dict[str, object] = {}
    host = cast(OnlineHostInterface, _EnvVarFakeHost())
    approve_api_key_for_claude(data, host=host, options=_empty_create_agent_options())
    approved = cast(dict[str, list[str]], data["customApiKeyResponses"])["approved"]
    assert key[-20:] in approved


def test_approve_api_key_collects_keys_from_every_source(monkeypatch: pytest.MonkeyPatch) -> None:
    """Different sources yield different keys; all suffixes should end up approved."""
    proc_key = "sk-ant-api03-" + "1" * 80 + "proc-tail-end-here"
    options_key = "sk-ant-api03-" + "2" * 80 + "options-tail-here"
    host_key = "sk-ant-api03-" + "3" * 80 + "host-tail-end-here"
    monkeypatch.setenv("ANTHROPIC_API_KEY", proc_key)
    data: dict[str, object] = {}
    host = cast(OnlineHostInterface, _EnvVarFakeHost(host_env_vars={"ANTHROPIC_API_KEY": host_key}))
    approve_api_key_for_claude(
        data,
        host=host,
        options=_create_agent_options_with_env_var(options_key),
    )
    approved = cast(dict[str, list[str]], data["customApiKeyResponses"])["approved"]
    assert proc_key[-20:] in approved
    assert options_key[-20:] in approved
    assert host_key[-20:] in approved


def test_approve_api_key_no_host_argument_falls_back_to_process_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """The deploy-image caller passes neither ``host`` nor ``options``; the function still
    has to honor ``os.environ`` so the deploy path keeps working."""
    key = "sk-ant-api03-" + "d" * 80 + "deploy-tail-here"
    monkeypatch.setenv("ANTHROPIC_API_KEY", key)
    data: dict[str, object] = {}
    approve_api_key_for_claude(data)
    approved = cast(dict[str, list[str]], data["customApiKeyResponses"])["approved"]
    assert key[-20:] in approved


def test_stacked_role_prompts_reach_claude_as_one_flag_carrying_every_block() -> None:
    """Claude gets ONE --append-system-prompt whose value holds every stacked role's block.

    One flag rather than one per block because claude's flag is last-wins (verified against
    claude 2.1.220): repeating it would deliver only the final block and silently drop every
    role stacked before it. The sentinels make both blocks' presence checkable.
    """
    agent = ClaudeAgent.model_construct(
        agent_config=ClaudeAgentConfig(
            append_system_prompt=(SystemPromptText("SENTINEL_A"), SystemPromptText("SENTINEL_B")),
            check_installation=False,
        )
    )
    args = agent._build_append_system_prompt_args()
    assert len(args) == 2, f"expected exactly one flag and one value, got {args!r}"
    flag, value = args
    assert flag == "--append-system-prompt"
    assert "SENTINEL_A" in value
    assert "SENTINEL_B" in value
    assert value.index("SENTINEL_A") < value.index("SENTINEL_B"), "blocks must keep stack order"


def test_claude_emits_no_prompt_flag_when_no_role_contributed_one() -> None:
    agent = ClaudeAgent.model_construct(agent_config=ClaudeAgentConfig(check_installation=False))
    assert agent._build_append_system_prompt_args() == ()


def test_preflight_waits_for_an_unpainted_pane_instead_of_refusing(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """A pane that has not drawn its input box yet is waited for, not refused.

    `create` delivers a new agent's first message as soon as the session_started hook fires,
    and that hook runs when claude STARTS, not when its TUI has painted. Preflight runs before
    the readiness wait, so refusing on the first look would fail the opening message of every
    new agent -- the `/welcome` chat among them.
    """
    blank_then_ready: list[str | None] = ["", _NORMAL_READY_PANE]
    agent = _make_scripted_agent(
        local_provider, tmp_path, temp_mngr_ctx, blank_then_ready, agent_class=_PaintsLaterClaudeAgent
    )
    agent._preflight_send_message(_TARGET)


class _VersionedScriptedClaudeAgent(_ScriptedPaneClaudeAgent):
    """Scripted agent whose host reports a fixed claude version, so no ``claude`` binary is run."""

    def _get_installed_claude_version(self) -> str | None:
        return "9.9.9"


def _unrecognized_dialog_shape_logs(log_warnings: list[str]) -> list[str]:
    return [message for message in log_warnings if message.startswith("Unrecognized dialog refused a send")]


def test_preflight_refusing_an_unrecognized_dialog_logs_its_shape_without_its_text(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext, log_warnings: list[str]
) -> None:
    """The refusal logs the claude version and the pane's shape -- and none of the pane's words."""
    pane = "  Try the new widget?\n\n  ❯ 1. Yes, try it\n    2. Not now\n"
    agent = _make_scripted_agent(
        local_provider, tmp_path, temp_mngr_ctx, [pane], agent_class=_VersionedScriptedClaudeAgent
    )
    with pytest.raises(DialogDetectedError):
        agent._preflight_send_message(_TARGET)
    shape_logs = _unrecognized_dialog_shape_logs(log_warnings)
    assert len(shape_logs) == 1
    shape_log = shape_logs[0]
    assert "claude version: 9.9.9" in shape_log
    assert "selector present: True" in shape_log
    assert "selector options: 2" in shape_log
    assert "esc phrase in bottom 3 lines: False" in shape_log
    assert "widget" not in shape_log and "Not now" not in shape_log


def test_preflight_refusing_an_uncapturable_pane_logs_no_shape(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext, log_warnings: list[str]
) -> None:
    """A capture that fails is logged as uncaptured, not as a dialog with no selector and no footer."""
    agent = _make_scripted_agent(
        local_provider, tmp_path, temp_mngr_ctx, [None], agent_class=_VersionedScriptedClaudeAgent
    )
    with pytest.raises(DialogDetectedError):
        agent._preflight_send_message(_TARGET)
    shape_logs = _unrecognized_dialog_shape_logs(log_warnings)
    assert len(shape_logs) == 1
    assert "pane could not be captured" in shape_logs[0]
    assert "selector present" not in shape_logs[0]


class _CaptureFailingClaudeAgent(_VersionedScriptedClaudeAgent):
    """Scripted agent whose pane capture fails the way a dropped SSH connection does."""

    def _capture_input_box_pane_content(self, tmux_target: TmuxWindowTarget | str) -> str | None:
        raise HostConnectionError("connection dropped")


def test_unrecognized_dialog_shape_log_survives_a_capture_that_loses_the_host(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext, log_warnings: list[str]
) -> None:
    """A lost connection is logged as an uncaptured pane rather than raised over the send's refusal."""
    agent = _make_scripted_agent(local_provider, tmp_path, temp_mngr_ctx, [], agent_class=_CaptureFailingClaudeAgent)
    agent._log_unrecognized_dialog_shape(_TARGET)
    shape_logs = _unrecognized_dialog_shape_logs(log_warnings)
    assert len(shape_logs) == 1
    assert "pane could not be captured" in shape_logs[0]


class _MarkActiveFailingHost(Host):
    """A local Host on which the command that sets an agent's ``active`` marker fails."""

    def execute_stateful_command(
        self,
        command: str,
        user: str | None = None,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        timeout_seconds: float | None = None,
        on_output: Callable[[str, bool], None] | None = None,
    ) -> CommandResult:
        if MARK_ACTIVE_AND_EMIT_ACTIVITY_EVENT in command:
            return CommandResult(stdout="", stderr="touch: active: Permission denied", success=False)
        return super().execute_stateful_command(command, user, cwd, env, timeout_seconds, on_output)


def test_a_failed_active_mark_for_a_message_taken_before_its_turn_is_recorded_as_a_message_event(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    host = make_local_host_of_class(local_provider, _MarkActiveFailingHost)
    agent, _ = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx, host=host)

    agent._on_message_taken_before_turn()

    events_path = agent._get_agent_dir() / "events" / "messages" / "events.jsonl"
    events = [json.loads(line) for line in events_path.read_text().splitlines()]
    assert [(event["type"], event["detail"]) for event in events] == [
        (
            "mark_active_failed",
            "the agent holds a message it has not started, but setting its active marker failed: touch: active: Permission denied",
        )
    ]


class _UnreachableFakeHost(FakeHost):
    """A host whose commands fail the way a remote host's do when SSH times out or drops."""

    def execute_idempotent_command(
        self,
        command: str,
        user: str | None = None,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        timeout_seconds: float | None = None,
    ) -> CommandResult:
        raise HostConnectionError("connection timed out")


class _ScriptedResultFakeHost(FakeHost):
    """A host that answers every command with one fixed result, so no real binary is run."""

    scripted_result: CommandResult = Field(description="The result every command returns")

    def execute_idempotent_command(
        self,
        command: str,
        user: str | None = None,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        timeout_seconds: float | None = None,
    ) -> CommandResult:
        return self.scripted_result


@pytest.mark.parametrize(
    ("host", "expected_version"),
    [
        pytest.param(
            _ScriptedResultFakeHost(
                scripted_result=CommandResult(stdout="2.1.50 (Claude Code)\n", stderr="", success=True)
            ),
            "2.1.50",
            id="reports-version",
        ),
        pytest.param(
            _ScriptedResultFakeHost(
                scripted_result=CommandResult(stdout="", stderr="claude: command not found", success=False)
            ),
            None,
            id="command-fails",
        ),
        # The probe only feeds the refusal's log, so an unreachable host must not raise over the refusal.
        pytest.param(_UnreachableFakeHost(), None, id="host-unreachable"),
    ],
)
def test_installed_claude_version_reads_what_the_host_reports(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    host: FakeHost,
    expected_version: str | None,
) -> None:
    agent = _make_scripted_agent(local_provider, tmp_path, temp_mngr_ctx, [])
    agent = agent.model_copy_update(to_update(agent.field_ref().host, cast(OnlineHostInterface, host)))
    assert agent._get_installed_claude_version() == expected_version


def test_preflight_refusing_a_named_dialog_does_not_log_an_unrecognized_shape(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext, log_warnings: list[str]
) -> None:
    agent = _make_scripted_agent(
        local_provider, tmp_path, temp_mngr_ctx, [_COMMAND_SHELL_MODE_PANE], agent_class=_VersionedScriptedClaudeAgent
    )
    with pytest.raises(DialogDetectedError):
        agent._preflight_send_message(_TARGET)
    assert not _unrecognized_dialog_shape_logs(log_warnings)


def test_preflight_still_refuses_a_pane_that_never_paints(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """The grace above is a wait, not a bypass: a pane that stays unreadable is still refused."""
    agent = _make_scripted_agent(
        local_provider,
        tmp_path,
        temp_mngr_ctx,
        ["something we cannot name"],
        agent_class=_VersionedScriptedClaudeAgent,
    )
    with pytest.raises(DialogDetectedError):
        agent._preflight_send_message(_TARGET)
