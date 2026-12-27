from __future__ import annotations

import copy
import getpass
import hashlib
import importlib.resources
import json
import os
import random
import shlex
from collections.abc import Mapping
from collections.abc import Sequence
from datetime import datetime
from datetime import timezone
from pathlib import Path
from typing import Annotated
from typing import Any
from typing import Callable
from typing import ClassVar
from typing import Final
from typing import assert_never

import click
from loguru import logger
from pydantic import Field

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.concurrency_group.errors import ProcessSetupError
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.logging import log_span
from imbue.imbue_common.pure import pure
from imbue.mngr.agents.base_agent import BaseAgent
from imbue.mngr.agents.base_agent import build_stderr_tee_redirect
from imbue.mngr.agents.base_agent import quote_agent_args
from imbue.mngr.agents.common_transcript import provision_scripts_to_commands_dir
from imbue.mngr.agents.installation import VersionMismatchPolicy
from imbue.mngr.agents.installation import ensure_cli_installed
from imbue.mngr.agents.installation import verify_pinned_cli_version
from imbue.mngr.agents.output_styles import read_output_style_files
from imbue.mngr.agents.output_styles import resolve_output_style
from imbue.mngr.agents.tui_agent import InteractiveTuiAgent
from imbue.mngr.agents.tui_utils import EnterRetryGate
from imbue.mngr.agents.tui_utils import PANE_TARGET_SHELL_VARIABLE
from imbue.mngr.agents.tui_utils import POST_SUBMIT_DIALOG_OBSERVE_SECONDS
from imbue.mngr.agents.tui_utils import SubmissionConfirmationPolicy
from imbue.mngr.agents.tui_utils import SubmissionEvidenceProbe
from imbue.mngr.agents.tui_utils import TUI_READY_TIMEOUT_SECONDS
from imbue.mngr.agents.tui_utils import UnconfirmedSubmissionReading
from imbue.mngr.agents.tui_utils import build_changed_token_probe
from imbue.mngr.agents.tui_utils import build_file_mtime_token_command
from imbue.mngr.agents.tui_utils import build_normalized_message_probe
from imbue.mngr.agents.tui_utils import build_unsubmitted_message_retry_gate
from imbue.mngr.agents.tui_utils import is_shell_command_message
from imbue.mngr.agents.tui_utils import send_enter_keystroke
from imbue.mngr.agents.tui_utils import send_key_keystroke
from imbue.mngr.agents.update_policy import AgentUpdatePolicy
from imbue.mngr.agents.update_policy import is_self_update_disabled
from imbue.mngr.agents.upgrade import AGENT_DATA_RELATIVE_PATH
from imbue.mngr.agents.upgrade import build_command_script_files
from imbue.mngr.agents.upgrade import build_shared_shell_lib_files
from imbue.mngr.agents.upgrade import is_hooks_value_well_formed
from imbue.mngr.agents.upgrade import parse_json_object_input
from imbue.mngr.agents.upgrade import read_stored_launch_command
from imbue.mngr.api.preservation import PreservedItem
from imbue.mngr.api.preservation import adopt_sessions
from imbue.mngr.api.preservation import dedupe_by_resolved_path
from imbue.mngr.api.preservation import iter_agent_session_paths
from imbue.mngr.api.preservation import preserve_agent_state
from imbue.mngr.api.preservation import preserve_host_agents_on_destroy
from imbue.mngr.api.preservation import require_unique_match
from imbue.mngr.api.preservation import run_adopt_session_preflight
from imbue.mngr.config.data_types import AgentTypeConfig
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.config.external_settings import apply_settings_patch
from imbue.mngr.config.field_markers import SettingsPatchField
from imbue.mngr.errors import AgentStartError
from imbue.mngr.errors import ConfigError
from imbue.mngr.errors import ConfigParseError
from imbue.mngr.errors import HostConnectionError
from imbue.mngr.errors import InvalidUpgradeInputError
from imbue.mngr.errors import NoCommandDefinedError
from imbue.mngr.errors import PluginMngrError
from imbue.mngr.errors import SendFailureKind
from imbue.mngr.errors import SendMessageError
from imbue.mngr.errors import UserInputError
from imbue.mngr.hosts.common import classify_waiting_reason
from imbue.mngr.hosts.common import get_agent_state_dir_path
from imbue.mngr.hosts.common import is_macos
from imbue.mngr.hosts.file_upload import upload_files_in_bulk
from imbue.mngr.hosts.host import write_json_dict_via_host
from imbue.mngr.hosts.tmux import PANE_SESSION_NAME_SHELL_EXPRESSION
from imbue.mngr.hosts.tmux import TmuxWindowTarget
from imbue.mngr.hosts.tmux import upgrade_literal_session_name_argument
from imbue.mngr.interfaces.agent import AgentInterface
from imbue.mngr.interfaces.agent import CliBackedAgentMixin
from imbue.mngr.interfaces.agent import HasAutoInstallMixin
from imbue.mngr.interfaces.agent import HasCommonTranscriptMixin
from imbue.mngr.interfaces.agent import HasCompactionMixin
from imbue.mngr.interfaces.agent import HasSessionAdoptionMixin
from imbue.mngr.interfaces.agent import HasSessionPreservationMixin
from imbue.mngr.interfaces.agent import HasUnattendedModeMixin
from imbue.mngr.interfaces.agent import HasVersionManagementMixin
from imbue.mngr.interfaces.agent import SupportsLiveOutputMixin
from imbue.mngr.interfaces.agent import UpgradableAgentMixin
from imbue.mngr.interfaces.agent import read_idle_since_for_compaction
from imbue.mngr.interfaces.data_types import FileTransferSpec
from imbue.mngr.interfaces.data_types import FileType
from imbue.mngr.interfaces.data_types import HarnessFileSpec
from imbue.mngr.interfaces.data_types import RelativePath
from imbue.mngr.interfaces.host import CreateAgentOptions
from imbue.mngr.interfaces.host import HostInterface
from imbue.mngr.interfaces.host import HostLocation
from imbue.mngr.interfaces.host import OnlineHostInterface
from imbue.mngr.interfaces.live_output import LiveOutputReader
from imbue.mngr.plugins.hookspecs import OnBeforeCreateArgs
from imbue.mngr.primitives import AgentTypeName
from imbue.mngr.primitives import CommandString
from imbue.mngr.primitives import DiscoveredAgent
from imbue.mngr.primitives import OutputStyleName
from imbue.mngr.primitives import SystemPromptText
from imbue.mngr.primitives import TransferMode
from imbue.mngr.primitives import WaitingReason
from imbue.mngr.utils.git_utils import find_git_source_path
from imbue.mngr.utils.polling import poll_until
from imbue.mngr.utils.thread_cleanup import start_mngr_thread
from imbue.mngr_claude import hookimpl
from imbue.mngr_claude import resources as _claude_resources
from imbue.mngr_claude.claude_config import ClaudeDirectoryNotTrustedError
from imbue.mngr_claude.claude_config import ClaudeEffortCalloutNotDismissedError
from imbue.mngr_claude.claude_config import ClaudeOnboardingNotCompletedError
from imbue.mngr_claude.claude_config import ClaudeSettingsQueryError
from imbue.mngr_claude.claude_config import ClaudeSettingsSource
from imbue.mngr_claude.claude_config import GET_SETTINGS_REQUEST_LINE
from imbue.mngr_claude.claude_config import KEYBINDINGS_FILENAME
from imbue.mngr_claude.claude_config import MANAGED_SETTINGS_RELATIVE_PATH
from imbue.mngr_claude.claude_config import MARK_ACTIVE_AND_EMIT_ACTIVITY_EVENT
from imbue.mngr_claude.claude_config import PERMISSIONS_WAITING_FILENAME
from imbue.mngr_claude.claude_config import acknowledge_cost_threshold
from imbue.mngr_claude.claude_config import add_claude_trust_for_path
from imbue.mngr_claude.claude_config import auto_dismiss_claude_dialogs
from imbue.mngr_claude.claude_config import build_mngr_hook_configs_for_options
from imbue.mngr_claude.claude_config import check_claude_dialogs_dismissed
from imbue.mngr_claude.claude_config import complete_onboarding
from imbue.mngr_claude.claude_config import disable_lsp_recommendations
from imbue.mngr_claude.claude_config import dismiss_effort_callout
from imbue.mngr_claude.claude_config import encode_claude_project_dir_name
from imbue.mngr_claude.claude_config import ensure_chat_cancel_tap_keybinding
from imbue.mngr_claude.claude_config import find_project_config
from imbue.mngr_claude.claude_config import find_user_config_in_isolated_mode
from imbue.mngr_claude.claude_config import find_user_config_in_unisolated_mode
from imbue.mngr_claude.claude_config import fold_hook_configs
from imbue.mngr_claude.claude_config import get_agent_claude_config_dir
from imbue.mngr_claude.claude_config import get_agent_claude_plugin_dir
from imbue.mngr_claude.claude_config import get_agent_hook_settings_path
from imbue.mngr_claude.claude_config import get_claude_config_dir
from imbue.mngr_claude.claude_config import get_managed_settings_path
from imbue.mngr_claude.claude_config import get_user_claude_config_dir
from imbue.mngr_claude.claude_config import has_mngr_hook_entry
from imbue.mngr_claude.claude_config import is_effort_callout_dismissed
from imbue.mngr_claude.claude_config import is_onboarding_completed
from imbue.mngr_claude.claude_config import is_source_directory_trusted
from imbue.mngr_claude.claude_config import parse_settings_sources
from imbue.mngr_claude.claude_config import read_claude_config
from imbue.mngr_claude.claude_config import rebuild_hooks_keeping_agent_options
from imbue.mngr_claude.claude_config import remove_claude_trust_for_path
from imbue.mngr_claude.claude_config import resolve_shared_claude_config_dir
from imbue.mngr_claude.compaction import CLAUDE_DEFAULT_CACHE_TTL_MINUTES
from imbue.mngr_claude.compaction import get_agent_context_tokens
from imbue.mngr_claude.compaction import get_agent_idle_since
from imbue.mngr_claude.compaction import record_agent_compacted
from imbue.mngr_claude.dialogs import AGENT_LIST_MAIN_ROW_LABEL
from imbue.mngr_claude.dialogs import AGENT_LIST_UNVIEWED_ROW_GLYPH
from imbue.mngr_claude.dialogs import AGENT_LIST_VIEWED_ROW_GLYPHS
from imbue.mngr_claude.dialogs import CLAUDE_CODE_VERSION
from imbue.mngr_claude.dialogs import COMPACT_COMMAND
from imbue.mngr_claude.dialogs import DialogBlocked
from imbue.mngr_claude.dialogs import INPUT_PROMPT_GLYPH
from imbue.mngr_claude.dialogs import INPUT_REGION_LINES
from imbue.mngr_claude.dialogs import Unrecognized
from imbue.mngr_claude.dialogs import classify
from imbue.mngr_claude.dialogs import count_message_turns_above_input_row
from imbue.mngr_claude.dialogs import deal_with_dialogs
from imbue.mngr_claude.dialogs import describe_unrecognized_pane
from imbue.mngr_claude.dialogs import format_unrecognized_pane_shape
from imbue.mngr_claude.dialogs import get_input_row
from imbue.mngr_claude.dialogs import get_pane_text_without_input_row_hints
from imbue.mngr_claude.dialogs import has_input_prompt_line
from imbue.mngr_claude.dialogs import is_another_conversation_in_view
from imbue.mngr_claude.dialogs import is_input_text_of_message
from imbue.mngr_claude.dialogs import is_nonbenign_answer_allowed
from imbue.mngr_claude.dialogs import is_restored_compact_command
from imbue.mngr_claude.dialogs import is_stranded_in_empty_shell_mode
from imbue.mngr_claude.stream_buffer import SnapshotDeltaReader

_READY_SIGNAL_TIMEOUT_SECONDS: Final[float] = 10.0

# The agent's live model selection, at the agent state dir root, for any client
# that wants to show or reconcile it. Seeded at provision from the launch
# settings; thereafter written by the statusline script. Kept in sync with
# claude_status_line.sh, the workspace-side writer.
_MODEL_STATE_FILE_NAME: Final[str] = "model_state.json"

# Budget for leaving a bare-`!` shell-mode strand: retries, and the wait for the
# `❯` prompt to return after each.
_SHELL_MODE_EXIT_MAX_ATTEMPTS: Final[int] = 3
_SHELL_MODE_EXIT_POLL_SECONDS: Final[float] = 2.0

_SHORTCUTS_PANEL_KEY: Final[str] = "?"

# How long to wait for the input row to empty after pressing ``_INPUT_LINE_CLEAR_KEYS``.
_INPUT_LINE_CLEAR_POLL_SECONDS: Final[float] = 2.0

# How much of a message the screen probe compares against what Claude shows of it: more than one
# screen line of it ever holds.
_SCREEN_PROBE_MESSAGE_CHARS: Final[int] = 1000

# Reads Claude's screen (C locale, byte-wise) for a just-submitted message: prints how many past user
# turns above the input row show it, then 1 when the input row still holds it (its words, or a paste
# placeholder), else 0. Prints nothing when no input row is on screen (a dialog occupies it) or when the
# agent list under it shows a subagent's conversation on screen, where the turns shown are the
# subagent's. The input row is the lowest prompt-glyph line among the last ``region`` non-blank lines
# that is not the agent list's cursor row, as ``dialogs`` finds it.
_SCREEN_SUBMISSION_AWK: Final[str] = r"""
function norm(s) { s = tolower(s); gsub(/[^a-z0-9]/, "", s); return s }
function is_placeholder(s,   at) { at = index(s, ph); return at > 0 && at <= 6 }
function strip_lead(s) { sub(/^[ \t]+/, "", s); return s }
function agent_row_dot_length(s,   dot_count, idx, dots) {
  dot_count = split(viewed_dots " " unviewed_dot, dots, " ")
  for (idx = 1; idx <= dot_count; idx++) if (index(s, dots[idx]) == 1) return length(dots[idx])
  return 0
}
function is_focused_agent_row(s,   dot_length) {
  if (index(s, glyph) != 1) return 0
  s = substr(s, length(glyph) + 1)
  if (s !~ /^[ \t]/) return 0
  s = strip_lead(s)
  dot_length = agent_row_dot_length(s)
  return dot_length > 0 && substr(s, dot_length + 1) ~ /^[ \t]/
}
function is_unviewed_main_row(s) {
  if (index(s, glyph) == 1) s = substr(s, length(glyph) + 1)
  if (s !~ /^[ \t]/) return 0
  s = strip_lead(s); sub(/[ \t]+$/, "", s)
  if (index(s, unviewed_dot) != 1) return 0
  s = substr(s, length(unviewed_dot) + 1)
  return s ~ /^[ \t]/ && strip_lead(s) == main_label
}
{ line[NR] = $0 }
END {
  input = 0; seen = 0
  for (i = NR; i >= 1 && seen < region; i--) {
    if (line[i] ~ /[^ \t]/) { seen++; if (index(line[i], glyph) == 1 && !is_focused_agent_row(line[i])) { input = i; break } }
  }
  if (input == 0) exit
  for (i = input + 1; i <= NR; i++) if (is_unviewed_main_row(line[i])) exit
  count = 0
  for (i = 1; i < input; i++) {
    if (index(line[i], glyph) != 1) continue
    shown = substr(line[i], length(glyph) + 1)
    if (is_placeholder(shown)) { count++; continue }
    words = norm(shown)
    if (words != "" && index(msg, words) == 1) count++
  }
  held = substr(line[input], length(glyph) + 1)
  held_words = norm(held)
  in_box = is_placeholder(held) || (held_words != "" && index(msg, held_words) == 1)
  print count, (in_box ? 1 : 0)
}
"""
# Claude Code's editing keys that empty a one-line input: end of line, then delete to line start.
# Both are inert on an empty input (unlike Ctrl+C, whose second press exits).
_INPUT_LINE_CLEAR_KEYS: Final[tuple[str, ...]] = ("C-e", "C-u")

# Paths within ~/.claude/ to sync to the per-agent config dir.
# Used by both get_files_for_deploy() and provision() to ensure consistency.
_CLAUDE_HOME_SYNC_DIRS: Final[tuple[str, ...]] = ("skills", "agents", "commands", "plugins")

# Subset of _CLAUDE_HOME_SYNC_DIRS synced via child-level symlinks (one symlink per
# child) instead of a single dir-level symlink, so the per-agent config dir can hold
# its own real files alongside the shared source: plugins/ for generated config files,
# skills/ for a skill-provisioned agent's own primary skill.
_CLAUDE_HOME_CHILD_SYMLINK_DIRS: Final[tuple[str, ...]] = ("skills", "plugins")

# Individual files from ~/.claude/ to sync (not generated/transformed).
# settings.json is handled separately by _build_settings_json.
_CLAUDE_HOME_SYNC_FILES: Final[tuple[str, ...]] = ("keybindings.json",)

_INSTALLED_PLUGINS_RELATIVE_PATH: Final[Path] = Path("plugins") / "installed_plugins.json"
_KNOWN_MARKETPLACES_RELATIVE_PATH: Final[Path] = Path("plugins") / "known_marketplaces.json"

_INSTALLED_PLUGINS_SENTINEL_PREFIX: Final[str] = "/__mngr_plugins_source__"
"""Sentinel prefix written into plugin/marketplace path values at deploy build time.

At build time, ``get_files_for_deploy`` rewrites absolute local paths
(e.g. /home/user/.claude/plugins/cache/...) to use this sentinel prefix
in both installed_plugins.json (installPath) and known_marketplaces.json
(installLocation).  At runtime, ``_resolve_plugins_dir_sentinel``
rewrites the sentinel to the actual per-agent config dir.  This avoids
depending on the build machine's home directory path.
"""


# An mngr agent's isolated Claude config dir lives at
# <agent_state_dir>/plugin/claude/anthropic/ (the per-agent replacement for ~/.claude/),
# with session JSONLs filed under its projects/ subdir. Both live local mngr agents and
# preserved agents mirror this layout, so --adopt can resolve a session ID against
# either. Derived from the single-source ``get_agent_claude_config_dir`` (passing an empty
# base yields the agent-relative subpath) so this layout never drifts from it.
_AGENT_CLAUDE_CONFIG_RELPATH: Final[Path] = get_agent_claude_config_dir(Path())
_AGENT_CLAUDE_PROJECTS_RELPATH: Final[Path] = _AGENT_CLAUDE_CONFIG_RELPATH / "projects"


def _mngr_session_projects_dirs(mngr_ctx: MngrContext) -> list[Path]:
    """Return the per-agent Claude ``projects`` directories on the local host.

    Scans both live local mngr agents (``<host_dir>/agents/<id>/...``) and
    preserved agents (``<host_dir>/preserved/<name>--<id>/...``; see
    ``preserve_sessions_on_destroy``), each of which stores its session JSONLs
    at ``plugin/claude/anthropic/projects/<encoded-work-dir>/``.

    Only the local host dir is scanned: an adopted session's files are copied
    onto the destination host from a path that must already be reachable as a
    local source, so remote agents' session dirs are not searched here.
    """
    local_host_dir = Path(mngr_ctx.config.default_host_dir).expanduser()
    return iter_agent_session_paths(local_host_dir, _AGENT_CLAUDE_PROJECTS_RELPATH)


def _resolve_adopt_session(adopt_session_arg: str, mngr_ctx: MngrContext) -> tuple[str, Path]:
    """Resolve an --adopt argument to a (session_id, project_dir) pair.

    Accepts either:
    - A path to a .jsonl file (e.g. ~/.claude/projects/foo/abc123.jsonl)
    - A session ID string, searched across (all of):
      * the current config dir's ``projects/`` ($CLAUDE_CONFIG_DIR or ~/.claude)
      * the user-scope ``~/.claude/projects/``
      * every live local mngr agent's per-agent ``projects/`` dir
      * every preserved agent's ``projects/`` dir (preserve_sessions_on_destroy)

      All of these dirs are searched; a session ID matching in more than one is
      rejected as ambiguous (the user must pass the full ``.jsonl`` path).

    Returns (session_id, source_project_dir).
    """
    if adopt_session_arg.endswith(".jsonl"):
        session_file = Path(adopt_session_arg).resolve()
        if not session_file.exists():
            raise UserInputError(f"Session file not found: {session_file}")
        return session_file.stem, session_file.parent

    # Search the current config dir, the user-scope dir, and every live local
    # mngr agent and preserved agent (all of them -- a session ID matching in
    # multiple dirs is treated as ambiguous below, not resolved by order).
    # Inside an mngr agent CLAUDE_CONFIG_DIR points to the agent's isolated
    # config dir while the user's sessions live in the user-scope dir.
    current_config_dir = get_claude_config_dir()
    user_config_dir = get_user_claude_config_dir()

    candidate_dirs = [current_config_dir / "projects", user_config_dir / "projects"]
    candidate_dirs.extend(_mngr_session_projects_dirs(mngr_ctx))
    search_dirs = dedupe_by_resolved_path(candidate_dirs)

    matches: list[Path] = []
    for projects_dir in search_dirs:
        if projects_dir.exists():
            matches.extend(projects_dir.glob(f"*/{adopt_session_arg}.jsonl"))

    # Don't enumerate the searched dirs in the not-found message: there is one per local mngr
    # agent, so the list can run to hundreds of paths. The --adopt help documents the search
    # scope (current/user Claude config dirs, live agents, preserved agents).
    match = require_unique_match(
        matches,
        not_found_message=(
            f"Session {adopt_session_arg} not found. "
            "Check that the session ID is correct, or pass a path to the .jsonl file."
        ),
        ambiguous_message=(
            f"Session {adopt_session_arg} found in multiple project directories; "
            "pass the full path to the .jsonl file to specify which one:"
        ),
    )
    return adopt_session_arg, match.parent


# Separator between stacked `append_system_prompt` blocks. Blank line, so each role's
# block reads as its own paragraph in the assembled prompt.
APPEND_SYSTEM_PROMPT_SEPARATOR: Final[str] = "\n\n"


