"""``mngr_codex`` plugin -- registers the ``codex`` agent type for the OpenAI Codex CLI.

The Codex CLI (the Rust ``codex`` binary) has a hook system
(``UserPromptSubmit``/``Stop``/``SubagentStop``/...), a first-class config-dir
override env var, file-based auth, resume-by-id, and an append-as-you-go session
JSONL.

Isolation: codex resolves its whole config/auth/session/hook tree from ``CODEX_HOME``
(default ``~/.codex``). Pointing each agent at its own ``CODEX_HOME`` under the
agent state dir -- injected only on the codex process via ``env CODEX_HOME=...``
-- isolates the agent's config/permissions/transcripts while leaving the user's
real ``$HOME`` untouched. codex accepts the dotted ``~/.mngr/...`` cwd, so there
is no workspace symlink either.

The per-agent ``CODEX_HOME`` tree (mngr-owned files rewritten each provision;
see :mod:`imbue.mngr_codex.codex_config`)::

    config.toml              # model, sandbox, approval, credential-store pin, [notice], trust
    hooks.json               # the session-pointer recorder and turn hooks (guards live in the repo's .codex/hooks.json)
    auth.json -> ~/.codex/auth.json   # symlink: shared login, write-through refresh
    .personality_migration   # empty NUX-skip marker
    sessions/.../rollout-*.jsonl      # codex-owned transcripts

Auth: codex writes ``auth.json`` in place (verified against source: ``O_TRUNC``,
no atomic rename) and its refresh path reloads-before-refreshing, so a per-agent
``auth.json`` *symlink* to the shared ``~/.codex/auth.json`` lets one login
authenticate every agent and propagates refreshes. ``cli_auth_credentials_store
= "file"`` is pinned in config.toml so codex never falls back to a keyring store
keyed by the (per-agent) ``CODEX_HOME`` path, which would defeat sharing.

Lifecycle: codex's hooks keep the ``active`` turn marker and the
``permissions_waiting`` dialog marker (``codex_turn_hook.sh``), which mngr's shared
state probe reads on any host; the transcript streamer also opens and closes the turn
marker from the rollout's task records, and the background supervisor clears both at launch.
``record_background_tasks.py`` rewrites the ``background_tasks/task-*`` records from what the
daemon lists, run by the root turn's ``Stop`` and ``Interrupt`` hook and by the supervisor on each
pass; the supervisor clears them at launch.
``record_session_pointers.sh`` records the rollout session id + transcript path and
removes ``turn_end`` at ``UserPromptSubmit``; see :func:`codex_config.build_codex_hooks_config`.

Readiness: a successful ``initialize`` handshake with the ``codex app-server``
daemon over its unix socket -- an unambiguous programmatic signal, unlike the
lazy ``SessionStart`` hook (openai/codex issue #15269) the old glyph poll had to
work around. See ``wait_for_ready_signal`` / ``_probe_app_server_ready``.

Hook trust: codex runs a command hook only once it is trusted, and a resumed TUI
first stops on a review of every hook that is new or changed since it was trusted.
Before the TUI starts, each launch runs ``record_background_tasks.py --trust-hooks``,
which makes the two app-server calls the review's "Trust all and continue" makes
(``hooks/list``, then a ``config/batchWrite`` of ``hooks.state``), so the review never
shows. Because trusting the workspace also lets codex load any repo-local
``.codex/hooks.json``, that trust, like ``--dangerously-bypass-hook-trust``, is
consent-gated together with workspace trust (see ``_ensure_source_repo_trusted``) --
mngr never runs an agent on untrusted code, or bypasses codex's hook review, without
the user's say-so.

Resume: ``mngr stop``/``start`` resumes the prior conversation over the daemon
(the client's ``thread/resume`` on the persisted app-server thread id; codex's
rollout JSONL survives the hard kill ``mngr stop`` performs). The
``UserPromptSubmit`` hook (``record_session_pointers.sh``) records the root
rollout ``session_id`` for the adopt/preserve machinery and the rollout
``transcript_path`` for transcript scoping.
"""

from __future__ import annotations

import importlib.metadata
import importlib.resources
import json
import os
import re
import shlex
import time
from collections.abc import Mapping
from collections.abc import Sequence
from datetime import datetime
from enum import auto
from pathlib import Path
from typing import Annotated
from typing import Any
from typing import Callable
from typing import ClassVar
from typing import Final
from uuid import uuid4

import click
from loguru import logger
from pydantic import Field
from websockets.exceptions import WebSocketException

from imbue.imbue_common.enums import UpperCaseStrEnum
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.logging import log_span
from imbue.imbue_common.pure import pure
from imbue.mngr import hookimpl
from imbue.mngr.agents.base_agent import BaseAgent
from imbue.mngr.agents.common_transcript import provision_scripts_to_commands_dir
from imbue.mngr.agents.installation import VersionMismatchPolicy
from imbue.mngr.agents.installation import ensure_cli_installed
from imbue.mngr.agents.installation import verify_pinned_cli_version
from imbue.mngr.agents.output_styles import read_output_style_files
from imbue.mngr.agents.output_styles import resolve_output_style
from imbue.mngr.agents.upgrade import AGENT_DATA_RELATIVE_PATH
from imbue.mngr.agents.upgrade import build_command_script_files
from imbue.mngr.agents.upgrade import build_shared_shell_lib_files
from imbue.mngr.agents.upgrade import is_hooks_value_well_formed
from imbue.mngr.agents.upgrade import parse_json_object_input
from imbue.mngr.agents.upgrade import read_stored_launch_command
from imbue.mngr.api.activity_events import record_agent_started
from imbue.mngr.api.preservation import PreservedItem
from imbue.mngr.api.preservation import adopt_sessions
from imbue.mngr.api.preservation import build_transcript_preserved_items
from imbue.mngr.api.preservation import dedupe_by_resolved_path
from imbue.mngr.api.preservation import flag_gated_items
from imbue.mngr.api.preservation import iter_agent_session_paths
from imbue.mngr.api.preservation import preserve_agent_state
from imbue.mngr.api.preservation import preserve_host_agents_on_destroy
from imbue.mngr.api.preservation import require_unique_match
from imbue.mngr.api.preservation import run_adopt_session_preflight
from imbue.mngr.api.preservation import transfer_cloned_agent_session_store
from imbue.mngr.config.data_types import AgentTypeConfig
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.config.field_markers import SettingsPatchField
from imbue.mngr.errors import AgentStartError
from imbue.mngr.errors import InvalidUpgradeInputError
from imbue.mngr.errors import MessageDeliveredButBlockedError
from imbue.mngr.errors import PluginMngrError
from imbue.mngr.errors import SendMessageError
from imbue.mngr.errors import UserInputError
from imbue.mngr.hosts.common import classify_waiting_reason
from imbue.mngr.hosts.common import find_first_pane_info
from imbue.mngr.hosts.common import symlink_on_host
from imbue.mngr.hosts.tmux import PANE_SESSION_ID_SHELL_EXPRESSION
from imbue.mngr.hosts.tmux import PANE_SESSION_NAME_SHELL_EXPRESSION
from imbue.mngr.hosts.tmux import upgrade_literal_session_name_argument
from imbue.mngr.interfaces.agent import AgentInterface
from imbue.mngr.interfaces.agent import CliBackedAgentMixin
from imbue.mngr.interfaces.agent import HasAutoInstallMixin
from imbue.mngr.interfaces.agent import HasCommonTranscriptMixin
from imbue.mngr.interfaces.agent import HasCompactionMixin
from imbue.mngr.interfaces.agent import HasPermissionPolicyMixin
from imbue.mngr.interfaces.agent import HasSessionAdoptionMixin
from imbue.mngr.interfaces.agent import HasSessionPreservationMixin
from imbue.mngr.interfaces.agent import HasUnattendedModeMixin
from imbue.mngr.interfaces.agent import HasVersionManagementMixin
from imbue.mngr.interfaces.agent import InteractiveAgentMixin
from imbue.mngr.interfaces.agent import UpgradableAgentMixin
from imbue.mngr.interfaces.agent import read_idle_since_for_compaction
from imbue.mngr.interfaces.data_types import FileType
from imbue.mngr.interfaces.data_types import HarnessFileSpec
from imbue.mngr.interfaces.data_types import HostLifecycleSnapshot
from imbue.mngr.interfaces.host import CreateAgentOptions
from imbue.mngr.interfaces.host import HostInterface
from imbue.mngr.interfaces.host import HostLocation
from imbue.mngr.interfaces.host import OnlineHostInterface
from imbue.mngr.plugins.hookspecs import OnBeforeCreateArgs
from imbue.mngr.primitives import AgentLifecycleState
from imbue.mngr.primitives import AgentTypeName
from imbue.mngr.primitives import CommandString
from imbue.mngr.primitives import DiscoveredAgent
from imbue.mngr.primitives import LifecycleProbeResult
from imbue.mngr.primitives import OutputStyleName
from imbue.mngr.primitives import SystemPromptText
from imbue.mngr.primitives import WaitingReason
from imbue.mngr.utils.git_utils import find_git_source_path
from imbue.mngr.utils.polling import wait_for
from imbue.mngr_codex import resources as _codex_resources
from imbue.mngr_codex.app_server_client import AppServerTransport
from imbue.mngr_codex.app_server_client import CodexAppServerClient
from imbue.mngr_codex.app_server_client import CodexAppServerError
from imbue.mngr_codex.app_server_client import Disposition
from imbue.mngr_codex.app_server_client import DispositionKind
from imbue.mngr_codex.app_server_client import ThreadActivity
from imbue.mngr_codex.app_server_client import ThreadInfo
from imbue.mngr_codex.app_server_client import TransportClosedError
from imbue.mngr_codex.app_server_client import connect_app_server_transport
from imbue.mngr_codex.codex_config import ACTIVE_MARKER_FILENAME
from imbue.mngr_codex.codex_config import APP_SERVER_THREAD_FILENAME
from imbue.mngr_codex.codex_config import BACKGROUND_TASKS_SCRIPT_NAME
from imbue.mngr_codex.codex_config import COMMON_TRANSCRIPT_CONVERT_SCRIPT_NAME
from imbue.mngr_codex.codex_config import COMMON_TRANSCRIPT_SCRIPT_NAME
from imbue.mngr_codex.codex_config import DEVELOPER_INSTRUCTIONS_SEPARATOR
from imbue.mngr_codex.codex_config import PERMISSIONS_WAITING_FILENAME
from imbue.mngr_codex.codex_config import PROCESS_STARTED_MARKER_FILENAME
from imbue.mngr_codex.codex_config import RAW_TRANSCRIPT_SCRIPT_NAME
from imbue.mngr_codex.codex_config import RECORD_BACKGROUND_TASKS_SCRIPT_NAME
from imbue.mngr_codex.codex_config import RECORD_SESSION_POINTERS_SCRIPT_NAME
from imbue.mngr_codex.codex_config import ROOT_SESSION_FILENAME
from imbue.mngr_codex.codex_config import RUST_LOG_VALUE
from imbue.mngr_codex.codex_config import SESSIONS_RELATIVE_PATH
from imbue.mngr_codex.codex_config import TRANSCRIPT_PATH_FILENAME
from imbue.mngr_codex.codex_config import TURN_HOOK_SCRIPT_NAME
from imbue.mngr_codex.codex_config import build_codex_config
from imbue.mngr_codex.codex_config import build_codex_hooks_config
from imbue.mngr_codex.codex_config import extract_latest_codex_version
from imbue.mngr_codex.codex_config import get_codex_app_server_socket_path
from imbue.mngr_codex.codex_config import get_codex_auth_path
from imbue.mngr_codex.codex_config import get_codex_config_path
from imbue.mngr_codex.codex_config import get_codex_home
from imbue.mngr_codex.codex_config import get_codex_hooks_path
from imbue.mngr_codex.codex_config import get_codex_personality_migration_path
from imbue.mngr_codex.codex_config import get_codex_tui_log_dir
from imbue.mngr_codex.codex_config import get_codex_version_cache_path
from imbue.mngr_codex.codex_config import get_shared_output_styles_dir
from imbue.mngr_codex.codex_config import is_codex_update_available
from imbue.mngr_codex.codex_config import is_project_trusted
from imbue.mngr_codex.codex_config import is_turn_hook_installed
from imbue.mngr_codex.codex_config import merge_project_trust
from imbue.mngr_codex.codex_config import parse_codex_cli_version
from imbue.mngr_codex.codex_config import read_codex_config
from imbue.mngr_codex.codex_config import rebuild_codex_hooks_keeping_other_entries
from imbue.mngr_codex.codex_config import rewrite_rollout_record_cwd
from imbue.mngr_codex.codex_config import serialize_codex_config
from imbue.mngr_codex.codex_config import serialize_codex_hooks
from imbue.mngr_codex.compaction import CODEX_DEFAULT_CACHE_TTL_MINUTES
from imbue.mngr_codex.compaction import get_agent_context_tokens
from imbue.mngr_codex.compaction import get_agent_idle_since
from imbue.mngr_codex.compaction import record_agent_compacted
from imbue.mngr_codex.resources.record_background_tasks import HOOKS_TRUSTED_OUTCOME_PREFIX

# codex approval policy that suppresses every interactive approval dialog while
# keeping the sandbox on (the right unattended default). Applied only when
# ``auto_allow_permissions`` is set; otherwise codex's trust-derived default
# (``on-request`` for a trusted project) stands.
_APPROVAL_POLICY_NEVER: Final[str] = "never"

# Sentinel that separates the two payloads of the single-round-trip version probe
# (``codex --version`` output, then codex's version.json). Chosen to never collide
# with a version string or JSON content.
_VERSION_SPLIT_SENTINEL: Final[str] = "__MNGR_CODEX_VERSION_SPLIT__"

# The hidden sidecar tmux window (in the agent's own session) that runs the
# ``codex app-server`` daemon as its FOREGROUND process. Because it is a window
# process in the agent's session, ``tmux kill-session`` (mngr stop/destroy) reaps
# the daemon with everything else -- no orphaned daemons, no leaked sockets.
_APP_SERVER_WINDOW_NAME: Final[str] = "codex-app-server"

# The start of the command that spawns the app-server window, targeting the session of the pane
# the launch command runs in, read when it runs. The stored launch command outlives a rename, so
# one that named the session would spawn into a gone session and leave the TUI no daemon. The
# window is told the TUI's pane, so that the daemon's exit can end the TUI.
_APP_SERVER_WINDOW_SPAWN_PREFIX: Final[str] = (
    f"_MNGR_SESSION_ID={PANE_SESSION_ID_SHELL_EXPRESSION}; "
    + 'tmux new-window -d -e "_MNGR_TUI_PANE_ID=$TMUX_PANE" -t "${_MNGR_SESSION_ID}:" '
    + f"-n {shlex.quote(_APP_SERVER_WINDOW_NAME)}"
)