class ClaudeAgentConfig(AgentTypeConfig):
    """Config for the claude agent type."""

    # role behaviour, set by a create template and applied by this harness
    #
    # Both are harness-neutral *intent*: a role states them once and each harness applies
    # them its own way. They live on the harness subclasses rather than AgentTypeConfig so
    # a harness that cannot honour them has no field to route to -- the create then fails
    # naming the template, instead of launching an agent that quietly ignores its role.
    output_style: OutputStyleName | None = Field(
        default=None,
        description="Name of an output style to launch with, matched against the `name:` "
        "frontmatter of a file in the work dir's output-style directory. Scalar: the last "
        "template in the stack to set it wins.",
    )
    append_system_prompt: tuple[SystemPromptText, ...] = Field(
        default=(),
        description="Blocks to append to the agent's system prompt, in stack order. Aggregate: "
        "write `append_system_prompt__extend = [...]` in a template so stacked roles each "
        "contribute a block instead of the last one replacing the rest.",
    )

    command: CommandString = Field(
        default=CommandString("claude"),
        description="Command to run claude agent",
    )
    sync_home_settings: bool = Field(
        default=True,
        description="Whether to sync Claude settings from ~/.claude/ to the per-agent config dir",
    )
    sync_claude_json: bool = Field(
        default=True,
        description="Whether to sync the local ~/.claude.json to a remote host (useful for API key settings and permissions)",
    )
    sync_repo_settings: bool = Field(
        default=True,
        description="Whether to sync unversioned .claude/ settings from the repo to the agent work_dir",
    )
    sync_claude_credentials: bool = Field(
        default=True,
        description="Whether to sync the local ~/.claude/.credentials.json to the per-agent config dir",
    )
    override_settings_folder: Path | None = Field(
        default=None,
        description="Extra folder to sync to the repo .claude/ folder in the agent work_dir."
        "(files are transferred after user settings, so they can override)",
    )
    symlink_user_resources: bool = Field(
        default=True,
        description="Whether to symlink (True) or copy (False) user resources from ~/.claude/ "
        "into local per-agent config dirs. Symlinks avoid duplication and keep the "
        "per-agent dir lightweight; copies provide full isolation.",
    )
    convert_macos_credentials: bool = Field(
        default=True,
        description="Whether to convert macOS keychain credentials to flat files for remote hosts",
    )
    sync_credentials_on_login: bool = Field(
        default=True,
        description="Whether credential changes should propagate across sessions. "
        "On macOS, installs a hook to sync keychain entries after login. "
        "On Linux, symlinks (True) or copies (False) .credentials.json.",
    )
    check_installation: bool = Field(
        default=True,
        description="Check if claude is installed (if False, assumes it is already present)",
    )
    version: str | None = Field(
        default=None,
        description="Pin the Claude Code version to install (e.g., '2.1.50'). "
        "When set, installation uses this specific version and provisioning verifies the installed version matches "
        "(see `version_mismatch`), whether or not `check_installation` is set. "
        'If None, uses the latest available version. Pin alongside `update_policy = "NEVER"` to keep the '
        "binary on the pinned version (claude's auto-updater would otherwise move it off the pin).",
    )
    version_mismatch: VersionMismatchPolicy = Field(
        default=VersionMismatchPolicy.ERROR,
        description="What provisioning does when the installed claude does not report the pinned `version`. "
        "`ERROR` (default): fail the create. `WARN`: log a warning and continue on the installed binary.",
    )
    update_policy: AgentUpdatePolicy | None = Field(
        default=None,
        description="How to handle Claude Code's background auto-updater. NEVER sets DISABLE_AUTOUPDATER=1 "
        "in the agent environment so the binary stays on the installed version; AUTO leaves the auto-updater "
        "enabled. ASK has no interactive flow for claude and behaves like AUTO. When unset (the default), "
        "resolves to NEVER (auto-update disabled) so a managed agent stays on its installed version -- set "
        "AUTO to opt back into Claude Code's auto-updater. Ignored when isolate_local_config_dir=False "
        "(shared) mode.",
    )
    auto_dismiss_dialogs_at_startup: bool = Field(
        default=False,
        description="Automatically dismiss all Claude startup dialogs (trust, effort callout, onboarding) before "
        "startup. When False, the interactive flow prompts. The cost threshold and the LSP plugin offer are "
        "switched off regardless of this flag.",
    )

    auto_allow_permissions: bool = Field(
        default=False,
        description="When True, adds a PermissionRequest hook that auto-allows all permission dialogs. "
        "This means Claude Code will never pause for permission approval.",
    )
    auto_disable_questions: bool = Field(
        default=False,
        description="When True, adds `--disallowed-tools AskUserQuestion` to the agent invocation to "
        "prevent it from ever asking questions (which can cause the agent to get blocked)",
    )
    sensibly_deal_with_dialogs: tuple[str, ...] = Field(
        default=(),
        description="Nicknames of claude dialogs mngr may answer on the user's behalf when one is "
        "holding the TUI's input at send time (see mngr_claude.dialogs.SELECTABLE_NICKNAMES). Two "
        "tokens stand in for a list. 'ALL_KNOWN_DIALOGS' is every dialog mngr names an option for, "
        "each answered on that option, so it grows with the catalogue without ever becoming "
        "a guess. 'ALL_KNOWN_AND_UNKNOWN_DIALOGS' adds a fallback for surfaces mngr cannot name: "
        "press '1'. That one IS a guess -- an unnamed dialog's first option is unknown by "
        "definition -- and is only sent to a pane showing a numbered selector; if the surface "
        "does not clear, the send still refuses. "
        "Empty (the default) means mngr dismisses the dialogs "
        "Esc closes harmlessly but refuses the send for anything that needs a real answer. A dialog "
        "mngr answers is reached by cycling the selector onto a named option, never by pressing "
        "Enter on whatever happens to be highlighted.",
    )

    post_submit_dialog_observe_seconds: Annotated[float, Field(gt=0)] = Field(
        default=POST_SUBMIT_DIALOG_OBSERVE_SECONDS,
        description="How long (seconds) to keep observing the pane after a message is delivered before "
        "concluding that no blocking selector appeared -- a selector (e.g. the /model confirmation) can "
        "render a beat after the input is accepted. Also used as the per-accept poll window while clearing "
        "chained dialogs and while auto-accepting a pre-existing dialog during startup. Raise it on slow or "
        "high-latency hosts where dialogs take longer to render.",
    )
    settings_overrides: Annotated[dict[str, Any], SettingsPatchField()] = Field(
        default_factory=dict,
        description="A patch merged onto your home Claude settings at provisioning. A bare key assigns "
        "(narrowing-checked); to merge onto the base instead (or replace without the narrowing check), "
        'declare the key in a top-level `__mngr_merge` map -- `__mngr_merge = {"permissions.allow" = '
        '"extend"}` -- which vanilla Claude Code ignores. The `__extend`/`__assign` leaf suffixes are '
        "not accepted here (they would leak into settings.json as junk Claude keys). See mngr's config README.",
    )
    emit_common_transcript: bool = Field(
        default=True,
        description="Emit a common, agent-agnostic transcript alongside the raw Claude transcript. "
        "When enabled, a background process converts raw transcript events into a common format at "
        "events/claude/common_transcript/events.jsonl. The common format is an ATIF-shaped stream of "
        "user turns, agent turns, and tool results.",
    )
    preserve_sessions_on_destroy: bool = Field(
        default=True,
        description="When destroying this agent, first copy its transcripts and resumable session "
        "store to <local_host_dir>/preserved/ so they survive. Set to False to discard them.",
    )
    isolate_local_config_dir: bool = Field(
        default=True,
        description="When True (the default), provision a per-agent Claude config dir so each local agent is "
        "isolated and mngr never has to touch your default Claude config. When False, share the user's "
        "$CLAUDE_CONFIG_DIR across all claude agents instead of provisioning a per-agent config dir. In shared "
        "mode mngr still writes to your default Claude config to dismiss the cosmetic startup dialogs (trust, "
        "onboarding, effort callout) -- honoring auto_dismiss_dialogs_at_startup -- and to switch off the cost "
        "threshold and the LSP plugin offer, so none of them intercept automated input; it never accepts "
        "bypass-permissions mode there (that is handled via settings.json). "
        "Credentials stay in sync (which is what Claude subscriptions on macOS need). Only meaningful for local "
        "hosts: a non-local agent always uses an isolated config dir (the user's config and keychain live on the "
        "local machine), so this flag is ignored for remote agents. See the imbue-mngr-claude README for the "
        "shared-mode setup requirements and reduced-support limitations (including the `--settings` collision).",
    )
    use_env_config_dir: bool | None = Field(
        default=None,
        description="DEPRECATED: the old name for the inverse of isolate_local_config_dir; set "
        "isolate_local_config_dir instead. use_env_config_dir=true means the same as "
        "isolate_local_config_dir=false (share the user's $CLAUDE_CONFIG_DIR), and use_env_config_dir=false "
        "means isolate_local_config_dir=true (per-agent config dir). When set, mngr emits a deprecation "
        "warning; setting both keys to non-inverse values (e.g. both true) is an error.",
    )
    streaming_snapshot_interval_seconds: float = Field(
        default=0.0,
        description="Poll interval (in seconds) for the tmux-based response-streaming watcher. When > 0, a "
        "background watcher periodically captures the agent's tmux pane, reverse-maps the rendered "
        "assistant text back into markdown, and writes it to "
        "$MNGR_AGENT_STATE_DIR/plugin/claude/stream_buffer. When <= 0 (the default), the watcher is "
        "not provisioned or run.",
    )

    def resolve_isolate_local_config_dir(self) -> bool:
        """Return the effective ``isolate_local_config_dir``, reconciling the deprecated alias.

        ``use_env_config_dir`` is the deprecated inverse of ``isolate_local_config_dir``
        (``use_env_config_dir=true`` == ``isolate_local_config_dir=false``). When only
        the deprecated key is set, its inverse is used. When both are set they must be
        consistent inverses; setting them to the same value (e.g. both ``true``) is
        contradictory and raises. The deprecation warning is emitted separately (once,
        at provisioning time) rather than here, since this is called on every access.
        """
        if self.use_env_config_dir is None:
            return self.isolate_local_config_dir
        if "isolate_local_config_dir" in self.model_fields_set and (
            self.isolate_local_config_dir == self.use_env_config_dir
        ):
            raise ConfigError(
                "Contradictory Claude config: `isolate_local_config_dir` and the deprecated "
                "`use_env_config_dir` are inverses of each other, but both were set to the same value "
                f"(isolate_local_config_dir={self.isolate_local_config_dir}, "
                f"use_env_config_dir={self.use_env_config_dir}). Set only `isolate_local_config_dir`."
            )
        return not self.use_env_config_dir


def build_mngr_hook_configs(config: ClaudeAgentConfig, *, is_unattended: bool) -> list[dict[str, Any]]:
    """Build the list of mngr hook configs to fold into a Claude settings file.

    Always includes the readiness hooks. Adds the macOS keychain credential-sync
    hook when ``sync_credentials_on_login`` is set (on macOS), and the permission
    auto-allow hook when the agent runs unattended. The caller passes
    ``is_unattended`` from the ``HasUnattendedModeMixin`` contract
    (``is_unattended_enabled``) so the gate cannot drift from that contract; the
    agent-less deploy path passes the equivalent config field directly.
    """
    return build_mngr_hook_configs_for_options(
        is_credential_sync_enabled=config.sync_credentials_on_login and is_macos(),
        is_permission_auto_allow_enabled=is_unattended,
    )


_HOOK_GROUP_EXAMPLE: Final[str] = '{hooks = [{type = "command", command = "..."}]}'


@pure
def _is_hook_group_list(value: Any) -> bool:
    """Whether ``value`` is a list of hook groups, each a map whose ``hooks`` is a list of maps."""
    return isinstance(value, list) and all(
        isinstance(group, dict)
        and isinstance(group.get("hooks"), list)
        and all(isinstance(hook, dict) for hook in group["hooks"])
        for group in value
    )


@pure
def _check_settings_overrides_hooks_shape(settings_overrides: Mapping[str, Any]) -> None:
    """Raise ``ConfigParseError`` if the ``hooks`` that ``settings_overrides`` sets are not shaped as Claude reads them."""
    hooks = apply_settings_patch(
        {}, settings_overrides, allow_narrowing=True, base_description="an empty Claude settings file"
    ).get("hooks", {})
    if not isinstance(hooks, dict):
        raise ConfigParseError(
            "`hooks` in the agent type's `settings_overrides` must be a map from hook event name to a list of "
            f"hook groups, e.g. `hooks = {{Stop = [{_HOOK_GROUP_EXAMPLE}]}}`."
        )
    for event_name, groups in hooks.items():
        if not _is_hook_group_list(groups):
            raise ConfigParseError(
                f"`hooks.{event_name}` in the agent type's `settings_overrides` must be a list of hook groups, "
                f"each a map like `{_HOOK_GROUP_EXAMPLE}`."
            )


def _fold_mngr_hooks_and_settings_overrides(
    base_data: dict[str, Any],
    hook_configs: list[dict[str, Any]],
    settings_overrides: Mapping[str, Any],
) -> dict[str, Any]:
    """Fold ``hook_configs`` and then ``settings_overrides`` onto ``base_data``, keeping mngr's hooks through any override.

    ``hook_configs`` is folded again after the patch, so in a hook event the patch assigned, mngr's groups follow
    the user's.
    """
    patched = apply_settings_patch(
        fold_hook_configs(base_data, hook_configs),
        settings_overrides,
        allow_narrowing=True,
        base_description="mngr's Claude settings",
    )
    return fold_hook_configs(patched, hook_configs)


@pure
def _build_resumable_session_gate(encoded_project_dir: str, session_id_expression: str) -> str:
    """Shell gate that succeeds iff claude can actually resume ``session_id_expression``.

    ``claude --resume <id>`` only consults the project dir encoded from its
    (physical) cwd and ignores empty session files, so the gate checks that a
    non-empty ``<id>.jsonl`` exists at that exact path (``test -s``). A broader
    match would pass for sessions claude cannot resume -- e.g. one started from
    another cwd and filed under a different project dir -- and strand the
    launch on a fallback branch that cannot succeed either.

    A ``find`` over the whole ``projects/`` tree backstops the exact path in
    case ``encode_claude_project_dir_name`` ever diverges from Claude Code's
    encoder: a false-positive gate is harmless (claude's own failure cascades
    to the next launch branch), while a false negative would skip a viable
    resume. ``-size +0c`` keeps empty files out of the backstop too.

    ``session_id_expression`` may be a literal UUID or a shell variable
    reference like ``$MAIN_CLAUDE_SESSION_ID``; it is spliced into
    double-quoted contexts, so a variable expands at launch time.
    """
    session_file = (
        f'"${{CLAUDE_CONFIG_DIR:-$HOME/.claude}}/projects/{encoded_project_dir}/{session_id_expression}.jsonl"'
    )
    projects_root = '"${CLAUDE_CONFIG_DIR:-$HOME/.claude}/projects"'
    return (
        f"( test -s {session_file}"
        f' || find {projects_root} -name "{session_id_expression}.jsonl" -size +0c 2>/dev/null | grep -q . )'
    )


@pure
def _split_shell_words(shell_text: str) -> tuple[str, ...]:
    """The words a shell reads from ``shell_text``; its whitespace-separated pieces when its quoting does not parse."""
    try:
        return tuple(shlex.split(shell_text))
    except ValueError:
        return tuple(shell_text.split())


@pure
def _is_user_settings_flag_passed(command: str, cli_args: Sequence[str], agent_args: Sequence[str]) -> bool:
    """Whether a launch of ``command`` with these args carries a claude ``--settings`` flag (``--settings X`` or ``--settings=X``).

    ``command`` and ``cli_args`` are shell text; ``agent_args`` are raw argv.
    """
    launch_words = (
        *_split_shell_words(command),
        *(word for cli_arg in cli_args for word in _split_shell_words(cli_arg)),
        *agent_args,
    )
    return any(word == "--settings" or word.startswith("--settings=") for word in launch_words)


class ProvisioningContext(FrozenModel):
    """Runtime context derived from host type and transfer mode."""

    is_unattended: bool = Field(description="Agent runs without user interaction (remote/deploy)")
    is_auto_approve: bool = Field(
        default=False,
        description="The human auto-approved mngr's prompts (`mngr create --yes`). Dismisses first-run "
        "*dialogs* (onboarding/effort/trust), but -- unlike `is_unattended` -- does not accept "
        "bypass-permissions mode (tool auto-allow is governed by `auto_allow_permissions`).",
    )
    copy_project_config_from: Path | None = Field(
        default=None, description="Source dir to copy project config from (worktree mode)"
    )


# Claude Code auto-opens the diff sidebar in wide terminals inside a git repo; a persisted
# diffSidebarOpen=false is the opt-out, so every agent keeps the transcript at full width.
# lspRecommendationDisabled turns off the offer to install a language-server plugin (see
# claude_config.disable_lsp_recommendations).
_ALWAYS_CLAUDE_JSON_FLAGS: Final[Mapping[str, bool]] = {
    "hasAcknowledgedCostThreshold": True,
    "diffSidebarOpen": False,
    "lspRecommendationDisabled": True,
}
# First-run *dialog* dismissals (cosmetic startup prompts). Dismissed for an unattended agent
# OR when the human auto-approved mngr's prompts (--yes) -- neither changes tool permissions.
_DIALOG_DISMISS_CLAUDE_JSON_FLAGS: Final[Mapping[str, bool]] = {
    "effortCalloutDismissed": True,
    "hasCompletedOnboarding": True,
}
# Accepting bypass-permissions mode is a tool-permission change, so it applies only to a
# genuinely unattended (remote/deploy) agent -- NOT merely because the human passed --yes.
_PERMISSION_CLAUDE_JSON_FLAGS: Final[Mapping[str, bool]] = {"bypassPermissionsModeAccepted": True}
_UNATTENDED_SETTINGS_FLAGS: Final[Mapping[str, Any]] = {
    "skipDangerousModePermissionPrompt": True,
    # fastMode off by default in unattended mode (API limitation)
    "fastMode": False,
    # Feedback surveys and drafts prompt a human mid-session, which garbles an
    # unattended agent's automated input and output.
    "feedbackSurveyRate": 0,
    "feedbackDrafts": "off",
}


@pure
def compute_claude_json_flags(ctx: ProvisioningContext) -> Mapping[str, bool]:
    """Compute .claude.json flags based on provisioning context.

    Cosmetic first-run dialogs are dismissed when unattended OR when the human auto-approved
    mngr's prompts (--yes); the bypass-permissions-mode acceptance is added only when unattended.
    """
    flags = dict(_ALWAYS_CLAUDE_JSON_FLAGS)
    if ctx.is_unattended or ctx.is_auto_approve:
        flags.update(_DIALOG_DISMISS_CLAUDE_JSON_FLAGS)
    if ctx.is_unattended:
        flags.update(_PERMISSION_CLAUDE_JSON_FLAGS)
    return flags


@pure
def compute_settings_json_flags(ctx: ProvisioningContext) -> Mapping[str, Any]:
    """Compute settings.json flags based on provisioning context.

    The unattended set skips the dangerous-mode permission prompt, turns off fast mode (an
    API limitation), and silences the feedback survey and drafts, which only make sense with
    a human present. It applies only to an unattended agent -- not on a bare --yes, which
    auto-approves prompts but must not silently change tool permissions.
    """
    if ctx.is_unattended:
        return dict(_UNATTENDED_SETTINGS_FLAGS)
    return {}


@pure
def should_trust_work_dir(config: ClaudeAgentConfig, ctx: ProvisioningContext) -> bool:
    """Determine whether work_dir should be auto-trusted (a dialog-consent decision)."""
    return ctx.is_unattended or ctx.is_auto_approve or config.auto_dismiss_dialogs_at_startup


_MNGR_AGENT_CONFIG_DIR_MARKER: Final[str] = f"/{_AGENT_CLAUDE_CONFIG_RELPATH.as_posix()}/"
"""Path segment that identifies an mngr agent's Claude config directory.

Agent config dirs follow the pattern: <agent_state_dir>/plugin/claude/anthropic/.
Finding this segment in an installPath means the plugin was installed inside
an mngr agent rather than in the user's persistent ~/.claude/ directory.
"""

# The ``--settings`` flag passed to claude at launch (see ``assemble_command``),
# pointing at the per-agent managed settings file via the runtime
# $MNGR_AGENT_STATE_DIR. See ``get_managed_settings_path``.
_MANAGED_SETTINGS_SHELL_DIR: Final[str] = f"$MNGR_AGENT_STATE_DIR/{'/'.join(MANAGED_SETTINGS_RELATIVE_PATH[:-1])}"
_MANAGED_SETTINGS_SHELL_PATH: Final[str] = f"$MNGR_AGENT_STATE_DIR/{'/'.join(MANAGED_SETTINGS_RELATIVE_PATH)}"
MANAGED_SETTINGS_LAUNCH_ARG: Final[str] = f'--settings "{_MANAGED_SETTINGS_SHELL_PATH}"'

# Writes an empty managed settings file when the agent has none; claude exits when its --settings file is missing.
_MANAGED_SETTINGS_ENSURE: Final[str] = (
    f'{{ [ -e "{_MANAGED_SETTINGS_SHELL_PATH}" ]'
    f' || {{ mkdir -p "{_MANAGED_SETTINGS_SHELL_DIR}" && echo \'{{}}\' > "{_MANAGED_SETTINGS_SHELL_PATH}" ; }} ; }}'
)

# How mngr asks claude for the settings it resolves: one request on stdin, answered on stdout. --bare keeps the
# project's hooks from running.
_GET_SETTINGS_FLAGS: Final[str] = (
    "--bare -p --no-session-persistence --input-format stream-json --output-format stream-json --verbose"
)
_GET_SETTINGS_TIMEOUT_SECONDS: Final[float] = 30.0
# Printed in place of claude's answer when the host has no claude to ask.
_NO_CLAUDE_MARKER: Final[str] = "mngr-no-claude"

# Where a claude harness's stderr is captured, in the agent's state dir -- shared by
# the interactive launch below and the headless agent. The bug-report collector picks
# up any ``*.log`` there, so the name only has to end in ``.log``.
STDERR_LOG_NAME: Final[str] = "stderr.log"

# Where claude itself looks for output styles, relative to the work_dir. mngr validates
# `output_style` against this exact path -- the one claude will read -- so a name that
# resolves here is guaranteed to resolve for claude too.
CLAUDE_OUTPUT_STYLES_DIR: Final[str] = ".claude/output-styles"

# The settings.json key claude reads to select an output style by name.
OUTPUT_STYLE_SETTING_KEY: Final[str] = "outputStyle"


_PLUGINS_DIR_MARKER: Final[str] = "/plugins/"
"""Generic marker for extracting relative plugin paths.

Used as a fallback when the installPath doesn't start with the expected
source_claude_dir prefix. The path after the last '/plugins/' occurrence
is used as the relative path under the target config dir's plugins/ directory.
"""


def _rebase_plugin_path(path: str, source_claude_dir: Path, target_config_dir: Path) -> str | None:
    """Rebase an absolute plugin/marketplace path from source to target config dir.

    Returns the rebased path, or None if the path could not be rewritten
    (no '/plugins/' segment found). Handles two cases:
    1. Path starts with source_claude_dir -- direct prefix replacement.
    2. Path has a '/plugins/' segment -- best-effort extraction of the
       relative path after the last '/plugins/' occurrence.
    """
    source_prefix = str(source_claude_dir) + "/"
    if path.startswith(source_prefix):
        return str(target_config_dir / path[len(source_prefix) :])
    marker_idx = path.rfind(_PLUGINS_DIR_MARKER)
    if marker_idx != -1:
        relative = "plugins/" + path[marker_idx + len(_PLUGINS_DIR_MARKER) :]
        return str(target_config_dir / relative)
    return None


def _rewrite_installed_plugins_paths(content: str, source_claude_dir: Path, target_config_dir: Path) -> str:
    """Rewrite installPath values in installed_plugins.json for a target config dir.

    Rebases absolute paths from source_claude_dir onto target_config_dir
    so that Claude Code can find plugin files in the per-agent config dir.

    For paths that don't start with source_claude_dir, attempts a best-effort
    rewrite using the last '/plugins/' segment as a marker. Logs a warning
    with the expected persistent path so the user can fix their config.
    """
    data: dict[str, Any] = json.loads(content)
    source_prefix = str(source_claude_dir) + "/"
    installed_plugins_path = source_claude_dir / _INSTALLED_PLUGINS_RELATIVE_PATH
    for plugin_name, plugin_entries in data.get("plugins", {}).items():
        for entry in plugin_entries:
            install_path = entry.get("installPath", "")
            rewritten = _rebase_plugin_path(install_path, source_claude_dir, target_config_dir)
            if rewritten is not None:
                # Log warnings for best-effort rewrites (path didn't start with expected prefix).
                if not install_path.startswith(source_prefix):
                    expected_path = str(source_claude_dir / rewritten[len(str(target_config_dir)) + 1 :])
                    if _MNGR_AGENT_CONFIG_DIR_MARKER in install_path:
                        logger.warning(
                            "Plugin {!r} in {} has installPath pointing to a previous mngr agent's "
                            "config directory. Rewrote best-effort for remote provisioning.\n"
                            "  Current (stale): {}\n"
                            "  Expected:        {}\n"
                            "To fix, uninstall the plugin with '/plugin' and reinstall it.",
                            plugin_name,
                            installed_plugins_path,
                            install_path,
                            expected_path,
                        )
                    else:
                        logger.warning(
                            "Plugin {!r} in {} has installPath that does not start with {}. "
                            "Rewrote best-effort for remote provisioning.\n"
                            "  Current: {}\n"
                            "  Expected: {}\n"
                            "To fix, create a symlink under {}/plugins/cache/ pointing to "
                            "the local plugin directory, then update the installPath in {} "
                            "to use the symlink path.",
                            plugin_name,
                            installed_plugins_path,
                            source_prefix,
                            install_path,
                            expected_path,
                            source_claude_dir,
                            installed_plugins_path,
                        )
                entry["installPath"] = rewritten
            else:
                logger.warning(
                    "Plugin {!r} in {} has installPath {!r} that could not be rewritten "
                    "(no '{}' segment found). Keeping path as-is; the plugin may not "
                    "work on the remote host.",
                    plugin_name,
                    installed_plugins_path,
                    install_path,
                    _PLUGINS_DIR_MARKER,
                )
    return json.dumps(data, indent=2) + "\n"


def _build_settings_json(
    source_claude_dir: Path,
    config: ClaudeAgentConfig,
    ctx: ProvisioningContext,
    sync_local: bool,
    *,
    is_unattended: bool = False,
    allow_narrowing: bool = False,
    extra_settings: dict[str, Any] | None = None,
) -> str:
    """Build settings.json content for per-agent config dirs.

    Folds mngr's own hooks and the user's ``settings_overrides`` patch onto the home
    settings.json (or generated defaults) plus the context flags, via
    ``_fold_mngr_hooks_and_settings_overrides``. First refuses a patch whose hooks are
    malformed and then, unless ``allow_narrowing`` is set, one that would drop a value
    from the home settings (or defaults).

    The hooks land in the config-dir ``settings.json`` (the "user" layer Claude reads from
    ``$CLAUDE_CONFIG_DIR``) rather than a managed ``--settings`` file, so a user's own
    ``--settings`` passes through and Claude layers it natively.
    """
    _check_settings_overrides_hooks_shape(config.settings_overrides)
    source = source_claude_dir / "settings.json"
    if sync_local and source.exists():
        try:
            data: dict[str, Any] = json.loads(source.read_text())
            base_description = f"your home Claude settings ({source})"
        except json.JSONDecodeError:
            logger.warning("Corrupt settings.json at {}, using defaults", source)
            data = _generate_claude_home_settings()
            base_description = "mngr's generated Claude settings defaults"
    else:
        data = _generate_claude_home_settings()
        base_description = "mngr's generated Claude settings defaults"
    # Flags are flat scalars, so a shallow update is correct here.
    data.update(compute_settings_json_flags(ctx))

    if not allow_narrowing:
        apply_settings_patch(data, config.settings_overrides, allow_narrowing=False, base_description=base_description)
    data = _fold_mngr_hooks_and_settings_overrides(
        data, build_mngr_hook_configs(config, is_unattended=is_unattended), config.settings_overrides
    )
    # Applied last so a resolved agent-type setting (currently only `output_style`) wins
    # over a settings_overrides value for the same key.
    if extra_settings:
        data.update(extra_settings)
    return json.dumps(data, indent=2) + "\n"


def _build_claude_json(
    *,
    work_dir: Path,
    config: ClaudeAgentConfig,
    ctx: ProvisioningContext,
    sync_local: bool,
    version: str | None,
    current_time: datetime | None = None,
) -> dict[str, Any]:
    """Build .claude.json data for the per-agent config dir.

    Unified builder for local, remote, and deploy paths:
    1. Reads base config (global ~/.claude.json if sync_local, else generated defaults)
    2. Applies context-dependent flags (e.g. bypassPermissionsModeAccepted for unattended)
    3. Copies source project config to work_dir if ctx.copy_project_config_from is set
    4. Trusts work_dir if should_trust_work_dir(config, ctx)

    Returns the dict so callers can do further modifications (e.g. keychain merge)
    before serializing.
    """
    disable_auto_update = is_self_update_disabled(config.update_policy, is_unattended=ctx.is_unattended)
    if sync_local:
        local_config = read_claude_config(find_user_config_in_isolated_mode())
        data: dict[str, Any] = (
            local_config
            if local_config
            else _generate_claude_json(version, current_time=current_time, disable_auto_update=disable_auto_update)
        )
    else:
        data = _generate_claude_json(version, current_time=current_time, disable_auto_update=disable_auto_update)

    claude_json_flags = compute_claude_json_flags(ctx)
    data.update(claude_json_flags)

    projects = data.setdefault("projects", {})

    # Copy project config from source (worktree mode)
    if ctx.copy_project_config_from is not None:
        source_path = ctx.copy_project_config_from.resolve()
        # When sync_local=True, `projects` already holds the global projects (loaded above).
        # When sync_local=False, there are no global projects to search.
        source_config = find_project_config(projects if sync_local else {}, source_path)
        if source_config is not None:
            projects[str(source_path)] = source_config
            worktree_path_str = str(work_dir.resolve())
            if worktree_path_str not in projects:
                worktree_config = copy.deepcopy(source_config)
                worktree_config["_mngrCreated"] = True
                worktree_config["_mngrSourcePath"] = str(source_path)
                projects[worktree_path_str] = worktree_config

    # Trust work_dir if unattended or auto_dismiss_dialogs_at_startup
    resolved_work_dir = work_dir.resolve()
    if should_trust_work_dir(config, ctx):
        projects.setdefault(str(resolved_work_dir), {})["hasTrustDialogAccepted"] = True

    # Which first-run dismissals the agent starts with, so a startup prompt that later blocks a
    # send can be tied to them (and to the claude pin). They are read back from the finished
    # config: the generated defaults and a synced or copied config set them too, not only the
    # flags provisioning applies.
    dismissal_flags_set = sorted(
        flag for flag in (*_DIALOG_DISMISS_CLAUDE_JSON_FLAGS, *_PERMISSION_CLAUDE_JSON_FLAGS) if data.get(flag) is True
    )
    logger.debug(
        "Claude config flags: claude pinned at {}, dismissal flags set: {}, work dir trusted: {}, "
        "auto_dismiss_dialogs_at_startup: {}, flags applied by provisioning: {}",
        config.version or "unpinned",
        dismissal_flags_set,
        (find_project_config(projects, resolved_work_dir) or {}).get("hasTrustDialogAccepted") is True,
        config.auto_dismiss_dialogs_at_startup,
        sorted(claude_json_flags),
    )

    return data


def _generate_installed_plugins_content(source_claude_dir: Path, target_config_dir: Path) -> str | None:
    """Read installed_plugins.json from source and rewrite paths to target.

    Returns None if the file does not exist at source_claude_dir.
    """
    source_path = source_claude_dir / _INSTALLED_PLUGINS_RELATIVE_PATH
    if not source_path.exists():
        return None
    content = source_path.read_text()
    return _rewrite_installed_plugins_paths(content, source_claude_dir, target_config_dir)


def _rewrite_known_marketplaces_paths(content: str, source_claude_dir: Path, target_config_dir: Path) -> str:
    """Rewrite installLocation values in known_marketplaces.json for a target config dir.

    Rebases absolute paths from source_claude_dir onto target_config_dir so that
    Claude Code can find marketplace git clones in the per-agent config dir.
    Without this, Claude Code re-clones marketplaces from GitHub on startup and
    may invalidate plugin caches when the remote clone has a different HEAD.
    """
    data: dict[str, Any] = json.loads(content)
    for marketplace_name, marketplace_info in data.items():
        install_location = marketplace_info.get("installLocation", "")
        rewritten = _rebase_plugin_path(install_location, source_claude_dir, target_config_dir)
        if rewritten is not None:
            marketplace_info["installLocation"] = rewritten
        else:
            logger.warning(
                "Marketplace {!r} has installLocation {!r} that could not be rewritten "
                "(no '{}' segment found). Keeping path as-is; the marketplace may not "
                "work on the remote host.",
                marketplace_name,
                install_location,
                _PLUGINS_DIR_MARKER,
            )
    return json.dumps(data, indent=2) + "\n"


def _generate_known_marketplaces_content(source_claude_dir: Path, target_config_dir: Path) -> str | None:
    """Read known_marketplaces.json from source and rewrite paths to target.

    Returns None if the file does not exist at source_claude_dir.
    """
    source_path = source_claude_dir / _KNOWN_MARKETPLACES_RELATIVE_PATH
    if not source_path.exists():
        return None
    content = source_path.read_text()
    return _rewrite_known_marketplaces_paths(content, source_claude_dir, target_config_dir)


def _check_claude_installed(host: OnlineHostInterface) -> bool:
    """Check if claude is installed on the host."""
    result = host.execute_idempotent_command("command -v claude", timeout_seconds=10.0)
    return result.success


def _parse_claude_version_output(output: str) -> str | None:
    """Parse the version string from 'claude --version' output.

    Expected format: '2.1.50 (Claude Code)' -> '2.1.50'
    """
    stripped = output.strip()
    if not stripped:
        return None
    parts = stripped.split()
    return parts[0] if parts else None


def _get_local_claude_version(concurrency_group: ConcurrencyGroup) -> str | None:
    """Get the locally installed claude version.

    Returns the version string (e.g., '2.1.50') or None if claude is not installed locally.
    """
    try:
        result = concurrency_group.run_process_to_completion(
            ["claude", "--version"],
            is_checked_after=False,
        )
    except ProcessSetupError:
        logger.debug("claude binary not found locally")
        return None
    if result.returncode != 0:
        logger.debug("Failed to get local claude version (exit code {})", result.returncode)
        return None
    return _parse_claude_version_output(result.stdout)


def _build_install_command_hint(version: str | None = None) -> str:
    """Build the install command hint shown in user-facing messages."""
    if version:
        return f"curl -fsSL https://claude.ai/install.sh | bash -s {version}"
    return "curl -fsSL https://claude.ai/install.sh | bash"


CLAUDE_INSTALL_PATH: Final[str] = "$HOME/.local/bin"
"""Directory where the Claude Code installer places the claude binary."""


def _build_claude_install_command(version: str | None) -> str:
    """Build the official-installer shell command, pinning ``version`` when given."""
    version_arg = f" {shlex.quote(version)}" if version else ""
    steps = [
        "curl --version",
        "curl -fsSL https://claude.ai/install.sh -o /tmp/install_claude.sh",
        f"bash /tmp/install_claude.sh{version_arg}",
        "rm -f /tmp/install_claude.sh",
        f"test -x {CLAUDE_INSTALL_PATH}/claude",
        f"""grep -qF 'export PATH="{CLAUDE_INSTALL_PATH}:$PATH"' ~/.bashrc 2>/dev/null || echo 'export PATH="{CLAUDE_INSTALL_PATH}:$PATH"' >> ~/.bashrc""",
    ]
    return " && ".join(steps)


def _install_claude(host: OnlineHostInterface, version: str | None = None) -> None:
    """Install claude on the host using the official installer.

    Downloads the install script to a temp file, runs it, then verifies
    the binary exists. When version is specified, passes it as a positional
    argument (e.g., 'bash /tmp/install_claude.sh 2.1.50').
    """
    result = host.execute_idempotent_command(_build_claude_install_command(version), timeout_seconds=300.0)
    if not result.success:
        raise PluginMngrError(f"Failed to install claude. stderr: {result.stderr}")


def _prompt_user_for_installation(version: str | None = None) -> bool:
    """Prompt the user to install claude locally."""
    install_cmd = _build_install_command_hint(version)
    logger.info(
        "\nClaude is not installed on this machine.\nYou can install it by running:\n  {}\n",
        install_cmd,
    )
    return click.confirm("Would you like to install it now?", default=True)


def _warn_about_version_consistency(config: ClaudeAgentConfig, concurrency_group: ConcurrencyGroup) -> None:
    """Warn about potential version inconsistency when syncing local claude files to a remote host.

    When local claude files (settings, credentials) are synced to a remote host,
    version consistency matters:
    - If no version is pinned, the remote host may be running a different version
    - If a version is pinned but the local version differs, synced settings may be incompatible
    """
    local_version = _get_local_claude_version(concurrency_group)

    if config.version is None:
        logger.warning(
            "No claude version is pinned in agent config, but local claude files are being "
            "synced to the remote host. Consider setting 'version' in your claude agent config "
            "to ensure version consistency between local and remote. "
            "Local claude version: {}",
            local_version or "unknown",
        )
    elif local_version is not None and local_version != config.version:
        logger.warning(
            "Local claude version ({}) does not match the pinned version ({}). "
            "This may cause compatibility issues with synced settings.",
            local_version,
            config.version,
        )
    else:
        logger.debug("Version consistency check passed (pinned={}, local={})", config.version, local_version)


def _prompt_user_for_trust(source_path: Path) -> bool:
    """Prompt the user to trust a directory for Claude Code."""
    logger.info(
        "\nSource directory {} is not yet trusted by Claude Code.\n"
        "mngr needs to add a trust entry for this directory to ~/.claude.json\n"
        "so that the trust dialog doesn't interfere with automated input.\n",
        source_path,
    )
    return click.confirm("Would you like to update ~/.claude.json to trust this directory?", default=False)


def _prompt_user_for_effort_callout_dismissal() -> bool:
    """Prompt the user to dismiss the Claude Code effort callout."""
    logger.info(
        "\nClaude Code shows a one-time tip about setting model effort with /model.\n"
        "mngr needs to dismiss this tip in ~/.claude.json so that it doesn't\n"
        "interfere with automated input.\n",
    )
    return click.confirm("Would you like to update ~/.claude.json to dismiss this tip?", default=True)


def _prompt_user_for_onboarding_completion() -> bool:
    """Prompt the user to mark Claude Code onboarding as complete."""
    logger.info(
        "\nClaude Code onboarding has not been completed yet.\n"
        "mngr needs to mark onboarding as complete in ~/.claude.json so that\n"
        "the onboarding flow doesn't interfere with automated input.\n"
        "If you'd like to go through onboarding first, run `claude` directly.\n",
    )
    return click.confirm("Would you like to update ~/.claude.json to skip onboarding?", default=True)


def _claude_json_has_primary_api_key() -> bool:
    """Check if ~/.claude.json contains a non-empty primaryApiKey."""
    claude_json_path = find_user_config_in_isolated_mode()
    try:
        config_data = read_claude_config(claude_json_path)
    except (json.JSONDecodeError, OSError) as e:
        logger.warning("Could not read claude config at {}: {}", claude_json_path, e)
        return False
    return bool(config_data.get("primaryApiKey"))


def _read_macos_keychain_credential(label: str, concurrency_group: ConcurrencyGroup) -> str | None:
    """Read a credential from the macOS keychain by label."""
    try:
        result = concurrency_group.run_process_to_completion(
            ["security", "find-generic-password", "-l", label, "-w"],
            is_checked_after=False,
        )
    except ProcessSetupError:
        logger.debug("macOS security binary not found")
        return None
    if result.returncode != 0:
        logger.debug("No keychain credential found for label {!r}", label)
        return None
    return result.stdout.strip()


def _is_using_claude_oauth_subscription(source_claude_dir: Path, concurrency_group: ConcurrencyGroup) -> bool:
    """Detect whether the user authenticates Claude Code with subscription OAuth credentials.

    Claude Code stores claude.ai subscription tokens under the ``claudeAiOauth``
    key, either in ``<config_dir>/.credentials.json`` or -- on macOS -- in the
    login keychain under the "Claude Code-credentials" label. API-key auth uses a
    separate store ("Claude Code" / primaryApiKey), so the presence of OAuth
    credentials is a reliable signal that the user is on a subscription.
    """
    credentials_path = source_claude_dir / ".credentials.json"
    if credentials_path.exists():
        try:
            file_data = json.loads(credentials_path.read_text())
        except (json.JSONDecodeError, OSError):
            file_data = None
        if isinstance(file_data, dict) and "claudeAiOauth" in file_data:
            return True

    raw_keychain = _read_macos_keychain_credential("Claude Code-credentials", concurrency_group)
    if raw_keychain is None:
        return False
    try:
        keychain_data = json.loads(raw_keychain)
    except json.JSONDecodeError:
        return False
    return isinstance(keychain_data, dict) and "claudeAiOauth" in keychain_data


def _delete_macos_keychain_credential(label: str, concurrency_group: ConcurrencyGroup) -> bool:
    """Delete a credential from the macOS keychain by label.

    Returns True if the credential was deleted, False if it didn't exist or deletion failed.
    """
    account = getpass.getuser()
    try:
        result = concurrency_group.run_process_to_completion(
            ["security", "delete-generic-password", "-s", label, "-a", account],
            is_checked_after=False,
        )
    except ProcessSetupError:
        return False
    return result.returncode == 0


@pure
def _compute_keychain_label_suffix(config_dir: Path) -> str:
    """Compute the keychain label suffix Claude Code uses for a given CLAUDE_CONFIG_DIR.

    Claude Code appends -<sha256(config_dir)[:8]> to keychain labels when
    CLAUDE_CONFIG_DIR is set, to avoid collisions between config dirs.
    """
    normalized = str(config_dir).encode()
    return f"-{hashlib.sha256(normalized).hexdigest()[:8]}"


def _write_macos_keychain_credential(label: str, value: str, concurrency_group: ConcurrencyGroup) -> bool:
    """Write a credential to the macOS keychain under the given label.

    Returns True if the credential was written successfully.
    """
    account = getpass.getuser()
    # Remove any existing entry first -- add-generic-password fails if one already exists
    try:
        concurrency_group.run_process_to_completion(
            ["security", "delete-generic-password", "-s", label, "-a", account],
            is_checked_after=False,
        )
    except ProcessSetupError:
        pass
    try:
        result = concurrency_group.run_process_to_completion(
            ["security", "add-generic-password", "-s", label, "-a", account, "-l", label, "-w", value],
            is_checked_after=False,
        )
    except ProcessSetupError:
        logger.debug("macOS security binary not found")
        return False
    if result.returncode != 0:
        logger.warning("Failed to write keychain credential for label {!r}: {}", label, result.stderr)
        return False
    return True


def _provision_keychain_credentials(config_dir: Path, concurrency_group: ConcurrencyGroup) -> None:
    """macOS: copy keychain entries from the default label to the per-agent label.

    Claude Code hashes CLAUDE_CONFIG_DIR into keychain labels, so credentials
    stored under the default label are not found when CLAUDE_CONFIG_DIR is set.
    """
    suffix = _compute_keychain_label_suffix(config_dir)

    api_key = _read_macos_keychain_credential("Claude Code", concurrency_group)
    if api_key is not None:
        target = f"Claude Code{suffix}"
        if _write_macos_keychain_credential(target, api_key, concurrency_group):
            logger.debug("Copied API key to per-agent keychain label {!r}", target)

    credentials = _read_macos_keychain_credential("Claude Code-credentials", concurrency_group)
    if credentials is not None:
        target = f"Claude Code-credentials{suffix}"
        if _write_macos_keychain_credential(target, credentials, concurrency_group):
            logger.debug("Copied OAuth credentials to per-agent keychain label {!r}", target)


def _provision_local_credentials(host: OnlineHostInterface, config_dir: Path, *, symlink: bool) -> None:
    """Set up .credentials.json in the per-agent config dir (symlink or copy).

    When ``symlink`` is True, creates a symlink so credential updates propagate
    across sessions. When False, copies the file for full isolation.
    """
    credentials_source = get_user_claude_config_dir() / ".credentials.json"
    credentials_dest = config_dir / ".credentials.json"
    if credentials_source.exists():
        if symlink:
            host.execute_idempotent_command(
                f"ln -sfn {shlex.quote(str(credentials_source))} {shlex.quote(str(credentials_dest))}",
                timeout_seconds=5.0,
            )
        else:
            host.execute_idempotent_command(
                f"rm -f {shlex.quote(str(credentials_dest))}"
                f" && cp {shlex.quote(str(credentials_source))} {shlex.quote(str(credentials_dest))}"
                f" && chmod 600 {shlex.quote(str(credentials_dest))}",
                timeout_seconds=5.0,
            )
    else:
        logger.debug("No .credentials.json found to provision")


def _read_credentials_content(
    source_claude_dir: Path, config: ClaudeAgentConfig, concurrency_group: ConcurrencyGroup
) -> str | None:
    """Read credentials content from file or macOS keychain. Returns None if unavailable."""
    credentials_path = source_claude_dir / ".credentials.json"
    if credentials_path.exists():
        logger.info("Found .credentials.json at {}", credentials_path)
        return credentials_path.read_text()
    if config.convert_macos_credentials and is_macos():
        keychain_credentials = _read_macos_keychain_credential("Claude Code-credentials", concurrency_group)
        if keychain_credentials is not None:
            logger.info("Found macOS keychain OAuth credentials")
            return keychain_credentials
        logger.debug("No credentials found (file does not exist, no keychain credentials)")
    else:
        logger.debug("No credentials found (file does not exist at {})", credentials_path)
    return None


def _merge_keychain_api_key(
    claude_json_data: dict[str, Any],
    config: ClaudeAgentConfig,
    concurrency_group: ConcurrencyGroup,
) -> None:
    """Inject primaryApiKey from the macOS keychain into claude_json_data if not already present."""
    if claude_json_data.get("primaryApiKey"):
        return
    if not config.convert_macos_credentials or not is_macos():
        return
    keychain_api_key = _read_macos_keychain_credential("Claude Code", concurrency_group)
    if keychain_api_key is None:
        return
    logger.info("Merging macOS keychain API key into per-agent .claude.json...")
    claude_json_data["primaryApiKey"] = keychain_api_key


def _write_generated_files(
    host: OnlineHostInterface,
    config_dir: Path,
    generated_files: dict[Path, str],
) -> None:
    """Write generated config files to the per-agent config dir.

    For local hosts, writes files directly. For remote hosts, stages
    files to a local temp dir and rsyncs them in a single call.
    """
    if host.is_local:
        for relative, content in generated_files.items():
            dest = config_dir / relative
            dest.parent.mkdir(parents=True, exist_ok=True)
            # Break any existing symlink so we write a regular file instead
            # of following the symlink back to the source (e.g. ~/.claude/).
            # _sync_user_resources creates child-level symlinks for plugins/;
            # writing through them would corrupt the user's original files.
            if dest.is_symlink():
                dest.unlink()
            host.write_text_file(dest, content)
    else:
        # Remote host: transfer all generated files in a single rsync via the shared
        # bulk-upload helper (config_dir is absolute, so remote_home is unused).
        files: dict[Path, bytes | str | Path] = {
            config_dir / relative: content for relative, content in generated_files.items()
        }
        upload_files_in_bulk(host, files, "", skip_missing=False)


def _sync_user_resources(host: OnlineHostInterface, config_dir: Path, *, symlink: bool) -> None:
    """Sync user resource directories and files from the claude home dir into the per-agent config dir.

    Syncs directories (skills/, agents/, commands/, plugins/) and individual
    files (keybindings.json) depending on the ``symlink`` flag. In symlink mode,
    plugins/ and skills/ use child-level symlinks (not a dir-level symlink) so
    that per-agent real files can coexist with the shared source: plugins/ holds
    generated files (installed_plugins.json, known_marketplaces.json) and skills/
    holds a skill-provisioned agent's own primary skill, neither of which should
    leak back into the shared ~/.claude/. settings.json is handled separately by
    _build_settings_json. All symlinks use ``ln -sfn`` so that re-provisioning
    replaces an existing dest symlink instead of dereferencing it and nesting a
    new self-referential link inside the shared source.
    """
    home_claude = get_user_claude_config_dir()
    for dir_name in _CLAUDE_HOME_SYNC_DIRS:
        source = home_claude / dir_name
        if not source.exists():
            continue
        dest = config_dir / dir_name
        if not symlink:
            host.execute_idempotent_command(
                f"cp -r {shlex.quote(str(source))} {shlex.quote(str(dest))}", timeout_seconds=5.0
            )
        elif dir_name in _CLAUDE_HOME_CHILD_SYMLINK_DIRS:
            # Child-level symlinks so per-agent real files can coexist with shared
            # directory contents (cache/, marketplaces/, other skills, etc.). For
            # plugins/, skip the files that _write_generated_files overwrites;
            # symlinking them would cause writes to corrupt the shared source.
            host.execute_idempotent_command(f"mkdir -p {shlex.quote(str(dest))}", timeout_seconds=5.0)
            skip_names = (
                {_INSTALLED_PLUGINS_RELATIVE_PATH.name, _KNOWN_MARKETPLACES_RELATIVE_PATH.name}
                if dir_name == "plugins"
                else set()
            )
            for child in source.iterdir():
                if child.name in skip_names:
                    continue
                host.execute_idempotent_command(
                    f"ln -sfn {shlex.quote(str(child))} {shlex.quote(str(dest / child.name))}",
                    timeout_seconds=5.0,
                )
        else:
            host.execute_idempotent_command(
                f"ln -sfn {shlex.quote(str(source))} {shlex.quote(str(dest))}", timeout_seconds=5.0
            )
    # Sync individual files (e.g. keybindings.json)
    for file_name in _CLAUDE_HOME_SYNC_FILES:
        source = home_claude / file_name
        if not source.exists():
            continue
        dest = config_dir / file_name
        if symlink:
            host.execute_idempotent_command(
                f"ln -sfn {shlex.quote(str(source))} {shlex.quote(str(dest))}", timeout_seconds=5.0
            )
        else:
            host.execute_idempotent_command(
                f"cp {shlex.quote(str(source))} {shlex.quote(str(dest))}", timeout_seconds=5.0
            )


def _rsync_claude_home_directories(
    host: OnlineHostInterface,
    local_claude_dir: Path,
    config_dir: Path,
) -> None:
    """Transfer directories and individual files from ~/.claude/ to a remote config dir using rsync.

    Uses a single host.copy_local_directory (rsync) call with include/exclude filters
    to transfer all directories (skills/, agents/, commands/, plugins/) and
    individual files (keybindings.json) at once. Generated files like
    settings.json are handled separately by the caller.
    """
    include_args: list[str] = []
    for dir_name in _CLAUDE_HOME_SYNC_DIRS:
        if not (local_claude_dir / dir_name).exists():
            continue
        include_args.extend([f"--include={dir_name}/", f"--include={dir_name}/**"])
    for file_name in _CLAUDE_HOME_SYNC_FILES:
        if not (local_claude_dir / file_name).exists():
            continue
        include_args.append(f"--include={file_name}")
    if not include_args:
        return
    include_args.append("--exclude=*")
    with log_span("Rsyncing claude home directories to per-agent config dir"):
        host.copy_local_directory(local_claude_dir, config_dir, " ".join(include_args))


def _resolve_plugins_dir_sentinel(host: OnlineHostInterface) -> None:
    """Resolve sentinel-prefixed paths in the claude home plugins directory.

    Deploy images have paths rewritten to a sentinel prefix at build time
    (because the container's home directory isn't known then). This resolves
    them to the actual claude home path in place, so all downstream
    provisioning code can assume paths use the real claude home as the prefix.

    Handles both installed_plugins.json (installPath) and
    known_marketplaces.json (installLocation).

    No-op if the files don't exist or don't contain the sentinel.
    """
    local_claude_dir = get_user_claude_config_dir()

    installed_plugins_path = local_claude_dir / _INSTALLED_PLUGINS_RELATIVE_PATH
    if installed_plugins_path.exists():
        content = installed_plugins_path.read_text()
        if _INSTALLED_PLUGINS_SENTINEL_PREFIX in content:
            rewritten = _rewrite_installed_plugins_paths(
                content, Path(_INSTALLED_PLUGINS_SENTINEL_PREFIX), local_claude_dir
            )
            installed_plugins_path.write_text(rewritten)

    known_marketplaces_path = local_claude_dir / _KNOWN_MARKETPLACES_RELATIVE_PATH
    if known_marketplaces_path.exists():
        content = known_marketplaces_path.read_text()
        if _INSTALLED_PLUGINS_SENTINEL_PREFIX in content:
            rewritten = _rewrite_known_marketplaces_paths(
                content, Path(_INSTALLED_PLUGINS_SENTINEL_PREFIX), local_claude_dir
            )
            known_marketplaces_path.write_text(rewritten)


def _load_claude_resource_script(filename: str) -> str:
    """Load a resource script from the mngr_claude resources package."""
    resource_files = importlib.resources.files(_claude_resources)
    script_path = resource_files.joinpath(filename)
    return script_path.read_text()


# The single common-transcript converter that is gated by
# emit_common_transcript (returned by ClaudeAgent.get_common_transcript_scripts).
# It is omitted from the agent's commands/ dir entirely when the user opts out.
_CLAUDE_COMMON_TRANSCRIPT_SCRIPT_NAME: Final[str] = "common_transcript.sh"