# The spawn as launch commands stored it before the window was told the TUI's pane.
# CLEANUP: drop this, _EXECED_DAEMON_ENV, _DAEMON_LOG_REDIRECT_PATTERN and _TUI_GROUP_END_PATTERN
# (and their rewrites in upgrade_app_server_window_spawn) once every codex agent created before the
# daemon and the TUI ended each other has been started on an mngr that upgrades it (or destroyed).
_TUI_PANELESS_APP_SERVER_WINDOW_SPAWN_PREFIX: Final[str] = (
    f"_MNGR_SESSION_ID={PANE_SESSION_ID_SHELL_EXPRESSION}; "
    + 'tmux new-window -d -t "${_MNGR_SESSION_ID}:" '
    + f"-n {shlex.quote(_APP_SERVER_WINDOW_NAME)}"
)

# The spawn as older launch commands stored it, with the session named literally.
# CLEANUP: drop this pattern, upgrade_app_server_window_spawn and CodexAgent.upgrade_stored_command
# once every codex agent created before the spawn read its session at run time has been started on
# an mngr that upgrades it (or destroyed).
_SESSION_NAMING_APP_SERVER_WINDOW_SPAWN_PATTERN: Final[re.Pattern[str]] = re.compile(
    rf"tmux new-window -d -t (?:'[^']*'|[^\s'\"$]+) -n {re.escape(shlex.quote(_APP_SERVER_WINDOW_NAME))}"
)

# When the daemon exits (a memory shed, a crash), its window ends the TUI it served: SIGTERM to a
# codex process that is a child or a grandchild of the TUI's pane shell (an npm install's codex runs
# under ``node .../codex.js``). The TUI would otherwise sit at "Reconnecting to server..."
# for good, and with its process gone the agent reads DONE as soon as the pid watch notices, rather
# than at the next full read of the host. Double quotes only, as it rides inside the single-quoted
# daemon command. A ``tmux kill-session`` (stop, restart) takes the window's shell down before it
# gets here, so a restart's new TUI is never signalled.
_END_TUI_AFTER_DAEMON_EXIT: Final[str] = (
    '__mngr_tui_shell=$(tmux display-message -p -t "$_MNGR_TUI_PANE_ID" "#{pane_pid}") '
    + '&& for __mngr_pid in "$__mngr_tui_shell" $(pgrep -P "$__mngr_tui_shell"); '
    + 'do pkill -TERM -P "$__mngr_pid" -x codex; done'
)

# When the TUI exits (a memory shed, the user quitting it), the primary window then closes the
# daemon's window, so a daemon nothing can reach no longer holds its memory until the next restart.
_CLOSE_DAEMON_WINDOW_AFTER_TUI_EXIT: Final[str] = (
    'tmux kill-window -t "${_MNGR_SESSION_ID}:=' + _APP_SERVER_WINDOW_NAME + '" 2>/dev/null'
)

# The pieces of a launch command stored before the daemon and the TUI ended each other: the
# daemon ``exec``ed in its window, its window's command ending at the daemon log redirect, and
# the primary window's command group ending at the TUI.
_EXECED_DAEMON_ENV: Final[str] = "&& exec env CODEX_HOME="
_DAEMON_LOG_REDIRECT_PATTERN: Final[re.Pattern[str]] = re.compile(r"(> \S*app_server\.log 2>&1)'")
_TUI_GROUP_END_PATTERN: Final[re.Pattern[str]] = re.compile(r"; fi ; \}$")

# Turns on codex's hooks, off by default, in the daemon, where turns and so hooks run; each hook fires once trusted.
_DAEMON_HOOK_FLAGS: Final[str] = "--enable hooks"

# The primary window waits (bounded) for the daemon's unix socket to appear before
# launching ``codex --remote`` against it, so the two windows' start order does not
# matter. 100 polls * 0.1s = a 10s ceiling (the daemon is up in ~1-2s).
_SOCKET_WAIT_POLLS: Final[int] = 100
_SOCKET_WAIT_INTERVAL_SECONDS: Final[str] = "0.1"

# ``clientInfo`` sent on ``initialize`` (echoed back in the daemon's ``userAgent``).
# mngr identifies honestly as itself (never as ``codex-tui``).
_APP_SERVER_CLIENT_NAME: Final[str] = "mngr"

# Prefix for the ``clientUserMessageId`` mngr mints on every send. The daemon echoes
# it back on the committed ``userMessage`` item, so the system_interface ledger can
# reconcile delivery per id; the CLI just needs a unique, mngr-attributable id.
_CLIENT_ID_PREFIX: Final[str] = "mngr-cid-"


def _mint_client_id() -> str:
    """Mint a unique ``clientUserMessageId`` for one send (contract A4 join key)."""
    return f"{_CLIENT_ID_PREFIX}{uuid4().hex}"


# Items injected to MATERIALIZE the root thread's rollout at create WITHOUT a model turn
# (``thread/inject_items``). ``thread/start`` alone leaves the thread unmaterialized (no rollout
# on disk, so ``codex resume <id>`` cannot cold-load it), and the daemon rejects an empty items
# list; a single empty ``environmentContext`` item writes the rollout the way codex seeds a
# session itself, adding no visible user-message bubble so the conversation stays blank (verified
# live against codex 0.147).
_ROOT_MATERIALIZE_ITEMS: Final[tuple[Mapping[str, Any], ...]] = ({"type": "environmentContext", "text": ""},)

# How long to wait for the rollout to appear on disk after ``inject_items`` materializes it, before
# recording its path in ``codex_transcript_path``. The daemon writes it within a few ms; this is only
# a guard against the find racing the write.
_ROLLOUT_MATERIALIZE_TIMEOUT_SECONDS: Final[float] = 5.0

# The ``ThreadStatus`` tag that means a turn is in flight, including one parked on an approval.
_THREAD_STATUS_ACTIVE: Final[str] = "active"

# The states the shared probe reports when the visible TUI is still running in the primary window.
_LIVE_TUI_PROBE_STATES: Final[frozenset[AgentLifecycleState]] = frozenset(
    {AgentLifecycleState.RUNNING, AgentLifecycleState.RUNNING_BACKGROUND, AgentLifecycleState.WAITING}
)

# The states the shared probe reports for a live agent with no turn marker.
_TURNLESS_PROBE_STATES: Final[frozenset[AgentLifecycleState]] = frozenset(
    {AgentLifecycleState.WAITING, AgentLifecycleState.RUNNING_BACKGROUND}
)


class _LiveActivity(FrozenModel):
    """The daemon's live thread status: whether a turn is in flight, and whether it waits on an approval or input."""

    is_active: bool
    is_blocked: bool


def _app_server_client_version() -> str:
    """Return the plugin version for the ``initialize`` ``clientInfo`` (cosmetic)."""
    try:
        return importlib.metadata.version("imbue-mngr-codex")
    except importlib.metadata.PackageNotFoundError:
        return "0"


# How long the readiness poll waits between connect+initialize attempts.
_READY_POLL_INTERVAL_SECONDS: Final[float] = 0.25

# What the ``--remote`` TUI shows in its composer, and while its ``thread/resume`` is still in flight.
_TUI_COMPOSER_MARKER: Final[str] = "Ask Codex to do anything"
_TUI_RESUMING_MARKER: Final[str] = "Resuming session"

# How long create waits for the TUI to attach; a no-show is logged, not fatal.
_TUI_ATTACH_TIMEOUT_SECONDS: Final[float] = 15.0

# The start of the stored launch command's backgrounded supervisor launch.
_BACKGROUND_TASKS_INVOCATION: Final[str] = f"( bash $MNGR_AGENT_STATE_DIR/commands/{BACKGROUND_TASKS_SCRIPT_NAME}"

# The launch step that trusts the hooks codex would ask to review, run before the TUI starts.
_TRUST_HOOKS_INVOCATION: Final[str] = (
    f'python3 "$MNGR_AGENT_STATE_DIR/commands/{RECORD_BACKGROUND_TASKS_SCRIPT_NAME}" --trust-hooks'
)
_HOOK_TRUST_LOG_FILENAME: Final[str] = "hook_trust.log"

# The scripts every codex agent gets in its commands/ dir besides its raw-transcript streamer.
_ALWAYS_PROVISIONED_SCRIPT_NAMES: Final[tuple[str, ...]] = (
    BACKGROUND_TASKS_SCRIPT_NAME,
    RECORD_SESSION_POINTERS_SCRIPT_NAME,
    TURN_HOOK_SCRIPT_NAME,
    RECORD_BACKGROUND_TASKS_SCRIPT_NAME,
)

# What an upgrade reads and writes, relative to the agent's state dir.
_HOOKS_RELATIVE_PATH: Final[Path] = get_codex_hooks_path(get_codex_home(Path()))
_COMMON_TRANSCRIPT_SCRIPT_RELATIVE_PATHS: Final[tuple[Path, ...]] = tuple(
    Path("commands") / name for name in (COMMON_TRANSCRIPT_SCRIPT_NAME, COMMON_TRANSCRIPT_CONVERT_SCRIPT_NAME)
)
_HOOKS_FILE_MODE: Final[str] = "0644"


@pure
def _parse_live_hooks_file(hooks_content: str | None) -> dict[str, Any]:
    """The body of the agent's ``hooks.json``, with a ``hooks`` value that can be rebuilt; empty when the file is missing."""
    live_body = parse_json_object_input(_HOOKS_RELATIVE_PATH, hooks_content)
    if not is_hooks_value_well_formed(live_body.get("hooks", {})):
        raise InvalidUpgradeInputError(
            f"{_HOOKS_RELATIVE_PATH} has a `hooks` value that does not map each event to a list of hook groups"
        )
    return live_body


def _seconds_until(deadline: float) -> float:
    """The seconds left before ``deadline`` on the ``time.monotonic`` clock, or 0 once it has passed."""
    return max(0.0, deadline - time.monotonic())


def _probe_app_server_ready(socket_path: Path) -> bool:
    """Return whether the daemon accepts a WebSocket connect + ``initialize`` handshake.

    A not-yet-listening socket or a failed handshake returns ``False`` (the caller
    retries until the readiness deadline) rather than raising.
    """
    try:
        transport = connect_app_server_transport(socket_path)
    except (OSError, WebSocketException) as exc:
        logger.debug("codex app-server not yet reachable at {}: {}", socket_path, exc)
        return False
    try:
        client = CodexAppServerClient(transport=transport)
        client.initialize(_APP_SERVER_CLIENT_NAME, _app_server_client_version())
        return True
    except (OSError, WebSocketException, CodexAppServerError) as exc:
        logger.debug("codex app-server handshake not ready at {}: {}", socket_path, exc)
        return False
    finally:
        transport.close()


class CodexUpdatePolicy(UpperCaseStrEnum):
    """How mngr acts on an outdated codex CLI at provision (see ``CodexAgentConfig.update_policy``).

    The network-free version check always runs regardless of policy; only the action
    taken when codex is outdated differs.
    """

    # Upgrade silently (run ``codex update``, no prompt).
    AUTO = auto()
    # Prompt to update on an attended local run, otherwise just notify.
    ASK = auto()
    # Never update; only log a non-blocking notice.
    NEVER = auto()


@pure
def upgrade_app_server_window_spawn(command: str) -> str:
    """Return ``command`` with its app-server window spawn rewritten to this mngr's.

    An older spawn named its session (now read at run time), and before that did not couple the
    daemon and the TUI (now each one's exit ends the other).
    """
    upgraded = _SESSION_NAMING_APP_SERVER_WINDOW_SPAWN_PATTERN.sub(
        lambda _match: _APP_SERVER_WINDOW_SPAWN_PREFIX, command
    )
    upgraded = upgraded.replace(_TUI_PANELESS_APP_SERVER_WINDOW_SPAWN_PREFIX, _APP_SERVER_WINDOW_SPAWN_PREFIX)
    upgraded = upgraded.replace(_EXECED_DAEMON_ENV, "&& env CODEX_HOME=")
    upgraded = _DAEMON_LOG_REDIRECT_PATTERN.sub(
        lambda match: f"{match.group(1)}; {_END_TUI_AFTER_DAEMON_EXIT}'", upgraded
    )
    return _TUI_GROUP_END_PATTERN.sub(lambda _match: f"; fi; {_CLOSE_DAEMON_WINDOW_AFTER_TUI_EXIT} ; }}", upgraded)


def _load_codex_resource_script(filename: str) -> str:
    """Load a resource script from the mngr_codex resources package."""
    resource_files = importlib.resources.files(_codex_resources)
    return resource_files.joinpath(filename).read_text()