# The python converter that common_transcript.sh invokes (python3
# <dir>/common_transcript_convert.py). Provisioned alongside the .sh so the
# shell resolves it relative to itself; gated by the same emit_common_transcript.
_CLAUDE_COMMON_TRANSCRIPT_CONVERT_SCRIPT_NAME: Final[str] = "common_transcript_convert.py"

_CLAUDE_COMMON_TRANSCRIPT_SCRIPT_NAMES: Final[tuple[str, ...]] = (
    _CLAUDE_COMMON_TRANSCRIPT_SCRIPT_NAME,
    _CLAUDE_COMMON_TRANSCRIPT_CONVERT_SCRIPT_NAME,
)

# The raw-transcript streamer (returned by ClaudeAgent.get_raw_transcript_scripts
# per HasTranscriptMixin). Always provisioned: it tails Claude's native session
# JSONL files into logs/claude_transcript/events.jsonl, which is read by the
# common transcript converter *and* by ClaudeAgent._build_accept_marker_command
# (the enqueue-marker fallback for the UserPromptSubmit-via-tmux-wait-for hook),
# so the streamer must keep running even when the common transcript is disabled.
_CLAUDE_RAW_TRANSCRIPT_SCRIPT_NAME: Final[str] = "stream_transcript.sh"

_CLAUDE_BACKGROUND_TASKS_SCRIPT_NAME: Final[str] = "claude_background_tasks.sh"

# Claude-specific scripts that are always provisioned regardless of
# emit_common_transcript:
#   - claude_background_tasks.sh is the long-running orchestrator launched
#     by assemble_command. It does activity tracking, supervises
#     stream_transcript.sh, and launches the common transcript converter
#     when it finds the script on disk -- so disabled-emit takes effect
#     simply by not provisioning common_transcript.sh.
#   - wait_for_stop_hook.sh and sync_keychain_credentials.py are unrelated
#     helpers invoked by Claude hooks.
#
# The raw-transcript streamer (stream_transcript.sh) is also always provisioned,
# as the script of ``ClaudeCoreAgent.get_raw_transcript_scripts``.
_CLAUDE_ALWAYS_PROVISIONED_SCRIPT_NAMES: Final[tuple[str, ...]] = (
    _CLAUDE_BACKGROUND_TASKS_SCRIPT_NAME,
    "wait_for_stop_hook.sh",
    "sync_keychain_credentials.py",
)

# The tmux-based response-streaming watcher. Provisioned only when
# streaming_snapshot_interval_seconds > 0; claude_background_tasks.sh launches it
# when it finds the script on disk (the presence check is the single gate, just
# like common_transcript.sh).
_CLAUDE_STREAM_SNAPSHOT_SCRIPT_NAME: Final[str] = "stream_snapshot.py"

# What an upgrade reads, relative to the agent's state dir.
_MANAGED_SETTINGS_RELATIVE_PATH: Final[Path] = get_agent_hook_settings_path(Path(), use_env_config_dir=True)
_CONFIG_DIR_SETTINGS_RELATIVE_PATH: Final[Path] = get_agent_hook_settings_path(Path(), use_env_config_dir=False)
_COMMON_TRANSCRIPT_SCRIPT_RELATIVE_PATHS: Final[tuple[Path, ...]] = tuple(
    Path("commands") / name for name in _CLAUDE_COMMON_TRANSCRIPT_SCRIPT_NAMES
)
_STREAM_SNAPSHOT_SCRIPT_RELATIVE_PATH: Final[Path] = Path("commands") / _CLAUDE_STREAM_SNAPSHOT_SCRIPT_NAME

_HOOK_SETTINGS_FILE_MODE: Final[str] = "0644"

# The readiness marker claude's SessionStart hook creates in the agent's state dir.
_SESSION_STARTED_MARKER_NAME: Final[str] = "session_started"

# The record, in the agent's state dir, of the pid of the claude that owns the agent's hooks.
_MAIN_PID_CLAIM_NAME: Final[str] = "claude_main_pid"

# What every launch removes before claude starts.
_LAUNCH_MARKER_CLEAR: Final[str] = (
    f"rm -rf $MNGR_AGENT_STATE_DIR/{_SESSION_STARTED_MARKER_NAME} $MNGR_AGENT_STATE_DIR/{_MAIN_PID_CLAIM_NAME}"
)

# The same removal as launch commands stored before 2026-07-28 ran it, without the claim.
# CLEANUP: drop this and its rewrite in ClaudeAgent.upgrade_stored_command in the release after the first one
# that ships `mngr upgrade`, whose notes tell users to run `mngr upgrade` on claude agents created before 2026-07-28
# and to start once each one it reports as `(stopped)`.
_LAUNCH_MARKER_CLEAR_WITHOUT_MAIN_PID_CLAIM: Final[str] = (
    f"rm -rf $MNGR_AGENT_STATE_DIR/{_SESSION_STARTED_MARKER_NAME}"
)


@pure
def _get_hook_settings_relative_path(input_content_by_path: Mapping[Path, str | None]) -> Path:
    """The settings file holding the agent's hooks: the managed file when its stored launch command loads it, unless only its own config dir's settings hold a hook of mngr's."""
    if MANAGED_SETTINGS_LAUNCH_ARG not in read_stored_launch_command(input_content_by_path[AGENT_DATA_RELATIVE_PATH]):
        return _CONFIG_DIR_SETTINGS_RELATIVE_PATH
    managed_settings = _parse_live_hook_settings(
        _MANAGED_SETTINGS_RELATIVE_PATH, input_content_by_path[_MANAGED_SETTINGS_RELATIVE_PATH]
    )
    if has_mngr_hook_entry(managed_settings.get("hooks", {})):
        return _MANAGED_SETTINGS_RELATIVE_PATH
    config_dir_settings = _parse_live_hook_settings(
        _CONFIG_DIR_SETTINGS_RELATIVE_PATH, input_content_by_path[_CONFIG_DIR_SETTINGS_RELATIVE_PATH]
    )
    if has_mngr_hook_entry(config_dir_settings.get("hooks", {})):
        return _CONFIG_DIR_SETTINGS_RELATIVE_PATH
    return _MANAGED_SETTINGS_RELATIVE_PATH


@pure
def _parse_live_hook_settings(settings_path: Path, settings_content: str | None) -> dict[str, Any]:
    """The settings holding the agent's hooks, with a ``hooks`` value that can be rebuilt; empty when the file is missing."""
    live_settings = parse_json_object_input(settings_path, settings_content)
    if not is_hooks_value_well_formed(live_settings.get("hooks", {})):
        raise InvalidUpgradeInputError(
            f"{settings_path} has a `hooks` value that does not map each event to a list of hook groups"
        )
    return live_settings


def _check_python3_available(host: OnlineHostInterface) -> None:
    """Raise PluginMngrError if python3 is not available on the host.

    The response-streaming watcher is a python script, so the host must have a
    python3 interpreter when streaming is enabled.
    """
    result = host.execute_idempotent_command("command -v python3", timeout_seconds=10.0)
    if not result.success:
        raise PluginMngrError(
            "streaming_snapshot_interval_seconds > 0 requires python3 on the agent host, "
            "but no python3 interpreter was found. Install python3 on the host or set "
            "streaming_snapshot_interval_seconds = 0 to disable response streaming."
        )


def _write_stream_interval_file(host: OnlineHostInterface, agent_state_dir: Path, interval_seconds: float) -> None:
    """Write the response-streaming watcher's poll-interval file.

    The interval is written to a file (rather than passed via an env var) because
    env-var propagation into the background-tasks subshell that launches the
    watcher is unreliable; the watcher reads the interval from this file at
    runtime via $MNGR_AGENT_STATE_DIR, which it always has.
    """
    interval_path = get_agent_claude_plugin_dir(agent_state_dir) / "stream_interval"
    host.write_file(interval_path, f"{interval_seconds}\n".encode(), "0644")


def _has_api_credentials_available(
    host: OnlineHostInterface,
    options: CreateAgentOptions,
    config: ClaudeAgentConfig,
    concurrency_group: ConcurrencyGroup,
) -> bool:
    """Check whether API credentials appear to be available for Claude Code.

    Checks environment variables (process env for local hosts, agent env vars,
    host env vars), local credentials file (~/.claude/.credentials.json), and
    primaryApiKey in ~/.claude.json.

    Returns True if any credential source is detected, False otherwise.
    """
    # Local hosts inherit the process environment via tmux
    if host.is_local and os.environ.get("ANTHROPIC_API_KEY"):
        return True

    for env_var in options.environment.env_vars:
        if env_var.key == "ANTHROPIC_API_KEY":
            return True

    if host.get_env_var("ANTHROPIC_API_KEY"):
        return True

    # Check credentials file or macOS keychain (OAuth tokens)
    credentials_path = get_user_claude_config_dir() / ".credentials.json"
    is_oauth_available = credentials_path.exists() or (
        config.convert_macos_credentials
        and is_macos()
        and _read_macos_keychain_credential("Claude Code-credentials", concurrency_group) is not None
    )
    if is_oauth_available:
        if host.is_local:
            return True
        if config.sync_claude_credentials:
            return True

    # Check primaryApiKey in ~/.claude.json or macOS keychain (API key)
    is_api_key_available = _claude_json_has_primary_api_key() or (
        config.convert_macos_credentials
        and is_macos()
        and _read_macos_keychain_credential("Claude Code", concurrency_group) is not None
    )
    if is_api_key_available:
        if host.is_local:
            return True
        if config.sync_claude_json:
            return True

    return False


class UnknownDialogNicknameError(ConfigError, ValueError):
    """An entry in ``sensibly_deal_with_dialogs`` names no dialog mngr knows.

    Inherits ValueError as well as the package base because pydantic only treats a ValueError as
    a field validation failure -- anything else escapes the model as a raw exception instead of a
    readable "invalid config" report.
    """


class DialogDetectedError(SendMessageError):
    """Something in the terminal is holding the agent's input.

    ``dialog_description`` names it in a few words; ``recovery`` is the surface's own advice on
    what resolves it, which a dialog states better than this class can. They are kept separate
    because the description is interpolated into a sentence here -- passing a whole sentence as
    the description reads as one message wedged inside another.

    The reason is the dialog's own advice VERBATIM, with nothing wrapped around it. Every layer
    below already names the failure -- ``SendMessageError`` prefixes "Failed to send message to
    agent X", and a client puts that in a title of its own -- so a preamble here restated what
    the reader had already been told twice, and the nickname wedged into it was internal
    vocabulary leaking. The dialog says what is wrong and what clears it, once. How to REACH the
    terminal is the client's to say: a graphical client has a tab, a CLI user has ``mngr connect``,
    and a line naming one of those is wrong wherever the other is true.
    """

    def __init__(self, agent_name: str, dialog_description: str, recovery: str | None = None) -> None:
        self.dialog_description = dialog_description
        super().__init__(
            agent_name,
            recovery or f"A dialog ({dialog_description}) is open in the agent's terminal. Clear it there.",
            # Something is holding the input, which a person can clear in the terminal -- so a
            # client may offer to try again, unlike a failure where there is nothing to talk to.
            SendFailureKind.INPUT_BLOCKED,
        )


class ClaudeCoreAgent(
    BaseAgent[ClaudeAgentConfig],
    CliBackedAgentMixin,
    HasCommonTranscriptMixin,
    HasSessionPreservationMixin,
    HasUnattendedModeMixin,
    HasVersionManagementMixin,
    HasAutoInstallMixin,
):
    """Shared core for Claude agents (interactive and headless).

    Holds everything not tied to the interactive TUI: config-dir setup,
    credentials, transcript scripts, session preservation, auto-install, version
    management, and the provisioning flow. The interactive :class:`ClaudeAgent`
    subclass adds the TUI send/readiness pipeline, the streaming snapshot, and
    session adoption; the headless variant inherits this core directly and so
    does not carry those interactive-only capabilities.
    """

    # Launched through a shell chain of exports and resume fallbacks, but the process is always claude.
    fixed_process_name: ClassVar[str | None] = "claude"

    @property
    def is_common_transcript_enabled(self) -> bool:
        return self.agent_config.emit_common_transcript

    def get_raw_transcript_scripts(self) -> Mapping[str, str]:
        """Return Claude's raw-transcript streamer script.

        Always provisioned (per :class:`HasTranscriptMixin`): the streamer
        tails Claude's native session JSONL into
        ``logs/claude_transcript/events.jsonl``, which feeds both the
        common-transcript converter and the submission-evidence probes in
        ``_build_submission_evidence_probes``. The background orchestrator that
        supervises this streamer is one of ``_CLAUDE_ALWAYS_PROVISIONED_SCRIPT_NAMES``.
        """
        return {_CLAUDE_RAW_TRANSCRIPT_SCRIPT_NAME: _load_claude_resource_script(_CLAUDE_RAW_TRANSCRIPT_SCRIPT_NAME)}

    def get_common_transcript_scripts(self) -> Mapping[str, str]:
        """Return only the script gated by ``emit_common_transcript``.

        For Claude that's a converter shell script (``common_transcript.sh``)
        plus the python module it invokes (``common_transcript_convert.py``).
        The raw transcript streamer is on
        :meth:`get_raw_transcript_scripts` and the background
        orchestrator that supervises it is in
        ``_CLAUDE_ALWAYS_PROVISIONED_SCRIPT_NAMES``; both run regardless of
        whether the common transcript is on.
        """
        return {name: _load_claude_resource_script(name) for name in _CLAUDE_COMMON_TRANSCRIPT_SCRIPT_NAMES}

    def get_claude_config_dir(self) -> Path:
        """Return the Claude config directory for this agent.

        Default: per-agent isolated directory at
        ``$MNGR_AGENT_STATE_DIR/plugin/claude/anthropic/`` that replaces
        ``~/.claude/`` for this agent.

        In shared mode (local host + ``isolate_local_config_dir=False``):
        resolve to the value of ``$CLAUDE_CONFIG_DIR`` (the user's shared config
        dir), so multiple agents share a single directory. When the env var is
        unset, falls back to ``~/.claude/`` so the agent uses claude's own
        default.
        """
        if self._is_isolated_config_dir():
            return get_agent_claude_config_dir(self._get_agent_dir())
        return resolve_shared_claude_config_dir()

    def is_managed_settings_file_loaded(self) -> bool:
        """Whether this agent's launch command passes the managed ``--settings`` file to claude."""
        return MANAGED_SETTINGS_LAUNCH_ARG in self.get_command()

    def read_settings_sources(self, host: OnlineHostInterface) -> tuple[ClaudeSettingsSource, ...] | None:
        """Ask claude which settings it resolves in this agent's work dir and env, per source, lowest precedence first.

        The managed ``--settings`` file is among them when the launch loads it; a ``--settings`` of the user's never is.
        None when the host has no ``claude`` to ask.
        """
        query = f"printf '%s\\n' {shlex.quote(GET_SETTINGS_REQUEST_LINE)} | claude {_GET_SETTINGS_FLAGS}"
        if self.is_managed_settings_file_loaded():
            # A missing managed file reads as no settings, as an isolated-mode launch writes an empty one in its place.
            managed_settings_path = shlex.quote(str(get_managed_settings_path(self._get_agent_dir())))
            query = (
                f"if [ -e {managed_settings_path} ]; then {query} --settings {managed_settings_path}; else {query}; fi"
            )
        result = host.execute_idempotent_command(
            f"{host.build_source_env_prefix(self)}"
            # IS_SANDBOX lets a root claude start, as the launch sets it on remote hosts. The installer's
            # directory is not on a non-interactive shell's PATH.
            f'export IS_SANDBOX=1 PATH="$PATH:{CLAUDE_INSTALL_PATH}" && '
            f"{{ command -v claude >/dev/null 2>&1 || {{ echo {_NO_CLAUDE_MARKER} ; exit 0 ; }} ; }} && {query}",
            cwd=self.work_dir,
            timeout_seconds=_GET_SETTINGS_TIMEOUT_SECONDS,
        )
        if not result.success:
            raise ClaudeSettingsQueryError(
                f"claude failed to answer the get_settings request for agent {self.name}: {result.stderr.strip()}"
            )
        if result.stdout.strip() == _NO_CLAUDE_MARKER:
            return None
        return parse_settings_sources(result.stdout)

    def _is_isolated_config_dir(self) -> bool:
        """Whether this agent uses a per-agent (isolated) Claude config dir.

        ``isolate_local_config_dir`` only governs LOCAL agents. Remote agents
        always use an isolated per-agent config dir regardless of the flag: the
        user's ``$CLAUDE_CONFIG_DIR`` / keychain live on the local machine and
        are not reachable on the remote host, so there is nothing to share. This
        is why the flag carries ``local`` in its name -- it is ignored when the
        host is not local. ``resolve_isolate_local_config_dir`` reconciles the
        deprecated ``use_env_config_dir`` alias.
        """
        return self.agent_config.resolve_isolate_local_config_dir() or not self.host.is_local

    def _dialog_dismissal_config_path(self) -> Path:
        """Return the global ``.claude.json`` whose startup-dialog state this agent dismisses.

        Both modes record dialog dismissals (trust, onboarding, effort callout, cost
        threshold) and the LSP plugin offer opt-out in the user's *global* config --
        these are cosmetic prompts, never tool-permission grants
        (``bypassPermissionsModeAccepted`` is deliberately left untouched; see
        ``auto_dismiss_claude_dialogs``).

        Isolated mode writes to ``find_user_config_in_isolated_mode`` (the per-agent config dir is
        built from it via ``sync_local``, so it inherits the dismissals). Shared mode
        writes to ``find_user_config_in_unisolated_mode``, the file the agent's claude reads
        directly, resolved the same way ``modify_env_vars`` resolves ``CLAUDE_CONFIG_DIR``.
        """
        if self._is_isolated_config_dir():
            return find_user_config_in_isolated_mode()
        return find_user_config_in_unisolated_mode()

    def modify_env_vars(self, host: OnlineHostInterface, env_vars: dict[str, str]) -> None:
        """Add CLAUDE_CONFIG_DIR and ORIGINAL_CLAUDE_CONFIG_DIR.

        In isolated mode CLAUDE_CONFIG_DIR points at the per-agent config dir.

        In shared mode (``isolate_local_config_dir=False``) we export
        CLAUDE_CONFIG_DIR *only* when the user's own shell already had it set.
        Exporting it unconditionally is NOT a no-op even when the value equals the
        ``~/.claude`` that claude defaults to: claude reads its global
        ``.claude.json`` (onboarding state, theme, trust, history, ...) from
        ``$CLAUDE_CONFIG_DIR/.claude.json`` when the var is set, but from
        ``~/.claude.json`` (beside the dir) when it is unset. Forcing
        ``CLAUDE_CONFIG_DIR=~/.claude`` therefore points claude at an inner stub
        file that lacks the user's onboarding state, re-triggering the
        theme/onboarding screen on every shared-mode agent. Leaving it unset
        preserves claude's own default resolution. The launch command in
        ``assemble_command`` no longer depends on the var being exported: its
        session-file lookup falls back to ``$HOME/.claude`` via
        ``${CLAUDE_CONFIG_DIR:-$HOME/.claude}``.

        In shared mode we also do not set ORIGINAL_CLAUDE_CONFIG_DIR (there is no
        per-agent dir to distinguish from the user's) and do not force
        DISABLE_AUTOUPDATER, leaving the user's claude environment otherwise
        alone.

        The common-transcript opt-in/out is gated at provisioning time -- when
        disabled, the converter script is not written to commands/, so the
        background orchestrator finds nothing to launch.

        When the resolved update policy is NEVER, sets DISABLE_AUTOUPDATER=1 so
        Claude Code's background auto-updater does not move the binary off its
        installed (possibly pinned) version. setdefault leaves an explicit
        user-provided value untouched.
        """
        config = self.agent_config
        if self._is_isolated_config_dir():
            env_vars["CLAUDE_CONFIG_DIR"] = str(self.get_claude_config_dir())
            env_vars["ORIGINAL_CLAUDE_CONFIG_DIR"] = str(get_user_claude_config_dir())
            if is_self_update_disabled(config.update_policy, is_unattended=not host.is_local):
                env_vars.setdefault("DISABLE_AUTOUPDATER", "1")
        else:
            # Shared mode: only propagate CLAUDE_CONFIG_DIR when the user's own
            # shell already exported it (in which case their .claude.json already
            # lives inside that dir and sharing stays consistent). When unset,
            # leave it unset so claude resolves its default ~/.claude.json rather
            # than an empty inner stub. See the docstring for why this matters.
            user_config_dir = os.environ.get("CLAUDE_CONFIG_DIR")
            if user_config_dir:
                env_vars["CLAUDE_CONFIG_DIR"] = user_config_dir

    def is_blocked_on_dialog(self) -> bool:
        """Whether Claude has a tool-approval dialog or an AskUserQuestion left to the person.

        Hooks touch ``permissions_waiting`` for both. Dialogs that fire no hook are not covered -- a local
        slash-command picker such as ``/model``, or the cost threshold.
        """
        return self._check_file_exists(self._get_agent_dir() / PERMISSIONS_WAITING_FILENAME)

    def get_provision_file_transfers(
        self,
        host: OnlineHostInterface,
        options: CreateAgentOptions,
        mngr_ctx: MngrContext,
    ) -> Sequence[FileTransferSpec]:
        """Return file transfers for claude settings."""
        config = self.agent_config
        transfers: list[FileTransferSpec] = []

        # Transfer repo-local claude settings
        if config.sync_repo_settings:
            claude_dir = self.work_dir / ".claude"
            for file_path in claude_dir.rglob("*.local.*"):
                relative_path = file_path.relative_to(self.work_dir)
                transfers.append(
                    FileTransferSpec(local_path=file_path, agent_path=RelativePath(relative_path), is_required=True)
                )

        # Transfer override folder contents
        if config.override_settings_folder is not None:
            override_folder = config.override_settings_folder
            if override_folder.is_dir():
                for file_path in override_folder.rglob("*"):
                    if file_path.is_file():
                        relative_path = file_path.relative_to(override_folder)
                        remote_path = Path(".claude") / relative_path
                        transfers.append(
                            FileTransferSpec(
                                local_path=file_path,
                                agent_path=RelativePath(remote_path),
                                is_required=False,
                            )
                        )

        return transfers

    def _build_output_style_settings(self, host: OnlineHostInterface) -> dict[str, Any]:
        """Return the ``outputStyle`` settings patch for this agent type, or ``{}`` if unset.

        Claude resolves the style file itself at launch, so mngr only needs to pass the
        name -- but it validates first, against ``.claude/output-styles/`` in the work_dir:
        the very directory claude will read. Validating claude's own path (rather than
        wherever the styles are authored, which may be a symlink away) is what turns a
        broken link or a misspelled name into a failed create instead of an agent that
        launches silently unstyled.
        """
        if self.agent_config.output_style is None:
            return {}
        styles_dir = Path(self.work_dir) / CLAUDE_OUTPUT_STYLES_DIR
        # Raises UserInputError, listing what is available, when the name has no match.
        resolve_output_style(self.agent_config.output_style, read_output_style_files(host, styles_dir))
        return {OUTPUT_STYLE_SETTING_KEY: str(self.agent_config.output_style)}

    def _build_command_scripts(
        self, *, is_common_transcript_written: bool, is_stream_snapshot_written: bool
    ) -> dict[str, str]:
        """The scripts mngr generates for this agent in its ``commands/`` dir, by name.

        The background tasks script launches the common-transcript converter and the
        response-streaming watcher only when it finds them there, so an option that is
        off gets no script.
        """
        scripts = {name: _load_claude_resource_script(name) for name in _CLAUDE_ALWAYS_PROVISIONED_SCRIPT_NAMES}
        scripts.update(self.get_raw_transcript_scripts())
        if is_common_transcript_written:
            scripts.update(self.get_common_transcript_scripts())
        if is_stream_snapshot_written:
            scripts[_CLAUDE_STREAM_SNAPSHOT_SCRIPT_NAME] = _load_claude_resource_script(
                _CLAUDE_STREAM_SNAPSHOT_SCRIPT_NAME
            )
        return scripts

    def _configure_agent_hooks(self, host: OnlineHostInterface) -> None:
        """Write mngr's hooks (and the user's settings_overrides) to the managed settings file.

        This is the ``use_env_config_dir``-mode channel only. In that mode there
        is no per-agent config dir to bake hooks into, so mngr loads them at
        launch via ``claude --settings`` (see ``assemble_command``) from a file
        it owns under the agent state dir -- not the project's
        ``.claude/settings.local.json``, which plain ``claude`` also reads (see
        ``get_managed_settings_path``). Overwritten fresh each provision, so it
        never accumulates stale hooks.

        In normal mode the same content is baked into the per-agent config-dir
        ``settings.json`` by ``_build_settings_json`` instead; this method is not
        called.

        Always writes the readiness hooks (which mark the agent active/idle via
        files in its state dir). Adds the macOS keychain-sync hook when
        sync_credentials_on_login is set, and the permission auto-allow hook when
        unattended. Then folds the user's ``settings_overrides`` patch onto that,
        so the managed file is the single ``--settings`` overlay Claude layers
        (highest precedence) over the user's shared config. The fold's base is
        empty (Claude layers the shared config itself), so there is nothing here
        for an override to narrow.
        """
        _check_settings_overrides_hooks_shape(self.agent_config.settings_overrides)
        settings = _fold_mngr_hooks_and_settings_overrides(
            {},
            build_mngr_hook_configs(self.agent_config, is_unattended=self.is_unattended_enabled()),
            self.agent_config.settings_overrides,
        )
        # Folded on last so a role's `output_style` wins over a settings_overrides
        # outputStyle. Merged into the resolved dict rather than layered as config, so it
        # cannot disturb the model / fastMode / skipDangerousModePermissionPrompt keys
        # already resolved above.
        settings.update(self._build_output_style_settings(host))

        settings_path = get_managed_settings_path(self._get_agent_dir())
        # The plugin/claude/ parent may not exist yet (in use_env_config_dir
        # mode the per-agent config dir is not provisioned), so create it.
        with log_span("Configuring agent hooks in {}", settings_path):
            write_json_dict_via_host(host, settings_path, settings, make_parent=True)

    def _dismiss_start_dialogs(
        self, host: OnlineHostInterface, options: CreateAgentOptions, mngr_ctx: MngrContext
    ) -> None:
        """No-op for core/headless claude: there is no interactive TUI whose startup
        dialogs could intercept input, so no dialog handling runs at all. The
        interactive :class:`ClaudeAgent` subclass overrides this to dismiss (or
        auto-dismiss) trust / onboarding / effort dialogs before the agent starts.
        """

    def _find_git_source_path(self, concurrency_group: ConcurrencyGroup) -> Path | None:
        """Find the source repo path for the agent's work_dir, if it's a git worktree or mirror.

        Returns the parent of the git common dir (the source repo root),
        or None if work_dir is not inside a git repo. Delegates to the shared
        core helper ``imbue.mngr.utils.git_utils.find_git_source_path`` (also
        used by ``mngr_antigravity``).
        """
        return find_git_source_path(self.work_dir, concurrency_group)

    def _setup_per_agent_config_dir(
        self,
        host: OnlineHostInterface,
        options: CreateAgentOptions,
        mngr_ctx: MngrContext,
    ) -> None:
        """Create and populate the per-agent Claude config directory.

        Unified flow for local and remote hosts:
        1. Build runtime context (ProvisioningContext)
        2. Generate all file contents (.claude.json, settings.json, installed_plugins.json)
        3. Transfer directories (symlink/rsync) and set up credentials
        4. Stage generated files to temp dir and copy to config_dir
        """
        config = self.agent_config
        config_dir = self.get_claude_config_dir()
        source_claude_dir = get_user_claude_config_dir()
        logger.debug(
            "_setup_per_agent_config_dir: agent={} host.is_local={} config_dir={} "
            "sync_home_settings={} sync_claude_json={} sync_claude_credentials={}",
            self.id,
            host.is_local,
            config_dir,
            config.sync_home_settings,
            config.sync_claude_json,
            config.sync_claude_credentials,
        )

        # Build runtime context
        copy_project_config_from: Path | None = None
        if host.is_local and options.transfer_mode in (TransferMode.GIT_WORKTREE, TransferMode.GIT_MIRROR):
            copy_project_config_from = self._find_git_source_path(mngr_ctx.concurrency_group)
        ctx = ProvisioningContext(
            is_unattended=not host.is_local,
            is_auto_approve=mngr_ctx.is_auto_approve,
            copy_project_config_from=copy_project_config_from,
        )

        # Create the config directory (0700: contains credentials and session data)
        host.execute_idempotent_command(f"mkdir -p -m 0700 {shlex.quote(str(config_dir))}", timeout_seconds=5.0)

        # Warn about version consistency when syncing local files to remote
        if not host.is_local and (
            config.sync_home_settings or config.sync_claude_json or config.sync_claude_credentials
        ):
            _warn_about_version_consistency(config, mngr_ctx.concurrency_group)

        # Resolve work_dir on remote hosts (e.g. Modal symlinks /mngr/ -> /__modal/volumes/)
        work_dir = self.work_dir
        if not host.is_local:
            realpath_result = host.execute_idempotent_command(
                f"realpath {shlex.quote(str(self.work_dir))}", timeout_seconds=5.0
            )
            if realpath_result.success and realpath_result.stdout.strip():
                work_dir = Path(realpath_result.stdout.strip())

        # 1. Generate all file contents
        claude_json_data = _build_claude_json(
            work_dir=work_dir,
            config=config,
            ctx=ctx,
            sync_local=config.sync_claude_json,
            version=config.version,
        )
        # Pass host + options so approval finds keys arriving via --env, --pass-env,
        # --pass-host-env, --host-env, and --host-env-file -- not just os.environ. A
        # caller may land its ANTHROPIC_API_KEY only on the host's env file (via
        # --host-env-file <repo>/.env), so without these arguments the approval
        # missed the key and claude blocked on the custom-key TUI prompt.
        approve_api_key_for_claude(claude_json_data, host=host, options=options)

        settings_json = _build_settings_json(
            source_claude_dir,
            config,
            ctx,
            sync_local=config.sync_home_settings,
            is_unattended=self.is_unattended_enabled(),
            allow_narrowing=mngr_ctx.config.allow_settings_key_assignment_narrowing,
            # Same fold as the shared-mode path in _configure_agent_hooks.
            extra_settings=self._build_output_style_settings(host),
        )

        generated_files: dict[Path, str] = {
            Path("settings.json"): settings_json,
            Path(".claude.json"): json.dumps(claude_json_data, indent=2) + "\n",
        }
        if config.sync_home_settings and not host.is_local:
            # Rewrite plugin paths for remote hosts where ~/.claude/ doesn't exist.
            # Local hosts don't need rewriting: the original absolute paths under
            # ~/.claude/ are directly accessible, and _sync_user_resources already
            # provides the file (via symlink or copy).
            installed_plugins = _generate_installed_plugins_content(source_claude_dir, config_dir)
            if installed_plugins:
                generated_files[_INSTALLED_PLUGINS_RELATIVE_PATH] = installed_plugins
        if config.sync_home_settings:
            # Rewrite marketplace installLocation for both local and remote hosts.
            # Claude Code expects installLocation to point inside $CLAUDE_CONFIG_DIR.
            # Without rewriting, the paths point to ~/.claude/plugins/marketplaces/
            # which Claude Code treats as "corrupted", silently skipping marketplace
            # refreshes and leaving the plugin cache stale.
            known_marketplaces = _generate_known_marketplaces_content(source_claude_dir, config_dir)
            if known_marketplaces:
                generated_files[_KNOWN_MARKETPLACES_RELATIVE_PATH] = known_marketplaces

        # Remote credentials: read locally, include in generated files for staging
        if not host.is_local and config.sync_claude_credentials:
            credentials = _read_credentials_content(source_claude_dir, config, mngr_ctx.concurrency_group)
            if credentials:
                generated_files[Path(".credentials.json")] = credentials

        # Remote API key: merge from keychain if not already in .claude.json
        if not host.is_local:
            _merge_keychain_api_key(claude_json_data, config, mngr_ctx.concurrency_group)
            # Re-serialize after potential keychain merge
            generated_files[Path(".claude.json")] = json.dumps(claude_json_data, indent=2) + "\n"

        # 2. Transfer directories and set up local credentials
        if config.sync_home_settings:
            if host.is_local:
                _sync_user_resources(host, config_dir, symlink=config.symlink_user_resources)
            else:
                _rsync_claude_home_directories(host, source_claude_dir, config_dir)
        if host.is_local:
            if config.convert_macos_credentials and is_macos():
                _provision_keychain_credentials(config_dir, mngr_ctx.concurrency_group)
            else:
                _provision_local_credentials(host, config_dir, symlink=config.sync_credentials_on_login)

        # 3. Write generated files to config_dir
        _write_generated_files(host, config_dir, generated_files)

    def _maybe_warn_subscription_credentials(self, host: OnlineHostInterface, mngr_ctx: MngrContext) -> None:
        """Warn macOS subscription users that config-dir isolation breaks credentials.

        Claude Code hashes ``CLAUDE_CONFIG_DIR`` into the macOS keychain label, so
        an isolated (per-agent) config dir gets its own credential entry. mngr
        seeds a copy of the user's OAuth tokens there at provision time, but
        claude.ai subscription tokens are refreshed periodically and the per-agent
        copy goes stale, so the agent eventually fails to authenticate. Sharing
        the user's config dir (``isolate_local_config_dir=False``) avoids this by
        reusing the same keychain entry as the user's own claude. This is only a
        warning -- the user may have reasons to keep isolation on -- and prints
        the exact command to turn it off.
        """
        config = self.agent_config
        if not (host.is_local and is_macos() and config.resolve_isolate_local_config_dir()):
            return
        if not _is_using_claude_oauth_subscription(get_user_claude_config_dir(), mngr_ctx.concurrency_group):
            return
        logger.warning(
            "Detected Claude.ai subscription (OAuth) credentials on macOS while Claude config-dir "
            "isolation is enabled. Isolated agents use a separate keychain entry whose copy of your "
            "subscription credentials goes stale as the tokens refresh, so this agent will likely hit "
            "authentication errors later. To share your default Claude config (and credentials) instead, run:\n"
            "    mngr config set agent_types.claude.isolate_local_config_dir false --scope user"
        )

    def provision(
        self,
        host: OnlineHostInterface,
        options: CreateAgentOptions,
        mngr_ctx: MngrContext,
    ) -> None:
        """Provision the per-agent config dir, install Claude, and configure hooks.

        For local hosts, ensures all known Claude startup dialogs are dismissed
        in the global config so they don't intercept tmux input. Trust handling
        depends on the transfer mode:
        - git-worktree/git-mirror: trust is extended from the source directory
        - rsync/none: trust is prompted for the work_dir
        - auto_dismiss_dialogs_at_startup=True: trust is auto-added for work_dir

        In shared mode (``isolate_local_config_dir=False``): mngr still dismisses
        the cosmetic startup dialogs (trust, onboarding, effort callout, cost
        threshold) and switches off the LSP plugin offer directly in the user's
        global config so they don't intercept tmux input -- writing there is the
        whole point of shared mode, and these are not tool-permission grants. It
        still skips per-agent-only work: plugin path sentinel resolution and
        per-agent config dir setup.
        """
        config = self.agent_config

        # macOS subscription users hit credential trouble with per-agent config
        # isolation (the per-agent keychain copy of their OAuth tokens goes stale
        # as the subscription refreshes them). Warn before doing any work, with
        # the exact command to switch to the shared config dir.
        self._maybe_warn_subscription_credentials(host, mngr_ctx)

        # Resolve sentinel-prefixed installPaths in ~/.claude/ if present.
        # Deploy images have paths rewritten to a sentinel at build time
        # (because the container's home dir isn't known at build). Resolve
        # them to the actual ~/.claude/ path now, so all downstream code
        # can assume paths use ~/.claude/ as the prefix. Skipped in shared
        # mode because we don't want to rewrite the user's persistent config.
        if self._is_isolated_config_dir():
            _resolve_plugins_dir_sentinel(host)

        with mngr_ctx.concurrency_group.make_concurrency_group("claude_provisioning") as concurrency_group:
            command_scripts = self._build_command_scripts(
                is_common_transcript_written=self.is_common_transcript_enabled,
                is_stream_snapshot_written=config.streaming_snapshot_interval_seconds > 0,
            )
            provision_scripts_thread = start_mngr_thread(
                concurrency_group=concurrency_group,
                target=provision_scripts_to_commands_dir,
                args=(host, self._get_agent_dir(), command_scripts, concurrency_group),
            )

            if config.streaming_snapshot_interval_seconds > 0:
                _check_python3_available(host)
                _write_stream_interval_file(host, self._get_agent_dir(), config.streaming_snapshot_interval_seconds)

            # Dismiss start dialogs (TUI-only; a no-op on the headless core).
            self._dismiss_start_dialogs(host, options, mngr_ctx)

            # Ensure claude is installed via the shared helper (consent-gated locally,
            # config-gated remotely; claude's get_install_command pins the version),
            # then reconcile the installed binary's version against any pin, whether or
            # not the install check ran.
            if config.check_installation:
                ensure_cli_installed(host, mngr_ctx, self.get_install_binary_name(), self.get_install_command())
            self.reconcile_installed_version(host, mngr_ctx)

            # no matter what, *always* dismiss the cost popup, it's pointless. In
            # shared mode this targets the user's global config (the file claude
            # actually reads); in isolated mode the per-agent config inherits it.
            acknowledge_cost_threshold(self._dialog_dismissal_config_path())
            # Likewise the LSP plugin offer: it can only be answered by a
            # person, and a yes puts a language server behind every session.
            disable_lsp_recommendations(self._dialog_dismissal_config_path())

            # Seed the live model state from the launch settings so the chat
            # model bar is populatable the moment readiness fires (the
            # statusline, the live writer, first fires seconds later).
            self._seed_model_state(host)

            # Provision the Chat-only meta+q -> chat:cancel chord the dwt shoulder tap
            # delivers to flush the parked message queue natively. Merged into the
            # user-scope keybindings.json (idempotent, never clobbering an existing
            # meta+q): in shared mode claude reads it directly; in isolated mode the
            # per-agent config dir inherits it via _sync_user_resources, the same way
            # keybindings.json is already synced.
            ensure_chat_cancel_tap_keybinding(get_user_claude_config_dir() / KEYBINDINGS_FILENAME)

            # Transfer plugin data from source agent before config setup (if cloning via --from).
            # This copies sessions, memory, transcript offsets, etc. The subsequent config setup
            # will overwrite identity-specific files (.claude.json, credentials) with fresh values.
            if options.source_agent_state_location is not None:
                self._transfer_source_plugin_data(options.source_agent_state_location)

            # Set up per-agent config directory (skipped in shared mode -- the
            # shared $CLAUDE_CONFIG_DIR is the user's responsibility to populate).
            if self._is_isolated_config_dir():
                self._setup_per_agent_config_dir(host, options, mngr_ctx)

            # Isolated mode's hooks are in the per-agent config-dir settings.json, so its
            # managed --settings file starts empty. Shared mode has no per-agent config
            # dir, so its hooks go into the managed file.
            if self._is_isolated_config_dir():
                write_json_dict_via_host(host, get_managed_settings_path(self._get_agent_dir()), {})
            else:
                self._configure_agent_hooks(host)

            # should be done by now, just wanted to do in parallel for latency reasons
            provision_scripts_thread.join(60.0)

    def _seed_model_state(self, host: OnlineHostInterface) -> None:
        """Seed ``model_state.json`` from the launch settings before first start.

        The statusline script (``claude_status_line.sh``) is the live writer of
        this file, but its first fire lands seconds after the session starts --
        after the chat surface is already visible. The launch settings know the
        model at provision time, so seeding here makes the model bar populatable
        the moment readiness fires; the statusline's later writes reconcile the
        seed to claude's self-reported values. The seeded model is the settings
        value verbatim (a catalog option id like ``opus[1m]``), which the chat
        UI's matcher accepts alongside claude's reported ids. Skipped when no
        model is pinned in ``settings_overrides`` (nothing authoritative to
        seed).
        """
        overrides = self.agent_config.settings_overrides
        model = overrides.get("model")
        if not isinstance(model, str) or not model:
            return
        effort = overrides.get("effortLevel")
        state: dict[str, Any] = {
            "model": model,
            "effort": effort if isinstance(effort, str) else None,
            "fast": overrides.get("fastMode") is True,
        }
        state_path = self._get_agent_dir() / _MODEL_STATE_FILE_NAME
        with log_span("Seeding model state at {}", state_path):
            write_json_dict_via_host(host, state_path, state, make_parent=True)

    def _transfer_source_plugin_data(self, source_agent_state_location: HostLocation) -> None:
        """Rsync the source agent's ``plugin/`` into this agent's state dir.
        Runs before ``_setup_per_agent_config_dir`` (which overwrites
        identity-specific files); the destination-side rewiring runs later
        in ``on_after_provisioning`` via ``_adopt_cloned_session``.
        """
        source_host = source_agent_state_location.host
        source_plugin_dir = source_agent_state_location.path / "plugin"
        dest_plugin_dir = self._get_agent_dir() / "plugin"

        if not source_host.path_exists(source_plugin_dir):
            logger.debug("No plugin directory in source agent, skipping clone transfer")
            return

        with log_span("Transferring source plugin data"):
            self.host.copy_directory(source_host, source_plugin_dir, dest_plugin_dir)

    def _resolve_work_dir_on_host(self) -> Path:
        """Return ``self.work_dir`` with symlinks resolved as the destination
        host sees it. On Modal, ``/mngr/projects/agent-<uuid>`` is a symlink
        onto ``/__modal/volumes/<vol-id>/projects/agent-<uuid>``; claude
        uses the resolved form for its cwd and per-project storage.

        Falls back to the unresolved path on ``readlink -f`` failure, but
        warns -- on a host where the canonical path differs, the fallback
        will silently break clone-resume.
        """
        result = self.host.execute_idempotent_command(
            f"readlink -f {shlex.quote(str(self.work_dir))}", timeout_seconds=5.0
        )
        if result.success and result.stdout.strip():
            return Path(result.stdout.strip())
        logger.warning(
            "readlink -f {} failed (success={}, stderr={!r}); falling back to unresolved path",
            self.work_dir,
            result.success,
            result.stderr.strip(),
        )
        return self.work_dir

    def preserve_session_state(self, host: OnlineHostInterface) -> None:
        preserve_agent_state(_claude_preserved_items(is_shared_config=not self._is_isolated_config_dir()), self, host)

    def is_unattended_enabled(self) -> bool:
        return self.agent_config.auto_allow_permissions

    def reconcile_installed_version(self, host: OnlineHostInterface, mngr_ctx: MngrContext) -> None:
        """Verify the installed claude matches the pinned version, if one is set.

        claude pins a specific version when ``config.version`` is set, otherwise it
        follows its own auto-update (nothing to enforce). With a pin, a mismatch means
        the wrong version is on PATH; ``config.version_mismatch`` decides whether that
        fails provisioning or only warns.
        """
        pinned_version = self.agent_config.version
        if pinned_version is None:
            return
        verify_pinned_cli_version(
            host,
            binary_name=self.get_install_binary_name(),
            pinned_version=pinned_version,
            mismatch_policy=self.agent_config.version_mismatch,
        )

    def get_install_binary_name(self) -> str:
        return "claude"

    def get_install_command(self) -> str:
        return _build_claude_install_command(self.agent_config.version)

    def on_destroy(self, host: OnlineHostInterface) -> None:
        """Preserve session files and clean up per-agent credentials and trust entries.

        When preserve_sessions_on_destroy is enabled (default), copies session JSONL
        files, transcripts, and session history to the local mngr data directory
        before the agent state directory is deleted. For remote agents, files are
        pulled to the local machine so they survive host destruction.

        For agents with per-agent config dirs: cleans up macOS keychain entries
        (the config dir itself is deleted with the agent state).
        For legacy agents without per-agent config dirs: cleans up the global
        ~/.claude.json trust entry.

        In shared mode (``isolate_local_config_dir=False``): skip keychain / trust
        cleanup entirely.
        ``get_claude_config_dir()`` resolves to the user's shared $CLAUDE_CONFIG_DIR,
        which exists, so the per-agent-keychain branch would otherwise compute the
        same label hash Claude Code itself uses and delete the user's real
        credentials. provision() does write dialog-dismissal markers (trust,
        onboarding, effort, cost) into the user's global config in this mode, but we
        deliberately leave them: they are merged into the user's own global state
        (reverting onboarding/effort would harm the user), and the per-agent
        isolated path likewise leaves its global trust markers behind. Session
        preservation also skips copying the ``projects/`` directory in this mode
        (it lives in the user's persistent dir and contains all of their
        cross-project session history); only transcripts and the session-id
        history from the agent state dir are preserved.
        """
        # Preserve session files before the state dir is deleted
        if self.agent_config.preserve_sessions_on_destroy:
            self.preserve_session_state(host)

        if not self._is_isolated_config_dir():
            # Shared-config mode: mngr never wrote per-agent keychain entries, and the
            # dialog markers it did write to the global config are intentionally left
            # in place (see docstring). Any keychain delete here would target the
            # user's own credentials.
            return

        config_dir = self.get_claude_config_dir()
        per_agent_config_exists = host.execute_idempotent_command(
            f"test -d {shlex.quote(str(config_dir))}", timeout_seconds=5.0
        ).success

        if per_agent_config_exists and is_macos():
            # Clean up per-agent keychain entries
            suffix = _compute_keychain_label_suffix(config_dir)
            cg = self.mngr_ctx.concurrency_group
            if _delete_macos_keychain_credential(f"Claude Code{suffix}", cg):
                logger.debug("Removed per-agent API key keychain entry")
            if _delete_macos_keychain_credential(f"Claude Code-credentials{suffix}", cg):
                logger.debug("Removed per-agent OAuth credentials keychain entry")
        elif not per_agent_config_exists:
            # Legacy agent without per-agent config dir -- clean up global file
            removed = remove_claude_trust_for_path(find_user_config_in_isolated_mode(), self.work_dir)
            if removed:
                logger.debug("Removed Claude trust entry for {} from global config", self.work_dir)
        else:
            # Per-agent config dir on non-macOS: config dir is deleted with agent state, nothing extra to clean up
            pass


class _ClaudeDialogPane(FrozenModel):
    """Binds ``mngr_claude.dialogs`` to one agent's pane.

    Every keypress waits for the pane to actually change before returning: tmux
    ``send-keys`` is asynchronous, so a capture issued straight afterwards still shows the
    old screen, and the dialog loop would then read "nothing happened" and refuse a send
    it had in fact just unblocked.
    """

    agent: "ClaudeAgent"

    # Resolved once for this pane object. The dialog loop captures repeatedly -- once per settle
    # poll, several times a pass -- and this object lives only for the length of one preflight,
    # so the pane it names cannot change underneath it.
    resolved_target: str

    def capture(self) -> str:
        return self.agent._capture_input_box_pane_content(self.resolved_target) or ""

    def _press_and_settle(self, send: Callable[[], None]) -> None:
        # Leave copy-mode first. A pane in a mode swallows keys AND shows scrollback rather than
        # the live screen, so without this the loop would read a stale screen, press into nothing,
        # and conclude the surface was stuck.
        self.agent._clear_pane_modes(self.resolved_target)
        before = self.capture()
        send()
        poll_until(
            lambda: self.capture() != before,
            timeout=self.agent._dialog_observe_window_seconds(),
        )

    def press_enter(self) -> None:
        self._press_and_settle(lambda: self.agent._press_enter(self.resolved_target))

    def press_down(self) -> None:
        self._press_and_settle(lambda: self.agent._press_key(self.resolved_target, "Down"))

    def press_key(self, key: str) -> None:
        self._press_and_settle(lambda: self.agent._press_key(self.resolved_target, key))

    def accepts(self, nickname: str) -> bool:
        return is_nonbenign_answer_allowed(nickname, self.agent.agent_config.sensibly_deal_with_dialogs)