class CodexAgentConfig(AgentTypeConfig):
    """Config for the codex agent type."""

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
        default=CommandString("codex"),
        description="Command to run the OpenAI Codex CLI.",
    )
    cli_args: tuple[str, ...] = Field(
        default=(),
        description="Additional CLI arguments to pass to codex (rarely needed; most settings "
        "flow through the per-agent config.toml). Note: with conversation resume, these are "
        "appended after the `resume <id>` subcommand, so prefer config_overrides for anything "
        "the `resume` subcommand would reject.",
    )
    # model is intentionally not defaulted: codex picks the account's default,
    # and a ChatGPT-account login rejects some ``*-codex`` model slugs, so
    # forcing one could break the agent. Set this to a model your account
    # supports (e.g. "gpt-5.5") if codex's default fails (see the README), or
    # pair a pin with fall_back_to_account_default_model for accounts that lack it.
    model: str | None = Field(
        default=None,
        description="Model slug to pin in the per-agent config.toml (e.g. 'gpt-5.5'). None leaves "
        "codex's own default in force. A ChatGPT-account login rejects some *-codex model slugs.",
    )
    fall_back_to_account_default_model: bool = Field(
        default=False,
        description="When True and `model` is set, mngr reads the account's model list before starting "
        "a thread and, if the account does not offer the pinned model, starts the thread on the account's "
        "default model instead of one whose every turn the account would reject. A thread that already "
        "exists keeps its model.",
    )
    model_reasoning_effort: str | None = Field(
        default=None,
        description="Reasoning effort to pin (none|minimal|low|medium|high|xhigh). None leaves the default.",
    )
    sandbox_mode: str | None = Field(
        default="workspace-write",
        description="codex sandbox policy (read-only|workspace-write|danger-full-access). "
        "None leaves codex's default. Written to the per-agent config.toml.",
    )
    # auto_allow_permissions sets ``approval_policy = "never"`` in the per-agent
    # config.toml, which suppresses every approval dialog while keeping the
    # sandbox on. (codex's ``never`` is the "never *ask for* approval" value --
    # it auto-proceeds without prompting -- not "never allow".) codex honors
    # ``approval_policy`` directly, so no separate skip-all flag is needed. Sandbox
    # isolation is governed separately by ``sandbox_mode``.
    auto_allow_permissions: bool = Field(
        default=False,
        description="When True, set approval_policy='never' so codex never prompts for tool "
        "approval (the sandbox set by sandbox_mode still applies).",
    )
    check_installation: bool = Field(
        default=True,
        description="Check whether codex is installed and install it if missing "
        "(if False, assume it is already present).",
    )
    # config_overrides is a free-form blob merged last (shallow) into the
    # per-agent config.toml. Covers anything not surfaced as a typed knob (extra
    # [notice] keys, a [profiles.*] table, model_provider, etc.).
    config_overrides: Annotated[dict[str, Any], SettingsPatchField()] = Field(
        default_factory=dict,
        description="Key-value overrides merged last into the per-agent config.toml. Each config layer adds "
        "its keys to those of the layers below it. "
        'Example: {"model_provider": "openai", "approval_policy": "on-request"}.',
    )
    # auto_dismiss_dialogs_at_startup is the auto-consent knob. When True (or under
    # ``mngr create --yes``), provisioning silently records workspace trust + the
    # hook-bypass consent without prompting. When False (default), the user is
    # prompted via click.confirm before mngr mutates the global config or runs
    # codex with hook review bypassed.
    auto_dismiss_dialogs_at_startup: bool = Field(
        default=False,
        description="When True, trust the source repo and allow the codex hook-review bypass "
        "without prompting. When False (default), the user is prompted interactively.",
    )

    # update_policy governs how mngr handles an outdated codex CLI at provision. mngr
    # always runs a network-free check (comparing ``codex --version`` to the latest
    # version codex itself recorded in ~/.codex/version.json) -- it is the well-behaved
    # replacement for codex's own ``check_for_update_on_startup``, which mngr disables
    # because its blocking "Update available!" prompt would intercept the first pasted
    # message. The check is best-effort: any probe/parse failure is swallowed and never
    # blocks provisioning. Only the *action* taken when codex is outdated is governed by
    # this policy: ``auto`` upgrades, ``ask`` prompts (attended) or notifies, ``never``
    # only notifies. ``codex update`` self-detects the install method (brew/npm/
    # standalone), so mngr needs no per-method logic.
    update_policy: CodexUpdatePolicy = Field(
        default=CodexUpdatePolicy.ASK,
        description="How mngr handles an outdated codex CLI at provision (it always runs a "
        "network-free version check, best-effort -- failures never block provisioning). "
        "`AUTO`: run `codex update` with no prompt. `ASK` (default): prompt to update on an "
        "attended local run (interactive tty + local host, not `--yes`), otherwise just log a "
        "non-blocking notice (unattended remote/deploy hosts, or any non-interactive run). "
        "`NEVER`: only log a non-blocking notice, never update. Updating mutates the user's "
        "*global* codex install. mngr always disables codex's own blocking startup update prompt.",
    )
    version: str | None = Field(
        default=None,
        description="Pin the codex CLI version to install (e.g., '0.139.0'). When set, installation runs "
        "`npm i -g @openai/codex@<version>` and provisioning verifies the installed codex matches (see "
        "`version_mismatch`), whether or not `check_installation` is set. When None (the default), installs "
        "the latest version. A pin also suppresses the provision-time update check (`update_policy` is "
        "ignored), since updating would defeat the pin.",
    )
    version_mismatch: VersionMismatchPolicy = Field(
        default=VersionMismatchPolicy.ERROR,
        description="What provisioning does when the installed codex does not report the pinned `version`. "
        "`ERROR` (default): fail the create. `WARN`: log a warning and continue on the installed binary.",
    )
    # emit_common_transcript gates the rollout -> common-schema converter. The
    # raw transcript is always captured (HasTranscriptMixin); only the common
    # converter is gated.
    emit_common_transcript: bool = Field(
        default=True,
        description="When True, emit a common-schema transcript that `mngr transcript` reads.",
    )
    preserve_on_destroy: bool = Field(
        default=True,
        description="When destroying this agent, first copy its transcripts and resumable session "
        "store to <local_host_dir>/preserved/ so they survive. Set to False to discard them.",
    )