class ClaudeAgent(
    ClaudeCoreAgent,
    InteractiveTuiAgent[ClaudeAgentConfig],
    SupportsLiveOutputMixin,
    HasSessionAdoptionMixin,
    HasCompactionMixin,
    UpgradableAgentMixin,
):
    """Interactive (TUI-driven) Claude agent.

    Adds, on top of :class:`ClaudeCoreAgent`, the keystroke send / readiness
    pipeline, the live streaming snapshot, and session adoption
    (``--adopt`` / ``--from`` carry-forward). The headless variant
    inherits the core directly and so carries none of these interactive-only
    capabilities.
    """

    # Readiness is the input box being on screen. Unlike the "Claude Code" welcome banner, it
    # appears on BOTH a fresh start and a resume and stays visible while a turn is processing,
    # which makes it a universal readiness signal. It is supplied as a predicate by
    # get_tui_ready_indicator below rather than as a pattern here, because the question is
    # positional -- see has_input_prompt_line.

    # Claude Code shows a pasted message as e.g. ``[Pasted text #2 +20 lines]``.
    PASTE_PLACEHOLDER_PREFIXES: ClassVar[tuple[str, ...]] = ("[Pasted text ",)

    # Path expression for mngr's always-provisioned raw mirror of Claude's
    # session JSONL, read by the submission-evidence probes. The embedded
    # $MNGR_AGENT_STATE_DIR is evaluated on the host by the env prefix each
    # probe carries. Claude-specific.
    _RAW_TRANSCRIPT_PATH_EXPRESSION: ClassVar[str] = '"$MNGR_AGENT_STATE_DIR/logs/claude_transcript/events.jsonl"'

    # jq filter extracting the decoded text of records that prove a message was
    # accepted: ``queue-operation``/``enqueue`` events (recorded the instant
    # input is queued while a turn runs) and ``user`` records (direct
    # submissions). ``fromjson?`` skips partial or corrupt lines, and decoding
    # through jq unescapes JSON (``\n``, ``\uXXXX``, ...) so the normalized
    # output is directly comparable with a normalized message probe.
    _ACCEPTED_MESSAGE_TEXT_JQ_FILTER: ClassVar[str] = (
        "fromjson? "
        '| select((.type == "queue-operation" and .operation == "enqueue") or .type == "user") '
        "| (.content // .message.content // empty) "
        '| if type == "array" then (map(.text? // "") | join(" ")) else tostring end'
    )

    # jq filter selecting the warning record Claude writes the instant it
    # rejects an unrecognized slash command, e.g.
    # {"type":"system","level":"warning","content":"Unknown command: /zzz"}.
    # The content prefix is required alongside the structured fields so other
    # system warnings can never register as a rejection.
    _REJECTED_COMMAND_JQ_FILTER: ClassVar[str] = (
        "fromjson? "
        '| select(.type == "system" and .level == "warning") '
        '| .content // "" | tostring '
        '| select(startswith("Unknown command"))'
    )

    # Content probes shorter than this (after normalization) match too easily to
    # carry identity, so such messages fall back to any-accepted-record probes.
    _MIN_CONTENT_PROBE_LENGTH: ClassVar[int] = 3

    def _build_native_transcript_path_expression(self) -> str:
        """Shell path expression for Claude Code's own session JSONL.

        Resolved on the host at poll time: ``$CLAUDE_CONFIG_DIR`` (falling back
        to ``~/.claude``) comes from the agent env, and the session id is
        re-read from the ``claude_session_id`` marker on every poll so a
        mid-window ``/clear`` cannot strand the probe on a dead session file.
        The project dir segment uses the same encoder as session adoption.
        """
        encoded_project_dir = encode_claude_project_dir_name(self._resolve_work_dir_on_host())
        return (
            '"${CLAUDE_CONFIG_DIR:-$HOME/.claude}/projects/'
            + encoded_project_dir
            + '/$( cat "$MNGR_AGENT_STATE_DIR/claude_session_id" 2>/dev/null ).jsonl"'
        )

    def _build_transcript_size_baseline_command(self, file_path_expression: str) -> str:
        """Shell snippet printing the transcript's byte size (empty when missing).

        An empty baseline makes the poll scan from offset 0, so a transcript
        that first appears mid-window is still searched from its beginning.
        stderr is redirected before the input so a missing file's error goes
        there too.
        """
        env_command_prefix = self.host.build_source_env_prefix(self)
        return f"{env_command_prefix} wc -c 2>/dev/null < {file_path_expression} | tr -d '[:space:]'"

    def _build_content_evidence_probe(
        self, name: str, file_path_expression: str, normalized_probe: str
    ) -> SubmissionEvidenceProbe:
        """Probe confirming when the message's normalized tail appears in newly appended records."""
        env_command_prefix = self.host.build_source_env_prefix(self)
        poll_command = (
            f"{env_command_prefix} tail -c +$(( ${{base:-0}} + 1 )) {file_path_expression} 2>/dev/null "
            f"| jq -R -r {shlex.quote(self._ACCEPTED_MESSAGE_TEXT_JQ_FILTER)} 2>/dev/null "
            "| tr -cd '[:alnum:]' | tr '[:upper:]' '[:lower:]' "
            f"| grep -q -F {shlex.quote(normalized_probe)} && echo found"
        )
        return SubmissionEvidenceProbe(
            name=name,
            baseline_command=self._build_transcript_size_baseline_command(file_path_expression),
            poll_command=poll_command,
        )

    def _build_any_accepted_record_probe(self, name: str, file_path_expression: str) -> SubmissionEvidenceProbe:
        """Probe confirming when ANY accepted-message record is appended past the baseline.

        Used when the message itself carries no matchable content (a punctuation- or
        emoji-only message, or a slash command under the relaxed policy). A record counts
        once its text has anything but whitespace: a tool result's text is blank, and the
        message's own text may hold no letters or digits at all.
        """
        env_command_prefix = self.host.build_source_env_prefix(self)
        poll_command = (
            f"{env_command_prefix} tail -c +$(( ${{base:-0}} + 1 )) {file_path_expression} 2>/dev/null "
            f"| jq -R -r {shlex.quote(self._ACCEPTED_MESSAGE_TEXT_JQ_FILTER)} 2>/dev/null "
            "| grep -q '[^[:space:]]' && echo found"
        )
        return SubmissionEvidenceProbe(
            name=name,
            baseline_command=self._build_transcript_size_baseline_command(file_path_expression),
            poll_command=poll_command,
        )

    def _build_unknown_command_rejection_probe(self, name: str, file_path_expression: str) -> SubmissionEvidenceProbe:
        """Probe firing when Claude records an unknown-command warning past the baseline.

        Keyed on Claude's own runtime verdict, so it needs no knowledge of which
        commands exist: built-in, plugin, and user-defined commands never write
        this record, only input Claude itself failed to resolve.
        """
        env_command_prefix = self.host.build_source_env_prefix(self)
        poll_command = (
            f"{env_command_prefix} tail -c +$(( ${{base:-0}} + 1 )) {file_path_expression} 2>/dev/null "
            f"| jq -R -r {shlex.quote(self._REJECTED_COMMAND_JQ_FILTER)} 2>/dev/null "
            "| grep -q . && echo rejected"
        )
        return SubmissionEvidenceProbe(
            name=name,
            baseline_command=self._build_transcript_size_baseline_command(file_path_expression),
            poll_command=poll_command,
            is_rejection=True,
        )

    def _build_screen_submission_probe(self, message: str) -> SubmissionEvidenceProbe | None:
        """Probe confirming when Claude's screen shows the message taken: shown submitted above an input row that no longer holds it.

        Claude takes a message off its input box at once but starts its turn (UserPromptSubmit, then the
        record) only once its SessionStart hooks finish, so its screen is the first witness, and on
        confirming the probe sets the agent's ``active`` marker as that hook does. None for a message with no ASCII
        letters or digits to recognize it by.
        """
        message_words = "".join(char for char in message.lower() if char.isascii() and char.isalnum())
        if message_words == "":
            return None
        read_screen = (
            f"tmux capture-pane -p -t ${PANE_TARGET_SHELL_VARIABLE} 2>/dev/null | LC_ALL=C awk "
            f"-v glyph={shlex.quote(INPUT_PROMPT_GLYPH)} -v ph={shlex.quote(self.PASTE_PLACEHOLDER_PREFIXES[0])} "
            f"-v region={INPUT_REGION_LINES} -v viewed_dots={shlex.quote(' '.join(AGENT_LIST_VIEWED_ROW_GLYPHS))} "
            f"-v unviewed_dot={shlex.quote(AGENT_LIST_UNVIEWED_ROW_GLYPH)} -v main_label={shlex.quote(AGENT_LIST_MAIN_ROW_LABEL)} "
            f"-v msg={shlex.quote(message_words[:_SCREEN_PROBE_MESSAGE_CHARS])} {shlex.quote(_SCREEN_SUBMISSION_AWK)}"
        )
        return SubmissionEvidenceProbe(
            name="screen-taken",
            baseline_command=f"{read_screen} | cut -d' ' -f1",
            poll_command=(
                f'set -- $( {read_screen} ); [ -n "$base" ] && [ "${{2:-1}}" = 0 ] && [ "${{1:-0}}" -gt "$base" ] '
                f'&& {{ ( {self._build_mark_active_command()} ) >/dev/null 2>&1; echo "taken-$1"; }}'
            ),
        )

    def _build_mark_active_command(self) -> str:
        """Shell command that sets this agent's ``active`` marker, as its UserPromptSubmit hook does."""
        return (
            f"MNGR_AGENT_STATE_DIR={shlex.quote(str(self._get_agent_dir()))}; "
            f"MNGR_HOST_DIR={shlex.quote(str(self.host.host_dir))}; {MARK_ACTIVE_AND_EMIT_ACTIVITY_EVENT}"
        )

    def _build_enter_retry_gate(self, message: str) -> EnterRetryGate | None:
        return build_unsubmitted_message_retry_gate(
            message=message, paste_placeholder_prefixes=self.PASTE_PLACEHOLDER_PREFIXES
        )

    def _build_submission_evidence_probes(
        self, message: str, policy: SubmissionConfirmationPolicy
    ) -> Sequence[SubmissionEvidenceProbe]:
        """Build Claude's submission evidence.

        Content is verified against BOTH the native session JSONL and mngr's
        raw copy -- evidence in either confirms, so a dead transcript watcher
        or an unexpected config-dir layout cannot alone produce a false
        delivery failure. For a normal message the native transcript is
        checked first: Claude writes it as soon as it records the message, while
        the raw copy lags behind it by the watcher's poll. A normal message is
        also confirmed from Claude's screen (``screen-taken``), since Claude
        takes a message off its input box before it records it, which waits for
        its SessionStart hooks. Every artifact used
        here (transcript logs, the ``claude_session_id`` and ``active``
        markers) also exists on agents created by older mngr versions, so
        probes work without reprovisioning.
        """
        raw_expression = self._RAW_TRANSCRIPT_PATH_EXPRESSION
        native_expression = self._build_native_transcript_path_expression()
        match policy:
            case SubmissionConfirmationPolicy.STRICT:
                normalized_probe = build_normalized_message_probe(message)
                screen_probe = self._build_screen_submission_probe(message)
                screen_probes = [] if screen_probe is None else [screen_probe]
                if len(normalized_probe) >= self._MIN_CONTENT_PROBE_LENGTH:
                    return [
                        self._build_content_evidence_probe(
                            "content-native-transcript", native_expression, normalized_probe
                        ),
                        self._build_content_evidence_probe("content-raw-transcript", raw_expression, normalized_probe),
                        *screen_probes,
                    ]
                return [
                    self._build_any_accepted_record_probe("any-record-native-transcript", native_expression),
                    self._build_any_accepted_record_probe("any-record-raw-transcript", raw_expression),
                    *screen_probes,
                ]
            case SubmissionConfirmationPolicy.RELAXED:
                # Slash commands are TUI-local: /clear and /compact surface as a
                # session-id change (written by the SessionStart hook), other
                # commands at best as transcript records or an active-marker
                # touch. Any of these counts; none is required.
                env_command_prefix = self.host.build_source_env_prefix(self)
                session_id_token_command = (
                    f'{env_command_prefix} cat "$MNGR_AGENT_STATE_DIR/claude_session_id" 2>/dev/null'
                )
                active_marker_token_command = (
                    f"{env_command_prefix} {{ "
                    + build_file_mtime_token_command('"$MNGR_AGENT_STATE_DIR/active"')
                    + " ; }"
                )
                return [
                    build_changed_token_probe("session-id", session_id_token_command),
                    build_changed_token_probe("active-marker", active_marker_token_command),
                    self._build_any_accepted_record_probe("any-record-raw-transcript", raw_expression),
                    self._build_any_accepted_record_probe("any-record-native-transcript", native_expression),
                    self._build_unknown_command_rejection_probe("unknown-command-raw-transcript", raw_expression),
                    self._build_unknown_command_rejection_probe(
                        "unknown-command-native-transcript", native_expression
                    ),
                ]
            case _ as unreachable:
                assert_never(unreachable)

    def _capture_input_box_pane_content(self, tmux_target: TmuxWindowTarget | str) -> str | None:
        """Capture the pane with its styling and return its text without the input row's hints."""
        content = self._capture_pane_content(tmux_target, include_styles=True)
        return None if content is None else get_pane_text_without_input_row_hints(content)

    def _detect_preexisting_input_text(self, pane_content: str) -> str | None:
        """Detect leftover text on Claude Code's input row (the column-0 ``❯`` prompt line).

        Reads the input row as ``dialogs.get_input_row`` finds it and reports any text after the
        glyph -- typically a previously stranded, never-submitted message that the new paste would
        append to. That row starts at column 0, so an open selector's indented option line
        (``  ❯ 1. ...``) is not misread as leftover input, and neither is the agent list's cursor row.
        The pane comes from ``_capture_input_box_pane_content``, so the placeholder Claude draws
        in an empty box is already gone.
        """
        input_row = get_input_row(pane_content)
        if input_row is None or not input_row.startswith(INPUT_PROMPT_GLYPH):
            return None
        return input_row[len(INPUT_PROMPT_GLYPH) :].strip() or None

    def _clear_preexisting_input_text_if_restored_command(
        self, tmux_target: TmuxWindowTarget | str, leftover_text: str
    ) -> bool:
        """Clear a ``/compact`` that Claude Code restored to the input box when its compaction was cancelled.

        Appending the next message to it would submit ``/compact <message>``: another compaction,
        and the message lost. Any other leftover text may be a person's draft, so it is left for
        the append warning.
        """
        if not is_restored_compact_command(leftover_text):
            return False
        if self._clear_input_line(tmux_target):
            return True
        logger.warning(
            "Agent {} still shows text in its input box after clearing a restored {!r}", self.name, leftover_text
        )
        return False

    def _clear_input_line(self, tmux_target: TmuxWindowTarget | str) -> bool:
        """Press the keys that empty a one-line input, then return whether the input row was seen empty."""
        for key in _INPUT_LINE_CLEAR_KEYS:
            self._press_key(tmux_target, key)
        return poll_until(lambda: self._is_input_row_empty(tmux_target), timeout=_INPUT_LINE_CLEAR_POLL_SECONDS)

    def _is_input_row_empty(self, tmux_target: TmuxWindowTarget | str) -> bool:
        """Whether the pane shows Claude Code's input row with nothing typed in it."""
        content = self._capture_input_box_pane_content(tmux_target)
        return (
            content is not None
            and has_input_prompt_line(content)
            and self._detect_preexisting_input_text(content) is None
        )

    def _press_key(self, tmux_target: TmuxWindowTarget | str, key: str) -> None:
        """Send one named tmux key (e.g. ``C-u``) to the agent's pane."""
        send_key_keystroke(self, tmux_target, key)

    def _read_unconfirmed_submission(
        self, tmux_target: TmuxWindowTarget | str, message: str, pre_send_pane_content: str | None
    ) -> UnconfirmedSubmissionReading:
        """Read Claude Code's input box for a send its transcript never confirmed.

        Claude takes a message off the input box at once, but records it only when it starts the turn,
        which waits for its SessionStart hooks: an empty box with one more turn shown reading as the
        message than before the send is a message Claude holds. The message still in the box was never
        taken; it is cleared from there so that sending it again delivers it once. Anything else (a
        dialog, a subagent's conversation on screen, someone's draft, no input box in a capture from
        before the send to tell a draft by, a box that would not clear, no turn this send added) is
        left as it is.
        """
        content = self._capture_input_box_pane_content(tmux_target)
        if content is None or not has_input_prompt_line(content) or is_another_conversation_in_view(content):
            return UnconfirmedSubmissionReading.UNKNOWN
        leftover_text = self._detect_preexisting_input_text(content)
        if leftover_text is None:
            is_shown_submitted = self._is_message_shown_as_a_new_turn(content, pre_send_pane_content, message)
            return UnconfirmedSubmissionReading.TAKEN if is_shown_submitted else UnconfirmedSubmissionReading.UNKNOWN
        if (
            pre_send_pane_content is None
            or not has_input_prompt_line(pre_send_pane_content)
            or not is_input_text_of_message(leftover_text, message, self.PASTE_PLACEHOLDER_PREFIXES)
            or self._was_input_box_holding_a_draft(pre_send_pane_content)
        ):
            return UnconfirmedSubmissionReading.UNKNOWN
        if self._clear_input_line(tmux_target):
            return UnconfirmedSubmissionReading.NOT_TAKEN
        logger.warning("Agent {} still shows its untaken message in the input box after clearing it", self.name)
        return UnconfirmedSubmissionReading.UNKNOWN

    def _on_message_taken_before_turn(self) -> None:
        """Set the agent's ``active`` marker, as the screen probe does when it confirms a send."""
        result = self.host.execute_stateful_command(
            self._build_mark_active_command(), timeout_seconds=self.send_command_timeout_seconds
        )
        if not result.success:
            self.record_message_delivery_event(
                "mark_active_failed",
                f"the agent holds a message it has not started, but setting its active marker failed: {result.stderr or result.stdout}",
            )

    def _was_input_box_holding_a_draft(self, pre_send_pane_content: str) -> bool:
        """Whether the box held text before the send that the send did not clear, so the message was appended to it.

        The box then holds that draft as well as the message, and a draft that is a paste
        placeholder reads as the start of any message. A restored ``/compact`` is the one leftover
        the send clears before typing.
        """
        pre_send_text = self._detect_preexisting_input_text(pre_send_pane_content)
        return pre_send_text is not None and not is_restored_compact_command(pre_send_text)

    def _is_message_shown_as_a_new_turn(
        self, pane_content: str, pre_send_pane_content: str | None, message: str
    ) -> bool:
        """Whether the pane shows more past turns reading as ``message`` than the capture from before it was typed."""
        if pre_send_pane_content is None:
            return False
        turns_before = count_message_turns_above_input_row(
            pre_send_pane_content, message, self.PASTE_PLACEHOLDER_PREFIXES
        )
        turns_now = count_message_turns_above_input_row(pane_content, message, self.PASTE_PLACEHOLDER_PREFIXES)
        return turns_before is not None and turns_now is not None and turns_now > turns_before

    def get_live_output_path(self) -> Path:
        """Return the path to this agent's response-streaming buffer file.

        Written by the stream_snapshot.py watcher when
        streaming_snapshot_interval_seconds > 0. The first line is the uuid of
        the last complete assistant message; the remaining lines are the
        in-progress assistant text reverse-mapped to markdown.
        """
        return get_agent_claude_plugin_dir(self._get_agent_dir()) / "stream_buffer"

    def make_live_output_reader(self) -> LiveOutputReader:
        """Diff successive stream_buffer snapshots into incremental assistant-text deltas."""
        return SnapshotDeltaReader()

    def _preflight_send_message(self, tmux_target: TmuxWindowTarget | str) -> str | None:
        """Check for (and optionally clear) blocking input states before sending a message.

        Everything that can hold the TUI's input goes through one loop: a dialog, and shell
        mode, which hides the ``❯`` prompt exactly the same way. ``mngr_claude.dialogs``
        decides what each one is and how to deal with it -- Escape it, Backspace out of it,
        answer it by cycling onto a named option, or refuse the send with an actionable error.

        The permission marker is checked first and separately: it is a hook-written file, not
        something visible in the pane, so no amount of pane reading would find it.

        Returns the input-box capture on which nothing held the input, which shows the input
        prompt the readiness check looks for, or None when the pane was only seen to be ready
        through the unpainted-pane grace below.
        """
        if self._check_file_exists(self._get_agent_dir() / PERMISSIONS_WAITING_FILENAME):
            raise DialogDetectedError(
                str(self.name),
                "permission dialog",
                "Claude is waiting for you to answer a permission request. Answer it in the agent's terminal.",
            )
        return self._deal_with_blocking_input(tmux_target)

    def _dialog_pane(self, tmux_target: TmuxWindowTarget | str) -> "_ClaudeDialogPane":
        """The pane surface ``mngr_claude.dialogs`` operates through, bound to this agent."""
        return _ClaudeDialogPane(agent=self, resolved_target=self._send_target_arg(tmux_target))

    def _deal_with_blocking_input(self, tmux_target: TmuxWindowTarget | str) -> str | None:
        """Clear whatever is holding the input, or raise the matching send error (see ``_preflight_send_message``)."""
        try:
            return deal_with_dialogs(self._dialog_pane(tmux_target))
        except DialogBlocked as e:
            is_unrecognized = e.nickname == Unrecognized().get_nickname()
            if is_unrecognized and poll_until(
                lambda: self._input_prompt_present(tmux_target),
                timeout=self._unpainted_pane_grace_seconds(),
            ):
                # Nothing recognisable and no input box yet is what a pane that has not finished
                # painting looks like, and preflight runs before the readiness wait -- so raising
                # here on the first look would fail sends that only needed a moment. `create`
                # delivers the first message as soon as the session_started hook fires, which is
                # when claude STARTS, not when its TUI has drawn.
                return None
            if is_unrecognized:
                self._log_unrecognized_dialog_shape(tmux_target)
            raise DialogDetectedError(str(self.name), e.nickname, e.message) from e

    def _log_unrecognized_dialog_shape(self, tmux_target: TmuxWindowTarget | str) -> None:
        """Log what an unnamed dialog that refused a send looks like, without any of its text.

        The facts here are the ones that decide how to handle a new Claude Code surface: which
        claude is installed, whether a digit could answer it, and whether it carries an Esc footer that
        ``GenericBenign`` missed only because of where (or with which verb) it is drawn.
        """
        try:
            pane_content = self._capture_input_box_pane_content(tmux_target)
        except HostConnectionError as e:
            logger.debug("Could not capture agent {}'s pane to describe its dialog: {}", self.name, e)
            pane_content = None
        # A failed capture is reported as such: described as an empty pane it would read as a
        # dialog with no selector and no footer, which is a diagnosis rather than a missing one.
        shape_summary = (
            "pane could not be captured"
            if pane_content is None
            else format_unrecognized_pane_shape(describe_unrecognized_pane(pane_content))
        )
        logger.warning(
            "Unrecognized dialog refused a send to agent {} (installed claude version: {}; pinned: {}; "
            "dialog patterns read from: {}; {})",
            self.name,
            self._get_installed_claude_version() or "unknown",
            self.agent_config.version or "unpinned",
            CLAUDE_CODE_VERSION,
            shape_summary,
        )

    def _get_installed_claude_version(self) -> str | None:
        """The version the agent's host reports for ``claude --version``, or None when it reports none.

        This is the binary on PATH, which an auto-update can move past the process still running.
        A host that cannot be reached also yields None: this only feeds a diagnostic log written
        while a send is being refused, and it must not replace that refusal with its own error.
        """
        env_command_prefix = self.host.build_source_env_prefix(self)
        try:
            result = self.host.execute_idempotent_command(
                f"{env_command_prefix} claude --version", timeout_seconds=10.0
            )
        except HostConnectionError as e:
            logger.debug("Could not read the claude version on agent {}'s host: {}", self.name, e)
            return None
        return _parse_claude_version_output(result.stdout) if result.success else None

    def _unpainted_pane_grace_seconds(self) -> float:
        """How long preflight waits for the input box before refusing an unreadable pane.

        The same window the readiness check itself polls for. A method so a test can shorten it.
        """
        return TUI_READY_TIMEOUT_SECONDS

    def _dialog_observe_window_seconds(self) -> float:
        """The per-agent window (seconds) used to observe the pane for blocking dialogs.

        Governs the post-submit selector-appearance wait, the per-accept re-check window while
        clearing chained dialogs, and the post-clear startup grace. Defaults to
        POST_SUBMIT_DIALOG_OBSERVE_SECONDS but is user-configurable per agent.
        """
        return float(self.agent_config.post_submit_dialog_observe_seconds)

    def _run_post_submit_dialog_check(self, tmux_target: TmuxWindowTarget | str) -> None:
        """Leave a bare-``!`` shell-mode strand behind after a delivered message.

        Submitting a lone ``!`` runs nothing and stays in shell mode, hiding the ``❯``
        prompt every later check keys off. Only mngr's own send can produce it, so mngr
        backspaces out of it here rather than leaving the agent stranded.

        Dialogs are NOT handled here. One opened by the just-delivered message is dealt with
        by the next send's preflight, which reads the pane as it actually is rather than
        racing the render -- and preflight is where the operator's
        ``sensibly_deal_with_dialogs`` choice is applied.
        """
        self._exit_empty_shell_mode(tmux_target)

    def _press_enter(self, tmux_target: TmuxWindowTarget | str) -> None:
        """Send a single Enter keystroke to the agent's pane (accepts a selector's highlighted default)."""
        send_enter_keystroke(self, tmux_target)

    def _is_message_delivered_as_paste(self, message: str) -> bool:
        """Paste a lone ``?``, which typed into an empty input box opens the shortcuts panel instead.

        Only the lone keystroke is a shortcut: a longer message starting with ``?`` reaches Claude
        as one chunk and is inserted as text.
        """
        return message == _SHORTCUTS_PANEL_KEY or super()._is_message_delivered_as_paste(message)

    def _determine_confirmation_policy(self, message: str) -> SubmissionConfirmationPolicy:
        """Confirm a leading-``!`` shell command under the relaxed policy, like a slash command.

        A ``!`` message leaves no durable submission record, so a strict confirmation
        would hang for the full window and then wrongly fail.
        """
        if is_shell_command_message(message):
            return SubmissionConfirmationPolicy.RELAXED
        return super()._determine_confirmation_policy(message)

    def _exit_empty_shell_mode(self, tmux_target: TmuxWindowTarget | str) -> None:
        """Leave Claude's shell mode if a bare ``!`` submission stranded the agent on an empty line.

        Empty-only by design. Every message mngr delivers is submitted with Enter, so a
        ``!<command>`` runs and leaves shell mode on its own; only a lone ``!`` submits nothing and
        stays. A non-empty line is a command a human typed and did not submit -- refused up front by
        ``_preflight_send_message`` (see ``is_pending_shell_command``), never finished or deleted here.
        """
        content = self._capture_input_box_pane_content(tmux_target)
        if content is None or not is_stranded_in_empty_shell_mode(content):
            return
        logger.info(
            "Agent {} is in Claude shell mode after an empty `!`; sending Backspace to restore the input prompt",
            self.name,
        )
        for _ in range(_SHELL_MODE_EXIT_MAX_ATTEMPTS):
            self._press_backspace(tmux_target)
            if poll_until(lambda: self._input_prompt_present(tmux_target), timeout=_SHELL_MODE_EXIT_POLL_SECONDS):
                self.record_message_delivery_event(
                    "exited_shell_mode", "left Claude shell mode after an empty `!` submission"
                )
                return
        logger.warning(
            "Agent {} still lacks the `❯` input prompt after attempting to leave Claude shell mode", self.name
        )

    def get_tui_ready_indicator(self) -> Callable[[str], bool]:
        """Readiness is a predicate, not a pattern: the input box is identified by position.

        Returned from a method rather than set as the TUI_READY_INDICATOR ClassVar on purpose.
        A plain function stored on a class is a descriptor, so reading it through an instance
        binds it, and the readiness poll would then call it with the agent as a first argument
        and raise TypeError on every send.
        """
        return has_input_prompt_line

    def _input_prompt_present(self, tmux_target: TmuxWindowTarget | str) -> bool:
        """Whether the pane currently shows Claude Code's column-0 ``❯`` input prompt."""
        content = self._capture_pane_content(tmux_target)
        return content is not None and has_input_prompt_line(content)

    def _press_backspace(self, tmux_target: TmuxWindowTarget | str) -> None:
        """Send a single Backspace keystroke to the agent's pane (leaves an empty shell mode)."""
        self._press_key(tmux_target, "BSpace")

    def wait_for_ready_signal(
        self, is_readiness_awaited: bool, start_action: Callable[[], None], timeout: float | None = None
    ) -> None:
        """Wait for the agent to become ready, executing start_action then polling.

        Polls for the 'session_started' file that the SessionStart hook creates.
        This indicates Claude Code has started and is ready for input.

        Raises AgentStartError if the agent doesn't signal readiness within the timeout, and
        DialogDetectedError if a dialog it can name holds the pane instead.
        """
        if timeout is None:
            timeout = _READY_SIGNAL_TIMEOUT_SECONDS

        with log_span("Waiting for session_started file (timeout={}s)", timeout):
            # Run the start action, but always skip the base class's generic TUI-ready wait
            # (is_readiness_awaited=False): Claude's authoritative readiness signal is the
            # session_started marker polled below, a stronger signal than the input-prompt glyph.
            # Leaving the generic wait on would, for a freshly created agent, block for the full
            # timeout if a startup dialog suppressed the column-0 prompt -- before the
            # session_started poll below ever got to see the marker that was already there.
            with log_span("Calling start_action..."):
                super().wait_for_ready_signal(is_readiness_awaited=False, start_action=start_action, timeout=timeout)
            self._wait_for_session_started_marker(timeout)

    def get_ready_signal_paths(self) -> tuple[Path, ...]:
        return (Path(_SESSION_STARTED_MARKER_NAME), Path(_MAIN_PID_CLAIM_NAME))

    def wait_for_ready_after_restart(self, timeout: float) -> None:
        with log_span("Waiting for session_started file after a restart (timeout={}s)", timeout):
            self._wait_for_session_started_marker(timeout)

    def _wait_for_session_started_marker(self, timeout: float) -> None:
        """Poll for the marker the SessionStart hook creates, raising when the agent does not signal readiness in time."""
        session_started_path = self._get_agent_dir() / _SESSION_STARTED_MARKER_NAME
        if poll_until(
            lambda: self._check_file_exists(session_started_path),
            timeout=timeout,
            poll_interval=0.05,
        ):
            return

        # Readiness never signaled -- an unexpected startup dialog may be holding the pane.
        # A dialog found here is reported, never acted on: pressing keys at a pane whose TUI never
        # signalled readiness is guesswork. Known startup dialogs are pre-dismissed by config before
        # launch, via auto_dismiss_dialogs_at_startup.
        # Only a dialog we can name counts: a claude still booting has no input prompt yet and
        # classifies as Unrecognized.
        startup_dialog = classify(self._capture_input_box_pane_content(self.tmux_target) or "")
        if startup_dialog is not None and not isinstance(startup_dialog, Unrecognized):
            raise DialogDetectedError(
                str(self.name),
                startup_dialog.get_nickname(),
                startup_dialog.get_startup_message()
                or f"Claude stopped on a dialog ({startup_dialog.get_nickname()}) while starting.",
            )

        # No dialog explains the silence; give the session a short grace to signal anyway.
        if poll_until(
            lambda: self._check_file_exists(session_started_path),
            timeout=self._dialog_observe_window_seconds(),
            poll_interval=0.05,
        ):
            return

        raise AgentStartError(
            str(self.name),
            f"Agent did not signal readiness within {timeout}s. "
            "This may indicate a trust dialog appeared or Claude Code failed to start.",
        )

    # HasCompactionMixin capability implementation

    def request_compaction(
        self,
        instructions: str | None = None,
        message_lock_timeout_seconds: float | None = None,
        expected_idle_since: datetime | None = None,
    ) -> None:
        """Perform context compaction by sending /compact to Claude Code.

        If ``instructions`` is provided, it is appended to the ``/compact`` command
        (e.g. ``/compact <instructions>``).
        """
        command = (
            f"{COMPACT_COMMAND} {instructions.strip()}" if instructions and instructions.strip() else COMPACT_COMMAND
        )
        with self._message_lock(timeout_seconds=message_lock_timeout_seconds):
            read_idle_since_for_compaction(self, self.name, expected_idle_since)
            try:
                self._send_message_holding_lock(command)
            finally:
                # Even if compaction fails, we still record it.
                # The goal of this is to be conservative around compaction: We want to avoid trying to compact an
                # agent over and over as part of `mngr autocompact` when compaction isn't going through.
                # We prefer in that case to just not compact, rather than continuously sending more compaction
                # requests to the agent.
                record_agent_compacted(self)

    def get_cache_ttl_minutes(self) -> int | None:
        """Return Claude Code's prompt cache TTL (60 minutes)."""
        return CLAUDE_DEFAULT_CACHE_TTL_MINUTES

    def get_context_tokens(self) -> int | None:
        """Extract prompt context token count from Claude's transcript."""
        return get_agent_context_tokens(self)

    def get_idle_since(self) -> datetime | None:
        """Return the datetime when the Claude agent entered idle state, or None."""
        return get_agent_idle_since(self)

    def _build_background_tasks_command(self, primary_window_name: str) -> str:
        """Build a shell command that starts the background tasks script.

        The background tasks script (provisioned to $MNGR_AGENT_STATE_DIR/commands/)
        handles both activity tracking and transcript export. It runs in the
        background while the tmux session is alive. ``primary_window_name`` is
        passed through so the response-streaming watcher captures the agent pane
        by window name rather than the literal :0 index (base-index agnostic).
        """
        script_path = f"$MNGR_AGENT_STATE_DIR/commands/{_CLAUDE_BACKGROUND_TASKS_SCRIPT_NAME}"
        return f"( {script_path} {PANE_SESSION_NAME_SHELL_EXPRESSION} {shlex.quote(primary_window_name)} ) &"

    def upgrade_stored_command(self, command: CommandString) -> CommandString:
        command_reading_session_name = upgrade_literal_session_name_argument(
            command, f"( $MNGR_AGENT_STATE_DIR/commands/{_CLAUDE_BACKGROUND_TASKS_SCRIPT_NAME}"
        )
        return CommandString(
            command_reading_session_name.replace(
                f"{_LAUNCH_MARKER_CLEAR_WITHOUT_MAIN_PID_CLAIM} &&", f"{_LAUNCH_MARKER_CLEAR} &&"
            )
        )

    def get_upgrade_input_paths(self) -> tuple[Path, ...]:
        return (
            AGENT_DATA_RELATIVE_PATH,
            _MANAGED_SETTINGS_RELATIVE_PATH,
            _CONFIG_DIR_SETTINGS_RELATIVE_PATH,
            *_COMMON_TRANSCRIPT_SCRIPT_RELATIVE_PATHS,
            _STREAM_SNAPSHOT_SCRIPT_RELATIVE_PATH,
        )

    def get_upgrade_unsupported_detail(self, input_content_by_path: Mapping[Path, str | None]) -> str | None:
        """None when the stored launch command loads the managed settings file, or the settings of the agent's own Claude config dir hold a hook of mngr's; raises InvalidUpgradeInputError when a settings file it reads is malformed."""
        hook_settings_path = _get_hook_settings_relative_path(input_content_by_path)
        if hook_settings_path == _MANAGED_SETTINGS_RELATIVE_PATH:
            return None
        config_dir_settings = _parse_live_hook_settings(hook_settings_path, input_content_by_path[hook_settings_path])
        if has_mngr_hook_entry(config_dir_settings.get("hooks", {})):
            return None
        return "created before mngr kept its hooks in a file of its own; first remove the hooks mngr left in .claude/settings.local.json in its work dir"

    def build_upgraded_files(self, input_content_by_path: Mapping[Path, str | None]) -> dict[Path, HarnessFileSpec]:
        """mngr's shared libs and scripts, an optional script only where the agent has it, and the settings file holding its hooks when they differ."""
        hook_settings_path = _get_hook_settings_relative_path(input_content_by_path)
        live_settings = _parse_live_hook_settings(hook_settings_path, input_content_by_path[hook_settings_path])
        command_scripts = self._build_command_scripts(
            is_common_transcript_written=any(
                input_content_by_path[path] is not None for path in _COMMON_TRANSCRIPT_SCRIPT_RELATIVE_PATHS
            ),
            is_stream_snapshot_written=input_content_by_path[_STREAM_SNAPSHOT_SCRIPT_RELATIVE_PATH] is not None,
        )
        upgraded_files = {**build_shared_shell_lib_files(), **build_command_script_files(command_scripts)}
        upgraded_hooks = rebuild_hooks_keeping_agent_options(live_settings.get("hooks", {}))
        if upgraded_hooks == live_settings.get("hooks"):
            return upgraded_files
        upgraded_settings_content = json.dumps({**live_settings, "hooks": upgraded_hooks}, indent=2) + "\n"
        return {
            **upgraded_files,
            hook_settings_path: HarnessFileSpec(content=upgraded_settings_content, mode=_HOOK_SETTINGS_FILE_MODE),
        }

    def _build_append_system_prompt_args(self) -> tuple[str, ...]:
        """Turn this agent type's ``append_system_prompt`` blocks into claude's own flag.

        Joined into ONE flag rather than repeated: claude's ``--append-system-prompt`` is
        last-wins, verified against claude 2.1.220, so passing the flag per block would
        deliver only the final one and silently drop every role stacked before it.

        ``output_style`` is deliberately absent here: claude takes it as the ``outputStyle``
        setting written during provisioning (see ``_build_output_style_settings``), not as a
        launch flag.
        """
        blocks = self.agent_config.append_system_prompt
        if not blocks:
            return ()
        return ("--append-system-prompt", APPEND_SYSTEM_PROMPT_SEPARATOR.join(str(block) for block in blocks))

    def assemble_command(
        self,
        host: OnlineHostInterface,
        agent_args: tuple[str, ...],
        command_override: CommandString | None,
        initial_message: str | None = None,
    ) -> CommandString:
        """Assemble the launch command as a self-healing resume chain.

        The command format is a three-branch chain:

            'claude --resume $SID || claude --resume UUID || claude --session-id UUID'

        where each resume branch is gated on its target session actually being
        resumable (see ``_build_resumable_session_gate``) and UUID is the agent's
        own id -- its first session. $MAIN_CLAUDE_SESSION_ID resolves at runtime
        from the session tracking file (falling back to the agent UUID on first
        run). The middle branch exists because the final ``--session-id`` branch
        can never succeed once the UUID session exists (claude refuses to create
        a session whose id is already in use): without it, a tracking file
        pointing at an unresumable session (clobbered by a nested claude,
        blank/deleted session file) deadlocks every subsequent launch. Falling
        back to the agent's own first session explicitly at least resumes *this*
        agent's conversation, and the SessionStart hook then heals the tracking
        file. Each fallback branch re-exports MAIN_CLAUDE_SESSION_ID to the id
        it actually launches so the hooks and env stay truthful.

        This chain also lets users hit 'up' and 'enter' in tmux to re-run the
        whole launch after an exit.

        An activity updater is started in the background to keep the agent's activity
        timestamp up-to-date while the tmux session is alive.

        ``initial_message`` is accepted for interface compatibility; the
        interactive ClaudeAgent delivers ``--message`` content through
        ``send_message`` after the tmux pane is ready, not via the command
        line, so it is ignored here.
        """
        if command_override is not None:
            base = str(command_override)
        elif self.agent_config.command is not None:
            base = str(self.agent_config.command)
        else:
            raise NoCommandDefinedError(f"No command defined for agent type '{self.agent_type}'")

        # Use the agent ID as the stable UUID for session identification
        agent_uuid = str(self.id.get_uuid())

        # Build the additional arguments (cli_args from config + agent_args from CLI).
        # cli_args arrive already shell-safe; agent_args are raw argv and must be quoted
        # before being spliced into this shell-evaluated command (see ``quote_agent_args``).
        # A user ``--settings`` passes through verbatim; claude honors only the last
        # ``--settings`` it is given (see ``mngr_settings_arg`` below).
        cli_args = self.agent_config.cli_args
        all_extra_args = cli_args + quote_agent_args(agent_args)
        # Role-contributed system-prompt blocks, joined into a single flag (see
        # _build_append_system_prompt_args). Quoted here rather than in the builder so the
        # builder stays a plain value function.
        all_extra_args = all_extra_args + quote_agent_args(self._build_append_system_prompt_args())
        # Claude appends & unions repeated --disallowed-tools flags.
        if self.agent_config.auto_disable_questions:
            all_extra_args = all_extra_args + ("--disallowed-tools", "AskUserQuestion")
        args_str = " ".join(all_extra_args) if all_extra_args else ""

        # Read the latest session ID from the tracking file written by the SessionStart hook.
        # This handles session replacement (e.g., exit plan mode, /clear, compaction) where
        # Claude Code creates a new session with a different UUID. Falls back to the agent UUID
        # if the tracking file doesn't exist (first run) or is empty (crash during write).
        sid_export = (
            f'_MNGR_READ_SID=$(cat "$MNGR_AGENT_STATE_DIR/claude_session_id" 2>/dev/null || true);'
            f' export MAIN_CLAUDE_SESSION_ID="${{_MNGR_READ_SID:-{agent_uuid}}}"'
        )

        # Build the three launch branches using the dynamic session ID. The
        # resume gates use $CLAUDE_CONFIG_DIR to find session files in the
        # per-agent config dir rather than ~/.claude/. In shared mode the var
        # may be unset (so claude resolves its default ~/.claude.json -- see
        # modify_env_vars), so the lookup falls back to $HOME/.claude where the
        # shared session files live. The project dir segment is encoded from
        # the host-resolved work dir with the same encoder as session adoption
        # and the submission-evidence probes, matching where claude itself
        # files (and looks up) this agent's sessions.
        # mngr passes the managed settings file with --settings: always in shared mode,
        # where it holds mngr's hooks (a user --settings is rejected there), and in
        # isolated mode unless the launch carries a --settings of the user's, which claude
        # would honor in its place.
        is_isolated = self._is_isolated_config_dir()
        is_managed_settings_loaded = not is_isolated or not _is_user_settings_flag_passed(base, cli_args, agent_args)
        mngr_settings_arg = f" {MANAGED_SETTINGS_LAUNCH_ARG}" if is_managed_settings_loaded else ""
        # Shared mode's managed file holds mngr's hooks, so a missing one must stay an error there.
        managed_settings_ensure = (
            f" && {_MANAGED_SETTINGS_ENSURE}" if is_isolated and is_managed_settings_loaded else ""
        )
        encoded_project_dir = encode_claude_project_dir_name(self._resolve_work_dir_on_host())
        marker_gate = _build_resumable_session_gate(encoded_project_dir, "$MAIN_CLAUDE_SESSION_ID")
        uuid_gate = _build_resumable_session_gate(encoded_project_dir, agent_uuid)

        resume_cmd = f'{marker_gate} && {base}{mngr_settings_arg} --resume "$MAIN_CLAUDE_SESSION_ID"'
        # Self-healing fallback: when the tracking file points at a session
        # claude cannot resume, resume the agent's own first session (its UUID)
        # explicitly. The inequality keeps this branch from re-launching the id
        # the first branch just failed with. Re-exporting MAIN_CLAUDE_SESSION_ID
        # lets the SessionStart hook accept the launched session and heal the
        # tracking file.
        resume_uuid_cmd = (
            f'[ "$MAIN_CLAUDE_SESSION_ID" != "{agent_uuid}" ] && {uuid_gate}'
            f" && export MAIN_CLAUDE_SESSION_ID={agent_uuid}"
            f" && {base}{mngr_settings_arg} --resume {agent_uuid}"
        )
        create_cmd = (
            f"export MAIN_CLAUDE_SESSION_ID={agent_uuid} && {base}{mngr_settings_arg} --session-id {agent_uuid}"
        )

        # Append additional args to all launch branches if present
        if args_str:
            resume_cmd = f"{resume_cmd} {args_str}"
            resume_uuid_cmd = f"{resume_uuid_cmd} {args_str}"
            create_cmd = f"{create_cmd} {args_str}"

        # Build the environment exports
        # IS_SANDBOX is only set for remote hosts (not local)
        env_exports = f"export IS_SANDBOX=1 && {sid_export}" if not host.is_local else sid_export

        # Build the background tasks command (activity tracking + transcript export)
        background_cmd = self._build_background_tasks_command(self.mngr_ctx.config.tmux.primary_window_name)

        # Combine: start background tasks, export env (including session ID), then run the main command (and make sure we get rid of the session started marker on each run so that wait_for_ready_signal works correctly for both new and resumed sessions).
        # claude_main_pid is cleared alongside it: whenever this chain runs, any
        # previous main claude of this agent has exited, so the recorded claim is
        # stale by definition -- and after a host reboot the recycled pid could
        # belong to another agent's live claude, which would otherwise block every
        # guarded hook (including the SessionStart re-claim) until that process
        # died. The new main claude re-claims on SessionStart.
        # Every branch is wrapped in a brace group: && and || have equal
        # precedence in the shell, so a bare final branch containing && (the
        # export) would run its tail even after an earlier branch succeeded.
        # Braces rather than ( ) subshells, deliberately: a subshell forks a
        # bash that becomes the pane's foreground process-group leader for the
        # branch's whole lifetime, and the lifecycle probe reads a shell in the
        # foreground with no expected-process descendant as DONE (see
        # determine_lifecycle_probe_result). A brace group runs in the pane
        # shell itself, so the branch's own command (claude, or a custom base
        # like a command agent's `sleep infinity`) stays the
        # foreground command, exactly like the pre-chain launch command.
        # Copy the harness's stderr into the agent's state dir (while keeping it on the
        # pane): claude runs under tmux rather than supervisord, so a startup error or
        # crash reaches none of the workspace's service logs and a bug report has no other
        # way to see it. Claude renders its TUI on stdout, which is untouched.
        #
        # The redirect wraps the whole fallback chain rather than each branch, so a branch
        # that fails does not have its own stderr truncated by the branch that follows it
        # -- that output is exactly why the fallback happened. An outer brace group (not a
        # subshell) for the same reason the inner ones are braces: it does not fork, so the
        # launched claude stays the pane's foreground command.
        stderr_redirect = build_stderr_tee_redirect(f'"$MNGR_AGENT_STATE_DIR/{STDERR_LOG_NAME}"')
        return CommandString(
            f"{background_cmd} {env_exports}"
            f" && {_LAUNCH_MARKER_CLEAR}{managed_settings_ensure}"
            f" && {{ {{ {resume_cmd} ; }} || {{ {resume_uuid_cmd} ; }} || {{ {create_cmd} ; }} ; }}"
            f" {stderr_redirect}"
        )

    def on_before_provisioning(
        self,
        host: OnlineHostInterface,
        options: CreateAgentOptions,
        mngr_ctx: MngrContext,
    ) -> None:
        """Validate preconditions before provisioning (read-only).

        This method performs read-only validation only. No writes to
        disk or interactive prompts -- actual setup happens in provision().

        For non-interactive local runs: validates that all known Claude
        startup dialogs are dismissed so we fail early with a clear message.
        Interactive and auto-approve runs skip these checks because
        provision() will handle them.

        The dialog-dismissal validation runs for any local agent (both config
        modes), since provision() dismisses dialogs in the user's global config in
        either mode. Remote agents have no local user config to validate against,
        so ``host.is_local`` gates the check.

        Also surfaces the ``use_env_config_dir`` deprecation: warns once if the
        old key is set, and raises early if it contradicts ``isolate_local_config_dir``.
        In shared mode it additionally rejects a user-supplied ``--settings`` that
        would collide with mngr's own managed ``--settings``.
        """
        config = self.agent_config

        if config.use_env_config_dir is not None:
            logger.warning(
                "The claude `use_env_config_dir` config option is deprecated; set `isolate_local_config_dir` "
                "(its inverse) instead. use_env_config_dir={} is being treated as isolate_local_config_dir={}.",
                config.use_env_config_dir,
                not config.use_env_config_dir,
            )
        # Resolve once here so a contradictory use_env_config_dir / isolate_local_config_dir
        # pairing fails early with a clear message (the call raises on conflict).
        config.resolve_isolate_local_config_dir()

        # In shared mode (local + not isolated) mngr injects its own `--settings` (the managed
        # hooks file), which would collide with a user-supplied `--settings` (Claude is last-wins).
        # mngr can't reliably merge them -- a `--settings` value may be inline JSON, not a file --
        # so fail fast and point at the supported alternatives. Remote agents are always isolated,
        # so this never applies to them.
        launch_command = options.command if options.command is not None else config.command
        if not self._is_isolated_config_dir() and _is_user_settings_flag_passed(
            str(launch_command) if launch_command is not None else "", config.cli_args, options.agent_args
        ):
            raise UserInputError(
                "Sharing the Claude config dir (isolate_local_config_dir=False) passes mngr's own "
                "`--settings` to claude (to load its hooks), which collides with the `--settings` you "
                "supplied via the command, cli_args or agent_args. Put those settings in the agent type's "
                "`settings_overrides`, or set isolate_local_config_dir=True so mngr provisions a per-agent "
                "config dir and claude layers your `--settings` natively."
            )

        # Validate dialogs for non-interactive local runs so we fail early with
        # a clear message. Skip when auto_dismiss_dialogs_at_startup is True (provision()
        # auto-dismisses) and for remote hosts (no local user config to validate).
        # Both config modes are validated -- provision() dismisses against the
        # user's global config in either mode.
        if (
            host.is_local
            and not mngr_ctx.is_interactive
            and not mngr_ctx.is_auto_approve
            and not config.auto_dismiss_dialogs_at_startup
        ):
            transfer_mode = options.transfer_mode
            if transfer_mode in (TransferMode.GIT_WORKTREE, TransferMode.GIT_MIRROR):
                source_path = self._find_git_source_path(mngr_ctx.concurrency_group)
                trust_path = source_path if source_path is not None else self.work_dir
            else:
                trust_path = self.work_dir
            check_claude_dialogs_dismissed(self._dialog_dismissal_config_path(), trust_path)
        if not config.check_installation:
            logger.debug("Skipped claude installation check (check_installation=False)")
            return

        if not _has_api_credentials_available(host, options, config, mngr_ctx.concurrency_group):
            logger.warning(
                "No API credentials detected for Claude Code. The agent may fail to start.\n"
                "Provide credentials via one of:\n"
                "  - Set ANTHROPIC_API_KEY environment variable (use --pass-env ANTHROPIC_API_KEY)\n"
                "  - Run 'claude login' to create ~/.claude/.credentials.json"
            )

    def _dismiss_start_dialogs(
        self, host: OnlineHostInterface, options: CreateAgentOptions, mngr_ctx: MngrContext
    ) -> None:
        """Dismiss blocking Claude startup dialogs before the agent starts so they don't
        intercept tmux input. Acts on local hosts in either config mode (isolated
        writes to the user's global config that the per-agent dir inherits; shared
        writes to the global config claude reads directly). Remote hosts have no
        local user config to dismiss against, so they are skipped.
        ``auto_dismiss_dialogs_at_startup`` silently approves, otherwise routes through
        ``interactively_dismiss_claude_dialogs`` (prompt/validate per mode).
        """
        config = self.agent_config
        if not host.is_local:
            return
        # Determine the source path for trust extension.
        source_path: Path | None = None
        if options.transfer_mode in (TransferMode.GIT_WORKTREE, TransferMode.GIT_MIRROR):
            source_path = self._find_git_source_path(mngr_ctx.concurrency_group)
        if config.auto_dismiss_dialogs_at_startup:
            # Auto-approve all dialogs for agents that opt into dismissal.
            auto_dismiss_claude_dialogs(self._dialog_dismissal_config_path(), self.work_dir)
        else:
            # source_path=None (clone/no-git) means trust is prompted for work_dir.
            self.interactively_dismiss_claude_dialogs(source_path, mngr_ctx)

    def interactively_dismiss_claude_dialogs(self, source_path: Path | None, mngr_ctx: MngrContext) -> None:
        """Ensure all known Claude startup dialogs are dismissed in the global config.

        All dialogs that could intercept tmux input must be dismissed before
        starting an agent, otherwise mngr message will break. Writes to the
        user's global config to record intent. In isolated mode the per-agent
        config dir inherits these settings; in shared mode the agent's claude
        reads the global config directly (see ``_dialog_dismissal_config_path``).

        For auto-approve mode, silently dismisses all dialogs. For interactive
        mode, prompts the user for each undismissed dialog. For non-interactive
        mode, raises the appropriate error.

        source_path is the trusted source directory (for git-worktree/git-mirror modes).
        When None (rsync/none mode), trust is prompted for work_dir instead.
        """
        global_config_path = self._dialog_dismissal_config_path()
        trust_path = source_path if source_path is not None else self.work_dir

        if mngr_ctx.is_auto_approve:
            auto_dismiss_claude_dialogs(global_config_path, trust_path)
            return

        if not is_source_directory_trusted(global_config_path, trust_path):
            if not mngr_ctx.is_interactive or not _prompt_user_for_trust(trust_path):
                raise ClaudeDirectoryNotTrustedError(str(trust_path))
            add_claude_trust_for_path(global_config_path, trust_path)

        if not is_effort_callout_dismissed(global_config_path):
            if not mngr_ctx.is_interactive or not _prompt_user_for_effort_callout_dismissal():
                raise ClaudeEffortCalloutNotDismissedError()
            dismiss_effort_callout(global_config_path)

        if not is_onboarding_completed(global_config_path):
            if not mngr_ctx.is_interactive or not _prompt_user_for_onboarding_completion():
                raise ClaudeOnboardingNotCompletedError()
            complete_onboarding(global_config_path)

        # Note: bypassPermissionsModeAccepted is NOT checked here because Claude Code
        # periodically resets it to null in ~/.claude.json, causing repeated prompts.
        # The bypass-permissions warning is reliably suppressed by
        # skipDangerousModePermissionPrompt in settings.json instead.

    def on_after_provisioning(
        self,
        host: OnlineHostInterface,
        options: CreateAgentOptions,
        mngr_ctx: MngrContext,
    ) -> None:
        """Adopt a session after provisioning so the agent's claude resumes existing context."""
        self.adopt_session(host, options, mngr_ctx)

    def adopt_session(
        self,
        host: OnlineHostInterface,
        options: CreateAgentOptions,
        mngr_ctx: MngrContext,
    ) -> None:
        """Adopt a session so the agent's claude resumes existing context.

        Delegates to :func:`~imbue.mngr.api.preservation.adopt_sessions`, which copies
        every ``--adopt`` session (``copy_explicit``) and the ``--from`` clone
        (``copy_clone``) into this agent, then resumes one (``resume``): the clone when
        ``--from`` is given, otherwise the last ``--adopt`` value. The rest are left
        available in the new agent's session switcher. With neither option set nothing
        is adopted (fresh start). Claude can only resume a single session at a time.

        Each ``copy_explicit`` call copies one named session's source project dir into the
        destination's encoded project dir, deduplicating by source project dir name across
        calls (multiple named sessions may share one project dir).

        Destination resolution depends on ``isolate_local_config_dir``:
        - Default (``True``): copies into the per-agent config dir at
          ``$MNGR_AGENT_STATE_DIR/plugin/claude/anthropic/projects/<encoded>/``.
        - Shared (``False``): copies into the user's shared
          ``$CLAUDE_CONFIG_DIR/projects/<encoded-work_dir>/``. Per spec decision
          4c this is the only sanctioned mngr write to the user's config dir
          in shared mode, and it only adds new project subdirs -- it never
          modifies existing user files.
        """
        # Shared across copy_explicit calls so a project dir holding several named
        # sessions is copied only once.
        copied_project_dirs: set[str] = set()

        adopt_sessions(
            options.adopt_session,
            options.source_agent_state_location,
            copy_explicit=lambda arg: self._copy_explicit_session(host, arg, copied_project_dirs),
            copy_clone=lambda location: self._adopt_cloned_session(host, location),
            resume=lambda session_id: self._finalize_adopted_session(
                host, self._dest_adopted_project_dir(), session_id
            ),
        )

    def _copy_explicit_session(self, host: OnlineHostInterface, arg: str, copied_project_dirs: set[str]) -> str:
        """Resolve one explicit ``--adopt`` value and copy its project dir into this agent.

        ``copied_project_dirs`` is shared across calls so a project dir holding several
        named sessions is copied only once. Returns the resolved session id; the
        orchestrator decides which session is resumed.
        """
        session_id, source_project_dir = _resolve_adopt_session(arg, self.mngr_ctx)
        if source_project_dir.name not in copied_project_dirs:
            with log_span("Adopting session {}", session_id):
                host.copy_directory(host, source_project_dir, self._dest_adopted_project_dir())
            copied_project_dirs.add(source_project_dir.name)
        return session_id

    def _dest_adopted_project_dir(self) -> Path:
        """Return the encoded project dir adopted sessions are placed under.

        Claude Code organizes sessions by encoded working directory path, so adopted
        sessions live under the project dir matching this agent's work_dir; see
        ``_resolve_work_dir_on_host`` for why we resolve through symlinks.
        """
        dest_project_name = encode_claude_project_dir_name(self._resolve_work_dir_on_host())
        return self.get_claude_config_dir() / "projects" / dest_project_name

    def _finalize_adopted_session(
        self,
        host: OnlineHostInterface,
        adopted_project_dir: Path,
        adopted_session_id: str,
    ) -> None:
        """Drop the stale ``sessions-index.json`` (claude rebuilds it; the
        rsynced one points at source paths and blocks lookup of the
        adopted session) and write ``claude_session_id`` so the startup
        ``claude --resume "$MAIN_CLAUDE_SESSION_ID"`` targets it.
        """
        stale_index = adopted_project_dir / "sessions-index.json"
        host.execute_idempotent_command(f"rm -f {shlex.quote(str(stale_index))}", timeout_seconds=5.0)
        host.write_text_file(self._get_agent_dir() / "claude_session_id", adopted_session_id)

    def _adopt_cloned_session(self, host: OnlineHostInterface, source_location: HostLocation) -> str | None:
        """Rewire the rsynced plugin/ so ``claude --resume`` finds the source's session.

        After ``_transfer_source_plugin_data`` rsyncs the source's
        ``plugin/``, the JSONL is filed under the *source* agent's
        encoded work_dir; claude on the destination searches under
        ``projects/<dest-encoded-work-dir>/`` so it can't see it.

        This method discovers the source's active session source-side
        (``ls -t``, so we can bail without a second destination round-trip
        if there's nothing to adopt), carries ``claude_session_id_history``
        forward, renames the project subdir to the destination's encoded
        work_dir, and returns the discovered session id (the caller resumes it).

        A ``--from`` clone is a workspace clone; carrying the source's session
        forward is a bonus, so a source with no resumable session JSONL warns and
        returns ``None`` (the caller then resumes the last ``--adopt`` instead, or
        starts fresh).

        Session id comes from the JSONL filename, not the source's
        ``claude_session_id`` file: ``claude -p`` ignores ``--session-id``
        and auto-generates its own, so the file (defaulted to the agent
        UUID by the SessionStart hook) disagrees with the JSONL on disk.
        """
        source_host = source_location.host
        source_state_dir = source_location.path

        # Carry the source's claude_session_id_history forward so the
        # destination's history reflects the prior run.
        source_history_path = source_state_dir / "claude_session_id_history"
        if source_host.path_exists(source_history_path):
            host.write_text_file(
                self._get_agent_dir() / "claude_session_id_history",
                source_host.read_text_file(source_history_path),
            )

        # Layout: plugin/claude/anthropic/projects/<encoded-work-dir>/<sid>.jsonl.
        # The shallow ``*/*.jsonl`` glob excludes nested subagent transcripts
        # at ``<sid>/subagents/agent-X.jsonl``.
        source_projects_dir = source_state_dir / _AGENT_CLAUDE_PROJECTS_RELPATH
        latest_on_source = source_host.execute_idempotent_command(
            f"ls -t {shlex.quote(str(source_projects_dir))}/*/*.jsonl 2>/dev/null | head -n1",
            timeout_seconds=5.0,
        )
        if not (latest_on_source.success and latest_on_source.stdout.strip()):
            # A ``--from`` clone is a workspace clone; carrying the source's session
            # forward is a bonus, so nothing to resume (no session, or the ``ls``
            # failed) is not fatal -- warn and let the caller fall back.
            logger.warning(
                "Clone adopt: no session JSONL found at source {} (ls success={}, stderr={!r}); "
                "not resuming the clone's conversation.",
                source_projects_dir,
                latest_on_source.success,
                latest_on_source.stderr.strip(),
            )
            return None
        latest_path = Path(latest_on_source.stdout.strip())
        source_project_name = latest_path.parent.name
        adopted_session_id = latest_path.stem

        # Rekey the source-encoded project subdir onto the destination's encoded
        # work_dir. The target dir may already exist (e.g. an explicit ``--adopt``
        # session was copied into it first), so merge the source subdir's *files*
        # into the target rather than moving the whole dir. Refuse only on a
        # per-file collision (same filename in both): that means real data would
        # be lost, while distinct session JSONLs coexist cleanly in one project dir.
        dest_projects_dir = self._get_agent_dir() / _AGENT_CLAUDE_PROJECTS_RELPATH
        dest_project_name = encode_claude_project_dir_name(self._resolve_work_dir_on_host())
        if source_project_name != dest_project_name:
            source_subdir = dest_projects_dir / source_project_name
            target_dir = dest_projects_dir / dest_project_name
            self._merge_project_subdir(host, source_subdir, target_dir)

        return adopted_session_id

    def _merge_project_subdir(self, host: OnlineHostInterface, source_subdir: Path, target_dir: Path) -> None:
        """Non-destructively merge ``source_subdir``'s files into ``target_dir``.

        Moves each entry from the source subdir into the (possibly pre-existing)
        target dir, then removes the now-empty source subdir. Raises
        :class:`AgentStartError` on a per-file collision (same filename in both),
        which would otherwise silently lose data.
        """
        entry_names = [Path(entry.path).name for entry in host.list_directory(source_subdir)]
        collisions = sorted(name for name in entry_names if host.path_exists(target_dir / name))
        if collisions:
            raise AgentStartError(
                str(self.name),
                f"Refusing to merge cloned project subdir {source_subdir} into {target_dir}: "
                f"file(s) {collisions} already exist in the target, so the cloned agent "
                "cannot resume the source's session without overwriting existing data.",
            )
        # Move each entry by name (portable across BSD/GNU mv -- no -t/-n flags),
        # then drop the now-empty source subdir.
        move_steps = [f"mkdir -p {shlex.quote(str(target_dir))}"]
        for name in entry_names:
            move_steps.append(f"mv {shlex.quote(str(source_subdir / name))} {shlex.quote(str(target_dir / name))}")
        move_steps.append(f"rmdir {shlex.quote(str(source_subdir))}")
        merge_result = host.execute_idempotent_command(" && ".join(move_steps), timeout_seconds=10.0)
        if not merge_result.success:
            raise AgentStartError(
                str(self.name),
                f"Failed to merge cloned project subdir {source_subdir} into {target_dir}: "
                f"{merge_result.stderr.strip()}",
            )


def _claude_preserved_items(is_shared_config: bool) -> list[PreservedItem]:
    """Return the files to preserve from a Claude agent's state directory.

    Paths are relative to the agent state directory and are identical for the
    online and offline preservation paths:

    - ``plugin/claude/anthropic/projects`` -- the per-agent Claude config dir's
      session JSONLs. Skipped in shared (``isolate_local_config_dir=False``) mode, where projects
      live in the user's persistent ``$CLAUDE_CONFIG_DIR`` (not under the agent
      state dir, and shared across all of the user's projects); they survive
      destruction already and must not be duplicated per-agent.
    - ``logs/claude_transcript`` -- the raw, agent-native transcript.
    - ``events/claude/common_transcript`` -- the common (agent-agnostic) transcript.
    - ``claude_session_id_history`` -- the session-id history file.
    """
    items: list[PreservedItem] = []
    if not is_shared_config:
        items.append(PreservedItem(rel_path=_AGENT_CLAUDE_PROJECTS_RELPATH.as_posix(), kind=FileType.DIRECTORY))
    items.append(PreservedItem(rel_path="logs/claude_transcript", kind=FileType.DIRECTORY))
    items.append(PreservedItem(rel_path="events/claude/common_transcript", kind=FileType.DIRECTORY))
    items.append(PreservedItem(rel_path="claude_session_id_history", kind=FileType.FILE))
    return items