class CodexAgent(
    BaseAgent[CodexAgentConfig],
    InteractiveAgentMixin,
    CliBackedAgentMixin,
    HasCommonTranscriptMixin,
    HasSessionPreservationMixin,
    HasSessionAdoptionMixin,
    HasUnattendedModeMixin,
    HasPermissionPolicyMixin,
    HasVersionManagementMixin,
    HasAutoInstallMixin,
    HasCompactionMixin,
    UpgradableAgentMixin,
):
    """Agent implementation for the OpenAI Codex CLI (``codex``), driven over the app-server.

    Instead of screen-scraping the TUI with ``tmux send-keys``, this agent drives the
    stock ``codex app-server`` daemon over its WebSocket JSON-RPC surface (see
    :class:`~imbue.mngr_codex.app_server_client.CodexAppServerClient`). ``assemble_command``
    launches the daemon as a hidden sidecar window and a visible ``codex --remote`` TUI in
    the primary window; readiness (``wait_for_ready_signal``) is a successful ``initialize``
    handshake; and ``send_message`` delivers a message as a ``turn/start`` (idle) or parks
    it as a ``turn/steer`` (busy) over a short-lived per-call connection. Hooks / subagents
    / sandbox / approval are engine-level (``codex-core``), so they fire identically whether
    a human types in the TUI or mngr drives the daemon.

    ``clientInfo.name`` is ``"mngr"`` -- mngr identifies honestly and never spoofs
    ``codex-tui`` (codex treats these names as a trust boundary; the override env var is
    literally ``CODEX_INTERNAL_ORIGINATOR_OVERRIDE``). For the ``*-codex`` models gated to
    the first-party client on a ChatGPT login, authenticate with an API key (the documented
    path for programmatic workflows).

    The lifecycle state comes from the shared probe over the ``active`` and
    ``permissions_waiting`` markers codex's hooks and the transcript streamer keep. A
    ``--remote`` TUI outlives its daemon (it keeps reconnecting), so an agent whose daemon
    window is gone reads DONE even while the TUI runs.

    This class subclasses ``BaseAgent`` directly (not ``SendKeysAgent`` / ``InteractiveTuiAgent``)
    because codex is driven over the app-server and sends nothing through the send-keys /
    evidence-probe / ready-glyph pipeline: ``send_message`` and ``wait_for_ready_signal`` are
    overridden below to talk JSON-RPC to the daemon, matching how ``pi`` / ``opencode`` subclass
    ``BaseAgent`` and override their own transport.
    """

    # The codex CLI is a single Rust binary; ps/tmux show the literal name.
    fixed_process_name: ClassVar[str | None] = "codex"

    def probe_lifecycle_from_snapshot(self, lifecycle_snapshot: HostLifecycleSnapshot | None) -> LifecycleProbeResult:
        """The shared probe, DONE when the TUI outlived its daemon, or for an agent whose hooks keep no turn marker, the turn its daemon reports."""
        probe = super().probe_lifecycle_from_snapshot(lifecycle_snapshot)
        if (
            probe.state in _LIVE_TUI_PROBE_STATES
            and lifecycle_snapshot is not None
            and not self._is_app_server_window_live(lifecycle_snapshot)
        ):
            return LifecycleProbeResult(state=AgentLifecycleState.DONE)
        if probe.state not in _TURNLESS_PROBE_STATES:
            return probe
        activity = self._read_daemon_turn_without_turn_hook()
        if activity is None or not activity.is_active:
            return probe
        state = AgentLifecycleState.WAITING if activity.is_blocked else AgentLifecycleState.RUNNING
        return LifecycleProbeResult(state=state, pid=probe.pid)

    def _is_app_server_window_live(self, lifecycle_snapshot: HostLifecycleSnapshot) -> bool:
        """Whether the agent's session still holds its daemon's window, with a pane that has not exited."""
        session_name = self._find_session_name(lifecycle_snapshot)
        if session_name is None:
            return False
        pane_info = find_first_pane_info(lifecycle_snapshot.panes, session_name, _APP_SERVER_WINDOW_NAME)
        if pane_info is None:
            return False
        is_pane_dead = pane_info.split("|", 1)[0] == "1"
        return not is_pane_dead

    def is_blocked_on_dialog(self) -> bool:
        """Whether codex's hooks recorded an approval or a question the root thread's turn waits on."""
        return self._check_file_exists(self._get_agent_dir() / PERMISSIONS_WAITING_FILENAME)

    def compute_waiting_reason(self) -> WaitingReason | None:
        """Why the agent is waiting, or None while its turn runs, from its turn and dialog markers."""
        is_active = self._check_file_exists(self._get_agent_dir() / ACTIVE_MARKER_FILENAME)
        if not is_active:
            activity = self._read_daemon_turn_without_turn_hook()
            if activity is not None:
                return classify_waiting_reason(activity.is_active, activity.is_blocked)
        return classify_waiting_reason(is_active, is_active and self.is_blocked_on_dialog())

    # CLEANUP: drop this method, _resolve_live_activity, _read_live_thread_activity, _bind_existing_thread,
    # _LiveActivity, _THREAD_STATUS_ACTIVE, _TURNLESS_PROBE_STATES and codex_config.is_turn_hook_installed
    # once no codex agent created before codex_turn_hook.sh remains; such an agent gains the hook when
    # `mngr create <name> --reuse --update` re-provisions it.
    def _read_daemon_turn_without_turn_hook(self) -> _LiveActivity | None:
        """The daemon's live turn for an agent on a local host whose ``hooks.json`` predates the turn hook, else None."""
        if not self.host.is_local:
            return None
        try:
            hooks_json_text = self.host.read_text_file(get_codex_hooks_path(self._get_codex_home()))
        except FileNotFoundError:
            hooks_json_text = ""
        if is_turn_hook_installed(hooks_json_text):
            return None
        return self._resolve_live_activity()

    def _resolve_live_activity(self) -> _LiveActivity | None:
        """Read the daemon's live thread status into ``(is_active, is_blocked)``, or None when it cannot be read."""
        thread_activity = self._read_live_thread_activity()
        if thread_activity is None:
            return None
        return _LiveActivity(
            is_active=thread_activity.status_type == _THREAD_STATUS_ACTIVE,
            is_blocked=thread_activity.is_blocked_on_input,
        )

    def _read_live_thread_activity(self) -> ThreadActivity | None:
        """Query the daemon for this agent's root-thread status, or None if it cannot be read.

        Uses a short-lived connection through the same ``_connect_app_server_transport`` seam as
        ``send_message`` (so tests inject a scripted transport). Binds the agent's ROOT thread
        without ever starting a fresh one -- a status probe must not create a conversation -- and
        returns None when no root thread is bound/loadable or on any failure, so a probe never raises.
        """
        if not self.host.is_local:
            return None
        try:
            transport = self._connect_app_server_transport()
        except SendMessageError as exc:
            logger.debug("codex app-server not reachable for a status probe of {}: {}", self.name, exc)
            return None
        client = CodexAppServerClient(transport=transport)
        try:
            client.initialize(_APP_SERVER_CLIENT_NAME, _app_server_client_version())
            if not self._bind_existing_thread(client):
                return None
            return client.read_thread_activity()
        except (CodexAppServerError, OSError, WebSocketException) as exc:
            logger.debug("codex app-server status probe of {} failed: {}", self.name, exc)
            return None
        finally:
            client.close()

    def _bind_existing_thread(self, client: CodexAppServerClient) -> bool:
        """Bind the agent's root thread WITHOUT starting one; return whether a thread was bound.

        Mirrors ``_bind_thread_for_send`` but omits the fresh-``thread/start`` branch: a status
        probe must be side-effect-light and must never create a conversation. Prefers the persisted
        root id (already loaded, else reloaded from its rollout via ``thread/resume``); with no
        persisted id, adopts a single loaded thread (e.g. the visible ``--remote`` TUI's). Returns
        False when there is no unambiguous root to read.
        """
        persisted_thread_id = self._read_persisted_thread_id()
        loaded_thread_ids = client.thread_loaded_list()
        if persisted_thread_id is not None and persisted_thread_id in loaded_thread_ids:
            client.bind_thread(persisted_thread_id)
            return True
        if persisted_thread_id is not None:
            return self._try_resume_thread(client, persisted_thread_id)
        if len(loaded_thread_ids) == 1:
            client.bind_thread(loaded_thread_ids[0])
            return True
        return False

    def wait_for_ready_signal(
        self, is_readiness_awaited: bool, start_action: Callable[[], None], timeout: float | None = None
    ) -> None:
        """Launch the agent, then block until it can take input.

        Readiness is a successful JSON-RPC handshake with the daemon: a WebSocket
        connect plus ``initialize`` on the per-agent socket. This replaces the
        readiness glyph poll the send-keys TUI drive used (the daemon is a clean,
        unambiguous readiness signal -- no lazy-``SessionStart`` race). The
        ``start_action`` brings up the session (daemon + ``--remote`` windows); the
        primary window independently waits for the socket, so ordering is irrelevant.

        Callers pass ``is_readiness_awaited=True`` on create and ``False`` on
        start/resume. A start/resume waits for the daemon's handshake and, on a local host, for
        the TUI to open its conversation (a turn sent while the TUI resumes its thread is
        aborted), so a message sent right after it (``mngr message --start``, a chat send's
        revive) is taken. A TUI that never opens its conversation is logged, and the start
        goes ahead without it. On a local host it then records an activity event
        (``record_agent_started``) so a running ``mngr observe`` re-reads the host and watches
        the new TUI, which no codex hook tells it about. It does not wait for the hook trust
        step, which delivery does not depend on and which launch commands from before that
        step never log. On create,
        once the daemon is ready, mngr establishes+materializes+persists the ONE root
        conversation (see :meth:`_establish_root_conversation`) -- the app-server
        analogue of the session file a TUI agent gets for free at launch. On a local host,
        where the TUI resumes that conversation, it then waits for the launch's hook trust
        (raising AgentStartError unless the hooks were trusted, within the same ``timeout``
        as the daemon) and for the TUI to attach (see :meth:`_wait_for_tui_attached`).
        """
        start_action()
        timeout_seconds = timeout if timeout is not None else self.get_ready_timeout_seconds()
        if is_readiness_awaited:
            deadline = time.monotonic() + timeout_seconds
            self._wait_for_app_server_ready(timeout_seconds)
            self._establish_root_conversation()
            if self.host.is_local:
                self._wait_for_hooks_trusted(_seconds_until(deadline))
                self._wait_for_tui_attached()
        else:
            deadline = time.monotonic() + timeout_seconds
            self._wait_for_app_server_ready(timeout_seconds)
            if self.host.is_local:
                try:
                    self._wait_for_tui_conversation_loaded(_seconds_until(deadline))
                except AgentStartError as error:
                    logger.warning("starting codex agent {} without its TUI: {}", self.name, error.reason)
                record_agent_started(self.host, self.id)

    def get_ready_signal_paths(self) -> tuple[Path, ...]:
        return (Path(_HOOK_TRUST_LOG_FILENAME),)

    def wait_for_ready_after_restart(self, timeout: float) -> None:
        """The daemon, the launch's hook trust, then on a local host the TUI's conversation loaded in the daemon, all within ``timeout``; raises AgentStartError.

        On a local host it then records an activity event, as a start does (see ``wait_for_ready_signal``).
        """
        deadline = time.monotonic() + timeout
        with log_span("Waiting for codex's app-server, hook trust and TUI after a restart (timeout={}s)", timeout):
            self._wait_for_app_server_ready(timeout)
            self._wait_for_hooks_trusted(_seconds_until(deadline))
            if self.host.is_local:
                self._wait_for_tui_conversation_loaded(_seconds_until(deadline))
                record_agent_started(self.host, self.id)

    def _wait_for_hooks_trusted(self, timeout: float) -> None:
        """Wait for the launch's hook trust step to log its outcome; raises AgentStartError unless its last line says it trusted the hooks."""
        try:
            wait_for(
                lambda: self._read_hook_trust_log() != "",
                timeout=timeout,
                poll_interval=_READY_POLL_INTERVAL_SECONDS,
                error_message="codex's hook trust step logged no outcome",
            )
        except TimeoutError as exc:
            raise AgentStartError(
                str(self.name),
                f"codex's hook trust step logged no outcome to {_HOOK_TRUST_LOG_FILENAME} in {timeout:.0f}s",
            ) from exc
        hook_trust_log = self._read_hook_trust_log()
        if not hook_trust_log.splitlines()[-1].startswith(HOOKS_TRUSTED_OUTCOME_PREFIX):
            raise AgentStartError(str(self.name), f"codex's hook trust step did not trust its hooks: {hook_trust_log}")

    def _read_hook_trust_log(self) -> str:
        """The trust step's output, which the launch moves into place only once the step has finished; empty until then."""
        try:
            return self.host.read_text_file(self._get_agent_dir() / _HOOK_TRUST_LOG_FILENAME).strip()
        except FileNotFoundError:
            return ""

    def _wait_for_tui_conversation_loaded(self, timeout: float) -> None:
        """Wait until the daemon has a thread loaded: in a daemon that just started, only the TUI opening its conversation loads one."""
        try:
            wait_for(
                self._is_any_thread_loaded,
                timeout=timeout,
                poll_interval=_READY_POLL_INTERVAL_SECONDS,
                error_message="codex's TUI did not open its conversation",
            )
        except TimeoutError as exc:
            raise AgentStartError(
                str(self.name), f"codex's TUI did not open its conversation within {timeout:.0f}s of its app-server"
            ) from exc

    def _is_any_thread_loaded(self) -> bool:
        try:
            client = self._open_app_server_client()
        except SendMessageError as exc:
            logger.debug("codex app-server of {} not reachable to list its loaded threads: {}", self.name, exc)
            return False
        try:
            return bool(client.thread_loaded_list())
        except (CodexAppServerError, OSError, WebSocketException) as exc:
            logger.debug("could not list the loaded threads of codex agent {}: {}", self.name, exc)
            return False
        finally:
            client.close()

    def _wait_for_tui_attached(self, timeout: float = _TUI_ATTACH_TIMEOUT_SECONDS) -> None:
        """Wait for the ``--remote`` TUI to finish resuming the root thread mngr established; a no-show is logged.

        The TUI's ``thread/resume`` rebuilds that idle thread, and a ``turn/start`` that lands meanwhile is aborted,
        so the initial message waits until the pane shows the resume is over.
        """
        try:
            wait_for(
                self._is_tui_attached,
                timeout=timeout,
                poll_interval=_READY_POLL_INTERVAL_SECONDS,
                error_message="codex TUI did not attach",
            )
        except TimeoutError:
            logger.warning(
                "codex TUI for {} did not show its composer within {:.0f}s; sending the initial message anyway",
                self.name,
                timeout,
            )

    def _is_tui_attached(self) -> bool:
        """Whether the primary window shows the TUI's composer with its resume over."""
        pane = self.capture_pane_content()
        return pane is not None and _TUI_COMPOSER_MARKER in pane and _TUI_RESUMING_MARKER not in pane

    def _establish_root_conversation(self) -> None:
        """Establish, materialize, and persist this agent's ONE root conversation (create only).

        The TUI form gets a session file the moment it launches; the app-server form must
        reproduce that. After the daemon is ready, mngr ``thread/start``s a thread, materializes
        its rollout with ``thread/inject_items`` (no model turn), and persists the returned id as
        the root -- so a durable conversation exists before any client connects,
        ``assemble_command``'s ``codex resume <id> --remote`` attaches the visible TUI to it, and
        every send binds it. This is the app-server analogue of pi opening its session / claude
        writing ``claude_session_id``; the id is written from HERE (where mngr learns it), not from
        the ``UserPromptSubmit`` hook (which fires only when a turn opens, once hooks are trusted).

        Skipped when a root is already persisted (an ``--adopt`` / ``--from`` clone wrote
        ``codex_root_session`` in ``on_after_provisioning`` -- that adopted session IS the root,
        resumed as-is), and on a remote host whose unix socket the mngr process cannot reach (the
        primary window then falls back to a fresh ``codex --remote``; establishment is a local-host
        convenience, not a correctness requirement). A failure to establish is logged and
        swallowed rather than aborting create: the primary window's bounded wait for the id file
        then times out and it launches a fresh ``codex --remote`` (degraded, not broken).
        """
        if not self.host.is_local:
            return
        adopted_root = self._read_root_session_id()
        if adopted_root is not None:
            # An `--adopt` / `--from` clone already established the root: `adopt_session`
            # (on_after_provisioning) copied its rollout store and wrote `codex_root_session`. Do NOT
            # start a second conversation over it -- but DO finish the pointers establishment would
            # otherwise write, which adopt does not: bind the send/status path to the adopted thread
            # (``codex_app_server_thread``) and record its rollout for the transcript streamer
            # (``codex_transcript_path``). Without these the adopted agent's sends open a stray thread,
            # so it never recalls its resumed history.
            self._write_persisted_thread_id(adopted_root)
            self._persist_transcript_path(adopted_root)
            return
        try:
            client = self._open_app_server_client()
        except SendMessageError as exc:
            logger.warning("could not establish codex root conversation for {} (handshake): {}", self.name, exc)
            return
        try:
            info = self._start_thread(client)
            client.inject_items(_ROOT_MATERIALIZE_ITEMS)
            self._persist_root_conversation(info.thread_id)
            self._persist_transcript_path(info.thread_id)
            logger.info("established codex root conversation {} for agent {}", info.thread_id, self.name)
        except (CodexAppServerError, OSError, WebSocketException) as exc:
            logger.warning("could not establish codex root conversation for {}: {}", self.name, exc)
        finally:
            client.close()

    def _persist_transcript_path(self, session_id: str) -> None:
        """Record the root rollout's absolute path in ``codex_transcript_path`` for the streamer.

        ``stream_transcript.sh`` tails the file named here to build the raw + common transcripts (what
        ``mngr transcript`` and the Imbue Studio web chat read). codex's ``UserPromptSubmit`` hook
        (``record_session_pointers.sh``) also records it, but only when a turn opens and only once hooks
        are trusted. mngr records it itself from the rollout ``inject_items`` just materialized; codex
        appends to that same rollout across restarts, so the one write stays valid.
        """
        sessions_dir = self._get_codex_home() / "sessions"
        try:
            wait_for(
                lambda: self._find_adopted_rollout_path(self.host, sessions_dir, session_id) is not None,
                timeout=_ROLLOUT_MATERIALIZE_TIMEOUT_SECONDS,
                poll_interval=_READY_POLL_INTERVAL_SECONDS,
                error_message=f"codex rollout for {session_id} did not materialize",
            )
        except TimeoutError:
            logger.warning(
                "could not find the materialized rollout for {} to record its transcript path; "
                "the transcript may stay empty until the first TUI-typed turn",
                session_id,
            )
            return
        rollout_path = self._find_adopted_rollout_path(self.host, sessions_dir, session_id)
        if rollout_path is None:
            return
        self.host.write_text_file(self._get_agent_dir() / TRANSCRIPT_PATH_FILENAME, str(rollout_path))

    def _read_root_session_id(self) -> str | None:
        """Return the persisted root ``codex_root_session`` id for this agent, or ``None``."""
        try:
            content = self.host.read_text_file(self._get_root_session_file_path())
        except FileNotFoundError:
            return None
        stripped = content.strip()
        return stripped or None

    def _persist_root_conversation(self, thread_id: str) -> None:
        """Persist ``thread_id`` as this agent's root, to BOTH pointer files.

        ``codex_root_session`` is what ``assemble_command``'s ``codex resume <id> --remote`` and
        the adopt/preserve machinery read; ``codex_app_server_thread`` is what the send/status bind
        path reads. The app-server thread id equals the rollout ``session_id``, so both hold the
        same value.
        """
        self.host.write_text_file(self._get_root_session_file_path(), thread_id)
        self._write_persisted_thread_id(thread_id)

    def _wait_for_app_server_ready(self, timeout: float) -> None:
        """Poll until the daemon is ready, or raise ``AgentStartError`` on timeout.

        On a local host readiness connects to the unix socket directly and completes
        the ``initialize`` handshake -- the strongest possible readiness signal. On a
        remote host (where the mngr process cannot reach the agent host's unix socket)
        it falls back to confirming the socket is present over the host shell.
        """
        socket_path = get_codex_app_server_socket_path(self._get_codex_home())
        try:
            wait_for(
                lambda: self._is_app_server_ready(socket_path),
                timeout=timeout,
                poll_interval=_READY_POLL_INTERVAL_SECONDS,
                error_message=f"codex app-server did not become ready within {timeout:.0f}s",
            )
        except TimeoutError as exc:
            reason = f"codex app-server did not become ready within {timeout:.0f}s (socket {socket_path})"
            raise AgentStartError(str(self.name), reason) from exc

    def _is_app_server_ready(self, socket_path: Path) -> bool:
        """Return whether the daemon is ready (WS handshake locally, socket presence remotely)."""
        if self.host.is_local:
            return _probe_app_server_ready(socket_path)
        return self._is_app_server_socket_present(socket_path)

    def _is_app_server_socket_present(self, socket_path: Path) -> bool:
        """Return whether the daemon's unix socket exists (checked over the host shell)."""
        result = self.host.execute_idempotent_command(
            f"test -S {shlex.quote(str(socket_path))} && echo ready", timeout_seconds=5.0
        )
        return result.success and result.stdout.strip() == "ready"

    def send_message(self, message: str) -> None:
        """Deliver ``message`` to the codex agent over the app-server (unchanged public contract).

        Replaces the send-keys paste+Enter+evidence-probe path. Over a short-lived
        per-call WebSocket connection to the daemon, this:

        1. connects + ``initialize`` (the handshake);
        2. resolves + binds the agent's root thread and reads its LIVE status so the
           idle-vs-busy decision is correct on a fresh connection (see
           :meth:`_bind_thread_for_send`);
        3. ``submit``s the message -- ``turn/start`` when idle (delivered as a new user
           turn) or ``turn/steer`` when a turn is running (parked into it) -- and closes.

        The stateless CLI agent object cannot hold a long-lived connection, and codex
        keeps the thread (and any running turn) loaded after the starting connection
        closes (verified live), so a short-lived connection is both sufficient and
        correct. A ``turn/steer`` on a fresh connection correctly parks into the running
        turn; a blind ``turn/start`` while busy would open a SECOND concurrent turn,
        which is why the live status is read first.

        Exceptions preserve the CLI's exit-code contract (mapped in
        ``libs/mngr/imbue/mngr/api/message.py``): a message that is not accepted raises
        :class:`SendMessageError`; a message that is delivered but leaves codex blocked
        on an approval/input it cannot self-clear raises
        :class:`MessageDeliveredButBlockedError`. The per-agent ``message.lock`` still
        serializes concurrent sends (its removal is a later, ledger-side phase).
        """
        with self._message_lock(), log_span("Sending message to codex agent {} (length={})", self.name, len(message)):
            client = self._open_app_server_client()
            try:
                self._bind_thread_for_send(client)
                disposition = self._submit_over_app_server(client, message)
                self._raise_if_delivered_but_blocked(client, disposition)
            finally:
                client.close()

    def _connect_app_server_transport(self) -> AppServerTransport:
        """Open a WebSocket transport to this agent's daemon socket (a test seam).

        Overridden in tests to inject a scripted in-memory transport, so ``send_message``
        is exercised end-to-end without a live daemon.
        """
        socket_path = get_codex_app_server_socket_path(self._get_codex_home())
        try:
            return connect_app_server_transport(socket_path)
        except (OSError, WebSocketException) as exc:
            raise SendMessageError(str(self.name), f"could not connect to the codex app-server: {exc}") from exc

    def _open_app_server_client(self) -> CodexAppServerClient:
        """Connect a client and complete the ``initialize`` handshake, or raise ``SendMessageError``."""
        transport = self._connect_app_server_transport()
        client = CodexAppServerClient(transport=transport)
        try:
            client.initialize(_APP_SERVER_CLIENT_NAME, _app_server_client_version())
        except (CodexAppServerError, OSError, WebSocketException) as exc:
            client.close()
            raise SendMessageError(str(self.name), f"codex app-server handshake failed: {exc}") from exc
        return client

    def _bind_thread_for_send(self, client: CodexAppServerClient) -> None:
        """Bind the agent's root thread and seed the client's active-turn state.

        The daemon may hold several loaded threads (the root plus any sub-agents), so the
        root is pinned by the persisted thread id when present; otherwise a single loaded
        thread is adopted (e.g. one the visible ``--remote`` TUI started), and with none
        loaded a fresh thread is started. After binding an existing thread the LIVE status
        is read so a running turn is steered (parked) rather than a second turn opened.
        """
        try:
            persisted_thread_id = self._read_persisted_thread_id()
            loaded_thread_ids = client.thread_loaded_list()
            if persisted_thread_id is not None and persisted_thread_id in loaded_thread_ids:
                client.bind_thread(persisted_thread_id)
            elif persisted_thread_id is not None:
                if not self._try_resume_thread(client, persisted_thread_id):
                    self._start_and_persist_thread(client)
                    return
            elif len(loaded_thread_ids) == 1:
                client.bind_thread(loaded_thread_ids[0])
                self._write_persisted_thread_id(loaded_thread_ids[0])
            else:
                self._start_and_persist_thread(client)
                return
            client.read_thread_status()
        except CodexAppServerError as exc:
            raise SendMessageError(str(self.name), f"could not bind the codex thread: {exc}") from exc

    def _try_resume_thread(self, client: CodexAppServerClient, thread_id: str) -> bool:
        """Reload a persisted-but-unloaded thread from its rollout; return whether it worked.

        The thread is not currently loaded (e.g. after a daemon restart), so it is
        reloaded from the on-disk rollout via ``thread/resume``. A brand-new thread with
        no persisted rollout yet errors (``-32600``); the caller then starts fresh.
        """
        try:
            client.thread_resume(thread_id, cwd=str(self.work_dir))
            return True
        except CodexAppServerError as exc:
            logger.debug("codex thread {} could not be resumed ({}); starting fresh", thread_id, exc)
            return False

    def _start_and_persist_thread(self, client: CodexAppServerClient) -> None:
        """Start a fresh thread (idle) and persist its id as this agent's root thread."""
        info = self._start_thread(client)
        self._write_persisted_thread_id(info.thread_id)

    def _start_thread(self, client: CodexAppServerClient) -> ThreadInfo:
        """``thread/start`` a fresh thread, on the account's default model if the pinned one is not offered."""
        return client.thread_start(cwd=str(self.work_dir), model=self._fallback_model_for_new_thread(client))

    def _fallback_model_for_new_thread(self, client: CodexAppServerClient) -> str | None:
        """The model to start a new thread on in place of the pinned ``model``, or ``None`` to keep the pin.

        ``None`` leaves the thread to the per-agent config.toml. A model list the daemon cannot
        produce is logged and keeps the pin: the send or create must not fail over it. A dead
        connection propagates, since the ``thread/start`` that would follow cannot succeed either.
        """
        pinned_model = self.agent_config.model
        if pinned_model is None or not self.agent_config.fall_back_to_account_default_model:
            return None
        try:
            offered_models = client.model_list(include_hidden=True)
        except TransportClosedError:
            raise
        except CodexAppServerError as exc:
            logger.warning(
                "could not read the codex account's models for {} ({}); starting on the pinned model {}",
                self.name,
                exc,
                pinned_model,
            )
            return None
        if any(offered.model == pinned_model for offered in offered_models):
            return None
        # codex marks exactly one entry of any non-empty list: the model it starts on with nothing configured.
        default_model = next((offered.model for offered in offered_models if offered.is_default), None)
        if default_model is None:
            logger.warning(
                "the codex account for {} does not offer the pinned model {} and marks no default model; "
                "starting on the pinned model",
                self.name,
                pinned_model,
            )
            return None
        logger.warning(
            "the codex account for {} does not offer the pinned model {}; starting on its default model {}",
            self.name,
            pinned_model,
            default_model,
        )
        return default_model

    def _submit_over_app_server(self, client: CodexAppServerClient, message: str) -> Disposition:
        """Submit ``message`` (mngr-minted client id); raise ``SendMessageError`` if not accepted."""
        client_id = _mint_client_id()
        try:
            return client.submit(message, client_id)
        except (CodexAppServerError, OSError, WebSocketException) as exc:
            raise SendMessageError(str(self.name), f"codex app-server did not accept the message: {exc}") from exc

    def _raise_if_delivered_but_blocked(self, client: CodexAppServerClient, disposition: Disposition) -> None:
        """Raise ``MessageDeliveredButBlockedError`` if a delivered message left codex blocked.

        Only a freshly-started turn can be immediately blocked on this send's behalf; a
        parked steer joins an already-running turn, whose blocking is that turn's concern.
        A message that is delivered but leaves codex parked on an approval/input it cannot
        self-clear (``thread/status`` ``active`` with ``waitingOnApproval`` /
        ``waitingOnUserInput``) is "delivered but blocked", which the CLI maps to a
        dedicated exit code -- distinct from a send that never landed. The status read is
        best-effort: a failure to read does not un-deliver the message.
        """
        if disposition.kind is not DispositionKind.STARTED:
            return
        try:
            thread_activity = client.read_thread_activity()
        except CodexAppServerError as exc:
            logger.debug("could not read codex thread status after send: {}", exc)
            return
        if thread_activity.is_blocked_on_input:
            raise MessageDeliveredButBlockedError(
                str(self.name),
                "message delivered, but codex is now blocked awaiting an approval or input mngr cannot clear",
            )

    def _read_persisted_thread_id(self) -> str | None:
        """Return the persisted root app-server thread id for this agent, or ``None``."""
        try:
            content = self.host.read_text_file(self._get_agent_dir() / APP_SERVER_THREAD_FILENAME)
        except FileNotFoundError:
            return None
        stripped = content.strip()
        return stripped or None

    def _write_persisted_thread_id(self, thread_id: str) -> None:
        """Persist ``thread_id`` as this agent's root app-server thread id."""
        self.host.write_text_file(self._get_agent_dir() / APP_SERVER_THREAD_FILENAME, thread_id)

    @property
    def is_common_transcript_enabled(self) -> bool:
        return self.agent_config.emit_common_transcript

    def get_raw_transcript_scripts(self) -> Mapping[str, str]:
        """Return the codex raw-transcript streamer (always provisioned)."""
        return {RAW_TRANSCRIPT_SCRIPT_NAME: _load_codex_resource_script(RAW_TRANSCRIPT_SCRIPT_NAME)}

    def get_common_transcript_scripts(self) -> Mapping[str, str]:
        """Return the codex common-transcript converter shell script and its python module."""
        return {
            name: _load_codex_resource_script(name)
            for name in (COMMON_TRANSCRIPT_SCRIPT_NAME, COMMON_TRANSCRIPT_CONVERT_SCRIPT_NAME)
        }

    def _get_codex_home(self) -> Path:
        """Per-agent ``CODEX_HOME`` (under the agent state dir)."""
        return get_codex_home(self._get_agent_dir())

    def _get_root_session_file_path(self) -> Path:
        """Per-agent file recording the root codex rollout ``session_id`` (for adopt/preserve).

        Written by ``record_session_pointers.sh`` at each turn boundary and by the
        adopt orchestrator's resume pointer; read by the adopt/preserve machinery to
        resolve which conversation a later agent resumes. Lives directly under the
        agent state dir so the hook's ``$MNGR_AGENT_STATE_DIR/{ROOT_SESSION_FILENAME}``
        and this path resolve to the same file.
        """
        return self._get_agent_dir() / ROOT_SESSION_FILENAME

    def preserve_session_state(self, host: OnlineHostInterface) -> None:
        preserve_agent_state(_codex_preserved_items(), self, host)

    def is_unattended_enabled(self) -> bool:
        return self.agent_config.auto_allow_permissions

    def get_permission_policy(self) -> Mapping[str, Any]:
        # codex's per-resource policy is its sandbox mode plus any approval_policy override.
        policy: dict[str, Any] = {"sandbox_mode": self.agent_config.sandbox_mode}
        if "approval_policy" in self.agent_config.config_overrides:
            policy["approval_policy"] = self.agent_config.config_overrides["approval_policy"]
        return policy

    def request_compaction(
        self,
        instructions: str | None = None,
        message_lock_timeout_seconds: float | None = None,
        expected_idle_since: datetime | None = None,
    ) -> None:
        """Perform context compaction on the Codex agent.

        Codex CLI does not accept additional instructions for compaction, so
        ``instructions`` is ignored.
        """
        with (
            self._message_lock(timeout_seconds=message_lock_timeout_seconds),
            log_span("Requesting context compaction for codex agent {}", self.name),
        ):
            current_idle_since = read_idle_since_for_compaction(self, self.name, expected_idle_since)
            try:
                client = self._open_app_server_client()
                try:
                    self._bind_thread_for_send(client)
                    client.thread_compact_start()
                except CodexAppServerError as exc:
                    raise SendMessageError(str(self.name), f"failed to request context compaction: {exc}") from exc
                finally:
                    client.close()
            finally:
                # Even if compaction fails, we still record it.
                # The goal of this is to be conservative around compaction: We want to avoid trying to compact an
                # agent over and over as part of `mngr autocompact` when compaction isn't going through.
                # We prefer in that case to just not compact, rather than continuously sending more compaction
                # requests to the agent.
                record_agent_compacted(self, idle_since=current_idle_since)

    def get_cache_ttl_minutes(self) -> int | None:
        """Return the Codex / OpenAI prompt cache TTL (30 minutes)."""
        return CODEX_DEFAULT_CACHE_TTL_MINUTES

    def get_context_tokens(self) -> int | None:
        """Return the total prompt context token count from the agent's most recent turn."""
        return get_agent_context_tokens(self)

    def get_idle_since(self) -> datetime | None:
        """Return the datetime when the agent became idle in the current turn, or None if active or compacted."""
        return get_agent_idle_since(self)

    def reconcile_installed_version(self, host: OnlineHostInterface, mngr_ctx: MngrContext) -> None:
        # With a pinned version, verify the installed codex matches (per version_mismatch) --
        # and skip the update check entirely, since prompting to update would defeat the pin.
        if self.agent_config.version is not None:
            self._verify_pinned_codex_version(host)
            return
        # Otherwise codex follows an update policy (ask / auto / never) rather than pinning a
        # version: a network-free check of the installed codex against its own recorded latest,
        # then the update_policy action. Best-effort and never fatal -- an outdated codex still runs.
        self._maybe_check_for_codex_update(host, self._resolve_user_codex_home(host), mngr_ctx)

    def _verify_pinned_codex_version(self, host: OnlineHostInterface) -> None:
        """Verify the installed codex matches ``config.version``, per ``config.version_mismatch``.

        Called only when a version is pinned. A mismatch means the wrong codex is on
        PATH (e.g. a pre-existing global install that ``check_installation`` left in
        place). Delegates to the shared verifier so codex matches the pin the same
        (scheme-agnostic) way as the other agents.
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
        return "codex"

    def get_install_command(self) -> str:
        version = self.agent_config.version
        package = f"@openai/codex@{version}" if version is not None else "@openai/codex"
        return f"npm i -g {shlex.quote(package)}"

    def on_destroy(self, host: OnlineHostInterface) -> None:
        """Preserve transcripts and session-id history before the state dir is deleted."""
        if self.agent_config.preserve_on_destroy:
            self.preserve_session_state(host)

    def _resolve_user_codex_home(self, host: OnlineHostInterface) -> Path:
        """Resolve the user's real ``CODEX_HOME`` over the host shell.

        Honors a ``CODEX_HOME`` override and falls back to ``$HOME/.codex``, read
        from the host shell (not ``Path.home()``) so the auth source is correct
        on remote hosts. This is the shared ``auth.json`` the per-agent token
        symlinks to.
        """
        result = host.execute_idempotent_command('printf %s "${CODEX_HOME:-$HOME/.codex}"', timeout_seconds=10.0)
        resolved = result.stdout.strip()
        if not result.success or not resolved:
            raise PluginMngrError(
                "Could not resolve the user's CODEX_HOME for codex provisioning "
                f"(exit_success={result.success}, stdout={result.stdout!r}); cannot locate the shared auth.json."
            )
        return Path(resolved)

    def _resolve_canonical_path(self, host: OnlineHostInterface, path: Path) -> str:
        """Resolve ``path`` to its canonical absolute form over the host shell.

        codex canonicalizes the cwd (resolving symlinks) before its project-trust
        lookup, so the trust key we seed must be canonical too (e.g. macOS
        ``/tmp`` -> ``/private/tmp``). Resolved on the host so it is correct
        remotely. Falls back to the input path string if resolution fails (the
        literal path is also one of codex's lookup keys).
        """
        quoted = shlex.quote(str(path))
        result = host.execute_idempotent_command(
            f"cd {quoted} 2>/dev/null && pwd -P || printf %s {quoted}", timeout_seconds=10.0
        )
        resolved = result.stdout.strip()
        return resolved or str(path)

    def provision(
        self,
        host: OnlineHostInterface,
        options: CreateAgentOptions,
        mngr_ctx: MngrContext,
    ) -> None:
        """Build the per-agent ``CODEX_HOME`` tree and install the transcript scripts.

        Steps:

        1. Resolve the user's real ``CODEX_HOME`` (the shared-auth source) and the
           canonical work-dir path (the trust key codex matches).
        2. Ensure the source repo is trusted (consent-gated; also gates the
           hook-review bypass) -- a clean ``SystemExit`` if consent is unavailable.
        3. Surface (and, if opted in, apply) a codex CLI update -- best-effort and
           never fatal (an outdated codex still runs).
        4. Build the per-agent ``CODEX_HOME`` (config.toml, hooks.json, the
           auth.json symlink, the NUX-skip marker).
        5. Install the transcript scripts, background supervisor, background task record writer and hook scripts under
           ``$MNGR_AGENT_STATE_DIR/commands/``.
        """
        if self.agent_config.check_installation:
            ensure_cli_installed(host, mngr_ctx, self.get_install_binary_name(), self.get_install_command())
        user_codex_home = self._resolve_user_codex_home(host)
        canonical_work_dir = self._resolve_canonical_path(host, self.work_dir)
        self._ensure_source_repo_trusted(host, user_codex_home, mngr_ctx)
        self.reconcile_installed_version(host, mngr_ctx)
        self._provision_codex_home(host, user_codex_home, canonical_work_dir)
        with mngr_ctx.concurrency_group.make_concurrency_group("codex_provisioning") as concurrency_group:
            provision_scripts_to_commands_dir(
                host,
                self._get_agent_dir(),
                self._build_command_scripts(is_common_transcript_written=self.is_common_transcript_enabled),
                concurrency_group,
            )

    def _build_command_scripts(self, *, is_common_transcript_written: bool) -> dict[str, str]:
        """The scripts mngr generates for this agent in its ``commands/`` dir, by name.

        codex_background_tasks.sh launches the common-transcript converter only when it finds
        it there, so an agent with the option off gets no converter.
        """
        scripts = {name: _load_codex_resource_script(name) for name in _ALWAYS_PROVISIONED_SCRIPT_NAMES}
        scripts.update(self.get_raw_transcript_scripts())
        if is_common_transcript_written:
            scripts.update(self.get_common_transcript_scripts())
        return scripts

    def get_upgrade_input_paths(self) -> tuple[Path, ...]:
        return (AGENT_DATA_RELATIVE_PATH, _HOOKS_RELATIVE_PATH, *_COMMON_TRANSCRIPT_SCRIPT_RELATIVE_PATHS)

    def get_upgrade_unsupported_detail(self, input_content_by_path: Mapping[Path, str | None]) -> str | None:
        """None when the stored launch command starts the supervisor, the app-server with hooks on at the socket this mngr connects to, and the hook trust step."""
        stored_launch_command = read_stored_launch_command(input_content_by_path[AGENT_DATA_RELATIVE_PATH])
        if (
            _BACKGROUND_TASKS_INVOCATION in stored_launch_command
            and self._build_daemon_invocation() in stored_launch_command
            and _TRUST_HOOKS_INVOCATION in stored_launch_command
        ):
            return None
        return (
            "its launch command does not start mngr's background tasks, codex's app-server with hooks on at the "
            "socket this mngr uses, and the step that trusts codex's hooks before its TUI"
        )

    def build_upgraded_files(self, input_content_by_path: Mapping[Path, str | None]) -> dict[Path, HarnessFileSpec]:
        """mngr's shared libs and scripts, the common-transcript converter only where the agent has it, and ``hooks.json`` when mngr's entries in it differ."""
        live_hooks_body = _parse_live_hooks_file(input_content_by_path[_HOOKS_RELATIVE_PATH])
        command_scripts = self._build_command_scripts(
            is_common_transcript_written=any(
                input_content_by_path[path] is not None for path in _COMMON_TRANSCRIPT_SCRIPT_RELATIVE_PATHS
            )
        )
        upgraded_files = {**build_shared_shell_lib_files(), **build_command_script_files(command_scripts)}
        upgraded_hooks = rebuild_codex_hooks_keeping_other_entries(live_hooks_body.get("hooks", {}))
        if upgraded_hooks == live_hooks_body.get("hooks"):
            return upgraded_files
        upgraded_hooks_content = serialize_codex_hooks({**live_hooks_body, "hooks": upgraded_hooks})
        return {
            **upgraded_files,
            _HOOKS_RELATIVE_PATH: HarnessFileSpec(content=upgraded_hooks_content, mode=_HOOKS_FILE_MODE),
        }

    def _build_developer_instructions(self, host: OnlineHostInterface) -> str | None:
        """Join this agent type's system-prompt additions into one blob, or None if there are none.

        The ``append_system_prompt`` blocks come first, in stack order, and the style body
        last. Codex has no output-style concept, so ``output_style`` reaches it as instruction
        text rather than a named setting: the style file's body is used **verbatim**,
        frontmatter block included, so a style reads identically whichever agent type runs
        it. Placing it last means it is the nearest instruction to the model, matching how a
        harness with a real output-style setting applies the style over the prompt.

        The style directory read here is ``.agents/output-styles`` -- the source of truth
        where styles are authored. (Claude validates against its own ``.claude/output-styles``
        instead, since that is the path it will read; the two are the same files.)
        """
        blocks: list[str] = [str(prompt) for prompt in self.agent_config.append_system_prompt]
        if self.agent_config.output_style is not None:
            styles_dir = get_shared_output_styles_dir(Path(self.work_dir))
            # Raises UserInputError, listing what is available, when the name has no match.
            blocks.append(
                resolve_output_style(self.agent_config.output_style, read_output_style_files(host, styles_dir))
            )
        if not blocks:
            return None
        return DEVELOPER_INSTRUCTIONS_SEPARATOR.join(blocks)

    def _provision_codex_home(
        self,
        host: OnlineHostInterface,
        user_codex_home: Path,
        canonical_work_dir: str,
    ) -> None:
        """Write the mngr-owned per-agent ``CODEX_HOME`` tree (idempotent each provision).

        Provisions the auth.json symlink, config.toml (model/sandbox/approval +
        the credential-store pin + the trusted work-dir + notice suppressors +
        overrides + the ``developer_instructions`` role/harness prompt), hooks.json,
        and the personality-migration NUX-skip marker. ``host.write_text_file`` creates
        intermediate dirs; codex-owned ``sessions/`` is left intact across re-provision.
        """
        codex_home = self._get_codex_home()
        self._provision_auth_symlink(host, user_codex_home, codex_home)

        approval_policy = _APPROVAL_POLICY_NEVER if self.is_unattended_enabled() else None
        config = build_codex_config(
            model=self.agent_config.model,
            model_reasoning_effort=self.agent_config.model_reasoning_effort,
            sandbox_mode=self.agent_config.sandbox_mode,
            approval_policy=approval_policy,
            trusted_projects=[canonical_work_dir],
            config_overrides=self.agent_config.config_overrides,
            log_dir=str(get_codex_tui_log_dir(codex_home)),
            developer_instructions=self._build_developer_instructions(host),
        )
        config_path = get_codex_config_path(codex_home)
        with log_span("Writing per-agent codex config to {}", config_path):
            host.write_text_file(config_path, serialize_codex_config(config))

        hooks_path = get_codex_hooks_path(codex_home)
        with log_span("Installing codex hooks at {}", hooks_path):
            host.write_text_file(hooks_path, serialize_codex_hooks(build_codex_hooks_config()))

        # Empty marker: codex skips the personality-migration prompt when it exists.
        host.write_text_file(get_codex_personality_migration_path(codex_home), "")

    def _provision_auth_symlink(self, host: OnlineHostInterface, user_codex_home: Path, codex_home: Path) -> None:
        """Symlink the per-agent ``auth.json`` to the shared user ``auth.json``.

        Always create the symlink, even when the shared file does not exist yet
        (a dangling symlink). codex writes ``auth.json`` in place (verified
        against source -- ``O_TRUNC``, no atomic rename), so the first agent's
        login writes *through* the symlink to the shared path, authenticating
        every agent and propagating refreshes (codex's refresh reloads the file
        first, so concurrent agents don't clobber each other). The
        ``cli_auth_credentials_store = "file"`` pin in config.toml keeps codex on
        the file store rather than a ``CODEX_HOME``-keyed keyring entry that would
        defeat sharing.
        """
        symlink_on_host(
            host,
            get_codex_auth_path(user_codex_home),
            get_codex_auth_path(codex_home),
            ensure_source_parent=True,
        )

    def _find_git_source_path(self, mngr_ctx: MngrContext) -> Path | None:
        """Find the source repo root for this agent's ``work_dir`` (or None if not in a repo).

        Delegates to the shared core helper. The source-repo root is the durable
        thing trust is persisted against, so a single grant covers every worktree
        of the same repo. Kept as a method so tests can override without
        monkeypatching.
        """
        return find_git_source_path(self.work_dir, mngr_ctx.concurrency_group)

    def _ensure_source_repo_trusted(
        self, host: OnlineHostInterface, user_codex_home: Path, mngr_ctx: MngrContext
    ) -> None:
        """Ensure the source repo is trusted, persisting durable trust to the user's global config.

        This single consent covers two things that are enabled together by
        trusting the workspace:

        * codex's first-launch folder-trust dialog (seeded per-agent in
          ``_provision_codex_home`` via ``[projects."<work_dir>"] trusted``), and
        * the ``--dangerously-bypass-hook-trust`` the launch command passes so
          mngr's lifecycle hooks run -- which, on a trusted workspace, also lets
          codex load any repo-local ``.codex/hooks.json`` unreviewed.

        Gating: source already trusted in the user's global ``config.toml`` ->
        no-op (consent previously given); ``auto_dismiss_dialogs_at_startup`` or
        ``mngr_ctx.is_auto_approve`` -> silent; interactive -> ``click.confirm``
        (default False); non-interactive without opt-in, or declined ->
        ``SystemExit(1)``. We never run an agent on untrusted code, or bypass
        codex's hook review, without the user's say-so.

        ``SystemExit`` (not ``UserInputError``) because ``provision_agent`` wraps
        its body in a ``ConcurrencyExceptionGroup`` that re-raises
        ``BaseException`` unwrapped but turns ``Exception`` into a noisy
        auto-diagnostics traceback.
        """
        user_config_path = get_codex_config_path(user_codex_home)
        existing_config = read_codex_config(host, user_config_path)

        source_path = self._find_git_source_path(mngr_ctx) or self.work_dir
        canonical_source = self._resolve_canonical_path(host, source_path)
        if is_project_trusted(existing_config, canonical_source):
            logger.debug("Source {} already trusted in {}", canonical_source, user_config_path)
            return

        if not (self.agent_config.auto_dismiss_dialogs_at_startup or mngr_ctx.is_auto_approve):
            if not mngr_ctx.is_interactive:
                logger.error(
                    "Source directory {} is not trusted by the Codex CLI. mngr will not silently "
                    "run a codex agent on untrusted code (which also bypasses codex's hook review). "
                    "Re-run interactively to be prompted, re-run with `--yes`, or set "
                    "`auto_dismiss_dialogs_at_startup = true` on the codex agent type.",
                    canonical_source,
                )
                raise SystemExit(1)
            if not self._prompt_user_to_trust_workspace(Path(canonical_source), user_config_path):
                logger.error("User declined to trust {}. Aborting agent creation.", canonical_source)
                raise SystemExit(1)

        merged = merge_project_trust(existing_config, canonical_source)
        if merged is not None:
            with log_span("Persisting trusted source repo {} in {}", canonical_source, user_config_path):
                # The user's own config: written in place so a dotfiles symlink stays one.
                host.write_text_file(user_config_path, serialize_codex_config(merged), is_atomic=False)

    def _prompt_user_to_trust_workspace(self, source_path: Path, config_path: Path) -> bool:
        """Prompt to trust the source repo (and allow the codex hook-review bypass).

        Refers to the *source* directory (git repo root, or the bare work_dir)
        so the user sees a stable path across worktrees. Defaults to False so a
        stray Enter never grants trust. Exposed as a method so tests can override
        without monkeypatching.
        """
        logger.info(
            "\nSource directory {} is not yet trusted by the Codex CLI.\n"
            "To run a codex agent here, mngr needs to:\n"
            "  - add a trust entry for this directory to {}, and\n"
            "  - run codex with `--dangerously-bypass-hook-trust` so mngr's lifecycle hooks\n"
            "    work (this also lets codex run any repo-local .codex/hooks.json unreviewed).\n",
            source_path,
            config_path,
        )
        return click.confirm(
            f"Trust {source_path} and allow mngr to run codex with its hook review bypassed?",
            default=False,
        )

    def _maybe_check_for_codex_update(
        self, host: OnlineHostInterface, user_codex_home: Path, mngr_ctx: MngrContext
    ) -> None:
        """Surface (and optionally apply) a codex CLI update at provision.

        mngr disables codex's own ``check_for_update_on_startup`` (its blocking
        "Update available!" prompt would intercept the first pasted message), so this
        is the well-behaved replacement: a network-free check (codex's own
        ``version.json`` vs ``codex --version``) that always runs, plus -- when
        outdated -- the action chosen by ``update_policy``: an automatic ``codex
        update`` (``AUTO``), an interactive prompt on an attended local run else a
        notice (``ASK``), or just a non-blocking notice (``NEVER``). Updating is
        optional -- an outdated codex still runs -- so, unlike workspace trust, a
        declined, never, or non-interactive case never aborts provisioning, and any
        probe/parse failure is swallowed (debug-logged) so the check never blocks.
        """
        installed, latest = self._read_codex_versions(host, user_codex_home)
        if installed is None or latest is None:
            logger.debug(
                "Could not determine codex version (installed={!r}, latest={!r}); skipping update check.",
                installed,
                latest,
            )
            return
        if not is_codex_update_available(installed, latest):
            logger.debug("codex CLI is up to date (installed {}).", installed)
            return
        self._handle_codex_update_available(host, installed, latest, mngr_ctx)

    def _read_codex_versions(self, host: OnlineHostInterface, user_codex_home: Path) -> tuple[str | None, str | None]:
        """Resolve ``(installed, latest)`` codex versions over the host in one round-trip.

        ``installed`` comes from ``codex --version``; ``latest`` from the
        ``latest_version`` codex itself recorded in ``<user_codex_home>/version.json``
        (no network call). Either is None when it cannot be determined (codex not
        installed, no cache yet, an unparseable value), and the caller then skips the
        check. Exposed as a method so tests can inject versions without a real codex.
        """
        base = str(self.agent_config.command)
        quoted_cache = shlex.quote(str(get_codex_version_cache_path(user_codex_home)))
        # One command: the installed version, a sentinel, then the version cache
        # (empty if absent). ``2>/dev/null`` hides a missing-codex error and
        # ``cat ... || true`` keeps a missing cache non-fatal, so the probe still
        # exits 0 and we fall through to "could not determine" rather than failing.
        probe = (
            f"{base} --version 2>/dev/null; "
            f"printf '%s\\n' {shlex.quote(_VERSION_SPLIT_SENTINEL)}; "
            f"cat {quoted_cache} 2>/dev/null || true"
        )
        result = host.execute_idempotent_command(probe, timeout_seconds=30.0)
        if not result.success:
            logger.debug("codex version probe failed (stderr={!r}); skipping update check.", result.stderr)
            return None, None
        version_text, _, cache_text = result.stdout.partition(_VERSION_SPLIT_SENTINEL)
        return parse_codex_cli_version(version_text), self._parse_latest_codex_version(cache_text)

    def _parse_latest_codex_version(self, cache_text: str) -> str | None:
        """Parse the ``latest_version`` out of codex's ``version.json`` text, or None.

        A blank cache (file absent) yields None silently -- the normal fresh-install
        case. Malformed JSON is surfaced at warning level (it is codex-managed machine
        state, so corruption is abnormal) and then skipped.
        """
        stripped = cache_text.strip()
        if not stripped:
            return None
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError as exc:
            logger.warning("codex version cache is not valid JSON ({}); skipping update check.", exc)
            return None
        if not isinstance(parsed, Mapping):
            return None
        return extract_latest_codex_version(parsed)

    def _handle_codex_update_available(
        self, host: OnlineHostInterface, installed: str, latest: str, mngr_ctx: MngrContext
    ) -> None:
        """Apply or surface an available codex update, per ``update_policy``.

        ``AUTO`` -> run ``codex update`` with no prompt. ``ASK`` -> prompt to update
        only on an *attended* run (a local host driven from an interactive terminal,
        and not ``--yes``); in every other case (``--yes``, non-interactive, or an
        *unattended* remote/deploy host) just log a non-blocking notice. ``NEVER`` ->
        only the notice. We never mutate the *global* codex install at provision
        without ``AUTO`` or an interactive yes.

        Unattended is keyed off ``not host.is_local`` -- mirroring the claude plugin's
        ``is_unattended`` -- so provisioning a *remote* codex agent from a local tty
        never prompts (and never silently upgrades the remote's global install), even
        though the local terminal is interactive. (``--yes`` clears blocking
        prerequisites like trust, but an optional global upgrade is heavier, so it is
        gated on ``AUTO`` alone, not on auto-approve.)
        """
        # Attended = a local host driven from an interactive terminal. A remote/deploy
        # host is unattended even when the local stdout is a tty, so it never prompts.
        is_attended = mngr_ctx.is_interactive and host.is_local
        policy = self.agent_config.update_policy
        should_update = policy is CodexUpdatePolicy.AUTO
        if policy is CodexUpdatePolicy.ASK and is_attended and not mngr_ctx.is_auto_approve:
            should_update = self._prompt_user_to_update_codex(installed, latest)
        if should_update:
            self._run_codex_update(host, installed, latest)
            return
        logger.warning(
            "A newer codex CLI is available ({} -> {}). Run `codex update` to upgrade, or set "
            '`update_policy = "AUTO"` on the codex agent type to have mngr do it. (mngr disables '
            "codex's own blocking startup update prompt, so it won't interrupt the agent.)",
            installed,
            latest,
        )

    def _prompt_user_to_update_codex(self, installed: str, latest: str) -> bool:
        """Prompt to run ``codex update`` now. Defaults to False (no stray upgrade).

        Exposed as a method so tests can override without driving click.confirm.
        """
        logger.info(
            "\nA newer codex CLI is available: you're on {}, latest is {}.\n"
            "`codex update` self-detects your install method (brew/npm/standalone) and upgrades.\n",
            installed,
            latest,
        )
        return click.confirm(f"Update codex now ({installed} -> {latest})?", default=False)

    def _run_codex_update(self, host: OnlineHostInterface, installed: str, latest: str) -> None:
        """Run ``codex update`` over the host (best-effort; never fatal).

        ``codex update`` self-detects the install method and shells out to the right
        updater (``brew upgrade --cask codex`` for brew, ``npm i -g`` for npm, the curl
        installer for standalone); for an install it cannot update it prints its own
        "update manually" guidance and exits non-zero, which we surface as a warning. A
        failed update must not abort agent creation -- the (outdated) codex still works.
        Exposed as a method so tests can override it without invoking codex.
        """
        update_command = f"{self.agent_config.command} update"
        with log_span("Updating codex CLI {} -> {} via `codex update`", installed, latest):
            result = host.execute_idempotent_command(update_command, timeout_seconds=600.0)
        if result.success:
            logger.info("codex update completed (was {}, latest {}).", installed, latest)
        else:
            logger.warning(
                "`codex update` did not complete (stderr={!r}); continuing with codex {}. "
                "You may need to update manually (e.g. `brew upgrade --cask codex`).",
                result.stderr.strip(),
                installed,
            )

    def _build_background_tasks_command(self) -> str:
        """Shell snippet that launches the backgrounded transcript supervisor.

        One backgrounded subshell owns the streamer + converter lifecycle
        (pidfile-deduped, restart-on-death), so replaying the command on restart
        is safe.
        """
        return f"{_BACKGROUND_TASKS_INVOCATION} {PANE_SESSION_NAME_SHELL_EXPRESSION} ) &"

    def _build_daemon_invocation(self) -> str:
        """The end of the daemon's command: its hook flags, the subcommand and the socket it listens on."""
        socket_url = shlex.quote(f"unix://{get_codex_app_server_socket_path(self._get_codex_home())}")
        return f"{_DAEMON_HOOK_FLAGS} app-server --listen {socket_url}"

    def upgrade_stored_command(self, command: CommandString) -> CommandString:
        upgraded = upgrade_literal_session_name_argument(command, _BACKGROUND_TASKS_INVOCATION)
        return CommandString(upgrade_app_server_window_spawn(upgraded))

    def assemble_command(
        self,
        host: OnlineHostInterface,
        agent_args: tuple[str, ...],
        command_override: CommandString | None,
        initial_message: str | None = None,
    ) -> CommandString:
        """Build the full launch command (the app-server drive).

        The primary window runs the visible ``codex --remote`` TUI; a hidden sidecar
        window in the same session runs the ``codex app-server`` daemon it connects to.
        Composition of the primary-window command (left to right):

        1. ``( bash codex_background_tasks.sh <session> ) &`` -- backgrounded
           transcript supervisor (scoped to ``&`` so the foreground process is codex).
        2. ``mkdir -p <TUI-log dir>`` + ``cd <work_dir>`` -- ensure dirs, and codex's
           cwd becomes the (trusted) work dir.
        3. ``{ <stamp-process-start>; rm -f <hook_trust.log>; rm -f <sock>; <spawn daemon
           window>; <wait for sock>; <trust hooks>; env CODEX_HOME=<home> codex --remote
           unix://<sock>; }`` -- clear the last launch's hook trust outcome and the stale
           socket, spawn the daemon as the FOREGROUND process of a detached sidecar
           window (so ``tmux kill-session`` reaps it -- no orphan daemons, no leaked
           sockets), wait (bounded) for the socket, trust the hooks codex would ask to review
           (its output moved to ``hook_trust.log`` once it ends), then run the visible ``--remote`` TUI
           in the foreground (what ``connect``/open-terminal attaches to, what
           ``capture_pane_content`` reads, and what process detection matches -- still
           ``codex``).

        The daemon window runs ``codex app-server --listen unix://<sock>`` under the
        per-agent ``CODEX_HOME``. ``codex --remote`` does not exit when its daemon dies (it
        keeps trying to reconnect), so each window ends the other: the daemon's window ends the
        TUI once the daemon exits, and the primary window closes the daemon's window once the TUI
        exits. Either way the agent reads DONE (no auto-respawn; a send or ``mngr start --restart``
        relaunches both). The lifecycle probe also reads a missing daemon window as DONE, for a
        TUI the daemon's window could not end.

        The supervisor clears the turn and dialog markers a previous process left. The
        process-start stamp is retained (the system_interface activity tracker uses its
        mtime as a stale-tail gate). The primary window resumes the persisted root conversation with
        ``codex resume <root_session_id> --remote`` (self-healing: fresh ``codex --remote`` when
        there is no persisted root), after a bounded wait for mngr to write ``codex_root_session``.

        Bash precedence: ``A & B && C`` parses as ``A &`` then ``B && C``, so the
        supervisor subshell is backgrounded while ``mkdir`` / ``cd`` / the codex group
        form the foreground chain.
        """
        codex_home = self._get_codex_home()
        base = str(command_override) if command_override is not None else str(self.agent_config.command)
        socket_path = get_codex_app_server_socket_path(codex_home)
        socket_url = shlex.quote(f"unix://{socket_path}")
        quoted_socket = shlex.quote(str(socket_path))

        # cli_args + agent_args are threaded to the engine (the daemon) as top-level
        # codex flags, before the ``app-server`` subcommand.
        extra_args = list(self.agent_config.cli_args) + [shlex.quote(arg) for arg in agent_args]
        extra_str = (" " + " ".join(extra_args)) if extra_args else ""

        background_cmd = self._build_background_tasks_command()
        # Make the TUI-log dir too, so codex's file layer can open the heartbeat log.
        mkdir_cmd = f"mkdir -p {shlex.quote(str(get_codex_tui_log_dir(codex_home)))}"
        cd_cmd = f"cd {shlex.quote(str(self.work_dir))}"
        home_env = f"env CODEX_HOME={shlex.quote(str(codex_home))}"
        # RUST_LOG=...,codex_otel=info makes codex-core (in the daemon) write
        # `codex.sse_event` delta lines into the TUI log (log_dir is set in config.toml);
        # the system_interface still tails those during the migration.
        daemon_env = f"{home_env} RUST_LOG={shlex.quote(RUST_LOG_VALUE)}"

        # Stamp the process-start boundary on every launch/resume (activity-tracker mtime gate).
        state = "$MNGR_AGENT_STATE_DIR"
        process_started_cmd = f'touch "{state}/{PROCESS_STARTED_MARKER_FILENAME}" 2>/dev/null || true'

        # Create the agent's private socket directory (codex refuses a parent other users can write
        # to) and remove any stale socket a prior run left behind before the daemon binds.
        prepare_socket_cmd = f"mkdir -p -m 700 {shlex.quote(str(socket_path.parent))} && rm -f {quoted_socket}"

        # The daemon runs as the foreground process of a detached sidecar window in the
        # SAME session, so `tmux kill-session` reaps it. It is not `exec`ed: the window's
        # shell outlives it to end the TUI (_END_TUI_AFTER_DAEMON_EXIT), then the window closes.
        #
        # The daemon is where TURNS run, so it is where codex fires its hooks (the
        # UserPromptSubmit marker writer that records the live rollout path, the PreToolUse
        # policy hooks, ...). Those hooks are invoked as `bash "$MNGR_AGENT_STATE_DIR/..."`
        # and `bash "$MNGR_AGENT_WORK_DIR/..."`, so they need the agent env. The primary
        # window gets that env because mngr prefixes its launch command with the same source
        # step; this detached sidecar window is spawned by `tmux new-window` with a bare
        # environment, so without this prefix every hook resolves to a nonexistent path and
        # dies (exit 127) -- which silently breaks the transcript marker (empty web chat) and
        # the safety hooks. Source the host + agent env here so the daemon and its hook
        # children inherit it (the source paths are absolute, so a bare window can run them).
        source_env_prefix = host.build_source_env_prefix(self)
        # Capture the daemon's own stdout/stderr to a per-agent log so a daemon that dies on
        # launch (bad env, codex startup error) leaves a diagnosable trace instead of a window
        # that silently closes. Absolute path (computed here), since the bare sidecar window has no
        # agent env until ``source_env_prefix`` runs -- and the redirect must also catch a failure
        # in that prefix or the ``cd``.
        daemon_log = shlex.quote(str(self._get_agent_dir() / "app_server.log"))
        daemon_cmd = (
            f"{{ {source_env_prefix}{cd_cmd} && {daemon_env} {base}{extra_str} "
            f"{self._build_daemon_invocation()} ; }} > {daemon_log} 2>&1; {_END_TUI_AFTER_DAEMON_EXIT}"
        )
        spawn_daemon_cmd = f"{_APP_SERVER_WINDOW_SPAWN_PREFIX} {shlex.quote(daemon_cmd)}"

        # Wait (bounded) for the daemon's socket so window start-order is irrelevant.
        wait_for_socket_cmd = (
            f"__mngr_i=0; while [ ! -S {quoted_socket} ] && "
            f'[ "$__mngr_i" -lt {_SOCKET_WAIT_POLLS} ]; do sleep {_SOCKET_WAIT_INTERVAL_SECONDS}; '
            "__mngr_i=$((__mngr_i+1)); done"
        )
        hook_trust_log = f'"{state}/{_HOOK_TRUST_LOG_FILENAME}"'
        partial_hook_trust_log = f'"{state}/{_HOOK_TRUST_LOG_FILENAME}.partial"'
        clear_hook_trust_log_cmd = f"rm -f {hook_trust_log}"
        trust_hooks_cmd = f"{_TRUST_HOOKS_INVOCATION} > {partial_hook_trust_log} 2>&1; mv -f {partial_hook_trust_log} {hook_trust_log}"
        # Wait (bounded) for mngr to persist the root session id before the TUI launches, so the
        # visible window attaches to the ONE root conversation. On create, ``wait_for_ready_signal``
        # writes ``codex_root_session`` after the daemon is ready (which happens in parallel with
        # this window's wait -- no deadlock, the handshake uses the sidecar daemon's socket). On
        # resume the file already exists, so this passes immediately. If it never appears (a
        # degraded create where establishment failed, or a remote host), the wait times out and the
        # TUI launches fresh -- self-healing, never a hang.
        quoted_root_file = shlex.quote(str(self._get_root_session_file_path()))
        wait_for_root_id_cmd = (
            f"__mngr_j=0; while [ ! -s {quoted_root_file} ] && "
            f'[ "$__mngr_j" -lt {_SOCKET_WAIT_POLLS} ]; do sleep {_SOCKET_WAIT_INTERVAL_SECONDS}; '
            "__mngr_j=$((__mngr_j+1)); done"
        )
        # The visible TUI, in the foreground of the primary window: a self-healing
        # ``codex resume <root_session_id> --remote`` that attaches to the persisted root thread
        # (the daemon cold-loads it from its rollout), falling back to a fresh ``codex --remote``
        # only when there is genuinely no persisted root. Mirrors pi's ``pi --session <file>`` /
        # claude's ``--resume`` chain, so ``stop`` -> ``start`` returns to the same conversation.
        #
        # ``--dangerously-bypass-hook-trust`` asks the daemon to run hooks without trust on the threads
        # this TUI starts or resumes, but does not skip the startup review of a ``codex resume`` against it.
        remote_base = f"{home_env} {base}"
        remote_tail = f"--remote {socket_url} --dangerously-bypass-hook-trust"
        remote_cmd = (
            f"__mngr_sid=$(cat {quoted_root_file} 2>/dev/null || true); "
            f'if [ -n "$__mngr_sid" ]; then {remote_base} resume "$__mngr_sid" {remote_tail}; '
            f"else {remote_base} {remote_tail}; fi"
        )

        return CommandString(
            f"{background_cmd} {mkdir_cmd} && {cd_cmd} "
            f"&& {{ {process_started_cmd}; {clear_hook_trust_log_cmd}; {prepare_socket_cmd}; "
            f"{spawn_daemon_cmd}; {wait_for_socket_cmd}; {trust_hooks_cmd}; {wait_for_root_id_cmd}; {remote_cmd}; "
            f"{_CLOSE_DAEMON_WINDOW_AFTER_TUI_EXIT} ; }}"
        )

    def on_after_provisioning(
        self,
        host: OnlineHostInterface,
        options: CreateAgentOptions,
        mngr_ctx: MngrContext,
    ) -> None:
        """Adopt an existing codex session so the new agent resumes its conversation."""
        self.adopt_session(host, options, mngr_ctx)

    def adopt_session(
        self,
        host: OnlineHostInterface,
        options: CreateAgentOptions,
        mngr_ctx: MngrContext,
    ) -> None:
        """Adopt existing codex conversation(s) into this newly provisioned agent.

        Two sources, combined via the shared ``adopt_sessions`` orchestrator:

        - ``--adopt`` (``options.adopt_session``, the tuple of values passed to the
          command-global ``multiple=True`` flag): each value (a codex session id or an
          absolute rollout ``.jsonl`` path) is resolved to a
          ``(session_id, source_sessions_dir)`` (see ``_resolve_adopt_session``) and its
          source ``sessions/`` tree is copied into this agent's ``CODEX_HOME/sessions``.
          Rollouts are date-nested, so multiple values coexist; each rollout's cwd is
          rebound to this agent's work dir.

        - ``--from <agent>`` (``options.source_agent_state_location``): a generic clone that
          copies the source workspace but *not* the source agent's state dir. The source's
          native session store is transferred in, and its most-recent rollout rebound.

        The session actually resumed -- via the resume pointer (``codex_root_session``) that
        ``assemble_command``'s prelude reads -- is the ``--from`` clone's when given, else the
        last ``--adopt`` value; any others are left available for codex's own session
        switcher. With neither option set, nothing is adopted (fresh start). Rebinding a
        rollout rewrites its recorded cwd to this agent's work dir so ``codex resume`` does
        not pop the working-directory modal.
        """
        adopt_sessions(
            options.adopt_session,
            options.source_agent_state_location,
            copy_explicit=lambda arg: self._copy_explicit_codex_session(host, arg, mngr_ctx),
            copy_clone=lambda location: self._copy_cloned_codex_session(host, location),
            resume=lambda session_id: self._write_codex_resume_pointer(host, session_id),
        )

    def _copy_explicit_codex_session(self, host: OnlineHostInterface, adopt_arg: str, mngr_ctx: MngrContext) -> str:
        """Resolve an explicit ``--adopt`` value, copy its ``sessions/`` tree in, rebind its cwd.

        Additive: each call copies one resolved source ``sessions/`` tree into this agent's
        ``CODEX_HOME/sessions``. Rollouts are date-nested, so multiple ``--adopt`` values
        coexist. Returns the resolved session id; the orchestrator decides which is resumed.
        """
        user_codex_home = self._resolve_user_codex_home(host)
        session_id, source_sessions_dir = _resolve_adopt_session(adopt_arg, mngr_ctx, user_codex_home)
        dest_sessions_dir = self._get_codex_home() / "sessions"
        with log_span("Adopting codex session {}", session_id):
            host.copy_directory(host, source_sessions_dir, dest_sessions_dir)
            self._rebind_adopted_rollout_cwd(host, dest_sessions_dir, session_id)
        logger.info("Adopted codex session {} into agent {}", session_id, self.id)
        return session_id

    def _copy_cloned_codex_session(self, host: OnlineHostInterface, source_location: HostLocation) -> str | None:
        """Transfer the cloned source agent's native session store in, rebind its latest rollout.

        Transfers the source's native session store (the same relpath the agent preserves
        and scans) into this agent's state dir, and rebinds the source's most-recent rollout
        cwd. Returns the discovered session id, or ``None`` when there is nothing to resume.

        The clone's session id is read from the *source* store (which holds only the source
        agent's own sessions), not the merged destination store: any ``--adopt`` sessions the
        orchestrator copied in first were rewritten by their cwd-rebind (bumping their mtime to
        "now"), so an ``ls -t`` over the destination could rank one of them ahead of the clone's
        older transferred rollout and resume the wrong session.

        Warns and returns ``None`` when the source has no session store, or the store holds no
        rollout: a ``--from`` clone is fundamentally a workspace clone, so carrying the session
        forward is a bonus -- an empty source falls back to a fresh start (or the last
        ``--adopt``), not a hard failure.
        """
        source_sessions_dir = source_location.path / _AGENT_SESSIONS_RELPATH
        if not source_location.host.path_exists(source_sessions_dir):
            logger.warning("clone source agent {} has no codex session store to resume", source_location.path)
            return None
        session_id = self._find_latest_session_id(source_location.host, source_sessions_dir)
        if session_id is None:
            logger.warning("no rollout found in codex session store at {}", source_sessions_dir)
            return None
        transfer_cloned_agent_session_store(host, self._get_agent_dir(), source_location, _AGENT_SESSIONS_RELPATH)
        dest_sessions_dir = self._get_codex_home() / "sessions"
        with log_span("Adopting cloned codex session {}", session_id):
            self._rebind_adopted_rollout_cwd(host, dest_sessions_dir, session_id)
        logger.info("Adopted cloned codex session {} into agent {}", session_id, self.id)
        return session_id

    def _write_codex_resume_pointer(self, host: OnlineHostInterface, session_id: str) -> None:
        """Write ``session_id`` to ``codex_root_session`` so the launch prelude resumes it.

        The resume pointer ``assemble_command``'s prelude reads. Called once by the
        ``adopt_sessions`` orchestrator on the single session it selects to resume.
        """
        host.write_text_file(self._get_root_session_file_path(), session_id)

    def _find_latest_session_id(self, host: OnlineHostInterface, sessions_dir: Path) -> str | None:
        """Return the session id of the most-recent rollout under ``sessions_dir``, or None.

        Codex files rollouts under ``sessions/YYYY/MM/DD/`` as
        ``rollout-<timestamp>-<id>.jsonl``; ``find ... | xargs -r ls -t`` walks the date
        nesting and picks the newest by mtime, and its trailing UUID is the id codex
        resumes by. Resolved over the host shell (a recursive ``find``, not a globstar
        glob) so it works remotely and under any shell. ``|| true`` keeps an empty store
        non-fatal; ``xargs -r`` (``--no-run-if-empty``) is required because GNU xargs would
        otherwise run ``ls -t`` with no args (listing the cwd) when ``find`` matches nothing.
        """
        quoted_dir = shlex.quote(str(sessions_dir))
        result = host.execute_idempotent_command(
            f"find {quoted_dir} -type f -name 'rollout-*.jsonl' -print0 2>/dev/null "
            "| xargs -0 -r ls -t 2>/dev/null | head -n1 || true",
            timeout_seconds=10.0,
        )
        latest = result.stdout.strip()
        if not latest:
            return None
        return _session_id_from_rollout_path(Path(latest))

    def _rebind_adopted_rollout_cwd(self, host: OnlineHostInterface, sessions_dir: Path, session_id: str) -> None:
        """Rewrite the recorded cwd in the adopted rollout to this agent's work dir.

        Codex resumes by id and compares the rollout's recorded cwd against the actual
        cwd; a mismatch (always, when adopting into a fresh worktree) pops the "Choose
        working directory to resume this session" modal. Rewriting every ``payload.cwd``
        in the adopted rollout removes the mismatch. The work dir is resolved through
        symlinks on the host so it matches the path codex canonicalizes its cwd to.

        Codex writes exactly one rollout file per session id, so a single read/rewrite/
        write suffices (no per-file upload loop).
        """
        new_cwd = self._resolve_canonical_path(host, self.work_dir)
        rollout_path = self._find_adopted_rollout_path(host, sessions_dir, session_id)
        if rollout_path is None:
            logger.warning(
                "Adopted codex session {} has no rollout file under {}; the resume modal may appear.",
                session_id,
                sessions_dir,
            )
            return
        original = host.read_text_file(rollout_path)
        host.write_text_file(rollout_path, self._rewrite_rollout_text_cwd(original, new_cwd, rollout_path))

    def _rewrite_rollout_text_cwd(self, rollout_text: str, new_cwd: str, rollout_path: Path) -> str:
        """Rewrite every recorded ``payload.cwd`` in a rollout JSONL to ``new_cwd``.

        Parses each JSONL line, applies the pure per-record rewrite, and rejoins
        (preserving a trailing newline). A malformed line is passed through unchanged
        but logged at warning level: the rollout is codex-owned state, so we never drop
        content we cannot parse, but surface the corruption rather than swallow it.
        """
        has_trailing_newline = rollout_text.endswith("\n")
        rewritten_lines: list[str] = []
        for line in rollout_text.splitlines():
            if not line.strip():
                rewritten_lines.append(line)
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError as exc:
                logger.warning("Skipping unparseable line in adopted rollout {}: {}", rollout_path, exc)
                rewritten_lines.append(line)
                continue
            if isinstance(record, Mapping):
                rewritten_lines.append(json.dumps(rewrite_rollout_record_cwd(record, new_cwd)))
            else:
                rewritten_lines.append(line)
        result = "\n".join(rewritten_lines)
        if has_trailing_newline and result:
            result += "\n"
        return result

    def _find_adopted_rollout_path(
        self, host: OnlineHostInterface, sessions_dir: Path, session_id: str
    ) -> Path | None:
        """Return the copied rollout JSONL path for ``session_id``, or None if absent.

        Codex files rollouts under ``sessions/YYYY/MM/DD/`` and embeds the id in the
        filename (``rollout-<timestamp>-<id>.jsonl``), so a recursive name glob finds it
        regardless of date nesting. Resolved over the host shell so it works remotely. A
        session id maps to a single rollout file; the first match is returned.
        """
        quoted_dir = shlex.quote(str(sessions_dir))
        pattern = shlex.quote(f"rollout-*-{session_id}.jsonl")
        result = host.execute_idempotent_command(
            f"find {quoted_dir} -type f -name {pattern} 2>/dev/null || true", timeout_seconds=10.0
        )
        for line in result.stdout.splitlines():
            if line.strip():
                return Path(line.strip())
        return None


# Per-agent codex sessions store, as a rel-path under the agent state dir. Both live
# local mngr agents (``agents/<id>/...``) and preserved agents
# (``preserved/<name>--<id>/...``) mirror this layout, so an adopt argument can be
# resolved against either (matching ``SESSIONS_RELATIVE_PATH``).
_AGENT_SESSIONS_RELPATH: Final[Path] = Path(SESSIONS_RELATIVE_PATH)


def _mngr_session_dirs(mngr_ctx: MngrContext) -> list[Path]:
    """Return the per-agent codex ``sessions`` directories on the local host.

    Scans both live local mngr agents (``<host_dir>/agents/<id>/...``) and preserved
    agents (``<host_dir>/preserved/<name>--<id>/...``; see ``preserve_session_state``),
    each of which stores its rollout JSONLs under
    ``plugin/codex/home/sessions/``.

    Only the local host dir is scanned: an adopted session's files are copied onto the
    destination host from a path that must already be reachable as a local source, so
    remote agents' session dirs are not searched here (mirrors the claude plugin).
    """
    local_host_dir = Path(mngr_ctx.config.default_host_dir).expanduser()
    return iter_agent_session_paths(local_host_dir, _AGENT_SESSIONS_RELPATH)


def _resolve_adopt_session(adopt_session_arg: str, mngr_ctx: MngrContext, user_codex_home: Path) -> tuple[str, Path]:
    """Resolve a codex adopt argument to a ``(session_id, source_sessions_dir)`` pair.

    Accepts either:

    - An absolute path to a rollout ``.jsonl`` file (its ``<uuid>`` is the session id;
      the returned source dir is the ``sessions/`` root so the whole date-nested tree
      copies, matching how codex files rollouts).
    - A bare session id, searched (across *all of*) the user-native store
      (``<user_codex_home>/sessions``), every live local mngr agent's per-agent
      ``sessions/`` dir, and every preserved agent's ``sessions/`` dir. A rollout
      filename embeds the id as ``rollout-<timestamp>-<id>.jsonl``, so the id is
      matched by globbing ``**/rollout-*-<id>.jsonl``. An id matching in more than one
      store is rejected as ambiguous (the user must pass the full ``.jsonl`` path).

    Returns ``(session_id, source_sessions_dir)`` where ``source_sessions_dir`` is the
    ``sessions/`` root to copy into the new agent's ``CODEX_HOME/sessions``.
    """
    if adopt_session_arg.endswith(".jsonl"):
        rollout_file = Path(adopt_session_arg).resolve()
        if not rollout_file.exists():
            raise UserInputError(f"Session file not found: {rollout_file}")
        return _session_id_from_rollout_path(rollout_file), _sessions_root_for_rollout(rollout_file)

    # Search the user-native store plus every live and preserved local mngr agent (all
    # of them -- an id matching in multiple stores is treated as ambiguous below, not
    # resolved by search order). Dedupe by resolved path (the user store can coincide
    # with a scanned agent dir) while preserving candidate ordering.
    candidate_dirs: list[Path] = [user_codex_home / "sessions", *_mngr_session_dirs(mngr_ctx)]
    deduped_dirs = dedupe_by_resolved_path(candidate_dirs)

    matched_dirs: list[Path] = []
    for sessions_dir in deduped_dirs:
        if sessions_dir.is_dir() and any(sessions_dir.glob(f"**/rollout-*-{adopt_session_arg}.jsonl")):
            matched_dirs.append(sessions_dir)

    matched_dir = require_unique_match(
        matched_dirs,
        not_found_message=(
            f"Codex session {adopt_session_arg} not found. Check that the session id is correct, "
            "or pass an absolute path to the rollout .jsonl file. (Searched the user's "
            "~/.codex/sessions, every live mngr codex agent, and every preserved one.)"
        ),
        ambiguous_message=(
            f"Codex session {adopt_session_arg} found in multiple session stores; "
            "pass the absolute path to the rollout .jsonl file to specify which one:"
        ),
    )
    return adopt_session_arg, matched_dir


def _session_id_from_rollout_path(rollout_file: Path) -> str:
    """Extract the codex session id (the trailing UUID) from a rollout filename.

    Codex names rollouts ``rollout-<ISO-timestamp>-<uuid>.jsonl``; the id codex
    resumes by is that ``<uuid>``. A UUID has four ``-`` separators, so the id is the
    last five ``-``-joined fields of the stem.
    """
    parts = rollout_file.stem.split("-")
    if len(parts) < 5:
        raise UserInputError(
            f"Rollout filename {rollout_file.name!r} does not embed a session id "
            "(expected rollout-<timestamp>-<uuid>.jsonl)."
        )
    return "-".join(parts[-5:])


def _sessions_root_for_rollout(rollout_file: Path) -> Path:
    """Return the ``sessions/`` root above a rollout file (its ``YYYY/MM/DD`` ancestors).

    Codex files rollouts under ``sessions/YYYY/MM/DD/``; the whole ``sessions/`` tree
    is the unit copied into the new agent so codex's date-nested scan finds the
    adopted rollout. Falls back to the rollout's own parent if a ``sessions`` ancestor
    is not present (e.g. a flat layout).
    """
    for ancestor in rollout_file.parents:
        if ancestor.name == "sessions":
            return ancestor
    return rollout_file.parent


def _codex_preserved_items() -> list[PreservedItem]:
    """Return the files to preserve from a codex agent's state directory.

    The raw and common transcripts, the root session-id history (used to resume
    the conversation), and codex's native resumable rollout store. The native
    JSONLs are preserved by targeting ``CODEX_HOME/sessions`` specifically, which
    excludes the auth-token symlink and config that sit as siblings in CODEX_HOME.
    """
    return [
        *build_transcript_preserved_items("codex"),
        PreservedItem(rel_path=ROOT_SESSION_FILENAME, kind=FileType.FILE),
        PreservedItem(rel_path=SESSIONS_RELATIVE_PATH, kind=FileType.DIRECTORY),
    ]


def _codex_items_to_preserve_for_discovered_agent(ref: DiscoveredAgent) -> Sequence[PreservedItem] | None:
    """Return the items to preserve for a discovered (offline) codex agent, or None to skip it."""
    return flag_gated_items(ref, "preserve_on_destroy", _codex_preserved_items())


@hookimpl
def on_before_host_destroy(host: HostInterface, mngr_ctx: MngrContext) -> None:
    """Preserve codex transcripts from the host's volume before it is destroyed.

    Mirrors ``CodexAgent.on_destroy`` for the offline path, where a host is
    destroyed without per-agent ``on_destroy`` calls but agent state still lives
    on the host's persisted volume.
    """
    preserve_host_agents_on_destroy(
        host, mngr_ctx, AgentTypeName("codex"), _codex_items_to_preserve_for_discovered_agent
    )


def _user_native_codex_home() -> Path:
    """Resolve the user's real ``CODEX_HOME`` on the local machine.

    Honors a ``CODEX_HOME`` override, else ``$HOME/.codex`` -- the same precedence the
    plugin uses over the host shell and the release test seeds. Used by
    ``on_before_create``, which runs before any host exists and whose source is always
    local, so a local-process resolution matches the later host-shell resolution.
    """
    override = os.environ.get("CODEX_HOME")
    return Path(override) if override else Path.home() / ".codex"


@hookimpl
def on_before_create(args: OnBeforeCreateArgs, mngr_ctx: MngrContext) -> OnBeforeCreateArgs | None:
    """Codex-specific fail-fast pre-resolution of ``--adopt`` session ids (see ``run_adopt_session_preflight``)."""
    user_codex_home = _user_native_codex_home()
    run_adopt_session_preflight(
        args.agent_options.agent_type,
        args.agent_options.adopt_session,
        mngr_ctx,
        CodexAgent,
        resolve_one=lambda session_arg: _resolve_adopt_session(session_arg, mngr_ctx, user_codex_home),
    )
    return None


@hookimpl
def register_agent_type() -> tuple[str, type[AgentInterface] | None, type[AgentTypeConfig]]:
    """Register the codex agent type."""
    return ("codex", CodexAgent, CodexAgentConfig)


def _waiting_reason(agent: AgentInterface, host: OnlineHostInterface) -> WaitingReason | None:
    """Why a codex agent is waiting (see ``CodexAgent.compute_waiting_reason``); None for an agent of another type."""
    return agent.compute_waiting_reason() if isinstance(agent, CodexAgent) else None


@hookimpl
def agent_field_generators() -> tuple[str, dict[str, Callable[[AgentInterface, OnlineHostInterface], Any]]] | None:
    """Expose codex-specific agent fields for listing."""
    return ("codex", {"waiting_reason": _waiting_reason})