def _should_preserve_sessions(ref: DiscoveredAgent) -> bool:
    """Check whether an agent's config has preserve_sessions_on_destroy enabled.

    Reads from certified_data (the raw data.json) so it works for offline
    hosts without needing to resolve the full agent type.
    """
    agent_config = ref.certified_data.get("agent_config", {})
    return bool(agent_config.get("preserve_sessions_on_destroy"))


def _claude_items_to_preserve_for_discovered_agent(ref: DiscoveredAgent) -> list[PreservedItem] | None:
    """Return the items to preserve for a discovered (offline) Claude agent, or None to skip it."""
    if not _should_preserve_sessions(ref):
        return None
    agent_config = ref.certified_data.get("agent_config", {})
    # Mirror ClaudeAgentConfig.resolve_isolate_local_config_dir on the raw record:
    # the deprecated ``use_env_config_dir`` (when set) is the inverse of
    # ``isolate_local_config_dir`` and takes precedence; otherwise fall back to
    # ``isolate_local_config_dir`` (default True -> isolated). An agent record
    # that set neither key -- or one created before either existed -- is treated
    # as isolated, so its per-agent ``projects/`` is preserved.
    legacy_use_env = agent_config.get("use_env_config_dir")
    if legacy_use_env is not None:
        is_shared_config = bool(legacy_use_env)
    else:
        is_shared_config = not agent_config.get("isolate_local_config_dir", True)
    return _claude_preserved_items(is_shared_config=is_shared_config)


def _generate_claude_home_settings() -> dict[str, Any]:
    """default contents for ~/.claude/settings.json"""
    return {"skipDangerousModePermissionPrompt": True}


def _generate_claude_json(
    version: str | None, current_time: datetime | None = None, disable_auto_update: bool = True
) -> dict[str, Any]:
    """default contents for .claude.json

    ``disable_auto_update`` sets the ``autoUpdates`` flag: the authoritative lever
    is the ``DISABLE_AUTOUPDATER`` env var (set in ``modify_env_vars``), but the
    generated default mirrors the resolved update policy so a fresh config is
    internally consistent.
    """
    if version is None:
        version = "2.1.50"
    if current_time is None:
        current_time = datetime.now(timezone.utc)
        current_time_str = current_time.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        current_time_millis = int(current_time.timestamp() * 1000)
        cache_time_millis = current_time_millis + 50 + random.random() * 1000
        change_log_time_millis = cache_time_millis + 500 + random.random() * 5000
    else:
        current_time_str = current_time.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        cache_time_millis = int(current_time.timestamp() * 1000) + 50
        change_log_time_millis = cache_time_millis + 500
    return {
        "numStartups": 1,
        "installMethod": "native",
        "autoUpdates": not disable_auto_update,
        "firstStartTime": current_time_str,
        "opusProMigrationComplete": True,
        "sonnet1m45MigrationComplete": True,
        "clientDataCache": {"data": None, "timestamp": cache_time_millis},
        "cachedChromeExtensionInstalled": False,
        "changelogLastFetched": change_log_time_millis,
        "hasCompletedOnboarding": True,
        "lastOnboardingVersion": version,
        "lastReleaseNotesSeen": version,
        "effortCalloutDismissed": True,
        "bypassPermissionsModeAccepted": True,
        "officialMarketplaceAutoInstallAttempted": True,
        "officialMarketplaceAutoInstalled": True,
        "autoUpdatesProtectedForNative": True,
        "hasAcknowledgedCostThreshold": True,
    }


@hookimpl
def register_agent_type() -> tuple[str, type[AgentInterface] | None, type[AgentTypeConfig]]:
    """Register the claude agent type."""
    return ("claude", ClaudeAgent, ClaudeAgentConfig)


def _waiting_reason(agent: AgentInterface, host: OnlineHostInterface) -> WaitingReason | None:
    """Return why the agent is waiting based on marker files, or None.

    Reads ``active`` directly rather than calling get_lifecycle_state() (which runs
    tmux/ps SSH commands), and takes the block through the agent -- the same call the
    lifecycle makes -- so the reason and the state cannot disagree about one agent. The
    block is only consulted while ``active`` is present, since the classifier ignores it
    outside a turn.

    Field generators run for every listed agent whatever its type, so an agent of
    another type gets no field rather than a verdict read off markers it never writes.
    """
    if not isinstance(agent, ClaudeAgent):
        return None
    agent_dir = get_agent_state_dir_path(host.host_dir, agent.id)
    is_active = host.path_exists(agent_dir / "active")
    return classify_waiting_reason(is_active, is_active and agent.is_blocked_on_dialog())


@hookimpl
def agent_field_generators() -> tuple[str, dict[str, Callable[[AgentInterface, OnlineHostInterface], Any]]] | None:
    """Expose Claude-specific agent fields for listing."""
    return ("claude", {"waiting_reason": _waiting_reason})


@hookimpl
def on_before_host_destroy(host: HostInterface, mngr_ctx: MngrContext) -> None:
    """Preserve Claude session files from the host's volume before it is destroyed.

    When a host goes offline and is destroyed without calling agent.on_destroy(),
    session data still lives on the host's persisted volume. The shared
    :func:`preserve_host_agents_on_destroy` reads the declared files straight off
    that volume (when the host surfaces one) for each Claude agent that opted in.
    """
    preserve_host_agents_on_destroy(
        host, mngr_ctx, AgentTypeName("claude"), _claude_items_to_preserve_for_discovered_agent
    )


@hookimpl
def on_before_create(args: OnBeforeCreateArgs, mngr_ctx: MngrContext) -> OnBeforeCreateArgs | None:
    """Fail-fast pre-resolution of claude ``--adopt`` session ids (see ``run_adopt_session_preflight``)."""
    run_adopt_session_preflight(
        args.agent_options.agent_type,
        args.agent_options.adopt_session,
        mngr_ctx,
        ClaudeAgent,
        lambda session_arg: _resolve_adopt_session(session_arg, mngr_ctx),
    )
    return None


@hookimpl
def get_files_for_deploy(
    mngr_ctx: MngrContext,
    include_user_settings: bool,
    include_project_settings: bool,
    repo_root: Path,
) -> dict[Path, Path | str]:
    """Register claude-specific files for scheduled deployments.

    Files use ~/.claude/ prefix paths and are staged to $HOME/.claude/ in
    the deploy image. At runtime, mngr create triggers provisioning which
    copies these into the per-agent config directory (CLAUDE_CONFIG_DIR).

    Always includes settings.json and .claude.json (using generated defaults
    when local files are unavailable or user settings are excluded).
    When include_user_settings is True, also includes keybindings.json,
    skills/, agents/, commands/, plugins/, and credentials.
    """
    files: dict[Path, Path | str] = {}

    local_claude_dir = get_user_claude_config_dir()
    deploy_ctx = ProvisioningContext(is_unattended=True, copy_project_config_from=None)
    deploy_config = ClaudeAgentConfig()

    # settings.json always ships (generated, not a direct copy). There is no agent
    # instance here, so the unattended gate reads the config field directly -- the
    # field-based equivalent of Claude's is_unattended_enabled().
    files[Path("~/.claude/settings.json")] = _build_settings_json(
        local_claude_dir,
        deploy_config,
        deploy_ctx,
        sync_local=include_user_settings,
        is_unattended=deploy_config.auto_allow_permissions,
        allow_narrowing=mngr_ctx.config.allow_settings_key_assignment_narrowing,
    )

    # Always ship .claude.json to $HOME/.claude/ in the deploy image.
    # we set the time to a constant for better caching:
    FIXED_TIME = datetime(2026, 2, 23, 3, 4, 7, tzinfo=timezone.utc)
    claude_json_data = _build_claude_json(
        work_dir=repo_root,
        config=deploy_config,
        ctx=deploy_ctx,
        sync_local=False,
        version=None,
        current_time=FIXED_TIME,
    )
    # also inject our API key here, since deployed versions need it
    approve_api_key_for_claude(claude_json_data)
    files[Path("~/.claude.json")] = json.dumps(claude_json_data, indent=2) + "\n"

    if include_user_settings:
        # Collect individual sync files (e.g. keybindings.json)
        for file_name in _CLAUDE_HOME_SYNC_FILES:
            file_path = local_claude_dir / file_name
            if file_path.exists():
                files[Path("~/.claude") / file_name] = file_path

        # Collect directory contents (skills, agents, commands, plugins)
        for dir_name in _CLAUDE_HOME_SYNC_DIRS:
            dir_path = local_claude_dir / dir_name
            if not dir_path.exists():
                continue
            for file_path in dir_path.rglob("*"):
                if not file_path.is_file():
                    continue
                relative_path = file_path.relative_to(local_claude_dir)
                # Rewrite installPath values at build time to use the sentinel prefix,
                # so the runtime fixup can rewrite them to the actual config_dir
                # without needing to know the build machine's home directory
                if relative_path == _INSTALLED_PLUGINS_RELATIVE_PATH:
                    content = _rewrite_installed_plugins_paths(
                        file_path.read_text(), local_claude_dir, Path(_INSTALLED_PLUGINS_SENTINEL_PREFIX)
                    )
                    files[Path("~/.claude") / relative_path] = content
                elif relative_path == _KNOWN_MARKETPLACES_RELATIVE_PATH:
                    content = _rewrite_known_marketplaces_paths(
                        file_path.read_text(), local_claude_dir, Path(_INSTALLED_PLUGINS_SENTINEL_PREFIX)
                    )
                    files[Path("~/.claude") / relative_path] = content
                else:
                    files[Path("~/.claude") / relative_path] = file_path

        # ~/.claude/.credentials.json (OAuth tokens)
        credentials = local_claude_dir / ".credentials.json"
        if credentials.exists():
            files[Path("~/.claude/.credentials.json")] = credentials

    if include_project_settings:
        # Include unversioned project-specific claude settings (e.g.
        # .claude/settings.local.json) from the repo root directory.
        # These are typically gitignored and contain project-specific config.
        project_claude_dir = repo_root / ".claude"
        if project_claude_dir.is_dir():
            for file_path in project_claude_dir.rglob("*.local.*"):
                if file_path.is_file():
                    relative_path = file_path.relative_to(repo_root)
                    files[Path(str(relative_path))] = file_path

    return files


@hookimpl
def modify_env_vars_for_deploy(
    mngr_ctx: MngrContext,
    env_vars: dict[str, str],
) -> None:
    if "ANTHROPIC_API_KEY" not in env_vars:
        deploy_ctx = ProvisioningContext(is_unattended=True, copy_project_config_from=None)
        user_claude_json_data = _build_claude_json(
            work_dir=Path("."), config=ClaudeAgentConfig(), ctx=deploy_ctx, sync_local=True, version=None
        )
        token = user_claude_json_data.get("primaryApiKey", "") or os.environ.get("ANTHROPIC_API_KEY", "")
        if not token:
            raise UserInputError(
                "ANTHROPIC_API_KEY environment variable is not set and no API key found in ~/.claude.json. "
                "You must provide credentials to authenticate with Claude Code in order for the deployment to work."
            )
        env_vars["ANTHROPIC_API_KEY"] = token
    env_vars["IS_SANDBOX"] = "1"


def approve_api_key_for_claude(
    data: dict[str, Any],
    host: OnlineHostInterface | None = None,
    options: CreateAgentOptions | None = None,
) -> None:
    """Approve every reachable ANTHROPIC_API_KEY so claude doesn't block on the custom-key dialog.

    Claude challenges any ``ANTHROPIC_API_KEY`` it sees in env that doesn't match either
    ``primaryApiKey`` in its config or an entry in ``customApiKeyResponses.approved``. The
    challenge is interactive (TUI prompt), which deadlocks ``mngr``'s ``wait_for_ready_signal``.

    Sources we consult, in priority order, mirroring ``_has_api_credentials_available``:

    - ``os.environ.get("ANTHROPIC_API_KEY")`` -- the running mngr process (e.g. ``mngr_imbue_cloud``
      injects the LiteLLM key here via ``subprocess_env`` before calling ``mngr create``).
    - ``options.environment.env_vars`` -- explicit ``--env`` / ``--pass-env`` from the CLI.
    - ``host.get_env_var("ANTHROPIC_API_KEY")`` -- the *target host's* env file, populated by
      ``_write_host_env_vars`` from ``--host-env``, ``--pass-host-env``, and ``--host-env-file``.
      The last one is critical: a caller may pass a project ``.env`` via ``--host-env-file`` with
      its ``ANTHROPIC_API_KEY`` only ever living there, never in ``os.environ``, so consulting the
      host env is the only way to approve keys arriving through that path.
    - ``primaryApiKey`` in the user's ``~/.claude.json``.

    ``host`` and ``options`` default to ``None`` because :func:`approve_api_key_for_claude` is
    also called from the deploy-image path (``_collect_files_for_deploy``) where there is no
    host yet and the only credential source is ``os.environ`` / the user's claude config.
    """
    keys_to_approve: list[str] = []

    env_key = os.environ.get("ANTHROPIC_API_KEY", "")
    if env_key:
        keys_to_approve.append(env_key)

    if options is not None:
        for env_var in options.environment.env_vars:
            if env_var.key == "ANTHROPIC_API_KEY" and env_var.value:
                keys_to_approve.append(env_var.value)

    if host is not None:
        host_key = host.get_env_var("ANTHROPIC_API_KEY") or ""
        if host_key:
            keys_to_approve.append(host_key)

    user_config = read_claude_config(find_user_config_in_isolated_mode())
    conf_key = user_config.get("primaryApiKey", "")
    if conf_key:
        keys_to_approve.append(conf_key)

    if not keys_to_approve:
        return

    approved_section = data.setdefault("customApiKeyResponses", {})
    approved_list = list(approved_section.get("approved", []))
    for key in keys_to_approve:
        suffix = key[-20:]
        if suffix not in approved_list:
            approved_list.append(suffix)
    approved_section["approved"] = approved_list
    approved_section["rejected"] = []
