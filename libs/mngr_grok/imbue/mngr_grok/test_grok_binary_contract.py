"""Binary-contract tests: what the plugin relies on in the pinned grok (``resources/test_fixtures/grok_version.txt``).

The agent tests create a grok agent with mngr's API on the local provider, on the stub model with no credential, with
every proxy and xAI origin in its environment pointing at the stub. They need the pinned binary, named ``grok``, first
on PATH: without it they skip, or fail when ``MNGR_GROK_REQUIRE_PINNED_BINARY=1``.

``release-tests.yml`` runs them before every mngr release, to catch a grok version that breaks what the plugin
assumes. Run them yourself after changing the pinned version or how this package drives grok.
"""

import json
import os
import re
import shlex
import subprocess
import time
from collections import Counter
from collections.abc import Callable
from collections.abc import Generator
from collections.abc import Mapping
from collections.abc import Sequence
from contextlib import contextmanager
from datetime import datetime
from datetime import timezone
from pathlib import Path
from typing import Any
from typing import Final

import psutil
import pytest
import tomlkit
from inline_snapshot import snapshot

from imbue.imbue_common.model_update import to_update
from imbue.imbue_common.primitives import NonNegativeInt
from imbue.imbue_common.primitives import PositiveFloat
from imbue.imbue_common.primitives import PositiveInt
from imbue.mngr.agents.agent_release_testing import RECALL_PROMPT
from imbue.mngr.api.activity_events import get_activity_events_path
from imbue.mngr.api.create import create
from imbue.mngr.api.find import start_agents_locked
from imbue.mngr.api.providers import get_local_host
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.errors import AgentStartError
from imbue.mngr.errors import UserInputError
from imbue.mngr.hosts.common import get_agent_state_dir_path
from imbue.mngr.hosts.tmux import LONG_MESSAGE_THRESHOLD
from imbue.mngr.interfaces.host import AgentProvisioningOptions
from imbue.mngr.interfaces.host import CreateAgentOptions
from imbue.mngr.interfaces.host import HostLocation
from imbue.mngr.interfaces.host import OnlineHostInterface
from imbue.mngr.interfaces.host import UploadFileSpec
from imbue.mngr.plugin_catalog import GrokSignalCheck
from imbue.mngr.plugin_catalog import check_signal
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import AgentLifecycleState
from imbue.mngr.primitives import AgentName
from imbue.mngr.primitives import AgentTypeName
from imbue.mngr.primitives import BackgroundTaskKind
from imbue.mngr.primitives import CommandString
from imbue.mngr.primitives import SystemPromptText
from imbue.mngr.primitives import TransferMode
from imbue.mngr.primitives import TurnEndKind
from imbue.mngr.utils.polling import poll_until
from imbue.mngr.utils.polling import wait_for
from imbue.mngr.utils.testing import capture_loguru
from imbue.mngr.utils.testing import capture_tmux_pane_contents
from imbue.mngr.utils.testing import get_short_random_string
from imbue.mngr.utils.testing import init_git_repo
from imbue.mngr.utils.testing import read_session_title_in
from imbue.mngr.utils.testing import tmux_session_cleanup
from imbue.mngr.utils.testing import write_executable_script
from imbue.mngr_grok.grok_config import CONFIG_FILENAME
from imbue.mngr_grok.grok_config import GROK_HOOK_EVENT_NAMES
from imbue.mngr_grok.grok_config import GROK_PLUGIN_STATE_RELATIVE_PATH
from imbue.mngr_grok.grok_config import LOCKED_GROK_SETTINGS
from imbue.mngr_grok.grok_config import PROCESS_STARTED_MARKER_FILENAME
from imbue.mngr_grok.grok_config import REMOVED_GROK_ENVIRONMENT_VARIABLE_NAMES
from imbue.mngr_grok.grok_config import ROOT_TURNS_RELATIVE_PATH
from imbue.mngr_grok.grok_config import SESSION_ID_RELATIVE_PATH
from imbue.mngr_grok.grok_config import build_config_toml
from imbue.mngr_grok.grok_config import build_pinned_grok_environment
from imbue.mngr_grok.grok_config import fill_in_still_title_items
from imbue.mngr_grok.grok_config import get_grok_home
from imbue.mngr_grok.grok_config import render_toml
from imbue.mngr_grok.grok_config import verify_grok_arguments_keep_locked_settings
from imbue.mngr_grok.grok_config import write_pinned_grok_home_config
from imbue.mngr_grok.grok_screen import GrokGateScreen
from imbue.mngr_grok.grok_screen import composer_holds_text
from imbue.mngr_grok.grok_screen import detect_gate_screen
from imbue.mngr_grok.grok_screen import has_cancel_hint
from imbue.mngr_grok.grok_screen import has_press_again_hint
from imbue.mngr_grok.grok_screen import is_idle_and_empty
from imbue.mngr_grok.grok_screen import is_ready_for_paste
from imbue.mngr_grok.grok_screen import read_composer_text
from imbue.mngr_grok.grok_sessions import GROK_SESSIONS_RELATIVE_PATH
from imbue.mngr_grok.grok_sessions import ROOTS_RELATIVE_PATH
from imbue.mngr_grok.grok_sessions import SESSION_META_FILENAME
from imbue.mngr_grok.grok_sessions import SESSION_WORKSPACE_PATHS_KEY
from imbue.mngr_grok.grok_sessions import find_local_session_dir
from imbue.mngr_grok.grok_sessions import list_local_root_session_dirs
from imbue.mngr_grok.plugin import GrokAgent
from imbue.mngr_grok.plugin import GrokAgentConfig
from imbue.mngr_grok.plugin import GrokCommandRefusedError
from imbue.mngr_grok.plugin import GrokInputBlockedError
from imbue.mngr_grok.plugin import GrokKeyRefusedError
from imbue.mngr_grok.resources import common_transcript_convert
from imbue.mngr_grok.resources.grok_hook import ACTIVE_MARKER_FILENAME
from imbue.mngr_grok.resources.grok_hook import AUTO_WAKE_TAIL_MARKER
from imbue.mngr_grok.resources.grok_hook import BACKGROUND_TASK_DIRNAME
from imbue.mngr_grok.resources.grok_hook import BACKGROUND_TASK_NAME_PREFIX
from imbue.mngr_grok.resources.grok_hook import BACKGROUND_TASK_STARTED_RESULT_TYPE
from imbue.mngr_grok.resources.grok_hook import HOOK_EVENT_HANDLERS
from imbue.mngr_grok.resources.grok_hook import PERMISSIONS_WAITING_FILENAME
from imbue.mngr_grok.resources.grok_hook import RUN_MARKER_PATH_FORMAT
from imbue.mngr_grok.resources.grok_hook import STALE_RUNS_FILENAME
from imbue.mngr_grok.resources.grok_hook import SUBMISSIONS_LOG_FILENAME
from imbue.mngr_grok.resources.grok_hook import TERMINAL_FILE_GLOB_FORMAT
from imbue.mngr_grok.resources.grok_hook import TRANSCRIPT_EVENTS_FILENAME
from imbue.mngr_grok.resources.grok_hook import normalized_prompt_tail
from imbue.mngr_grok.resources.grok_hook import snake_case_event_name
from imbue.mngr_grok.resources.grok_statusline import MODEL_STATE_FILENAME
from imbue.mngr_grok.resources.grok_transcript_streamer import find_root_transcript_path
from imbue.mngr_grok.resources.testing import read_common_record_extra
from imbue.mngr_grok.resources.testing import read_common_transcript_records
from imbue.mngr_grok.resources.testing import read_complete_jsonl_records
from imbue.mngr_grok.resources.testing import read_launch_log_messages
from imbue.mngr_grok.resources.testing import read_raw_transcript_entries
from imbue.mngr_grok.testing import AWAITED_TASK_TRIGGER
from imbue.mngr_grok.testing import BACKGROUND_SHELL_DONE_FILENAME
from imbue.mngr_grok.testing import BACKGROUND_SHELL_TRIGGER
from imbue.mngr_grok.testing import BACKGROUND_SUBAGENT_TRIGGER
from imbue.mngr_grok.testing import EMPTY_REPLY_TRIGGER
from imbue.mngr_grok.testing import FAILED_REQUEST_TRIGGER
from imbue.mngr_grok.testing import FOREGROUND_SUBAGENT_TRIGGER
from imbue.mngr_grok.testing import GrokStubModelServer
from imbue.mngr_grok.testing import GrokStubReplyKind
from imbue.mngr_grok.testing import GrokStubScenario
from imbue.mngr_grok.testing import GrokStubServerConfig
from imbue.mngr_grok.testing import HELD_REPLY_TRIGGER
from imbue.mngr_grok.testing import NARRATED_TOOL_CALL_TRIGGER
from imbue.mngr_grok.testing import NESTED_GROK_OUTPUT_FILENAME
from imbue.mngr_grok.testing import NESTED_GROK_PROMPT
from imbue.mngr_grok.testing import NESTED_GROK_TRIGGER
from imbue.mngr_grok.testing import RATE_LIMITED_REQUEST_TRIGGER
from imbue.mngr_grok.testing import READ_FILE_TRIGGER
from imbue.mngr_grok.testing import READ_TARGET_FILENAME
from imbue.mngr_grok.testing import SLOW_REPLY_TRIGGER
from imbue.mngr_grok.testing import SLOW_TOOL_TRIGGER
from imbue.mngr_grok.testing import SUBAGENT_PROMPT
from imbue.mngr_grok.testing import SUBAGENT_TOOL_TRIGGER
from imbue.mngr_grok.testing import TASK_OUTPUT_TOOL_NAME
from imbue.mngr_grok.testing import TOOL_CALL_MARKER_FILENAME
from imbue.mngr_grok.testing import TOOL_CALL_MARKER_TEXT
from imbue.mngr_grok.testing import TOOL_CALL_NARRATION
from imbue.mngr_grok.testing import TOOL_CALL_TRIGGER
from imbue.mngr_grok.testing import TOOL_ENVIRONMENT_FILENAME
from imbue.mngr_grok.testing import UNDISPATCHABLE_TOOL_TRIGGER
from imbue.mngr_grok.testing import build_stub_custom_model_settings_overrides
from imbue.mngr_grok.testing import build_stub_grok_config
from imbue.mngr_grok.testing import extract_message_text
from imbue.mngr_grok.testing import find_last_user_text
from imbue.mngr_grok.testing import get_chat_messages
from imbue.mngr_grok.testing import get_offered_tool_names
from imbue.mngr_grok.testing import read_pinned_grok_version
from imbue.mngr_grok.testing import running_grok_stub_model_server

_GROK_AGENT_TYPE: Final[AgentTypeName] = AgentTypeName("grok")
_READY_TIMEOUT_SECONDS: Final[float] = 90.0
_TURN_TIMEOUT_SECONDS: Final[float] = 60.0
_SETTLED_CANCEL_TIMEOUT_SECONDS: Final[float] = 10.0
_COMMAND_END_TO_ACTIVITY_EVENT_TIMEOUT_SECONDS: Final[float] = 5.0
# Under GrokAgent's cancel settle deadline: mngr clears a restored prompt about 2 seconds after its Ctrl+C.
_CANCEL_SETTLED_BOUND_SECONDS: Final[float] = 3.5
_PROCESS_TIMEOUT_SECONDS: Final[float] = 30.0
# The `(path, kind)` config warnings `grok inspect` reports for tables mngr writes, each one grok reads.
_KNOWN_CONFIG_WARNINGS: Final[tuple[tuple[str, str], ...]] = (
    # grok's Claude import marker.
    ("claude_compat", "unknown-field"),
    # The answers to xAI's notices.
    ("consent", "unknown-field"),
    # The privacy banner's acknowledgement.
    ("privacy", "unknown-field"),
    # The terminal title's items.
    ("ui.notifications", "unknown-field"),
)
_GROK_DEFAULT_TITLE_ITEMS: Final[tuple[str, ...]] = ("action-required", "spinner", "activity", "session-name", "grok")
_BRAILLE_BLOCK_FIRST: Final[str] = "\u2800"
_BRAILLE_BLOCK_LAST: Final[str] = "\u28ff"
_TITLE_LOG_OPTION: Final[str] = "@mngr_test_pane_titles"
_TITLE_LOG_HOOK_COMMAND: Final[str] = f'set-option -apF {_TITLE_LOG_OPTION} "#{{pane_title}}\\n"'
# The config reference grok extracts under its home's `docs` when it runs, such as `user-guide/26-config-reference.md`.
_CONFIG_REFERENCE_FILENAME_PATTERN: Final[str] = "*-config-reference.md"
_CONFIG_REFERENCE_KEY_COLUMN: Final[str] = "Key"
_CONFIG_REFERENCE_DETAILS_COLUMN: Final[str] = "Details"
_CONFIG_REFERENCE_ROW_COLUMNS: Final[tuple[str, ...]] = (
    "Type / Values",
    "Requirements",
    "Managed",
    _CONFIG_REFERENCE_DETAILS_COLUMN,
)
_GROK_VARIABLE_NAME_RE: Final[re.Pattern[str]] = re.compile(r"\bGROK_[A-Z0-9_]*[A-Z0-9]\b")
_COMMAND_LINE_FLAG_RE: Final[re.Pattern[str]] = re.compile(r"(?<![\w-])--[a-z][a-z0-9-]*")
# Variables setting a key mngr writes that the launch leaves alone: the model choice, and turning update checks off.
_KEPT_OVERRIDE_VARIABLE_NAMES: Final[tuple[str, ...]] = ("GROK_DEFAULT_MODEL", "GROK_DISABLE_AUTOUPDATER")
# The flags verify_grok_arguments_keep_locked_settings refuses.
_REFUSED_GROK_FLAGS: Final[tuple[str, ...]] = ("--minimal", "--sandbox")
# A config.toml table whose keys name things rather than settings: `[subagents.toggle] <name> = false`.
_NAMED_ENTRY_TABLE_PATHS: Final[tuple[str, ...]] = ("subagents.toggle",)
# Tables mngr copies from its inputs rather than writing keys of its own.
_COPIED_TABLE_NAMES: Final[tuple[str, ...]] = ("model", "consent")
_HOOK_LOG_RELATIVE_PATH: Final[Path] = Path("logs", "grok_hooks.log")
# A hook-mode line of grok_hooks.log; the handler's own invocations log their flag as the event.
_HOOK_LOG_HOOK_RUN_RE: Final[re.Pattern[str]] = re.compile(
    r"^\S+ event=(?P<event>[a-z_]+) session=(?P<session>\S+) ", re.MULTILINE
)
_FOOTER_HINT_SEPARATOR: Final[str] = "  │"
# grok's git refresh of a GitHub-sourced Claude plugin marketplace, which it attempts even under mngr's isolation.
_GITHUB_MARKETPLACE_PROXY_TARGET: Final[str] = "github.com:443"
_CLAUDE_PROBE_HOOK_EVENT_NAMES: Final[tuple[str, ...]] = ("UserPromptSubmit", "Stop")
_CURSOR_PROBE_HOOK_EVENT_NAMES: Final[tuple[str, ...]] = ("beforeSubmitPrompt", "stop")
_CLAUDE_SETTINGS_HOOK_PROBE_NAME: Final[str] = "claude_settings_hook.sh"
_CLAUDE_PLUGIN_HOOK_PROBE_NAME: Final[str] = "claude_plugin_hook.sh"
_CURSOR_HOOK_PROBE_NAME: Final[str] = "cursor_hook.sh"
_ISOLATION_PROBE_MARKER_NAMES: Final[tuple[str, ...]] = (
    "plugin_skill",
    "plugin_agent",
    "claude_skill",
    "claude_agent",
    "legacy_grok_agent",
    "control_skill",
)
# Runs grok with its Claude Code and Cursor hook import on, past the launch environment that turns it off.
_FOREIGN_HOOKS_ENABLED_GROK_COMMAND: Final[CommandString] = CommandString(
    "env GROK_CLAUDE_HOOKS_ENABLED=1 GROK_CURSOR_HOOKS_ENABLED=1 grok"
)
_SECOND_STUB_MODEL_ALIAS: Final[str] = "stub2"
_SECOND_STUB_MODEL_ID: Final[str] = "stub-model-two"
_MESSAGE_EVENTS_RELATIVE_PATH: Final[Path] = Path("events", "messages", "events.jsonl")
_STATUS_LINE_LOG_RELATIVE_PATH: Final[Path] = Path("logs", "grok_statusline.log")
# Words in the system prompt of each request grok makes to generate a session's title.
_SESSION_TITLE_REQUEST_MARKER: Final[str] = "session title"
# The starts of the row grok shows for a status-line command it could not run or a `[ui.status_line]` it could not read.
_STATUS_LINE_ERROR_ROW_PREFIXES: Final[tuple[str, ...]] = ("[status line:", "[ui.status_line]")
# What grok answers to `/remote` and to `grok cloud send` under the `[features]` keys mngr turns off.
_REMOTE_CONTROL_OFF_NOTICE: Final[str] = (
    "Remote Control is off on this computer: [features] remote_control is set to false"
)
_CLOUD_AGENTS_OFF_NOTICE: Final[str] = "Cloud agents are off on this computer: [features] cloud_agents is set to false"
# The server a grok with no credential asks for its sign-in.
_SIGN_IN_PROXY_TARGET: Final[str] = "api2.cursor.sh:443"
# A config layer in the grok home that the agent's config.toml outranks.
_MANAGED_CONFIG_FILENAME: Final[str] = "managed_config.toml"
# The tool grok offers the model for drafting feedback to xAI.
_FEEDBACK_TOOL_NAME: Final[str] = "SendFeedback"
# The end of the header row grok draws at the top of its session screen, and the tag that row shows under a sandbox.
_HEADER_ROW_END: Final[str] = "[Dashboard]"
_SANDBOX_HEADER_TAG: Final[str] = "sandbox:"
# grok's quit hint lasts its 1000ms double-press window, which GROK_DOUBLE_PRESS_MS sets.
_QUIT_HINT_LAPSE_BOUND_SECONDS: Final[float] = 2.5
# A value for each variable mngr removes at launch that would override a setting it pins or quit grok after a turn.
_OUTRANKING_GROK_ENVIRONMENT: Final[Mapping[str, str]] = {
    "GROK_PROMPT_SUGGESTIONS": "1",
    "GROK_REMOTE_CONTROL": "1",
    "GROK_CLOUD_AGENTS": "1",
    "GROK_SHARED_DAEMON": "1",
    "GROK_SHARED_DAEMON_KEEP_ALIVE": "1",
    "GROK_MEMORY": "1",
    "GROK_DEFAULT_SELECTED_PERMISSION": "allow_command_always",
    "GROK_SANDBOX": "workspace",
    "GROK_DOUBLE_PRESS_MS": "4000",
    "GROK_DEFAULT_PERMISSION_MODE": "ask",
    "GROK_SEND_FEEDBACK_TOOL": "1",
    "AGENT_CLI_EXIT_ON_COMPLETION": "true",
}
# The end of the composer's bottom border in grok's multiline mode: `╰──── Stub · ask ─multiline ─╯`.
_MULTILINE_BORDER_END: Final[str] = "─multiline ─╯"


def _build_hermetic_stub_grok_config(
    stub: GrokStubModelServer, build_hermetic_environment: Callable[[str], dict[str, str]]
) -> GrokAgentConfig:
    return build_stub_grok_config(stub, build_hermetic_environment(stub.get_origin_url()))


def _with_grok_config(mngr_ctx: MngrContext, grok_config: GrokAgentConfig) -> MngrContext:
    agent_types = {**mngr_ctx.config.agent_types, _GROK_AGENT_TYPE: grok_config}
    config = mngr_ctx.config.model_copy_update(to_update(mngr_ctx.config.field_ref().agent_types, agent_types))
    return mngr_ctx.model_copy_update(to_update(mngr_ctx.field_ref().config, config))


def _asking_before_the_slow_tool(grok_config: GrokAgentConfig) -> GrokAgentConfig:
    """`grok_config` with permission cards on and an ask rule for `sleep`, which grok otherwise runs without asking."""
    return grok_config.model_copy_update(
        to_update(grok_config.field_ref().auto_allow_permissions, False),
        to_update(
            grok_config.field_ref().settings_overrides,
            {**grok_config.settings_overrides, "permission": {"ask": ["Bash(sleep *)"]}},
        ),
    )


@contextmanager
def _running_grok_agent(
    mngr_ctx: MngrContext,
    grok_config: GrokAgentConfig,
    work_dir: Path,
    *,
    agent_id: AgentId | None = None,
    upload_files: Sequence[UploadFileSpec] = (),
    adopt_session: Sequence[str] = (),
) -> Generator[GrokAgent, None, None]:
    """A local grok agent, created and past its startup check; its tmux session is killed when the block exits."""
    agent_name = AgentName(f"grok-contract-{get_short_random_string()}")
    work_dir.mkdir(parents=True, exist_ok=True)
    grok_mngr_ctx = _with_grok_config(mngr_ctx, grok_config)
    local_host = get_local_host(grok_mngr_ctx)
    with tmux_session_cleanup(f"{mngr_ctx.config.prefix}{agent_name}"):
        result = create(
            source_location=HostLocation(host=local_host, path=work_dir),
            target_host=local_host,
            agent_options=CreateAgentOptions(
                agent_id=agent_id,
                name=agent_name,
                agent_type=_GROK_AGENT_TYPE,
                transfer_mode=TransferMode.NONE,
                ready_timeout_seconds=_READY_TIMEOUT_SECONDS,
                provisioning=AgentProvisioningOptions(upload_files=tuple(upload_files)),
                adopt_session=tuple(adopt_session),
            ),
            mngr_ctx=grok_mngr_ctx,
        )
        agent = result.agent
        assert isinstance(agent, GrokAgent)
        yield agent


def _state_dir(agent: GrokAgent) -> Path:
    return get_agent_state_dir_path(agent.host.host_dir, agent.id)


def _agent_session_id(agent: GrokAgent) -> str:
    return (_state_dir(agent) / SESSION_ID_RELATIVE_PATH).read_text().strip()


def _read_recorded_root_prompt_id(agent: GrokAgent) -> str:
    """The promptId mngr's handler records for the root session's turn, or "" when it records none."""
    turn_path = _state_dir(agent) / ROOT_TURNS_RELATIVE_PATH / _agent_session_id(agent)
    return turn_path.read_text().split("\n", 1)[0] if turn_path.is_file() else ""


def _session_store_dir(agent: GrokAgent) -> Path:
    return _state_dir(agent) / GROK_SESSIONS_RELATIVE_PATH


def _list_stored_session_ids(agent: GrokAgent) -> list[str]:
    """The id of every session in the agent's session store."""
    return sorted(path.name for path in _session_store_dir(agent).iterdir() if path.is_dir())


def _read_session_meta(agent: GrokAgent, session_id: str) -> dict[str, Any]:
    return json.loads((_session_store_dir(agent) / session_id / SESSION_META_FILENAME).read_text())


def _read_ended_subagent_session_ids(agent: GrokAgent) -> list[str]:
    """The session id of each subagent whose end mngr's handler logged, in order."""
    return [
        line.split(" session=", 1)[1].split(" ", 1)[0]
        for line in _read_hook_log(agent).splitlines()
        if " event=session_end " in line and line.endswith(" subagent:end")
    ]


def _read_transcript_events(agent: GrokAgent) -> list[dict[str, Any]]:
    """The hooks mngr's handler recorded for the transcript streamer, in order."""
    return read_complete_jsonl_records(
        _state_dir(agent) / GROK_PLUGIN_STATE_RELATIVE_PATH / TRANSCRIPT_EVENTS_FILENAME
    )


def _read_usage_turns(agent: GrokAgent) -> list[dict[str, Any]]:
    """The `turns` entries of the root session's usage.json."""
    usage_path = _session_store_dir(agent) / _agent_session_id(agent) / "usage.json"
    return json.loads(usage_path.read_text())["turns"]


def _read_submissions(agent: GrokAgent) -> list[tuple[str, str]]:
    """The (promptId, tail) pairs mngr's handler recorded in submissions.log, in order."""
    submissions_path = _state_dir(agent) / GROK_PLUGIN_STATE_RELATIVE_PATH / SUBMISSIONS_LOG_FILENAME
    if not submissions_path.is_file():
        return []
    return [
        (prompt_id, line_tail)
        for prompt_id, _, line_tail in (line.partition(" ") for line in submissions_path.read_text().splitlines())
    ]


def _read_submitted_tails(agent: GrokAgent) -> list[str]:
    """The tails mngr's handler recorded in submissions.log, in order."""
    return [line_tail for _, line_tail in _read_submissions(agent)]


def _find_submitted_prompt_id(agent: GrokAgent, message: str) -> str:
    """The promptId that mngr's handler recorded for `message` in submissions.log."""
    tail = normalized_prompt_tail(message)
    matching_prompt_ids = [prompt_id for prompt_id, line_tail in _read_submissions(agent) if line_tail == tail]
    assert len(matching_prompt_ids) == 1, f"expected one submission of {message!r}, found {matching_prompt_ids}"
    return matching_prompt_ids[0]


def _wait_for_submission(agent: GrokAgent, message: str) -> str:
    """Wait until mngr's handler records `message` as submitted, and return its promptId."""
    tail = normalized_prompt_tail(message)
    wait_for(
        lambda: tail in _read_submitted_tails(agent),
        timeout=_TURN_TIMEOUT_SECONDS,
        error_message=f"{message!r} was never submitted",
    )
    return _find_submitted_prompt_id(agent, message)


def _read_hook_log(agent: GrokAgent) -> str:
    hook_log_path = _state_dir(agent) / _HOOK_LOG_RELATIVE_PATH
    return hook_log_path.read_text() if hook_log_path.is_file() else ""


def _read_run_marker(agent: GrokAgent) -> str:
    """The promptId in the root session's run marker, or "" when grok has no run in progress there."""
    marker_relative_path = RUN_MARKER_PATH_FORMAT.format(session_id=_agent_session_id(agent))
    marker_path = _state_dir(agent) / GROK_PLUGIN_STATE_RELATIVE_PATH / marker_relative_path
    return marker_path.read_text().strip() if marker_path.is_file() else ""


def _is_turn_ended(agent: GrokAgent, prompt_id: str) -> bool:
    """Whether mngr's handler logged the end of the turn `prompt_id`, which it does after updating the markers."""
    return f" turn-ended={prompt_id}" in _read_hook_log(agent)


def _is_active(agent: GrokAgent) -> bool:
    return (_state_dir(agent) / ACTIVE_MARKER_FILENAME).exists()


def _is_background_shell_done(agent: GrokAgent) -> bool:
    return (agent.work_dir / BACKGROUND_SHELL_DONE_FILENAME).exists()


def _is_busy_composer_shown(pane: str) -> bool:
    return is_ready_for_paste(pane) and has_cancel_hint(pane)


def _is_tool_resolved(agent: GrokAgent) -> bool:
    """Whether mngr's handler logged a PostToolUse, which grok runs once a tool call has its result."""
    return " event=post_tool_use " in _read_hook_log(agent)


def _wait_for_tool_start(probe_log_path: Path) -> None:
    """Wait for grok's PreToolUse hook, recorded by a probe hooks file registered for that event."""
    wait_for(
        lambda: len(_read_probe_payloads(probe_log_path, "pre_tool_use")) > 0,
        timeout=_TURN_TIMEOUT_SECONDS,
        error_message="the tool call never started",
    )


def _wait_for_idle_after_turn(agent: GrokAgent, prompt_id: str) -> None:
    wait_for(
        lambda: _is_turn_ended(agent, prompt_id) and not _is_active(agent),
        timeout=_TURN_TIMEOUT_SECONDS,
        poll_interval=0.2,
        error_message=f"grok's turn {prompt_id} did not end and clear the active marker",
    )


def _wait_for_recorded_turn(agent: GrokAgent, prompt_id: str) -> None:
    """Wait until mngr's handler records the turn `prompt_id` in flight, which can be after the prompt's submission."""
    wait_for(
        lambda: _read_recorded_root_prompt_id(agent) == prompt_id,
        timeout=_TURN_TIMEOUT_SECONDS,
        error_message=f"mngr's handler never recorded grok's turn {prompt_id} in flight",
    )


def _send_and_wait_for_turn(agent: GrokAgent, message: str) -> str:
    """Send `message`, wait for its turn to end and the active marker to clear, and return its promptId."""
    agent.send_message(message)
    prompt_id = _find_submitted_prompt_id(agent, message)
    _wait_for_idle_after_turn(agent, prompt_id)
    return prompt_id


def _send_and_wait_for_failed_turn(agent: GrokAgent, message: str) -> str:
    """Send `message`, wait for its turn's StopFailure hook and the active marker to clear, and return its promptId.

    mngr's handler logs no `turn-ended` for a failed turn it never recorded in flight.
    """
    agent.send_message(message)
    prompt_id = _find_submitted_prompt_id(agent, message)
    stop_failure_fields = f" event=stop_failure session={_agent_session_id(agent)} prompt={prompt_id} "
    wait_for(
        lambda: stop_failure_fields in _read_hook_log(agent) and not _is_active(agent),
        timeout=_TURN_TIMEOUT_SECONDS,
        error_message=f"grok's turn {prompt_id} did not fail and clear the active marker",
    )
    return prompt_id


def _read_ended_wake_prompt_ids(agent: GrokAgent) -> list[str]:
    """The promptIds of the ended runs grok started with no UserPromptSubmit, in order."""
    return [prompt_id for prompt_id, line_tail in _read_submissions(agent) if line_tail == AUTO_WAKE_TAIL_MARKER]


def _is_idle_after_a_wake_turn(agent: GrokAgent) -> bool:
    return len(_read_ended_wake_prompt_ids(agent)) > 0 and not _is_active(agent)


def _wait_for_ended_wake_turn(agent: GrokAgent) -> str:
    """Wait until the one run grok started with no UserPromptSubmit has ended and the agent is idle; its promptId."""
    wait_for(
        lambda: _is_idle_after_a_wake_turn(agent),
        timeout=_TURN_TIMEOUT_SECONDS,
        error_message="no run without a UserPromptSubmit ended",
    )
    (wake_prompt_id,) = _read_ended_wake_prompt_ids(agent)
    return wake_prompt_id


def _read_lifecycle_states_through_the_wake_turn(agent: GrokAgent) -> list[AgentLifecycleState]:
    """Each state mngr's probe read, one probe after the other until a wake turn ended; repeats left out."""
    states: list[AgentLifecycleState] = []

    def is_idle_after_a_wake_turn_once_probed() -> bool:
        state = agent.get_lifecycle_state()
        if not states or states[-1] != state:
            states.append(state)
        return _is_idle_after_a_wake_turn(agent)

    wait_for(
        is_idle_after_a_wake_turn_once_probed,
        timeout=_TURN_TIMEOUT_SECONDS,
        poll_interval=0.01,
        error_message="no run without a UserPromptSubmit ended",
    )
    return states


def _hook_events_of_turn(hook_log: str, session_id: str, prompt_id: str) -> list[str]:
    """The events of the hook runs whose payload named the turn `prompt_id`, in order: `user_prompt_submit`, `stop`."""
    turn_fields = f" session={session_id} prompt={prompt_id} "
    return [line.split(" event=", 1)[1].split(" ", 1)[0] for line in hook_log.splitlines() if turn_fields in line]


def _hook_outcomes_of_turn(hook_log: str, session_id: str, prompt_id: str) -> list[str]:
    """What the handler logged for each hook run of one turn, in order, e.g. `prompt:submitted`."""
    turn_fields = f" session={session_id} prompt={prompt_id} "
    return [line.split(turn_fields, 1)[1] for line in hook_log.splitlines() if turn_fields in line]


def _wait_for_hook_log_containing(agent: GrokAgent, fragment: str) -> str:
    """The agent's grok_hooks.log once it contains `fragment`; the handler logs a run after updating the markers."""
    hook_log_path = _state_dir(agent) / _HOOK_LOG_RELATIVE_PATH
    wait_for(
        lambda: hook_log_path.is_file() and fragment in hook_log_path.read_text(),
        timeout=_TURN_TIMEOUT_SECONDS,
        error_message=f"grok's hook handler never logged {fragment!r}",
    )
    return hook_log_path.read_text()


def _restart_agent(agent: GrokAgent, local_host: OnlineHostInterface) -> None:
    """Stop the agent, then start it and wait for grok's startup check."""
    local_host.stop_agents([agent.id])
    agent.wait_for_ready_signal(
        is_readiness_awaited=True,
        start_action=lambda: start_agents_locked(local_host, [agent.id], is_restart=False),
        timeout=_READY_TIMEOUT_SECONDS,
    )


def _build_hooks_file(command: str, event_names: Sequence[str]) -> dict[str, Any]:
    return {
        "hooks": {event_name: [{"hooks": [{"type": "command", "command": command}]}] for event_name in event_names}
    }


def _upload_extra_hooks_file(
    tmp_path: Path, mngr_ctx: MngrContext, agent_id: AgentId, file_stem: str, hooks_file: Mapping[str, Any]
) -> UploadFileSpec:
    """Place `<file_stem>.json` beside mngr's hooks file in the agent's grok home, before grok first starts."""
    local_path = tmp_path / f"{file_stem}_hooks.json"
    local_path.write_text(json.dumps(hooks_file, indent=2) + "\n")
    agent_hooks_dir = get_grok_home(get_agent_state_dir_path(mngr_ctx.config.default_host_dir, agent_id)) / "hooks"
    return UploadFileSpec(local_path=local_path, remote_path=agent_hooks_dir / f"{file_stem}.json")


def _upload_managed_config(tmp_path: Path, mngr_ctx: MngrContext, agent_id: AgentId, text: str) -> UploadFileSpec:
    """Place `text` as the managed_config.toml of the agent's grok home, before grok first starts."""
    local_path = tmp_path / _MANAGED_CONFIG_FILENAME
    local_path.write_text(text)
    agent_grok_home = get_grok_home(get_agent_state_dir_path(mngr_ctx.config.default_host_dir, agent_id))
    return UploadFileSpec(local_path=local_path, remote_path=agent_grok_home / _MANAGED_CONFIG_FILENAME)


def _upload_payload_probe_hooks(
    tmp_path: Path, mngr_ctx: MngrContext, agent_id: AgentId, event_names: Sequence[str]
) -> tuple[UploadFileSpec, Path]:
    """A `probe` hooks file whose argument-free hook logs each event's payload and parts of its environment.

    Returns the hooks file's upload and the log's path.
    """
    log_path = tmp_path / "probe_hook_payloads.jsonl"
    probe_path = tmp_path / "probe_hook.py"
    write_executable_script(
        probe_path,
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "record = {\n"
        '    "payload": json.loads(sys.stdin.read() or "{}"),\n'
        '    "cursor_agent": os.environ.get("CURSOR_AGENT"),\n'
        '    "cursor_conversation_id": os.environ.get("CURSOR_CONVERSATION_ID"),\n'
        '    "grok_hook_event": os.environ.get("GROK_HOOK_EVENT"),\n'
        '    "agent_state_dir": os.environ.get("MNGR_AGENT_STATE_DIR"),\n'
        "}\n"
        f"with open({str(log_path)!r}, 'a') as log_file:\n"
        "    log_file.write(json.dumps(record) + '\\n')\n",
    )
    probe_hooks = _upload_extra_hooks_file(
        tmp_path, mngr_ctx, agent_id, "probe", _build_hooks_file(str(probe_path), event_names)
    )
    return probe_hooks, log_path


def _upload_transcript_probe_hooks(
    tmp_path: Path, mngr_ctx: MngrContext, agent_id: AgentId, event_names: Sequence[str]
) -> tuple[UploadFileSpec, Path]:
    """A `probe` hooks file whose hook logs each event's payload and what its `transcriptPath` file holds.

    Returns the hooks file's upload and the log's path.
    """
    log_path = tmp_path / "transcript_probe_fires.jsonl"
    probe_path = tmp_path / "transcript_probe_hook.py"
    write_executable_script(
        probe_path,
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        'payload = json.loads(sys.stdin.read() or "{}")\n'
        'transcript_path = payload.get("transcriptPath")\n'
        "transcript = None\n"
        "if transcript_path is not None and os.path.exists(transcript_path):\n"
        "    transcript = open(transcript_path).read()\n"
        f"with open({str(log_path)!r}, 'a') as log_file:\n"
        '    log_file.write(json.dumps({"payload": payload, "transcript": transcript}) + "\\n")\n',
    )
    probe_hooks = _upload_extra_hooks_file(
        tmp_path, mngr_ctx, agent_id, "probe", _build_hooks_file(str(probe_path), event_names)
    )
    return probe_hooks, log_path


def _read_probe_payloads(log_path: Path, event_name: str) -> list[dict[str, Any]]:
    return [
        record["payload"]
        for record in read_complete_jsonl_records(log_path)
        if record["payload"].get("hookEventName") == event_name
    ]


def _read_probe_end_turn_stops(log_path: Path, session_id: str) -> list[dict[str, Any]]:
    """The payloads of the end-of-turn Stop hooks grok ran for the session `session_id`, in order."""
    return [
        payload
        for payload in _read_probe_payloads(log_path, "stop")
        if payload.get("reason") == "end_turn" and payload["sessionId"] == session_id
    ]


def _send_and_wait_for_stop_hook(agent: GrokAgent, probe_log_path: Path, message: str) -> str:
    """Send `message`, wait for grok's end-of-turn Stop hook of its turn, and return the turn's promptId."""
    agent.send_message(message)
    prompt_id = _find_submitted_prompt_id(agent, message)
    session_id = _agent_session_id(agent)
    wait_for(
        lambda: prompt_id in [stop["promptId"] for stop in _read_probe_end_turn_stops(probe_log_path, session_id)],
        timeout=_TURN_TIMEOUT_SECONDS,
        error_message=f"grok ran no end-of-turn Stop hook for {message!r}",
    )
    return prompt_id


def _count_probe_hook_runs(log_path: Path) -> Counter[tuple[str, str]]:
    """How often the probe hook ran, by event name and session id."""
    return Counter(
        (record["payload"]["hookEventName"], record["payload"]["sessionId"])
        for record in read_complete_jsonl_records(log_path)
    )


def _count_own_probe_hook_runs(log_path: Path) -> Counter[tuple[str, str]]:
    """How often the probe hook ran for the agent's own sessions: without CURSOR_AGENT in its environment."""
    return Counter(
        (record["payload"]["hookEventName"], record["payload"]["sessionId"])
        for record in read_complete_jsonl_records(log_path)
        if record["cursor_agent"] is None
    )


def _count_handler_hook_runs(agent: GrokAgent) -> Counter[tuple[str, str]]:
    """How often mngr's handler logged a hook run, by event name and session id."""
    hook_log_path = _state_dir(agent) / _HOOK_LOG_RELATIVE_PATH
    hook_log = hook_log_path.read_text() if hook_log_path.is_file() else ""
    return Counter(
        (match.group("event"), match.group("session")) for match in _HOOK_LOG_HOOK_RUN_RE.finditer(hook_log)
    )


def _run_grok_subcommand(
    grok_binary: Path,
    grok_home: Path,
    hermetic_environment: Mapping[str, str],
    work_dir: Path,
    *arguments: str,
    is_under_mngr_s_environment_pins: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Run a grok subcommand in `work_dir` on a grok home, under mngr's environment pins unless told otherwise."""
    environment = {
        name: value for name, value in os.environ.items() if name not in REMOVED_GROK_ENVIRONMENT_VARIABLE_NAMES
    }
    environment.update(hermetic_environment)
    environment.update(
        build_pinned_grok_environment(grok_home=grok_home, is_isolated_from_claude_config=True)
        if is_under_mngr_s_environment_pins
        else {"GROK_HOME": str(grok_home)}
    )
    return subprocess.run(
        [str(grok_binary), *arguments],
        cwd=work_dir,
        env=environment,
        capture_output=True,
        text=True,
        timeout=_PROCESS_TIMEOUT_SECONDS,
    )


def _run_grok_inspect(
    grok_binary: Path,
    grok_home: Path,
    hermetic_environment: Mapping[str, str],
    work_dir: Path,
    is_under_mngr_s_environment_pins: bool = True,
) -> dict[str, Any]:
    """What `grok inspect --json` reports for a grok home, under mngr's environment pins unless told otherwise."""
    inspect_result = _run_grok_subcommand(
        grok_binary,
        grok_home,
        hermetic_environment,
        work_dir,
        "inspect",
        "--json",
        is_under_mngr_s_environment_pins=is_under_mngr_s_environment_pins,
    )
    assert inspect_result.returncode == 0, inspect_result.stderr
    return json.loads(inspect_result.stdout)


def _read_inspect_config_warnings(
    grok_binary: Path, grok_home: Path, hermetic_environment: Mapping[str, str], work_dir: Path
) -> tuple[tuple[str, str], ...]:
    """The sorted `(path, kind)` of each config warning `grok inspect` reports for a grok home under mngr's pins."""
    config_warnings = _run_grok_inspect(grok_binary, grok_home, hermetic_environment, work_dir)["configWarnings"]
    return tuple(sorted((warning["path"], warning["kind"]) for warning in config_warnings))


def _footer_first_hint(pane: str) -> str:
    non_blank_lines = [line for line in pane.split("\n") if line.strip()]
    return non_blank_lines[-1].strip().split(_FOOTER_HINT_SEPARATOR, 1)[0].strip() if non_blank_lines else ""


def _tmux_window_target(agent: GrokAgent) -> str:
    return f"={agent.tmux_target.session_name}:{agent.tmux_target.window}"


def _send_tmux_keys(agent: GrokAgent, *key_args: str) -> None:
    subprocess.run(
        ["tmux", "send-keys", "-t", _tmux_window_target(agent), *key_args],
        check=True,
        timeout=_PROCESS_TIMEOUT_SECONDS,
    )


def _type_into_pane(agent: GrokAgent, text: str) -> None:
    _send_tmux_keys(agent, "-l", text)


def _press_enter(agent: GrokAgent) -> None:
    _send_tmux_keys(agent, "Enter")


def _wait_for_pane_matching(
    agent: GrokAgent,
    predicate: Callable[[str], bool],
    description: str,
    timeout_seconds: float = _TURN_TIMEOUT_SECONDS,
) -> str:
    """Wait until the agent's pane meets `predicate`, and return that pane."""
    panes: list[str] = []

    def is_matching() -> bool:
        panes.append(capture_tmux_pane_contents(agent.tmux_target))
        return predicate(panes[-1])

    is_matched = poll_until(is_matching, timeout=timeout_seconds, poll_interval=0.2)
    assert is_matched, f"the pane never showed {description}; last pane:\n{panes[-1] if panes else ''}"
    return panes[-1]


def _wait_for_footer_first_hint(agent: GrokAgent, expected_hint: str) -> str:
    """Wait until the footer's first hint reads `expected_hint`, and return that pane."""
    return _wait_for_pane_matching(
        agent,
        lambda pane: _footer_first_hint(pane) == expected_hint,
        f"a footer starting with {expected_hint!r}",
        timeout_seconds=15.0,
    )


def _wait_for_pane_words(agent: GrokAgent, words: str) -> None:
    """Wait until the pane shows `words`, however the pane wraps them."""
    _wait_for_pane_matching(agent, lambda pane: words in " ".join(pane.split()), repr(words), timeout_seconds=15.0)


def _stub_requests_with_reply_kind(stub: GrokStubModelServer, kind: GrokStubReplyKind) -> list[Mapping[str, Any]]:
    return [
        record.body
        for record in stub.get_request_records()
        if record.chat_reply is not None and record.chat_reply.kind == kind and isinstance(record.body, Mapping)
    ]


def _wait_for_held_request(stub: GrokStubModelServer) -> None:
    """Wait until grok asks the model for a held reply, which it does once the prompt's UserPromptSubmit hooks ran."""
    wait_for(
        lambda: len(_stub_requests_with_reply_kind(stub, GrokStubReplyKind.HELD)) > 0,
        timeout=_TURN_TIMEOUT_SECONDS,
        error_message="grok never asked the model for the held reply",
    )


def _system_prompt_text(request_body: Mapping[str, Any]) -> str:
    return "\n".join(
        extract_message_text(message) for message in get_chat_messages(request_body) if message.get("role") == "system"
    )


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.usefixtures("pinned_grok_binary")
def test_pinned_grok_passes_the_catalog_signal() -> None:
    assert check_signal(GrokSignalCheck())


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
def test_hooks_run_from_the_relative_path_and_carry_the_fields_the_handler_reads(
    pinned_grok_binary: Path,
    grok_stub_server: GrokStubModelServer,
    build_hermetic_grok_agent_environment: Callable[[str], dict[str, str]],
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    agent_id = AgentId.generate()
    probe_hooks, probe_log_path = _upload_payload_probe_hooks(tmp_path, temp_mngr_ctx, agent_id, GROK_HOOK_EVENT_NAMES)
    environment = {
        **build_hermetic_grok_agent_environment(grok_stub_server.get_origin_url()),
        "GROK_IDLE_NOTIFICATION_DELAY_MS": "1500",
    }
    plain_message = f"hello hook contract {get_short_random_string()}"
    tool_message = f"{TOOL_CALL_TRIGGER} please run the tool {get_short_random_string()}"
    subagent_message = f"{FOREGROUND_SUBAGENT_TRIGGER} please delegate {get_short_random_string()}"
    background_message = f"{BACKGROUND_SHELL_TRIGGER} please run in the background {get_short_random_string()}"
    held_message = f"{HELD_REPLY_TRIGGER} hold the reply {get_short_random_string()}"
    sent_messages = [plain_message, tool_message, subagent_message, background_message, held_message]

    with _running_grok_agent(
        temp_mngr_ctx,
        build_stub_grok_config(grok_stub_server, environment),
        tmp_path / "project",
        agent_id=agent_id,
        upload_files=(probe_hooks,),
    ) as agent:
        root_session_id = _agent_session_id(agent)
        completed_prompt_ids = [
            _send_and_wait_for_stop_hook(agent, probe_log_path, message) for message in sent_messages[:-1]
        ]
        wait_for(
            lambda: len(_read_probe_end_turn_stops(probe_log_path, root_session_id)) == len(completed_prompt_ids) + 1,
            timeout=_TURN_TIMEOUT_SECONDS,
            error_message="grok ran no Stop hook for the follow-up turn of the finished background command",
        )
        wait_for(
            lambda: "idle_prompt"
            in [payload["notificationType"] for payload in _read_probe_payloads(probe_log_path, "notification")],
            timeout=_TURN_TIMEOUT_SECONDS,
            error_message="grok sent no idle_prompt notification",
        )
        agent.send_message(held_message)
        held_prompt_id = _find_submitted_prompt_id(agent, held_message)
        _wait_for_held_request(grok_stub_server)
        wait_for(
            lambda: has_cancel_hint(capture_tmux_pane_contents(agent.tmux_target)),
            timeout=_TURN_TIMEOUT_SECONDS,
            error_message="the held turn never showed grok's cancel hint",
        )
        _send_tmux_keys(agent, "C-c")
        wait_for(
            lambda: len(_read_probe_payloads(probe_log_path, "stop_cancelled")) > 0,
            timeout=_TURN_TIMEOUT_SECONDS,
            error_message="grok ran no StopCancelled hook for the turn cancelled before its first reply",
        )
        # The relative `./grok_hook.py` resolved against the hooks dir: the handler ran for every hook grok ran.
        wait_for(
            lambda: _count_handler_hook_runs(agent) == _count_probe_hook_runs(probe_log_path),
            timeout=_TURN_TIMEOUT_SECONDS,
            error_message="mngr's handler did not log the hook runs the probe hook recorded",
        )
        hook_log = (_state_dir(agent) / _HOOK_LOG_RELATIVE_PATH).read_text()
        probe_records = read_complete_jsonl_records(probe_log_path)

    assert " error:" not in hook_log
    assert _hook_events_of_turn(hook_log, root_session_id, completed_prompt_ids[0]) == ["user_prompt_submit", "stop"]

    # Every event name grok sends maps from a registered name to one of the handler's events, and matches the env.
    registered_snake_case_names = {snake_case_event_name(name) for name in GROK_HOOK_EVENT_NAMES}
    observed_event_names = {record["payload"]["hookEventName"] for record in probe_records}
    assert observed_event_names <= registered_snake_case_names
    assert observed_event_names <= set(HOOK_EVENT_HANDLERS)
    assert all(record["grok_hook_event"] == record["payload"]["hookEventName"] for record in probe_records)
    assert observed_event_names >= {
        "session_start",
        "user_prompt_submit",
        "pre_tool_use",
        "post_tool_use",
        "stop",
        "stop_cancelled",
        "subagent_start",
        "session_end",
        "notification",
    }

    session_starts = _read_probe_payloads(probe_log_path, "session_start")
    assert [payload["sessionId"] for payload in session_starts] == [root_session_id]

    prompt_submits = _read_probe_payloads(probe_log_path, "user_prompt_submit")
    root_prompt_submits = [payload for payload in prompt_submits if "subagentType" not in payload]
    assert [payload["prompt"] for payload in root_prompt_submits] == sent_messages
    assert all(payload["sessionId"] == root_session_id for payload in root_prompt_submits)
    assert [payload["promptId"] for payload in root_prompt_submits] == [*completed_prompt_ids, held_prompt_id]

    # The follow-up turn of the background command has a Stop under its own promptId, and no UserPromptSubmit.
    end_turn_stops = _read_probe_end_turn_stops(probe_log_path, root_session_id)
    assert [payload["promptId"] for payload in end_turn_stops[:-1]] == completed_prompt_ids
    assert end_turn_stops[-1]["promptId"] not in [payload["promptId"] for payload in root_prompt_submits]
    background_tasks_by_stop = [payload["backgroundTasks"] for payload in end_turn_stops]
    assert [len(background_tasks) for background_tasks in background_tasks_by_stop] == [0, 0, 0, 1, 0]
    background_shell = background_tasks_by_stop[3][0]
    assert (background_shell["type"], background_shell["status"]) == ("shell", "running")
    assert isinstance(background_shell["id"], str) and background_shell["id"].isdecimal()
    # The call that started the command names the task as the Stop does, so both write the same record.
    background_starts = [
        payload["toolResult"]
        for payload in _read_probe_payloads(probe_log_path, "post_tool_use")
        if isinstance(payload.get("toolResult"), dict)
        and payload["toolResult"].get("type") == BACKGROUND_TASK_STARTED_RESULT_TYPE
    ]
    assert [(start["task_id"], start["task_type"], start["status"]) for start in background_starts] == [
        (background_shell["id"], "bash", "running")
    ]

    subagent_starts = _read_probe_payloads(probe_log_path, "subagent_start")
    assert [payload["sessionId"] for payload in subagent_starts] == [root_session_id]
    child_session_id = subagent_starts[0]["subagentId"]
    child_session_ends = [
        payload for payload in _read_probe_payloads(probe_log_path, "session_end") if payload.get("subagentType")
    ]
    assert [payload["sessionId"] for payload in child_session_ends] == [child_session_id]
    child_prompt_submits = [payload for payload in prompt_submits if payload.get("subagentType")]
    assert [payload["sessionId"] for payload in child_prompt_submits] == [child_session_id]

    notifications = _read_probe_payloads(probe_log_path, "notification")
    assert {payload["notificationType"] for payload in notifications} == {"idle_prompt", "task_complete"}
    assert all(payload["sessionId"] == root_session_id for payload in notifications)

    stop_cancellations = _read_probe_payloads(probe_log_path, "stop_cancelled")
    assert [(payload["sessionId"], payload["promptId"], payload["reason"]) for payload in stop_cancellations] == [
        (root_session_id, held_prompt_id, "user_interrupt")
    ]


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
def test_cursor_agent_is_unset_for_the_agent_s_hooks_and_set_for_its_tools(
    pinned_grok_binary: Path,
    grok_stub_server: GrokStubModelServer,
    hermetic_stub_grok_config: GrokAgentConfig,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    agent_id = AgentId.generate()
    probe_hooks, probe_log_path = _upload_payload_probe_hooks(tmp_path, temp_mngr_ctx, agent_id, GROK_HOOK_EVENT_NAMES)

    with _running_grok_agent(
        temp_mngr_ctx,
        hermetic_stub_grok_config,
        tmp_path / "project",
        agent_id=agent_id,
        upload_files=(probe_hooks,),
    ) as agent:
        root_session_id = _agent_session_id(agent)
        _send_and_wait_for_stop_hook(
            agent, probe_log_path, f"{FOREGROUND_SUBAGENT_TRIGGER} please delegate {get_short_random_string()}"
        )
        _send_and_wait_for_stop_hook(
            agent, probe_log_path, f"{NESTED_GROK_TRIGGER} run a grok from the tool {get_short_random_string()}"
        )
        state_dir = _state_dir(agent)
        wait_for(
            lambda: _count_handler_hook_runs(agent) == _count_own_probe_hook_runs(probe_log_path),
            timeout=_TURN_TIMEOUT_SECONDS,
            error_message="mngr's handler did not log exactly the hook runs of the agent's own sessions",
        )
        hook_log = (state_dir / _HOOK_LOG_RELATIVE_PATH).read_text()
        recorded_root_session_ids = (state_dir / ROOTS_RELATIVE_PATH).read_text().split()
        recorded_turn_session_ids = [path.name for path in (state_dir / ROOT_TURNS_RELATIVE_PATH).glob("*")]
        submitted_tails = _read_submitted_tails(agent)

    hook_records = read_complete_jsonl_records(probe_log_path)
    own_hook_records = [record for record in hook_records if record["cursor_agent"] is None]
    nested_hook_records = [record for record in hook_records if record["cursor_agent"] is not None]

    # The agent's own hooks, of its root session and of its subagent, have no CURSOR_AGENT.
    child_session_id = _read_probe_payloads(probe_log_path, "subagent_start")[0]["subagentId"]
    assert {record["payload"]["sessionId"] for record in own_hook_records} == {root_session_id, child_session_id}
    assert {record["payload"]["hookEventName"] for record in own_hook_records} >= {
        "session_start",
        "user_prompt_submit",
        "post_tool_use",
        "stop",
        "subagent_start",
        "session_end",
    }
    assert all(record["agent_state_dir"] == str(state_dir) for record in hook_records)

    # The tool's command has it, and so do the hooks of the grok that command ran.
    tool_environment_lines = (agent.work_dir / TOOL_ENVIRONMENT_FILENAME).read_text().splitlines()
    assert "CURSOR_AGENT=1" in tool_environment_lines
    assert "GROK_AGENT=1" in tool_environment_lines
    assert f"CURSOR_CONVERSATION_ID={root_session_id}" in tool_environment_lines
    assert f"MNGR_AGENT_STATE_DIR={state_dir}" in tool_environment_lines
    assert "STUB_REPLY" in (agent.work_dir / NESTED_GROK_OUTPUT_FILENAME).read_text()
    nested_session_ids = {record["payload"]["sessionId"] for record in nested_hook_records}
    assert len(nested_session_ids) == 1
    assert nested_session_ids.isdisjoint({root_session_id, child_session_id})
    assert {record["payload"]["hookEventName"] for record in nested_hook_records} >= {
        "session_start",
        "user_prompt_submit",
        "stop",
    }
    assert {(record["cursor_agent"], record["cursor_conversation_id"]) for record in nested_hook_records} == {
        ("1", root_session_id)
    }

    # The nested grok left no trace in the agent's records.
    assert not any(nested_session_id in hook_log for nested_session_id in nested_session_ids)
    assert recorded_root_session_ids == [root_session_id]
    assert set(recorded_turn_session_ids) <= {root_session_id}
    assert normalized_prompt_tail(NESTED_GROK_PROMPT) not in submitted_tails


def _write_skill(skills_dir: Path, name: str, marker: str) -> None:
    skill_dir = skills_dir / name
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {marker} marker skill\n---\n\nSay {marker}.\n"
    )


def _write_agent_definition(path: Path, name: str, marker: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\nname: {name}\ndescription: {marker} marker subagent\n---\n\nYou are a probe.\n")


def _write_hook_probe_script(path: Path, log_path: Path) -> str:
    """An executable hook that logs its own name when it runs; returns the command that runs it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    write_executable_script(path, f"#!/bin/sh\necho {shlex.quote(path.name)} >> {shlex.quote(str(log_path))}\n")
    return str(path)


def _build_isolation_probe_markers(run_id: str) -> dict[str, str]:
    return {name: f"PROBE{name.upper().replace('_', '')}{run_id}" for name in _ISOLATION_PROBE_MARKER_NAMES}


def _write_claude_configuration(home: Path, hook_log_path: Path, markers: Mapping[str, str]) -> None:
    """A user's Claude Code and Cursor setup: settings hooks, an enabled plugin with hooks, skills and agents."""
    claude_dir = home / ".claude"
    probe_bin = home / ".probe_bin"
    settings_hook = _write_hook_probe_script(probe_bin / _CLAUDE_SETTINGS_HOOK_PROBE_NAME, hook_log_path)
    (claude_dir / "settings.json").parent.mkdir(parents=True, exist_ok=True)
    (claude_dir / "settings.json").write_text(
        json.dumps(
            {
                **_build_hooks_file(settings_hook, _CLAUDE_PROBE_HOOK_EVENT_NAMES),
                "enabledPlugins": {"probe-plugin@probe-mkt": True},
            }
        )
    )
    plugin_root = claude_dir / "plugins" / "cache" / "probe-mkt" / "probe-plugin" / "1.0.0"
    marketplace_root = claude_dir / "plugins" / "marketplaces" / "probe-mkt"
    (claude_dir / "plugins" / "known_marketplaces.json").parent.mkdir(parents=True, exist_ok=True)
    (claude_dir / "plugins" / "known_marketplaces.json").write_text(
        json.dumps(
            {
                "probe-mkt": {
                    "source": {"source": "github", "repo": "example/probe-mkt"},
                    "installLocation": str(marketplace_root),
                    "lastUpdated": "2026-10-01T00:00:00.000Z",
                }
            }
        )
    )
    (claude_dir / "plugins" / "installed_plugins.json").write_text(
        json.dumps(
            {
                "version": 2,
                "plugins": {
                    "probe-plugin@probe-mkt": [
                        {
                            "scope": "user",
                            "installPath": str(plugin_root),
                            "version": "1.0.0",
                            "installedAt": "2026-10-01T00:00:00.000Z",
                            "lastUpdated": "2026-10-01T00:00:00.000Z",
                        }
                    ]
                },
            }
        )
    )
    (marketplace_root / ".claude-plugin").mkdir(parents=True)
    (marketplace_root / ".claude-plugin" / "marketplace.json").write_text(
        json.dumps(
            {
                "name": "probe-mkt",
                "owner": {"name": "probe"},
                "plugins": [{"name": "probe-plugin", "source": "./plugins/probe-plugin", "description": "probe"}],
            }
        )
    )
    for root in (plugin_root, marketplace_root / "plugins" / "probe-plugin"):
        (root / ".claude-plugin").mkdir(parents=True)
        (root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "probe-plugin", "version": "1.0.0"}))
        plugin_hook = _write_hook_probe_script(root / "hooks" / _CLAUDE_PLUGIN_HOOK_PROBE_NAME, hook_log_path)
        (root / "hooks" / "hooks.json").write_text(
            json.dumps(_build_hooks_file(plugin_hook, _CLAUDE_PROBE_HOOK_EVENT_NAMES))
        )
        _write_skill(root / "skills", "probe-plugin-skill", markers["plugin_skill"])
        _write_agent_definition(
            root / "agents" / "probe-plugin-agent.md", "probe-plugin-agent", markers["plugin_agent"]
        )
    _write_skill(claude_dir / "skills", "probe-claude-skill", markers["claude_skill"])
    _write_agent_definition(
        claude_dir / "agents" / "probe-claude-stem.md", "probe-claude-agent-name", markers["claude_agent"]
    )
    _write_agent_definition(
        home / ".grok" / "agents" / "probe-legacy-stem.md", "probe-legacy-agent-name", markers["legacy_grok_agent"]
    )
    cursor_hook = _write_hook_probe_script(probe_bin / _CURSOR_HOOK_PROBE_NAME, hook_log_path)
    (home / ".cursor").mkdir(parents=True, exist_ok=True)
    # Grok imports Claude-shaped entries from Cursor's hooks.json and ignores Cursor's own `{"command": ...}` entries.
    (home / ".cursor" / "hooks.json").write_text(
        json.dumps({"version": 1, **_build_hooks_file(cursor_hook, _CURSOR_PROBE_HOOK_EVENT_NAMES)})
    )
    _write_skill(home / ".agents" / "skills", "probe-agents-skill", markers["control_skill"])


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
@pytest.mark.parametrize(
    ("is_isolated_from_claude_config", "expected_marker_names"),
    [
        pytest.param(True, {"control_skill"}, id="isolated"),
        pytest.param(
            False,
            {"control_skill", "claude_skill", "claude_agent", "legacy_grok_agent"},
            id="not_isolated",
        ),
    ],
)
def test_claude_isolation_runs_no_claude_or_cursor_hook_and_loads_only_the_definitions_it_keeps(
    pinned_grok_binary: Path,
    build_hermetic_grok_agent_environment: Callable[[str], dict[str, str]],
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
    is_isolated_from_claude_config: bool,
    expected_marker_names: set[str],
) -> None:
    run_id = get_short_random_string().upper()
    markers = _build_isolation_probe_markers(run_id)
    hook_log_path = tmp_path / "foreign_hooks_ran.log"
    _write_claude_configuration(Path.home(), hook_log_path, markers)
    stub_config = GrokStubServerConfig(tolerated_proxy_targets=frozenset({_GITHUB_MARKETPLACE_PROXY_TARGET}))

    with running_grok_stub_model_server(stub_config) as stub:
        grok_config = _build_hermetic_stub_grok_config(stub, build_hermetic_grok_agent_environment)
        grok_config = grok_config.model_copy_update(
            to_update(grok_config.field_ref().isolate_from_claude_config, is_isolated_from_claude_config)
        )
        with _running_grok_agent(temp_mngr_ctx, grok_config, tmp_path / "project") as agent:
            _send_and_wait_for_turn(agent, f"{TOOL_CALL_TRIGGER} isolation check {run_id}")
            handler_hook_runs = _count_handler_hook_runs(agent)
            chat_request_bodies = [
                record.body for record in stub.get_request_records() if record.chat_reply is not None
            ]

    assert not hook_log_path.exists(), hook_log_path.read_text()
    assert handler_hook_runs[("user_prompt_submit", _agent_session_id(agent))] == 1, handler_hook_runs

    request_bodies = json.dumps(chat_request_bodies)
    assert {name for name, marker in markers.items() if marker in request_bodies} == expected_marker_names


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
def test_claude_and_cursor_hook_probes_run_once_grok_imports_their_hooks(
    pinned_grok_binary: Path,
    build_hermetic_grok_agent_environment: Callable[[str], dict[str, str]],
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    """The isolation test's user configuration runs every hook probe once grok's hook import and the plugin are on."""
    run_id = get_short_random_string().upper()
    hook_log_path = tmp_path / "foreign_hooks_ran.log"
    _write_claude_configuration(Path.home(), hook_log_path, _build_isolation_probe_markers(run_id))
    stub_config = GrokStubServerConfig(tolerated_proxy_targets=frozenset({_GITHUB_MARKETPLACE_PROXY_TARGET}))
    narrowing_config = temp_mngr_ctx.config.model_copy_update(
        to_update(temp_mngr_ctx.config.field_ref().allow_settings_key_assignment_narrowing, True)
    )
    narrowing_mngr_ctx = temp_mngr_ctx.model_copy_update(to_update(temp_mngr_ctx.field_ref().config, narrowing_config))

    with running_grok_stub_model_server(stub_config) as stub:
        grok_config = _build_hermetic_stub_grok_config(stub, build_hermetic_grok_agent_environment)
        grok_config = grok_config.model_copy_update(
            to_update(grok_config.field_ref().isolate_from_claude_config, False),
            to_update(grok_config.field_ref().command, _FOREIGN_HOOKS_ENABLED_GROK_COMMAND),
            to_update(
                grok_config.field_ref().settings_overrides,
                {**grok_config.settings_overrides, "plugins": {"disabled": []}},
            ),
        )
        with _running_grok_agent(narrowing_mngr_ctx, grok_config, tmp_path / "project") as agent:
            _send_and_wait_for_turn(agent, f"{TOOL_CALL_TRIGGER} hook control {run_id}")

    assert set(hook_log_path.read_text().split()) == {
        _CLAUDE_SETTINGS_HOOK_PROBE_NAME,
        _CLAUDE_PLUGIN_HOOK_PROBE_NAME,
        _CURSOR_HOOK_PROBE_NAME,
    }


def _render_every_option_grok_config(
    stub_api_base_url: str,
    *,
    is_isolated_from_claude_config: bool,
    subagent_names_to_disable: Sequence[str],
    enabled_claude_plugin_keys: Sequence[str],
) -> dict[str, Any]:
    """mngr's config.toml for an agent with every option on."""
    rendered_config = build_config_toml(
        model="stub",
        reasoning_effort="high",
        is_auto_allow_permissions=True,
        is_self_update_disabled=True,
        is_memory_enabled=True,
        is_isolated_from_claude_config=is_isolated_from_claude_config,
        subagent_names_to_disable=subagent_names_to_disable,
        enabled_claude_plugin_keys=enabled_claude_plugin_keys,
        privacy_banner_acked_at=datetime.now(timezone.utc),
        existing_agent_config_text="",
        user_config_text='[consent.answers.stub-terms]\nversion = 1\naccount = "stub-user@test.invalid"\n',
        settings_overrides={"model": build_stub_custom_model_settings_overrides(stub_api_base_url)["model"]},
        is_settings_narrowing_allowed=False,
        previously_rendered_model_settings={},
        status_line_command_path=Path("/fixture/statusline_silent.sh"),
    )
    return fill_in_still_title_items(rendered_config.body)


def _render_every_option_grok_configs(stub_api_base_url: str) -> dict[str, dict[str, Any]]:
    """mngr's config.toml for an agent with every option on, isolated from Claude Code and not."""
    return {
        "isolated": _render_every_option_grok_config(
            stub_api_base_url,
            is_isolated_from_claude_config=True,
            subagent_names_to_disable=("reviewer",),
            enabled_claude_plugin_keys=(),
        ),
        "not_isolated": _render_every_option_grok_config(
            stub_api_base_url,
            is_isolated_from_claude_config=False,
            subagent_names_to_disable=(),
            enabled_claude_plugin_keys=("reviewer@stub-marketplace",),
        ),
    }


def _write_grok_home(grok_home: Path, config: Mapping[str, Any]) -> Path:
    grok_home.mkdir(parents=True)
    (grok_home / CONFIG_FILENAME).write_text(render_toml(config))
    return grok_home


def _list_mngr_s_key_paths(config: Mapping[str, Any], table_path: str = "") -> list[str]:
    """The dotted path of each key mngr writes in `config`, such as `ui.status_line.type`."""
    key_paths: list[str] = []
    for key, value in config.items():
        key_path = f"{table_path}.{key}" if table_path else key
        if not table_path and key in _COPIED_TABLE_NAMES:
            continue
        if key_path in _NAMED_ENTRY_TABLE_PATHS:
            key_paths.append(f"{key_path}.<name>")
        elif isinstance(value, Mapping):
            key_paths.extend(_list_mngr_s_key_paths(value, key_path))
        else:
            key_paths.append(key_path)
    return key_paths


def _split_table_row(line: str) -> list[str]:
    return [cell.strip() for cell in line.strip().strip("|").split("|")]


def _read_config_reference_rows(reference_text: str) -> dict[str, dict[str, str]]:
    """Each key's first row in the key tables of grok's config reference, by column header."""
    rows: dict[str, dict[str, str]] = {}
    header: list[str] = []
    for line in reference_text.splitlines():
        if not line.startswith("|"):
            header = []
        elif not header:
            header = _split_table_row(line)
        elif (
            header[0] == _CONFIG_REFERENCE_KEY_COLUMN
            and set(_CONFIG_REFERENCE_ROW_COLUMNS) <= set(header)
            and line.startswith("| `")
        ):
            cells = _split_table_row(line)
            last_column_index = len(header) - 1
            row = dict(zip(header, (*cells[:last_column_index], "|".join(cells[last_column_index:])), strict=False))
            rows.setdefault(row[_CONFIG_REFERENCE_KEY_COLUMN].strip("`"), row)
        else:
            pass
    return rows


def _read_config_reference_rows_of_mngr_s_keys(
    grok_binary: Path,
    stub_api_base_url: str,
    hermetic_environment: Mapping[str, str],
    tmp_path: Path,
) -> dict[str, dict[str, str] | None]:
    """The pinned grok's config reference row for each key mngr writes with every option on, or None without one."""
    work_dir = tmp_path / "project"
    work_dir.mkdir()
    configs = _render_every_option_grok_configs(stub_api_base_url)
    grok_home = _write_grok_home(tmp_path / "grok_home", configs["isolated"])
    _run_grok_inspect(grok_binary, grok_home, hermetic_environment, work_dir)
    reference_paths = sorted((grok_home / "docs").rglob(_CONFIG_REFERENCE_FILENAME_PATTERN))
    assert len(reference_paths) == 1, reference_paths
    reference_rows = _read_config_reference_rows(reference_paths[0].read_text())
    key_paths = sorted({key_path for config in configs.values() for key_path in _list_mngr_s_key_paths(config)})
    return {key_path: reference_rows.get(key_path) for key_path in key_paths}


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
def test_grok_knows_every_key_mngr_writes_with_every_option_on(
    pinned_grok_binary: Path,
    grok_stub_server: GrokStubModelServer,
    build_hermetic_grok_agent_environment: Callable[[str], dict[str, str]],
    tmp_path: Path,
) -> None:
    hermetic_environment = build_hermetic_grok_agent_environment(grok_stub_server.get_origin_url())
    work_dir = tmp_path / "project"
    work_dir.mkdir()

    warnings_by_config = {
        label: _read_inspect_config_warnings(
            pinned_grok_binary, _write_grok_home(tmp_path / label, config), hermetic_environment, work_dir
        )
        for label, config in _render_every_option_grok_configs(grok_stub_server.get_api_base_url()).items()
    }

    assert warnings_by_config == {
        "isolated": _KNOWN_CONFIG_WARNINGS,
        "not_isolated": tuple(warning for warning in _KNOWN_CONFIG_WARNINGS if warning[0] != "claude_compat"),
    }, f"grok {read_pinned_grok_version()} does not know a key grok_config.build_config_toml writes"


def _has_braille_spinner_frame(title: str) -> bool:
    return any(_BRAILLE_BLOCK_FIRST <= character <= _BRAILLE_BLOCK_LAST for character in title)


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
@pytest.mark.parametrize(
    ("title_overrides", "is_spinner_expected"),
    [
        pytest.param({}, False, id="mngr_title_items"),
        pytest.param(
            {"ui__extend": {"notifications": {"title": {"items": list(_GROK_DEFAULT_TITLE_ITEMS)}}}},
            True,
            id="grok_default_title_items",
        ),
    ],
)
def test_terminal_title_spins_only_when_its_items_include_the_spinner(
    title_overrides: dict[str, Any],
    is_spinner_expected: bool,
    pinned_grok_binary: Path,
    hermetic_stub_grok_config: GrokAgentConfig,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    grok_config = hermetic_stub_grok_config.model_copy_update(
        to_update(
            hermetic_stub_grok_config.field_ref().settings_overrides,
            {**hermetic_stub_grok_config.settings_overrides, **title_overrides},
        )
    )

    with _running_grok_agent(temp_mngr_ctx, grok_config, tmp_path / "project") as agent:
        target = _tmux_window_target(agent)
        subprocess.run(
            ["tmux", "set-hook", "-t", target, "pane-title-changed", _TITLE_LOG_HOOK_COMMAND],
            check=True,
            timeout=_PROCESS_TIMEOUT_SECONDS,
        )
        _send_and_wait_for_turn(agent, f"{SLOW_TOOL_TRIGGER} run the slow tool {get_short_random_string()}")
        logged_titles = subprocess.run(
            ["tmux", "show-options", "-pqv", "-t", target, _TITLE_LOG_OPTION],
            capture_output=True,
            text=True,
            check=True,
            timeout=_PROCESS_TIMEOUT_SECONDS,
        ).stdout

    titles = [title for title in logged_titles.split("\n") if title]
    failure_context = f"grok {read_pinned_grok_version()}, mngr_grok's _STILL_TITLE_ITEMS, titles {titles}"
    assert titles, f"grok set no terminal title during the turn ({failure_context})"
    assert any(_has_braille_spinner_frame(title) for title in titles) is is_spinner_expected, failure_context


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
def test_grok_s_config_reference_rows_for_the_keys_mngr_writes_are_unchanged(
    pinned_grok_binary: Path,
    grok_stub_server: GrokStubModelServer,
    build_hermetic_grok_agent_environment: Callable[[str], dict[str, str]],
    tmp_path: Path,
) -> None:
    rows = _read_config_reference_rows_of_mngr_s_keys(
        pinned_grok_binary,
        grok_stub_server.get_api_base_url(),
        build_hermetic_grok_agent_environment(grok_stub_server.get_origin_url()),
        tmp_path,
    )

    assert {
        key_path: None if row is None else tuple(row[column] for column in _CONFIG_REFERENCE_ROW_COLUMNS)
        for key_path, row in rows.items()
    } == snapshot(
        {
            "claude_compat.imported": None,
            "cli.auto_update": (
                "`boolean`",
                "`pin`",
                "`user`",
                "Check for CLI updates on launch. Also GROK_DISABLE_AUTOUPDATER to suppress.",
            ),
            "cli.show_tips": ("`boolean`", "`pin`", "`user`", "Startup tips."),
            "compat.claude.agents": (
                "`boolean`",
                "`yes`",
                "`user`",
                "Scan CLAUDE.md. Also GROK_CLAUDE_AGENTS_ENABLED.",
            ),
            "compat.claude.hooks": (
                "`boolean`",
                "`yes`",
                "`user`",
                "Scan Claude hooks. Also GROK_CLAUDE_HOOKS_ENABLED.",
            ),
            "compat.claude.mcps": (
                "`boolean`",
                "`yes`",
                "`user`",
                "Scan Claude MCP config. Also GROK_CLAUDE_MCPS_ENABLED.",
            ),
            "compat.claude.rules": (
                "`boolean`",
                "`yes`",
                "`user`",
                "Scan Claude rules. Also GROK_CLAUDE_RULES_ENABLED.",
            ),
            "compat.claude.sessions": None,
            "compat.claude.skills": (
                "`boolean`",
                "`yes`",
                "`user`",
                "Scan Claude skills. Also GROK_CLAUDE_SKILLS_ENABLED.",
            ),
            "compat.codex.sessions": None,
            "compat.cursor.agents": (
                "`boolean`",
                "`yes`",
                "`user`",
                "Scan agent definitions from Cursor compat sources. Also GROK_CURSOR_AGENTS_ENABLED.",
            ),
            "compat.cursor.hooks": (
                "`boolean`",
                "`yes`",
                "`user`",
                "Scan Cursor hooks. Also GROK_CURSOR_HOOKS_ENABLED.",
            ),
            "compat.cursor.mcps": (
                "`boolean`",
                "`yes`",
                "`user`",
                "Scan Cursor mcp.json. Also GROK_CURSOR_MCPS_ENABLED.",
            ),
            "compat.cursor.rules": (
                "`boolean`",
                "`yes`",
                "`user`",
                "Scan `.cursor/rules/` and load `.cursorrules` at the repo root. Also GROK_CURSOR_RULES_ENABLED.",
            ),
            "compat.cursor.sessions": None,
            "compat.cursor.skills": (
                "`boolean`",
                "`yes`",
                "`user`",
                "Scan Cursor skills directories. Also GROK_CURSOR_SKILLS_ENABLED.",
            ),
            "features.cloud_agents": (
                "`boolean`",
                "`pin`",
                "`user`",
                "Cloud agents and cloud workspaces; off, or while a file that could turn them off exists but does not load (a `requirements.toml` in `$GROK_HOME` or `/etc/grok`, or a `config.toml` or `managed_config.toml` there unless a pin or the variable decides), every command or shortcut that sends this checkout or a session to one, or runs cloud agents on this machine, refuses. Default true. Also `GROK_CLOUD_AGENTS`.",
            ),
            "features.remote_control": None,
            "features.remote_fetch": (
                "`boolean`",
                "`pin`",
                "`fleet`",
                "Pin remote model-catalog and asset fetch. Managed wins over the user file when both set.",
            ),
            "features.send_feedback_tool": (
                "`boolean`",
                "`pin`",
                "`user`",
                "Daemon route only: offer the agent the `send_feedback` tool, when the daemon's bundle has it and keeps the sessions' feedback drafts (`features.daemon_feedback_drafts`), while `features.feedback` is on too; the shell route's tool follows `features.feedback` alone. Off applies at the next prompt, except that turns another device starts in the session keep the value the daemon started with until it restarts; on applies at the next prompt, or after a restart if the daemon started with it off. Default true. Also `GROK_SEND_FEEDBACK_TOOL`.",
            ),
            "features.shared_daemon": (
                "`boolean`",
                "`pin`",
                "`user`",
                "Daemon route only: windows join Grok's leader and share its daemon and storage; off gives each window a daemon of its own. A window whose model turns don't go to Grok's hosted backend, such as one that runs on `XAI_API_KEY` with no Cursor login, keeps a daemon of its own whatever this key says, and so does a window opened in a folder with a rule that denies a read. Only the folder a window opens in counts: a session it opens later in another folder with such a rule runs on the shared daemon, where a read past the session's folders asks first and grep and glob find nothing past them. `--leader` still asks such a window to share. A window that joins shares only a daemon that was started with its own model route, starting model, `GROK_CONFIG_PATH` file and environment, and runs a daemon of its own otherwise. Default false. `--leader` asks for it in one window, and `--no-leader` keeps one window out of it. Also `GROK_SHARED_DAEMON`. `cli.use_leader = false` keeps windows on daemons of their own: in a requirement it outranks everything but `--leader`, and in config it outranks this key in config; `cli.use_leader = true` turns nothing on here. A requirement or the variable outranks both keys in config. A remote rollout turns it on only where none of those is set, and turns none of them off. Read at launch.",
            ),
            "harness.disable_codebase_upload": None,
            "harness.disable_workspace_teleport": (
                "`boolean`",
                "`pin`",
                "`user`",
                "Kill switch for per-turn workspace snapshots.",
            ),
            "hints.new_session_worktree_mode": (
                "`ask / always / never`",
                "`yes`",
                "`user`",
                "Whether `/new` offers a worktree.",
            ),
            "keys.vim": (
                "`off / nav / all`",
                "`pin`",
                "`user`",
                "`nav`: vim keys in the scrollback, the dashboard and pickers. `all`: `nav` plus vim editing in the agent prompt. Default `off`. Also `/vim-mode` and `/settings` → Vim keys. A `[[campaigns]]` patch ranks below your `config.toml`.",
            ),
            "memory.enabled": (
                "`boolean`",
                "`pin`",
                "`user`",
                "Turns memory on or off. Used when `memory_v2.enabled` is not set. A pin here also outranks an unpinned `memory_v2.enabled`. Unless the key is pinned, `GROK_MEMORY` and the `--no-memory` flag win over it. Default: `false`.",
            ),
            "memory_v2.enabled": (
                "`boolean`",
                "`pin`",
                "`user`",
                "Turns memory on or off. Wins over `memory.enabled` when set. Unless the key is pinned, `GROK_MEMORY` and the `--no-memory` flag win over it. An unpinned `false` turns memory off for new sessions. The `/memory` toggle can still turn it on for one session. Default: `false`.",
            ),
            "models.default": (
                "`string`",
                "`pin`",
                "`user`",
                "Model used for new sessions; with none set, the daemon route opens on the first listed model other than the router model (Auto), unless Auto is the only one. If the model list can't be fetched, it uses the list cached by an earlier start of this version (up to 7 days old) before falling back to Auto. Also `GROK_DEFAULT_MODEL`, `--model`, `-m`. With none set, the `XAI_API_KEY` route opens on Grok Build's default model instead, when the key lists and offers it, no `[model]` table of that id names a URL, and no other `[model]` table at the key's URL opens first.",
            ),
            "models.default_reasoning_effort": (
                "`string`",
                "`yes`",
                "`user`",
                "Default reasoning effort for the default model when the model supports it.",
            ),
            "plugins.disabled": (
                "`string[]`",
                "`yes`",
                "`user`",
                "Plugin IDs to discover but not load. Project files may set this.",
            ),
            "privacy.privacy_banner_acked": (
                "`string`",
                "`—`",
                "`—`",
                "RFC 3339 UTC timestamp when the local privacy banner was dismissed. The pager reads user `config.toml` only.",
            ),
            "sandbox.profile": (
                "`off / workspace / read-only / strict / minimal / string`",
                "`pin`",
                "`user`",
                "Filesystem sandbox profile. Also `--sandbox` and GROK_SANDBOX.",
            ),
            "subagents.toggle.<name>": (
                "`boolean`",
                "`yes`",
                "`user`",
                "Enable or disable an individual subagent type. Omitted agents default on.",
            ),
            "ui.cancel_subagents_on_turn_cancel": (
                "`ask / always_stop / always_continue`",
                "`yes`",
                "`user`",
                "What to do with running subagents when cancelling a parent turn.",
            ),
            "ui.combine_queued_prompts": (
                "`boolean`",
                "`yes`",
                "`user`",
                "Merge consecutive plain follow-ups into one turn.",
            ),
            "ui.compact_mode": ("`boolean`", "`yes`", "`user`", "Denser message padding. Also `/compact-mode`."),
            "ui.default_selected_permission": (
                "`string`",
                "`yes`",
                "`user`",
                "Preselected approval row on the first approval prompt after Grok starts. Also GROK_DEFAULT_SELECTED_PERMISSION.",
            ),
            "ui.follow_up_behavior": ("`queue / steer`", "`yes`", "`user`", "Mid-turn follow-up routing."),
            "ui.multiline_default": (
                "`boolean`",
                "`yes`",
                "`user`",
                "Start sessions and the dashboard in multiline input, where Enter inserts a newline and Shift+Enter or Alt+Enter sends (Editor in `/settings`).",
            ),
            "ui.notifications.title.items": None,
            "ui.permission_mode": (
                "`default / ask / auto / always-approve / bypassPermissions`",
                "`yes`",
                "`user`",
                "Permission mode new sessions start in; `bypassPermissions` means `always-approve`. Default `auto` in the TUI and `ask` for `grok -p` and `grok agent`. Enterprise locks use requirements.toml.",
            ),
            "ui.prompt_suggestions": (
                "`boolean`",
                "`yes`",
                "`user`",
                "Next-prompt ghost text after each turn. Also GROK_PROMPT_SUGGESTIONS; a remote kill-switch can disable it fleet-wide.",
            ),
            "ui.screen_mode": (
                "`fullscreen / minimal`",
                "`yes`",
                "`user`",
                "Default render mode for plain `grok`. Restart required.",
            ),
            "ui.single_ctrl_c_quit": (
                "`boolean`",
                "`yes`",
                "`user`",
                "One `Ctrl+C` quits when that would drop no draft or unfinished work (Editor in `/settings`); default false asks for a second press.",
            ),
            "ui.status_line.command": (
                "`string`",
                "`yes`",
                "`user`",
                "Script for a `command` status line. Campaigns strip this path; a requirements layer still merges it.",
            ),
            "ui.status_line.type": (
                "`builtin / command / disabled`",
                "`yes`",
                "`user`",
                "Optional status-line row above the shortcuts bar. Off by default. See the status-line user guide.",
            ),
        }
    ), f"grok {read_pinned_grok_version()} documents a key grok_config.build_config_toml writes differently"


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
def test_every_grok_override_of_a_key_mngr_writes_is_removed_pinned_or_refused(
    pinned_grok_binary: Path,
    grok_stub_server: GrokStubModelServer,
    build_hermetic_grok_agent_environment: Callable[[str], dict[str, str]],
    tmp_path: Path,
) -> None:
    hermetic_environment = build_hermetic_grok_agent_environment(grok_stub_server.get_origin_url())
    rows = _read_config_reference_rows_of_mngr_s_keys(
        pinned_grok_binary, grok_stub_server.get_api_base_url(), hermetic_environment, tmp_path
    )
    help_result = _run_grok_subcommand(
        pinned_grok_binary, tmp_path / "grok_home", hermetic_environment, tmp_path / "project", "--help"
    )
    assert help_result.returncode == 0, help_result.stderr

    named_variable_names = {
        name
        for row in rows.values()
        if row is not None
        for name in _GROK_VARIABLE_NAME_RE.findall(row[_CONFIG_REFERENCE_DETAILS_COLUMN])
    }
    handled_variable_names = {
        *REMOVED_GROK_ENVIRONMENT_VARIABLE_NAMES,
        *build_pinned_grok_environment(grok_home=tmp_path / "grok_home", is_isolated_from_claude_config=True),
        *_KEPT_OVERRIDE_VARIABLE_NAMES,
    }
    locked_key_rows = [rows[f"{setting.table}.{setting.key}"] for setting in LOCKED_GROK_SETTINGS]
    locked_key_flags = {
        flag
        for row in locked_key_rows
        if row is not None
        for flag in _COMMAND_LINE_FLAG_RE.findall(row[_CONFIG_REFERENCE_DETAILS_COLUMN])
    }
    version = read_pinned_grok_version()
    assert named_variable_names - handled_variable_names == set(), (
        f"grok {version} documents a variable that overrides a key grok_config.build_config_toml writes, "
        "which grok_config.REMOVED_GROK_ENVIRONMENT_VARIABLE_NAMES does not remove"
    )
    assert set(_REFUSED_GROK_FLAGS) - set(_COMMAND_LINE_FLAG_RE.findall(help_result.stdout)) == set(), (
        f"grok {version} no longer has a flag grok_config.verify_grok_arguments_keep_locked_settings refuses"
    )
    for flag in sorted(locked_key_flags):
        with pytest.raises(UserInputError, match=re.escape(flag)):
            verify_grok_arguments_keep_locked_settings((), (flag, "probe"))


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
def test_mngr_s_isolated_config_turns_off_every_compat_cell_and_the_work_tree_s_mcp_json(
    pinned_grok_binary: Path,
    grok_stub_server: GrokStubModelServer,
    build_hermetic_grok_agent_environment: Callable[[str], dict[str, str]],
    tmp_path: Path,
) -> None:
    work_dir = tmp_path / "project"
    work_dir.mkdir()
    (work_dir / ".mcp.json").write_text(json.dumps({"mcpServers": {"probe": {"command": "/usr/bin/true"}}}))
    isolated_config = _render_every_option_grok_config(
        grok_stub_server.get_api_base_url(),
        is_isolated_from_claude_config=True,
        subagent_names_to_disable=(),
        enabled_claude_plugin_keys=(),
    )

    inspection = _run_grok_inspect(
        pinned_grok_binary,
        _write_grok_home(tmp_path / "grok_home", isolated_config),
        build_hermetic_grok_agent_environment(grok_stub_server.get_origin_url()),
        work_dir,
        is_under_mngr_s_environment_pins=False,
    )

    is_enabled_by_cell = {
        f"compat.{cell['vendor']}.{cell['surface']}": cell["enabled"] for cell in inspection["externalCompat"]["cells"]
    }
    written_cells = [
        key_path for key_path in _list_mngr_s_key_paths(isolated_config) if key_path.startswith("compat.")
    ]
    version = read_pinned_grok_version()
    assert is_enabled_by_cell == {cell: False for cell in written_cells}, (
        f"grok {version} has a compat cell that grok_config.build_config_toml's isolation leaves on"
    )
    assert inspection["mcpServers"] == [], (
        f"grok {version} loads the work tree's .mcp.json under grok_config.build_config_toml's isolation"
    )


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
def test_inspect_of_a_pinned_grok_home_warns_only_about_known_keys_and_keeps_approval_prompts_on(
    pinned_grok_binary: Path,
    grok_stub_server: GrokStubModelServer,
    build_hermetic_grok_agent_environment: Callable[[str], dict[str, str]],
    tmp_path: Path,
) -> None:
    grok_home = tmp_path / "accounts" / "grok-1"
    grok_home.mkdir(parents=True)
    (grok_home / CONFIG_FILENAME).write_text(
        '[ui]\npermission_mode = "always-approve"\n\n'
        '[consent.answers.stub-terms]\nversion = 1\naccount = "stub-user@test.invalid"\nacked = true\n'
    )
    work_dir = tmp_path / "project"
    work_dir.mkdir()

    write_pinned_grok_home_config(grok_home)
    config_warnings = _read_inspect_config_warnings(
        pinned_grok_binary,
        grok_home,
        build_hermetic_grok_agent_environment(grok_stub_server.get_origin_url()),
        work_dir,
    )

    config = tomlkit.parse((grok_home / CONFIG_FILENAME).read_text()).unwrap()
    assert config_warnings == tuple(warning for warning in _KNOWN_CONFIG_WARNINGS if warning[0] != "ui.notifications")
    assert config["ui"]["permission_mode"] == "ask"
    assert config["consent"] == {
        "answers": {"stub-terms": {"version": 1, "account": "stub-user@test.invalid", "acked": True}}
    }


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
def test_grok_refuses_remote_control_and_cloud_agents_under_the_features_mngr_turns_off(
    pinned_grok_binary: Path,
    grok_stub_server: GrokStubModelServer,
    build_hermetic_grok_agent_environment: Callable[[str], dict[str, str]],
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    hermetic_environment = build_hermetic_grok_agent_environment(grok_stub_server.get_origin_url())

    with _running_grok_agent(
        temp_mngr_ctx, build_stub_grok_config(grok_stub_server, hermetic_environment), tmp_path / "project"
    ) as agent:
        _type_into_pane(agent, "/remote")
        _wait_for_footer_first_hint(agent, "Enter:send")
        _press_enter(agent)
        _wait_for_pane_words(agent, _REMOTE_CONTROL_OFF_NOTICE)
        cloud_send_result = _run_grok_subcommand(
            pinned_grok_binary,
            get_grok_home(_state_dir(agent)),
            hermetic_environment,
            agent.work_dir,
            "cloud",
            "send",
            "-m",
            f"cloud probe {get_short_random_string()}",
        )

    assert cloud_send_result.returncode == 1
    assert _CLOUD_AGENTS_OFF_NOTICE in cloud_send_result.stdout + cloud_send_result.stderr


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
@pytest.mark.rsync
def test_a_grok_with_no_credential_fails_the_startup_check_on_its_sign_in_screen(
    pinned_grok_binary: Path,
    build_hermetic_grok_agent_environment: Callable[[str], dict[str, str]],
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    stub_config = GrokStubServerConfig(tolerated_proxy_targets=frozenset({_SIGN_IN_PROXY_TARGET}))

    with running_grok_stub_model_server(stub_config) as stub:
        environment = build_hermetic_grok_agent_environment(stub.get_origin_url())
        grok_config = GrokAgentConfig(
            version=read_pinned_grok_version(),
            auto_dismiss_dialogs_at_startup=True,
            env=tuple(f"{name}={value}" for name, value in environment.items()),
        )
        with (
            pytest.raises(AgentStartError) as error_info,
            _running_grok_agent(temp_mngr_ctx, grok_config, tmp_path / "project"),
        ):
            pass
        records = stub.get_request_records()

    input_blocked_error = error_info.value.__cause__
    assert isinstance(input_blocked_error, GrokInputBlockedError), error_info.value
    assert input_blocked_error.gate_screen is GrokGateScreen.LOGIN
    assert not any(record.chat_reply is not None for record in records)


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
def test_a_new_session_has_its_meta_file_from_session_start_and_resumes_after_a_stop_before_its_first_prompt(
    pinned_grok_binary: Path,
    hermetic_stub_grok_config: GrokAgentConfig,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    local_host = get_local_host(temp_mngr_ctx)

    with _running_grok_agent(temp_mngr_ctx, hermetic_stub_grok_config, tmp_path / "work dir+ü.v2") as agent:
        session_id = str(agent.id.get_uuid())
        stored_session_ids_at_start = _list_stored_session_ids(agent)
        meta_at_start = _read_session_meta(agent, session_id)

        _restart_agent(agent, local_host)
        prompt_id = _send_and_wait_for_turn(agent, f"hello after the restart {get_short_random_string()}")

        session_id_after_restart = _agent_session_id(agent)
        stored_session_ids_after_restart = _list_stored_session_ids(agent)
        hook_log = _read_hook_log(agent)
        launch_messages = read_launch_log_messages(_state_dir(agent))

    failure_context = (
        f"pinned grok {read_pinned_grok_version()}; grok_launch.sh resumes a session whose "
        f"{GROK_SESSIONS_RELATIVE_PATH}/<session id>/{SESSION_META_FILENAME} exists, and "
        f"grok_sessions.rebind_session_meta rewrites its {SESSION_WORKSPACE_PATHS_KEY}. Meta at start: {meta_at_start}"
    )
    assert stored_session_ids_at_start == [session_id], failure_context
    assert meta_at_start["sessionId"] == session_id, failure_context
    assert meta_at_start[SESSION_WORKSPACE_PATHS_KEY] == [os.path.realpath(agent.work_dir)], failure_context
    assert session_id_after_restart == session_id, failure_context
    assert stored_session_ids_after_restart == [session_id], failure_context
    assert _hook_events_of_turn(hook_log, session_id, prompt_id) == ["user_prompt_submit", "stop"], failure_context
    assert [message for message in launch_messages if message.startswith("Launching grok")] == [
        f"Launching grok (new) with session {session_id}",
        f"Launching grok (resume) with session {session_id}",
    ]


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
def test_an_agent_has_its_root_and_child_sessions_found_locally(
    pinned_grok_binary: Path,
    hermetic_stub_grok_config: GrokAgentConfig,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    with _running_grok_agent(temp_mngr_ctx, hermetic_stub_grok_config, tmp_path / "project") as agent:
        _send_and_wait_for_turn(agent, f"{FOREGROUND_SUBAGENT_TRIGGER} delegate {get_short_random_string()}")
        state_dir = _state_dir(agent)
        session_store_dir = _session_store_dir(agent)
        root_session_id = _agent_session_id(agent)
        child_session_ids = _read_ended_subagent_session_ids(agent)
        root_session_dirs = list_local_root_session_dirs(state_dir)
        child_session_dirs = [find_local_session_dir(state_dir, session_id) for session_id in child_session_ids]
        is_each_session_stored = all(
            (session_dir / SESSION_META_FILENAME).is_file()
            for session_dir in [*root_session_dirs, *child_session_dirs]
            if session_dir is not None
        )
        is_process_started_marker_present = (state_dir / PROCESS_STARTED_MARKER_FILENAME).is_file()

    failure_context = (
        f"pinned grok {read_pinned_grok_version()}; grok_sessions.find_local_session_dir reads "
        f"{GROK_SESSIONS_RELATIVE_PATH}/<session id> for a top-level session and for a subagent's child session"
    )
    assert root_session_dirs == [session_store_dir / root_session_id], failure_context
    assert len(child_session_ids) == 1, failure_context
    assert child_session_dirs == [session_store_dir / child_session_ids[0]], failure_context
    assert is_each_session_stored, failure_context
    assert is_process_started_marker_present


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
@pytest.mark.rsync
def test_an_adopted_session_opens_in_the_agent_s_work_dir_with_its_history_and_the_source_s_role(
    pinned_grok_binary: Path,
    grok_stub_server: GrokStubModelServer,
    hermetic_stub_grok_config: GrokAgentConfig,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    run_id = get_short_random_string().upper()
    source_role = f"ROLEALPHA{run_id}"
    adopter_role = f"ROLEBRAVO{run_id}"
    secret = f"SECRET-{run_id}"
    role_field = hermetic_stub_grok_config.field_ref().append_system_prompt
    source_config = hermetic_stub_grok_config.model_copy_update(
        to_update(role_field, (SystemPromptText(f"You are {source_role}."),))
    )
    adopter_config = hermetic_stub_grok_config.model_copy_update(
        to_update(role_field, (SystemPromptText(f"You are {adopter_role}."),))
    )
    local_host = get_local_host(temp_mngr_ctx)

    with _running_grok_agent(temp_mngr_ctx, source_config, tmp_path / "source_project") as source:
        _send_and_wait_for_turn(source, f"Remember this exact secret for later: {secret}. Reply with just OK.")
        source_session_id = _agent_session_id(source)

        with _running_grok_agent(
            temp_mngr_ctx, adopter_config, tmp_path / "adopter_project", adopt_session=(source_session_id,)
        ) as adopter:
            session_id_at_start = _agent_session_id(adopter)
            _send_and_wait_for_turn(adopter, f"{TOOL_CALL_TRIGGER} write the marker {run_id}")

            _restart_agent(adopter, local_host)
            _send_and_wait_for_turn(adopter, RECALL_PROMPT)

            session_id_after_restart = _agent_session_id(adopter)
            stored_session_ids = _list_stored_session_ids(adopter)
            adopter_meta = _read_session_meta(adopter, source_session_id)
            source_meta = _read_session_meta(source, source_session_id)
            adopter_launch_messages = read_launch_log_messages(_state_dir(adopter))
            adopter_pane = capture_tmux_pane_contents(adopter.tmux_target)
            is_tool_marker_in_source_work_dir = (source.work_dir / TOOL_CALL_MARKER_FILENAME).exists()
            adopter_tool_marker_path = adopter.work_dir / TOOL_CALL_MARKER_FILENAME
            adopter_tool_marker = adopter_tool_marker_path.read_text() if adopter_tool_marker_path.is_file() else None

    failure_context = (
        f"pinned grok {read_pinned_grok_version()}; grok_sessions.rebind_session_meta rewrites "
        f"{SESSION_META_FILENAME}'s {SESSION_WORKSPACE_PATHS_KEY} so that grok opens a copied session in the agent's "
        f"work dir, with its tools. Adopter's meta: {adopter_meta}. Adopter's pane:\n{adopter_pane}"
    )
    assert (session_id_at_start, session_id_after_restart) == (source_session_id, source_session_id), failure_context
    assert stored_session_ids == [source_session_id], failure_context
    assert adopter_meta[SESSION_WORKSPACE_PATHS_KEY] == [os.path.realpath(adopter.work_dir)], failure_context
    assert source_meta[SESSION_WORKSPACE_PATHS_KEY] == [os.path.realpath(source.work_dir)], failure_context
    assert adopter_tool_marker == f"{TOOL_CALL_MARKER_TEXT}\n", failure_context
    assert not is_tool_marker_in_source_work_dir, failure_context
    assert [message for message in adopter_launch_messages if message.startswith("Launching grok")] == [
        f"Launching grok (resume) with session {source_session_id}",
        f"Launching grok (resume) with session {source_session_id}",
    ]
    recall_requests = _stub_requests_with_reply_kind(grok_stub_server, GrokStubReplyKind.RECALL)
    assert len(recall_requests) == 1
    recalled_history = "\n".join(extract_message_text(message) for message in get_chat_messages(recall_requests[0]))
    assert secret in recalled_history, failure_context
    adopter_system_prompt = _system_prompt_text(recall_requests[0])
    assert source_role in adopter_system_prompt
    assert adopter_role not in adopter_system_prompt


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
def test_footer_first_hint_names_what_enter_does(
    pinned_grok_binary: Path,
    hermetic_stub_grok_config: GrokAgentConfig,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    with _running_grok_agent(
        temp_mngr_ctx,
        hermetic_stub_grok_config,
        tmp_path / "project",
    ) as agent:
        idle_pane = capture_tmux_pane_contents(agent.tmux_target)
        assert is_idle_and_empty(idle_pane), idle_pane

        _type_into_pane(agent, f"{SLOW_REPLY_TRIGGER} footer probe {get_short_random_string()}")
        idle_with_text_pane = _wait_for_footer_first_hint(agent, "Enter:send")
        _press_enter(agent)
        wait_for(lambda: _is_active(agent), timeout=_TURN_TIMEOUT_SECONDS, error_message="the slow turn never started")

        _type_into_pane(agent, f"queued footer probe {get_short_random_string()}")
        busy_with_text_pane = _wait_for_footer_first_hint(agent, "Enter:queue")
        _press_enter(agent)
        busy_with_queued_message_pane = _wait_for_footer_first_hint(agent, "Enter:send now")
        _type_into_pane(agent, "more text")
        busy_with_text_and_queued_message_pane = _wait_for_footer_first_hint(agent, "Enter:queue")
        assert _is_active(agent), "the slow turn ended before every footer was seen"

    for pane in (idle_with_text_pane, busy_with_text_pane, busy_with_text_and_queued_message_pane):
        assert composer_holds_text(pane), pane
        assert is_ready_for_paste(pane), pane
    assert not composer_holds_text(busy_with_queued_message_pane)
    assert is_ready_for_paste(busy_with_queued_message_pane), busy_with_queued_message_pane


_STOP_BLOCK_FEEDBACK: Final[str] = f"{SLOW_REPLY_TRIGGER} continue once more"


def _write_run_probe_hook(tmp_path: Path, *, is_blocking_each_first_stop: bool) -> tuple[Path, Path]:
    """A hook logging each fire's event, session, promptId, run marker, whether `active` existed and the task records.

    When blocking, it blocks the first end-of-turn Stop of each prompt.
    """
    log_path = tmp_path / "run_probe_fires.jsonl"
    script_path = tmp_path / "run_probe_hook.py"
    write_executable_script(
        script_path,
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        'payload = json.loads(sys.stdin.read() or "{}")\n'
        'state_dir = os.environ["MNGR_AGENT_STATE_DIR"]\n'
        f"marker_relative_path = {RUN_MARKER_PATH_FORMAT!r}.format(session_id=payload.get('sessionId'))\n"
        f"marker_path = os.path.join(state_dir, {GROK_PLUGIN_STATE_RELATIVE_PATH.as_posix()!r}, marker_relative_path)\n"
        "run_marker = open(marker_path).read().strip() if os.path.exists(marker_path) else ''\n"
        f"record_dir = os.path.join(state_dir, {BACKGROUND_TASK_DIRNAME!r})\n"
        "record_names = os.listdir(record_dir) if os.path.isdir(record_dir) else []\n"
        f"log_path = {str(log_path)!r}\n"
        "previous_fires = []\n"
        "if os.path.exists(log_path):\n"
        "    previous_fires = [json.loads(line) for line in open(log_path) if line.strip()]\n"
        "fire = {\n"
        '    "event": payload.get("hookEventName"),\n'
        '    "session_id": payload.get("sessionId"),\n'
        '    "prompt_id": payload.get("promptId"),\n'
        '    "reason": payload.get("reason"),\n'
        '    "stop_hook_active": payload.get("stopHookActive"),\n'
        '    "run_marker": run_marker,\n'
        f'    "is_active": os.path.exists(os.path.join(state_dir, {ACTIVE_MARKER_FILENAME!r})),\n'
        '    "background_task_names": sorted(name for name in record_names if not name.startswith(".")),\n'
        "}\n"
        'is_first_stop = fire["event"] == "stop" and not any(\n'
        '    (previous["event"], previous["prompt_id"]) == ("stop", fire["prompt_id"]) for previous in previous_fires\n'
        ")\n"
        "with open(log_path, 'a') as log_file:\n"
        "    log_file.write(json.dumps(fire) + '\\n')\n"
        f'if {is_blocking_each_first_stop!r} and is_first_stop and fire["reason"] == "end_turn":\n'
        f"    sys.stderr.write({_STOP_BLOCK_FEEDBACK!r} + '\\n')\n"
        "    sys.exit(2)\n",
    )
    return script_path, log_path


def _read_run_probe_fires(log_path: Path) -> list[dict[str, Any]]:
    """The probe hook's fires for prompts and end-of-turn stops, in order."""
    return [fire for fire in read_complete_jsonl_records(log_path) if fire["reason"] in (None, "end_turn")]


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
def test_grok_started_run_holds_each_run_s_prompt_id_from_its_submit_to_after_its_last_stop(
    pinned_grok_binary: Path,
    build_hermetic_grok_agent_environment: Callable[[str], dict[str, str]],
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    agent_id = AgentId.generate()
    probe_script_path, fire_log_path = _write_run_probe_hook(tmp_path, is_blocking_each_first_stop=True)
    # Sorts before mngr.json, so grok runs this hook before mngr's handler.
    block_hooks = _upload_extra_hooks_file(
        tmp_path,
        temp_mngr_ctx,
        agent_id,
        "block",
        _build_hooks_file(str(probe_script_path), ("UserPromptSubmit", "Stop")),
    )
    stub_config = GrokStubServerConfig(slow_reply_seconds=PositiveFloat(5.0))
    run_id = get_short_random_string()
    message = f"hello blocking stop {run_id}"
    queued_message = f"queued behind the blocked stop {run_id}"

    with (
        running_grok_stub_model_server(stub_config) as stub,
        _running_grok_agent(
            temp_mngr_ctx,
            _build_hermetic_stub_grok_config(stub, build_hermetic_grok_agent_environment),
            tmp_path / "project",
            agent_id=agent_id,
            upload_files=(block_hooks,),
        ) as agent,
    ):
        agent.send_message(message)
        prompt_id = _find_submitted_prompt_id(agent, message)
        wait_for(
            lambda: len(_stub_requests_with_reply_kind(stub, GrokStubReplyKind.SLOW)) == 1,
            timeout=_TURN_TIMEOUT_SECONDS,
            error_message="grok never continued the turn its Stop hook blocked",
        )
        readings_during_continuation = (
            _is_active(agent),
            _read_recorded_root_prompt_id(agent),
            _read_run_marker(agent),
            _is_turn_ended(agent, prompt_id),
        )
        agent.send_message(queued_message)
        queued_prompt_id = _wait_for_submission(agent, queued_message)
        _wait_for_idle_after_turn(agent, queued_prompt_id)
        run_marker_after_the_last_turn = _read_run_marker(agent)
        session_id = _agent_session_id(agent)
        hook_log = _read_hook_log(agent)

    failure_context = f"pinned grok {read_pinned_grok_version()}. Hook log:\n{hook_log}"
    assert readings_during_continuation == (True, prompt_id, prompt_id, False), failure_context
    fires = _read_run_probe_fires(fire_log_path)
    assert [(fire["event"], fire["prompt_id"], fire["stop_hook_active"]) for fire in fires] == [
        ("user_prompt_submit", prompt_id, None),
        ("stop", prompt_id, False),
        ("stop", prompt_id, True),
        ("user_prompt_submit", queued_prompt_id, None),
        ("stop", queued_prompt_id, False),
        ("stop", queued_prompt_id, True),
    ], failure_context
    first_submit, first_stop, first_continued_stop, queued_submit, queued_stop, queued_continued_stop = fires
    # Grok writes a prompt's marker, and removes the previous run's, with no order against its UserPromptSubmit hooks.
    assert first_submit["run_marker"] in (prompt_id, ""), failure_context
    assert queued_submit["run_marker"] in (queued_prompt_id, "", prompt_id), failure_context
    assert [fire["run_marker"] for fire in (first_stop, first_continued_stop, queued_stop, queued_continued_stop)] == [
        prompt_id,
        prompt_id,
        queued_prompt_id,
        queued_prompt_id,
    ], failure_context
    assert first_continued_stop["is_active"] and queued_continued_stop["is_active"], failure_context
    hook_log_lines = hook_log.splitlines()
    for submitted_prompt_id in (prompt_id, queued_prompt_id):
        turn_start_idxs = [
            idx for idx, line in enumerate(hook_log_lines) if f" turn-started={submitted_prompt_id}" in line
        ]
        first_stop_idx = next(
            idx
            for idx, line in enumerate(hook_log_lines)
            if f" event=stop session={session_id} prompt={submitted_prompt_id} " in line
        )
        assert len(turn_start_idxs) == 1 and turn_start_idxs[0] <= first_stop_idx, failure_context
    assert run_marker_after_the_last_turn == "", failure_context


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
def test_a_wake_turn_runs_under_a_new_marker_with_no_prompt_submit(
    pinned_grok_binary: Path,
    hermetic_stub_grok_config: GrokAgentConfig,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    agent_id = AgentId.generate()
    probe_script_path, fire_log_path = _write_run_probe_hook(tmp_path, is_blocking_each_first_stop=False)
    probe_hooks = _upload_extra_hooks_file(
        tmp_path,
        temp_mngr_ctx,
        agent_id,
        "probe",
        _build_hooks_file(str(probe_script_path), ("UserPromptSubmit", "Stop")),
    )

    with _running_grok_agent(
        temp_mngr_ctx,
        hermetic_stub_grok_config,
        tmp_path / "project",
        agent_id=agent_id,
        upload_files=(probe_hooks,),
    ) as agent:
        spawn_prompt_id = _send_and_wait_for_turn(
            agent, f"{BACKGROUND_SHELL_TRIGGER} start the background job {get_short_random_string()}"
        )
        probe_while_shell_runs = agent.probe_lifecycle()
        wake_prompt_id = _wait_for_ended_wake_turn(agent)
        probe_after_wake_turn = agent.probe_lifecycle()
        run_marker_after_wake_turn = _read_run_marker(agent)
        hook_log = _read_hook_log(agent)

    failure_context = f"pinned grok {read_pinned_grok_version()}. Hook log:\n{hook_log}"
    assert (
        probe_while_shell_runs.state,
        [
            (task.kind, task.native_type, task.last_seen_at is not None)
            for task in probe_while_shell_runs.background_tasks
        ],
    ) == (AgentLifecycleState.RUNNING_BACKGROUND, [(BackgroundTaskKind.SHELL, "shell", True)]), (
        f"grok_hook.py's _record_line_of reads a background shell's type as `shell` in the Stop's backgroundTasks; "
        f"{failure_context}"
    )
    (shell_task,) = probe_while_shell_runs.background_tasks
    assert shell_task.name.removeprefix(BACKGROUND_TASK_NAME_PREFIX).isdecimal(), failure_context
    assert _is_background_shell_done(agent)
    fires = _read_run_probe_fires(fire_log_path)
    assert [(fire["event"], fire["prompt_id"]) for fire in fires] == [
        ("user_prompt_submit", spawn_prompt_id),
        ("stop", spawn_prompt_id),
        ("stop", wake_prompt_id),
    ], failure_context
    assert fires[0]["run_marker"] in (spawn_prompt_id, ""), failure_context
    assert [fire["run_marker"] for fire in fires[1:]] == [spawn_prompt_id, wake_prompt_id], failure_context
    assert all(fire["is_active"] for fire in fires if fire["event"] == "stop"), failure_context
    assert _hook_events_of_turn(hook_log, _agent_session_id(agent), wake_prompt_id) == ["stop"], failure_context
    assert hook_log.count(f" turn-started={wake_prompt_id}") == 1, failure_context
    assert (
        probe_after_wake_turn.state,
        probe_after_wake_turn.background_tasks,
        None
        if probe_after_wake_turn.turn_end is None
        else (probe_after_wake_turn.turn_end.kind, probe_after_wake_turn.turn_end.native_type),
    ) == (AgentLifecycleState.WAITING, (), (TurnEndKind.COMPLETED, "end_turn")), failure_context
    assert run_marker_after_wake_turn == "", failure_context


def _start_shell_command(agent: GrokAgent, command: str) -> str:
    """Type `!<command>` and Enter, wait until mngr records the command's run, and return the run's promptId."""
    _type_into_pane(agent, f"!{command}")
    _wait_for_footer_first_hint(agent, "Enter:send")
    _press_enter(agent)
    wait_for(
        lambda: _read_recorded_root_prompt_id(agent) != "",
        timeout=_TURN_TIMEOUT_SECONDS,
        error_message=f"mngr never recorded the run of the shell command {command!r}",
    )
    return _read_recorded_root_prompt_id(agent)


# Flaky: the message sent after the shell commands can reach the transcript after the read below (release-tests.yml, 2026-12-15).
@pytest.mark.flaky
@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
def test_a_shell_command_runs_under_its_own_run_marker_with_no_hook_and_reaches_the_transcript_at_the_next_prompt(
    pinned_grok_binary: Path,
    hermetic_stub_grok_config: GrokAgentConfig,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    run_id = get_short_random_string()
    shell_command = f"sleep 5; echo shell-mode-{run_id}"
    cancelled_shell_command = f"sleep 30; echo cancelled-shell-mode-{run_id}"
    after_message = f"after the shell commands {run_id}"

    with _running_grok_agent(temp_mngr_ctx, hermetic_stub_grok_config, tmp_path / "project") as agent:
        _send_and_wait_for_turn(agent, f"before the shell commands {run_id}")
        turn_end_before = agent.probe_lifecycle().turn_end
        hook_runs_before = _count_handler_hook_runs(agent)

        shell_prompt_id = _start_shell_command(agent, shell_command)
        readings_while_it_runs = (_read_run_marker(agent), agent.get_lifecycle_state())
        _wait_for_idle_after_turn(agent, shell_prompt_id)
        probe_after_shell_command = agent.probe_lifecycle()

        cancelled_prompt_id = _start_shell_command(agent, cancelled_shell_command)
        agent.press_key_chord("C-c")
        _wait_for_idle_after_turn(agent, cancelled_prompt_id)
        probe_after_cancel = agent.probe_lifecycle()
        run_marker_after_cancel = _read_run_marker(agent)
        hook_runs_after = _count_handler_hook_runs(agent)
        hook_log = _read_hook_log(agent)
        ended_hookless_prompt_ids = _read_ended_wake_prompt_ids(agent)
        records_before_next_prompt = read_common_transcript_records(_state_dir(agent))

        _send_and_wait_for_turn(agent, after_message)
        common_records = read_common_transcript_records(_state_dir(agent))

    failure_context = (
        f"pinned grok {read_pinned_grok_version()}; grok_hook.py's _sync_run_marker takes the run marker of a `!` "
        f"shell command for a run, which no hook reports. Hook log:\n{hook_log}"
    )
    assert turn_end_before is not None and turn_end_before.kind == TurnEndKind.COMPLETED, failure_context
    assert readings_while_it_runs == (shell_prompt_id, AgentLifecycleState.RUNNING), failure_context
    assert hook_runs_after == hook_runs_before, failure_context
    assert (probe_after_shell_command.state, probe_after_shell_command.turn_end) == (
        AgentLifecycleState.WAITING,
        None,
    ), failure_context
    assert (probe_after_cancel.state, probe_after_cancel.turn_end, run_marker_after_cancel) == (
        AgentLifecycleState.WAITING,
        None,
        "",
    ), failure_context
    assert ended_hookless_prompt_ids == [shell_prompt_id, cancelled_prompt_id], failure_context

    # grok writes each shell command into its transcript when the next prompt is submitted, ahead of that prompt.
    step_count_before_next_prompt = len(records_before_next_prompt) - 1
    new_steps = [
        (
            record["source"],
            record["message"],
            [(call["function_name"], call["arguments"]) for call in record.get("tool_calls", [])],
        )
        for record in common_records[1 + step_count_before_next_prompt :]
    ]
    assert step_count_before_next_prompt == 2, failure_context
    assert new_steps[:-1] == [
        ("system", f"Run the following command: {shell_command}", []),
        ("agent", "", [("Shell", {"command": shell_command})]),
        ("system", f"Run the following command: {cancelled_shell_command}", []),
        ("agent", "", [("Shell", {"command": cancelled_shell_command})]),
        ("user", after_message, []),
    ], failure_context


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
def test_a_background_subagent_holds_the_agent_running_background_until_it_ends_then_running_through_its_wake_turn(
    pinned_grok_binary: Path,
    grok_stub_server: GrokStubModelServer,
    hermetic_stub_grok_config: GrokAgentConfig,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    grok_stub_server.set_scenario(GrokStubScenario(is_child_reply_slow=True))
    agent_id = AgentId.generate()
    probe_script_path, fire_log_path = _write_run_probe_hook(tmp_path, is_blocking_each_first_stop=False)
    # Sorts after mngr.json, so each fire reads what mngr's handler left for the same hook.
    probe_hooks = _upload_extra_hooks_file(
        tmp_path, temp_mngr_ctx, agent_id, "probe", _build_hooks_file(str(probe_script_path), ("Stop", "SessionEnd"))
    )

    with _running_grok_agent(
        temp_mngr_ctx,
        hermetic_stub_grok_config,
        tmp_path / "project",
        agent_id=agent_id,
        upload_files=(probe_hooks,),
    ) as agent:
        spawn_prompt_id = _send_and_wait_for_turn(
            agent, f"{BACKGROUND_SUBAGENT_TRIGGER} please delegate in the background {get_short_random_string()}"
        )
        probe_while_subagent_runs = agent.probe_lifecycle()
        states_through_the_wake_turn = _read_lifecycle_states_through_the_wake_turn(agent)
        (wake_prompt_id,) = _read_ended_wake_prompt_ids(agent)
        root_session_id = _agent_session_id(agent)
        probe_after_wake_turn = agent.probe_lifecycle()
        hook_log = _read_hook_log(agent)

    failure_context = (
        f"pinned grok {read_pinned_grok_version()}; grok_hook.py's _handle_stop records the backgroundTasks of the "
        f"spawning turn's Stop, and its _end_subagent_session keeps a background subagent's record from its "
        f"SessionEnd until the run grok starts in its parent ends. Hook log:\n{hook_log}"
    )
    (subagent_task,) = probe_while_subagent_runs.background_tasks
    subagent_id = subagent_task.name.removeprefix(BACKGROUND_TASK_NAME_PREFIX)
    assert (
        probe_while_subagent_runs.state,
        subagent_task.kind,
        subagent_task.native_type,
        subagent_task.last_seen_at is not None,
    ) == (AgentLifecycleState.RUNNING_BACKGROUND, BackgroundTaskKind.SUBAGENT, "subagent", True), failure_context
    assert _hook_outcomes_of_turn(hook_log, root_session_id, spawn_prompt_id)[-1] == (
        "stop subagents-pruned=0 subagents-marked-background=1 background_tasks=1 turn_end:COMPLETED"
    ), failure_context
    # Grok writes the wake run's marker shortly before or after it starts the subagent's SessionEnd hook; in either
    # order the agent never reads idle before the wake turn ends.
    assert AgentLifecycleState.WAITING not in states_through_the_wake_turn[:-1], (
        f"read {states_through_the_wake_turn}; {failure_context}"
    )
    fires = read_complete_jsonl_records(fire_log_path)
    (subagent_end_fire,) = [
        fire for fire in fires if (fire["event"], fire["session_id"]) == ("session_end", subagent_id)
    ]
    assert subagent_end_fire["background_task_names"] == [subagent_task.name], failure_context
    hook_log_lines = hook_log.splitlines()
    (subagent_end_line,) = [line for line in hook_log_lines if f" event=session_end session={subagent_id} " in line]
    (wake_start_idx,) = [idx for idx, line in enumerate(hook_log_lines) if f" turn-started={wake_prompt_id}" in line]
    (record_drop_idx,) = [idx for idx, line in enumerate(hook_log_lines) if " ended-subagents-removed=" in line]
    assert subagent_end_line.endswith(" subagent:awaits-parent-run"), failure_context
    assert hook_log_lines[wake_start_idx].count(" active:on") == 1, failure_context
    assert wake_start_idx < record_drop_idx, failure_context
    assert f" turn-ended={wake_prompt_id} ended-subagents-removed=1 active:off" in hook_log_lines[record_drop_idx], (
        failure_context
    )
    assert [
        (fire["prompt_id"], fire["run_marker"], fire["is_active"], fire["background_task_names"])
        for fire in _read_run_probe_fires(fire_log_path)
    ] == [
        (spawn_prompt_id, spawn_prompt_id, True, [subagent_task.name]),
        (wake_prompt_id, wake_prompt_id, True, [subagent_task.name]),
    ], failure_context
    assert (probe_after_wake_turn.state, probe_after_wake_turn.background_tasks) == (AgentLifecycleState.WAITING, ())


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
def test_ctrl_c_during_a_foreground_tool_cancels_the_turn_and_leaves_grok_running(
    pinned_grok_binary: Path,
    hermetic_stub_grok_config: GrokAgentConfig,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    agent_id = AgentId.generate()
    probe_hooks, probe_log_path = _upload_payload_probe_hooks(tmp_path, temp_mngr_ctx, agent_id, ("PreToolUse",))
    message = f"{SLOW_TOOL_TRIGGER} run the slow tool {get_short_random_string()}"

    with _running_grok_agent(
        temp_mngr_ctx,
        hermetic_stub_grok_config,
        tmp_path / "project",
        agent_id=agent_id,
        upload_files=(probe_hooks,),
    ) as agent:
        agent.send_message(message)
        prompt_id = _find_submitted_prompt_id(agent, message)
        _wait_for_tool_start(probe_log_path)
        agent.press_key_chord("C-c")
        _wait_for_idle_after_turn(agent, prompt_id)
        wait_for(
            lambda: is_idle_and_empty(capture_tmux_pane_contents(agent.tmux_target)),
            timeout=_TURN_TIMEOUT_SECONDS,
            error_message="grok did not return to an idle, empty composer after the Ctrl+C",
        )
        with pytest.raises(GrokKeyRefusedError, match="grok is idle"):
            agent.press_key_chord("C-c")
        pane_after_refused_press = capture_tmux_pane_contents(agent.tmux_target)
        poll_until(lambda: agent.probe_lifecycle().turn_end is not None, timeout=_TURN_TIMEOUT_SECONDS)
        published_turn_end = agent.probe_lifecycle().turn_end
        hook_log = _read_hook_log(agent)
        is_tool_resolved = _is_tool_resolved(agent)

    assert _hook_events_of_turn(hook_log, _agent_session_id(agent), prompt_id) == [
        "user_prompt_submit",
        "stop_cancelled",
    ], hook_log
    assert not is_tool_resolved
    assert published_turn_end is not None and (published_turn_end.kind, published_turn_end.native_type) == (
        TurnEndKind.INTERRUPTED,
        "user_interrupt",
    ), (
        f"pinned grok {read_pinned_grok_version()}; grok_hook.py's _handle_stop_cancelled records a Ctrl+C as "
        f"turn_end INTERRUPTED with the StopCancelled payload's `reason`; published {published_turn_end!r}. "
        f"Hook log:\n{hook_log}"
    )
    assert is_idle_and_empty(pane_after_refused_press) and not has_press_again_hint(pane_after_refused_press)


def _write_held_stop_hook(tmp_path: Path) -> tuple[Path, Path]:
    """A Stop hook that logs each fire's promptId, then holds an `end_turn` stop's gate open on a FIFO nothing writes to."""
    log_path = tmp_path / "held_stop_fires.jsonl"
    hold_fifo_path = tmp_path / "held_stop_hold"
    os.mkfifo(hold_fifo_path)
    script_path = tmp_path / "held_stop_hook.py"
    write_executable_script(
        script_path,
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        'payload = json.loads(sys.stdin.read() or "{}")\n'
        f"with open({str(log_path)!r}, 'a') as log_file:\n"
        '    log_file.write(json.dumps({"prompt_id": payload.get("promptId")}) + "\\n")\n'
        'if payload.get("reason") == "end_turn":\n'
        f"    open({str(hold_fifo_path)!r}, 'rb').close()\n",
    )
    return script_path, log_path


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
def test_ctrl_c_during_a_stop_hook_ends_the_turn_cancelled_and_records_it_interrupted(
    pinned_grok_binary: Path,
    hermetic_stub_grok_config: GrokAgentConfig,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    agent_id = AgentId.generate()
    hold_script_path, hold_log_path = _write_held_stop_hook(tmp_path)
    # Sorts after mngr.json, so grok runs mngr's Stop hook to completion before this one holds the gate.
    hold_hooks = _upload_extra_hooks_file(
        tmp_path, temp_mngr_ctx, agent_id, "user_hold", _build_hooks_file(str(hold_script_path), ("Stop",))
    )
    message = f"hello held stop {get_short_random_string()}"

    with _running_grok_agent(
        temp_mngr_ctx,
        hermetic_stub_grok_config,
        tmp_path / "project",
        agent_id=agent_id,
        upload_files=(hold_hooks,),
    ) as agent:
        agent.send_message(message)
        prompt_id = _find_submitted_prompt_id(agent, message)
        wait_for(
            lambda: hold_log_path.is_file() and prompt_id in hold_log_path.read_text(),
            timeout=_TURN_TIMEOUT_SECONDS,
            error_message="the held Stop hook never started",
        )
        turn_end_at_the_held_stop = agent.probe_lifecycle().turn_end
        agent.press_key_chord("C-c")
        session_id = _agent_session_id(agent)
        _wait_for_hook_log_containing(agent, f"event=stop_cancelled session={session_id} prompt={prompt_id} ")
        _wait_for_idle_after_turn(agent, prompt_id)
        hook_log = _read_hook_log(agent)
        published_turn_end = agent.probe_lifecycle().turn_end

    assert turn_end_at_the_held_stop is None
    assert _hook_events_of_turn(hook_log, session_id, prompt_id) == [
        "user_prompt_submit",
        "stop",
        "stop_cancelled",
    ], f"pinned grok {read_pinned_grok_version()}. Hook log:\n{hook_log}"
    assert published_turn_end is not None and (published_turn_end.kind, published_turn_end.native_type) == (
        TurnEndKind.INTERRUPTED,
        "user_interrupt",
    ), (
        f"grok_hook.py's _handle_stop writes COMPLETED at the Stop this turn was cancelled in; published "
        f"{published_turn_end!r}. Hook log:\n{hook_log}"
    )


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
@pytest.mark.parametrize(
    ("earlier_turn_trigger", "cancelled_turn_trigger"),
    [
        pytest.param(None, FOREGROUND_SUBAGENT_TRIGGER, id="foreground"),
        pytest.param(None, f"{BACKGROUND_SUBAGENT_TRIGGER} {SLOW_REPLY_TRIGGER}", id="background"),
        pytest.param(BACKGROUND_SUBAGENT_TRIGGER, SLOW_REPLY_TRIGGER, id="background_from_an_earlier_turn"),
    ],
)
def test_ctrl_c_pressed_through_mngr_stops_a_running_subagent_without_asking_and_the_agent_reads_waiting(
    earlier_turn_trigger: str | None,
    cancelled_turn_trigger: str,
    pinned_grok_binary: Path,
    build_hermetic_grok_agent_environment: Callable[[str], dict[str, str]],
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    run_id = get_short_random_string()
    cancelled_message = f"{cancelled_turn_trigger} run then cancel {run_id}"

    # Only the cancel can end the subagent's reply within _SETTLED_CANCEL_TIMEOUT_SECONDS.
    with running_grok_stub_model_server(GrokStubServerConfig(slow_reply_seconds=PositiveFloat(60.0))) as stub:
        stub.set_scenario(GrokStubScenario(is_child_reply_slow=True))
        grok_config = _build_hermetic_stub_grok_config(stub, build_hermetic_grok_agent_environment)
        with _running_grok_agent(temp_mngr_ctx, grok_config, tmp_path / "project") as agent:
            if earlier_turn_trigger is not None:
                _send_and_wait_for_turn(agent, f"{earlier_turn_trigger} delegate in the background {run_id}")
            agent.send_message(cancelled_message)
            prompt_id = _find_submitted_prompt_id(agent, cancelled_message)
            _wait_for_hook_log_containing(agent, " subagent:start")
            wait_for(
                lambda: has_cancel_hint(capture_tmux_pane_contents(agent.tmux_target)),
                timeout=_TURN_TIMEOUT_SECONDS,
                error_message="the turn never showed grok's cancel hint",
            )
            _wait_for_recorded_turn(agent, prompt_id)
            agent.press_key_chord("C-c")
            wait_for(
                lambda: " subagent:end" in _read_hook_log(agent)
                and _is_turn_ended(agent, prompt_id)
                and not _is_active(agent),
                timeout=_SETTLED_CANCEL_TIMEOUT_SECONDS,
                error_message="the Ctrl+C did not end both the turn and its running subagent",
            )
            probe_after_cancel = agent.probe_lifecycle()
            hook_log = _read_hook_log(agent)

    failure_context = (
        f"pinned grok {read_pinned_grok_version()}; mngr renders [ui] cancel_subagents_on_turn_cancel = "
        f'"always_stop". Hook log:\n{hook_log}'
    )
    assert _hook_events_of_turn(hook_log, _agent_session_id(agent), prompt_id)[-1] == "stop_cancelled", failure_context
    assert hook_log.count(" subagent:end") == 1, failure_context
    assert (
        probe_after_cancel.state,
        probe_after_cancel.background_tasks,
        None
        if probe_after_cancel.turn_end is None
        else (probe_after_cancel.turn_end.kind, probe_after_cancel.turn_end.native_type),
    ) == (AgentLifecycleState.WAITING, (), (TurnEndKind.INTERRUPTED, "user_interrupt")), failure_context


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
def test_ctrl_c_in_the_stop_hook_of_a_turn_that_left_a_background_subagent_stops_it_and_the_agent_reads_waiting(
    pinned_grok_binary: Path,
    build_hermetic_grok_agent_environment: Callable[[str], dict[str, str]],
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    agent_id = AgentId.generate()
    hold_script_path, hold_log_path = _write_held_stop_hook(tmp_path)
    # Sorts after mngr.json, so grok runs mngr's Stop hook, which records the subagent, before this one holds the gate.
    hold_hooks = _upload_extra_hooks_file(
        tmp_path, temp_mngr_ctx, agent_id, "user_hold", _build_hooks_file(str(hold_script_path), ("Stop",))
    )
    message = f"{BACKGROUND_SUBAGENT_TRIGGER} delegate then hold the stop {get_short_random_string()}"

    # Only the cancel can end the subagent's reply within _SETTLED_CANCEL_TIMEOUT_SECONDS.
    with running_grok_stub_model_server(GrokStubServerConfig(slow_reply_seconds=PositiveFloat(60.0))) as stub:
        stub.set_scenario(GrokStubScenario(is_child_reply_slow=True))
        grok_config = _build_hermetic_stub_grok_config(stub, build_hermetic_grok_agent_environment)
        with _running_grok_agent(
            temp_mngr_ctx, grok_config, tmp_path / "project", agent_id=agent_id, upload_files=(hold_hooks,)
        ) as agent:
            agent.send_message(message)
            prompt_id = _find_submitted_prompt_id(agent, message)
            wait_for(
                lambda: hold_log_path.is_file() and prompt_id in hold_log_path.read_text(),
                timeout=_TURN_TIMEOUT_SECONDS,
                error_message="the held Stop hook never started",
            )
            _wait_for_recorded_turn(agent, prompt_id)
            session_id = _agent_session_id(agent)
            (subagent_record_path,) = (_state_dir(agent) / BACKGROUND_TASK_DIRNAME).iterdir()
            subagent_id = subagent_record_path.name.removeprefix(BACKGROUND_TASK_NAME_PREFIX)
            agent.press_key_chord("C-c")
            wait_for(
                lambda: f" event=stop_cancelled session={session_id} prompt={prompt_id} " in _read_hook_log(agent)
                and f" event=session_end session={subagent_id} " in _read_hook_log(agent)
                and not _is_active(agent),
                timeout=_SETTLED_CANCEL_TIMEOUT_SECONDS,
                error_message="the Ctrl+C did not end both the turn and its background subagent",
            )
            probe_after_cancel = agent.probe_lifecycle()
            hook_log = _read_hook_log(agent)

    failure_context = (
        f"pinned grok {read_pinned_grok_version()}; grok starts no run after a subagent a Ctrl+C stopped, so "
        f"grok_hook.py's _end_subagent_session keeps a background subagent's record only where its parent's turn is "
        f"in flight or ended COMPLETED. Hook log:\n{hook_log}"
    )
    subagent_events = [
        line.split(" event=", 1)[1].split(" ", 1)[0]
        for line in hook_log.splitlines()
        if f" session={subagent_id} " in line
    ]
    assert subagent_events == ["user_prompt_submit", "session_end"], failure_context
    assert _hook_events_of_turn(hook_log, session_id, prompt_id) == [
        "user_prompt_submit",
        "subagent_start",
        "stop",
        "stop_cancelled",
    ], failure_context
    assert (
        probe_after_cancel.state,
        probe_after_cancel.background_tasks,
        None
        if probe_after_cancel.turn_end is None
        else (probe_after_cancel.turn_end.kind, probe_after_cancel.turn_end.native_type),
    ) == (AgentLifecycleState.WAITING, (), (TurnEndKind.INTERRUPTED, "user_interrupt")), failure_context


def _build_one_line_held_message(run_id: str) -> str:
    return f"{HELD_REPLY_TRIGGER} hold the reply {run_id}"


def _build_pasted_held_message(run_id: str) -> str:
    """A held message of six long lines, which mngr pastes and grok puts back as a `[Pasted: 6 lines]` chip."""
    return "\n".join(
        f"{HELD_REPLY_TRIGGER} pasted line {number} {run_id} " + "the quick brown fox jumps over the lazy dog " * 4
        for number in range(1, 7)
    )


def _start_held_turn(agent: GrokAgent, stub: GrokStubModelServer, held_message: str, run_id: str) -> str:
    """After one ordinary turn, send `held_message`, and return its promptId once grok waits on the held reply."""
    _send_and_wait_for_turn(agent, f"hello before the held reply {run_id}")
    agent.send_message(held_message)
    held_prompt_id = _find_submitted_prompt_id(agent, held_message)
    _wait_for_held_request(stub)
    wait_for(
        lambda: has_cancel_hint(capture_tmux_pane_contents(agent.tmux_target)),
        timeout=_TURN_TIMEOUT_SECONDS,
        error_message="the held turn never showed grok's cancel hint",
    )
    return held_prompt_id


# Flaky: grok's run marker can still be empty for the held turn when it is read below (release-tests.yml, 2026-12-16).
@pytest.mark.flaky
@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
def test_a_turn_cancelled_before_its_first_reply_is_reported_cancelled_and_its_prompt_restored(
    pinned_grok_binary: Path,
    grok_stub_server: GrokStubModelServer,
    hermetic_stub_grok_config: GrokAgentConfig,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    run_id = get_short_random_string()
    held_message = _build_one_line_held_message(run_id)

    with _running_grok_agent(temp_mngr_ctx, hermetic_stub_grok_config, tmp_path / "project") as agent:
        prompt_id = _start_held_turn(agent, grok_stub_server, held_message, run_id)
        run_marker_while_held = _read_run_marker(agent)
        _send_tmux_keys(agent, "C-c")
        wait_for(
            lambda: read_composer_text(capture_tmux_pane_contents(agent.tmux_target)) == held_message,
            timeout=_TURN_TIMEOUT_SECONDS,
            error_message="grok did not put the cancelled prompt back in the input box",
        )
        wait_for(
            lambda: agent.get_lifecycle_state() == AgentLifecycleState.WAITING,
            timeout=_SETTLED_CANCEL_TIMEOUT_SECONDS,
            poll_interval=0.2,
            error_message="the agent did not report WAITING soon after the turn was cancelled",
        )
        hook_log = _wait_for_hook_log_containing(agent, " event=stop_cancelled ")
        published_turn_end = agent.probe_lifecycle().turn_end
        run_marker_after_cancel = _read_run_marker(agent)
        composer_text_at_waiting = read_composer_text(capture_tmux_pane_contents(agent.tmux_target))

    failure_context = f"pinned grok {read_pinned_grok_version()}. Hook log:\n{hook_log}"
    assert (run_marker_while_held, run_marker_after_cancel) == (prompt_id, ""), failure_context
    assert _hook_events_of_turn(hook_log, _agent_session_id(agent), prompt_id) == [
        "user_prompt_submit",
        "stop_cancelled",
    ], failure_context
    assert published_turn_end is not None and (published_turn_end.kind, published_turn_end.native_type) == (
        TurnEndKind.INTERRUPTED,
        "user_interrupt",
    ), failure_context
    assert composer_text_at_waiting == held_message


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
@pytest.mark.parametrize(
    ("build_held_message", "min_held_message_length"),
    [
        pytest.param(_build_one_line_held_message, 1, id="one_line"),
        pytest.param(_build_pasted_held_message, LONG_MESSAGE_THRESHOLD, id="pasted_six_lines"),
    ],
)
def test_mngr_s_ctrl_c_before_the_first_reply_ends_the_turn_and_clears_the_prompt_grok_puts_back(
    pinned_grok_binary: Path,
    grok_stub_server: GrokStubModelServer,
    hermetic_stub_grok_config: GrokAgentConfig,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
    build_held_message: Callable[[str], str],
    min_held_message_length: int,
) -> None:
    run_id = get_short_random_string()
    held_message = build_held_message(run_id)
    next_message = f"next after the cancel {run_id}"
    assert len(held_message) >= min_held_message_length

    with _running_grok_agent(temp_mngr_ctx, hermetic_stub_grok_config, tmp_path / "project") as agent:
        held_prompt_id = _start_held_turn(agent, grok_stub_server, held_message, run_id)
        _wait_for_recorded_turn(agent, held_prompt_id)
        pressed_at = time.monotonic()
        agent.press_key_chord("C-c")
        seconds_to_press_return = time.monotonic() - pressed_at
        state_at_press_return = agent.get_lifecycle_state()
        pane_at_press_return = capture_tmux_pane_contents(agent.tmux_target)
        hook_log = _read_hook_log(agent)
        _send_and_wait_for_turn(agent, next_message)
        pane_after_next_turn = capture_tmux_pane_contents(agent.tmux_target)
        state_after_next_turn = agent.get_lifecycle_state()

    assert _CANCEL_SETTLED_BOUND_SECONDS < agent.cancel_settle_timeout_seconds
    assert seconds_to_press_return < _CANCEL_SETTLED_BOUND_SECONDS, seconds_to_press_return
    assert state_at_press_return == AgentLifecycleState.WAITING
    assert is_idle_and_empty(pane_at_press_return) and not has_press_again_hint(pane_at_press_return), (
        pane_at_press_return
    )
    assert read_composer_text(pane_at_press_return) == ""
    assert _hook_events_of_turn(hook_log, _agent_session_id(agent), held_prompt_id) == [
        "user_prompt_submit",
        "stop_cancelled",
    ], hook_log
    assert is_idle_and_empty(pane_after_next_turn)
    assert state_after_next_turn == AgentLifecycleState.WAITING
    next_turn_user_texts = [
        find_last_user_text(get_chat_messages(record.body))
        for record in grok_stub_server.get_request_records()
        if record.chat_reply is not None
        and record.chat_reply.kind != GrokStubReplyKind.SIDE_CALL
        and isinstance(record.body, Mapping)
        and next_message in find_last_user_text(get_chat_messages(record.body))
    ]
    assert len(next_turn_user_texts) > 0
    assert all(held_message not in user_text for user_text in next_turn_user_texts), next_turn_user_texts


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
def test_a_turn_cancelled_during_its_prompt_submit_hooks_ends_with_no_hook_and_its_prompt_is_written_with_the_next_one(
    pinned_grok_binary: Path,
    grok_stub_server: GrokStubModelServer,
    hermetic_stub_grok_config: GrokAgentConfig,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    run_id = get_short_random_string()
    agent_id = AgentId.generate()
    first_message = f"hello before the cancel {run_id}"
    cancelled_message = _build_one_line_held_message(run_id)
    next_message = f"next after the cancel {run_id}"
    slow_hook_path = tmp_path / "slow_prompt_submit_hook.sh"
    write_executable_script(slow_hook_path, "#!/bin/sh\ncat >/dev/null\nsleep 5\n")
    # Grok runs this file's hook after the one in mngr's hooks file, which sorts before it.
    slow_hooks = _upload_extra_hooks_file(
        tmp_path, temp_mngr_ctx, agent_id, "slow", _build_hooks_file(str(slow_hook_path), ("UserPromptSubmit",))
    )

    with _running_grok_agent(
        temp_mngr_ctx,
        hermetic_stub_grok_config,
        tmp_path / "project",
        agent_id=agent_id,
        upload_files=(slow_hooks,),
    ) as agent:
        session_id = _agent_session_id(agent)
        first_prompt_id = _send_and_wait_for_turn(agent, first_message)
        agent.send_message(cancelled_message)
        cancelled_prompt_id = _find_submitted_prompt_id(agent, cancelled_message)
        _wait_for_recorded_turn(agent, cancelled_prompt_id)
        agent.press_key_chord("C-c")
        probe_at_press_return = agent.probe_lifecycle()
        pane_at_press_return = capture_tmux_pane_contents(agent.tmux_target)
        run_marker_at_press_return = _read_run_marker(agent)
        wait_for(
            lambda: cancelled_message
            in [step.get("message") for step in read_common_transcript_records(_state_dir(agent))],
            timeout=_TURN_TIMEOUT_SECONDS,
            error_message="the cancelled prompt never reached the common transcript",
        )
        steps_before_the_next_prompt = read_common_transcript_records(_state_dir(agent))[1:]
        transcript_path = find_root_transcript_path(_state_dir(agent), session_id)
        transcript_before_the_next_prompt = "" if transcript_path is None else transcript_path.read_text()
        next_prompt_id = _send_and_wait_for_turn(agent, next_message)
        hook_log = _read_hook_log(agent)
        steps = read_common_transcript_records(_state_dir(agent))[1:]

    assert len(_stub_requests_with_reply_kind(grok_stub_server, GrokStubReplyKind.HELD)) == 0
    assert _hook_events_of_turn(hook_log, session_id, cancelled_prompt_id) == ["user_prompt_submit"], hook_log
    assert (probe_at_press_return.state, probe_at_press_return.turn_end) == (AgentLifecycleState.WAITING, None)
    assert run_marker_at_press_return == ""
    assert is_idle_and_empty(pane_at_press_return), pane_at_press_return
    assert _hook_events_of_turn(hook_log, session_id, next_prompt_id) == ["user_prompt_submit", "stop"], hook_log
    # The cancelled prompt is a user step from its submission. Grok writes its user line once the next prompt is
    # submitted, ahead of that prompt's line, and mngr takes that line for the cancelled prompt's.
    assert cancelled_message not in transcript_before_the_next_prompt, transcript_before_the_next_prompt
    assert [step["message"] for step in steps_before_the_next_prompt if step["source"] == "user"] == [
        first_message,
        cancelled_message,
    ]
    assert [
        (step["source"], step["extra"].get("prompt_id"), step["extra"].get("finish_reason")) for step in steps
    ] == [
        ("user", first_prompt_id, None),
        ("agent", first_prompt_id, "end_turn"),
        ("user", cancelled_prompt_id, None),
        ("user", next_prompt_id, None),
        ("agent", next_prompt_id, "end_turn"),
    ], hook_log
    assert [step["message"] for step in steps if step["source"] == "user"] == [
        first_message,
        cancelled_message,
        next_message,
    ]


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
def test_a_turn_cancelled_with_a_message_queued_behind_it_ends_on_its_last_reply_unless_the_queued_prompt_came_first(
    pinned_grok_binary: Path,
    hermetic_stub_grok_config: GrokAgentConfig,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    run_id = get_short_random_string()
    cancelled_message = f"{SLOW_REPLY_TRIGGER} cancelled with a message queued {run_id}"
    queued_message = f"queued behind the cancel {run_id}"

    with _running_grok_agent(temp_mngr_ctx, hermetic_stub_grok_config, tmp_path / "project") as agent:
        session_id = _agent_session_id(agent)
        agent.send_message(cancelled_message)
        cancelled_prompt_id = _find_submitted_prompt_id(agent, cancelled_message)
        wait_for(
            lambda: "STUB_SLOW_REPLY" in capture_tmux_pane_contents(agent.tmux_target),
            timeout=_TURN_TIMEOUT_SECONDS,
            error_message="the slow reply never started streaming",
        )
        agent.send_message(queued_message)
        _wait_for_recorded_turn(agent, cancelled_prompt_id)
        agent.press_key_chord("C-c")
        queued_prompt_id = _wait_for_submission(agent, queued_message)
        _wait_for_idle_after_turn(agent, queued_prompt_id)
        hook_log = _read_hook_log(agent)
        recorded_hooks = [(event["type"], event.get("prompt_id")) for event in _read_transcript_events(agent)[1:]]
        common_records = read_common_transcript_records(_state_dir(agent))

    failure_context = (
        f"pinned grok {read_pinned_grok_version()}; mngr's handler recorded {recorded_hooks}. Hook log:\n{hook_log}"
    )
    assert _hook_events_of_turn(hook_log, session_id, cancelled_prompt_id) == [
        "user_prompt_submit",
        "stop_cancelled",
    ], failure_context
    assert _hook_events_of_turn(hook_log, session_id, queued_prompt_id) == ["user_prompt_submit", "stop"], (
        failure_context
    )
    # Grok starts the cancelled turn's StopCancelled hook and the queued prompt's UserPromptSubmit hook together.
    # The queued prompt's user step comes after the cancelled turn's last reply, which carries the interrupt when
    # mngr recorded the turn's end first, and is followed by an empty step carrying it otherwise.
    assert sorted(recorded_hooks[1:3]) == [("turn_end", cancelled_prompt_id), ("user_prompt", queued_prompt_id)], (
        failure_context
    )
    steps = common_records[1:]
    if recorded_hooks[1] == ("turn_end", cancelled_prompt_id):
        expected_steps = [
            ("user", cancelled_prompt_id, None),
            ("agent", cancelled_prompt_id, "user_interrupt"),
            ("user", queued_prompt_id, None),
        ]
    else:
        expected_steps = [
            ("user", cancelled_prompt_id, None),
            ("agent", None, None),
            ("user", queued_prompt_id, None),
            ("agent", cancelled_prompt_id, "user_interrupt"),
        ]
    assert [
        (step["source"], step["extra"].get("prompt_id"), step["extra"].get("finish_reason")) for step in steps
    ] == [*expected_steps, ("agent", queued_prompt_id, "end_turn")], failure_context
    assert steps[1]["message"].startswith("STUB_SLOW_REPLY"), failure_context


def _find_agent_grok_process(agent: GrokAgent) -> psutil.Process:
    """The grok the agent's pane runs: the earliest started of the pane's processes that run grok."""
    pane_pid_result = subprocess.run(
        ["tmux", "display-message", "-p", "-t", _tmux_window_target(agent), "#{pane_pid}"],
        check=True,
        capture_output=True,
        text=True,
        timeout=_PROCESS_TIMEOUT_SECONDS,
    )
    pane_process = psutil.Process(int(pane_pid_result.stdout))
    grok_processes = [
        process
        for process in (pane_process, *pane_process.children(recursive=True))
        if process.name() == "grok" or process.name().startswith("agent-host-")
    ]
    return min(grok_processes, key=lambda process: process.create_time())


def _press_ctrl_c_on_idle_grok(agent: GrokAgent, message: str) -> psutil.Process:
    """Send one Ctrl+C to the agent's grok once a turn on `message` has left it idle; return the grok process."""
    _send_and_wait_for_turn(agent, message)
    wait_for(
        lambda: is_idle_and_empty(capture_tmux_pane_contents(agent.tmux_target)),
        timeout=_TURN_TIMEOUT_SECONDS,
        error_message="grok did not return to an idle, empty composer after the turn",
    )
    grok_process = _find_agent_grok_process(agent)
    _send_tmux_keys(agent, "C-c")
    return grok_process


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
def test_a_killed_grok_leaves_its_marker_until_the_resumed_session_s_next_run(
    pinned_grok_binary: Path,
    grok_stub_server: GrokStubModelServer,
    hermetic_stub_grok_config: GrokAgentConfig,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    run_id = get_short_random_string()
    held_message = _build_one_line_held_message(run_id)
    next_message = f"next after the kill {run_id}"

    with _running_grok_agent(temp_mngr_ctx, hermetic_stub_grok_config, tmp_path / "project") as agent:
        local_host = get_local_host(temp_mngr_ctx)
        session_id = _agent_session_id(agent)
        stale_runs_path = _state_dir(agent) / GROK_PLUGIN_STATE_RELATIVE_PATH / STALE_RUNS_FILENAME
        killed_prompt_id = _start_held_turn(agent, grok_stub_server, held_message, run_id)
        _find_agent_grok_process(agent).kill()
        hook_log_after_kill = _wait_for_hook_log_containing(agent, f" event=session_end session={session_id} ")
        kill_context = f"pinned grok {read_pinned_grok_version()}. Hook log:\n{hook_log_after_kill}"
        assert (_read_run_marker(agent), _read_recorded_root_prompt_id(agent), _is_active(agent)) == (
            killed_prompt_id,
            "",
            False,
        ), kill_context
        assert stale_runs_path.read_text().splitlines() == [f"{session_id} {killed_prompt_id}"], kill_context
        assert _hook_events_of_turn(hook_log_after_kill, session_id, killed_prompt_id) == ["user_prompt_submit"], (
            f"grok reports no end for the turn its kill cut; {kill_context}"
        )

        _restart_agent(agent, local_host)
        readings_after_resume = (_read_run_marker(agent), _read_recorded_root_prompt_id(agent), _is_active(agent))
        state_after_resume = agent.get_lifecycle_state()
        stale_runs_after_resume = stale_runs_path.read_text().splitlines()
        next_prompt_id = _send_and_wait_for_turn(agent, next_message)
        run_marker_after_next_turn = _read_run_marker(agent)
        hook_log = _read_hook_log(agent)

    failure_context = f"pinned grok {read_pinned_grok_version()}. Hook log:\n{hook_log}"
    assert readings_after_resume == (killed_prompt_id, "", False), failure_context
    assert state_after_resume == AgentLifecycleState.WAITING, failure_context
    assert stale_runs_after_resume == [f"{session_id} {killed_prompt_id}"], failure_context
    assert _hook_events_of_turn(hook_log, session_id, killed_prompt_id) == ["user_prompt_submit"], failure_context
    assert _hook_events_of_turn(hook_log, session_id, next_prompt_id) == ["user_prompt_submit", "stop"], (
        failure_context
    )
    assert run_marker_after_next_turn == "", failure_context


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
def test_one_ctrl_c_on_an_idle_grok_only_arms_quit_unless_single_ctrl_c_quit_is_on(
    pinned_grok_binary: Path,
    hermetic_stub_grok_config: GrokAgentConfig,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    run_id = get_short_random_string()
    single_quit_config = hermetic_stub_grok_config.model_copy_update(
        to_update(
            hermetic_stub_grok_config.field_ref().settings_overrides,
            {**hermetic_stub_grok_config.settings_overrides, "ui__extend": {"single_ctrl_c_quit": True}},
        )
    )

    with _running_grok_agent(temp_mngr_ctx, hermetic_stub_grok_config, tmp_path / "two_press") as agent:
        grok_process = _press_ctrl_c_on_idle_grok(agent, f"a turn before a stray Ctrl+C {run_id}")
        is_quit_armed = poll_until(
            lambda: has_press_again_hint(capture_tmux_pane_contents(agent.tmux_target)),
            timeout=_SETTLED_CANCEL_TIMEOUT_SECONDS,
        )
        is_quit_hint_lapsed = poll_until(
            lambda: not has_press_again_hint(capture_tmux_pane_contents(agent.tmux_target)),
            timeout=_SETTLED_CANCEL_TIMEOUT_SECONDS,
        )
        is_grok_running_after_the_hint = grok_process.is_running()
        state_after_the_hint = agent.get_lifecycle_state()
        pane_after_the_hint = capture_tmux_pane_contents(agent.tmux_target)
        hook_log = _read_hook_log(agent)

    with _running_grok_agent(temp_mngr_ctx, single_quit_config, tmp_path / "single_press") as single_quit_agent:
        single_quit_grok_process = _press_ctrl_c_on_idle_grok(
            single_quit_agent, f"a turn before a stray Ctrl+C {run_id}"
        )
        is_single_quit_grok_gone = poll_until(
            lambda: not single_quit_grok_process.is_running(), timeout=_SETTLED_CANCEL_TIMEOUT_SECONDS
        )
        single_quit_hook_log = _read_hook_log(single_quit_agent)

    failure_context = (
        f"pinned grok {read_pinned_grok_version()}; mngr renders [ui] single_ctrl_c_quit = false. "
        f"Hook log:\n{hook_log}"
    )
    assert (is_quit_armed, is_quit_hint_lapsed, is_grok_running_after_the_hint, state_after_the_hint) == (
        True,
        True,
        True,
        AgentLifecycleState.WAITING,
    ), failure_context
    assert is_idle_and_empty(pane_after_the_hint), pane_after_the_hint
    assert " event=session_end " not in hook_log, failure_context
    assert is_single_quit_grok_gone, (
        f"one Ctrl+C did not quit grok under single_ctrl_c_quit = true. Hook log:\n{single_quit_hook_log}"
    )


def _count_turn_requests_ending_on(stub: GrokStubModelServer, message: str) -> int:
    """How many turns the stub was asked to answer whose last user query is exactly `message`."""
    return sum(
        1
        for record in stub.get_request_records()
        if record.chat_reply is not None
        and record.chat_reply.kind not in (GrokStubReplyKind.SIDE_CALL, GrokStubReplyKind.AFTER_TOOL)
        and isinstance(record.body, Mapping)
        and common_transcript_convert.unwrap_user_text(find_last_user_text(get_chat_messages(record.body))) == message
    )


def _read_header_row(agent: GrokAgent) -> str:
    """The header row at the top of grok's session screen."""
    pane = capture_tmux_pane_contents(agent.tmux_target)
    header_rows = [line.strip() for line in pane.splitlines() if line.rstrip().endswith(_HEADER_ROW_END)]
    assert len(header_rows) > 0, f"grok drew no header row ending in {_HEADER_ROW_END!r}:\n{pane}"
    return header_rows[0]


def _send_one_message(agent: GrokAgent, stub: GrokStubModelServer, run_id: str) -> tuple[str, ...]:
    message = f"one message to send {run_id}"
    _send_and_wait_for_turn(agent, message)
    return (message,)


def _send_one_message_outside_a_sandbox(agent: GrokAgent, stub: GrokStubModelServer, run_id: str) -> tuple[str, ...]:
    sent_messages = _send_one_message(agent, stub, run_id)
    header_row = _read_header_row(agent)
    assert _SANDBOX_HEADER_TAG not in header_row, header_row
    return sent_messages


def _cancel_a_held_turn_then_send(agent: GrokAgent, stub: GrokStubModelServer, run_id: str) -> tuple[str, ...]:
    """Cancel a turn before its first reply with mngr's Ctrl+C, then send; mngr clears the prompt grok puts back."""
    first_message = f"a turn before the held reply {run_id}"
    held_message = _build_one_line_held_message(run_id)
    next_message = f"next after the cancel {run_id}"
    _send_and_wait_for_turn(agent, first_message)
    agent.send_message(held_message)
    _wait_for_held_request(stub)
    _wait_for_recorded_turn(agent, _find_submitted_prompt_id(agent, held_message))
    agent.press_key_chord("C-c")
    _send_and_wait_for_turn(agent, next_message)
    return (first_message, held_message, next_message)


def _press_escape_then_send(agent: GrokAgent, stub: GrokStubModelServer, run_id: str) -> tuple[str, ...]:
    first_message = f"a turn before Escape {run_id}"
    message = f"fix the bug quickly {run_id}"
    _send_and_wait_for_turn(agent, first_message)
    agent.press_key_chord("Escape")
    _send_and_wait_for_turn(agent, message)
    return (first_message, message)


def _send_two_messages_during_a_turn(agent: GrokAgent, stub: GrokStubModelServer, run_id: str) -> tuple[str, ...]:
    """Send two messages while a slow turn runs; each must run as a turn of its own."""
    sent_messages = (
        f"{SLOW_REPLY_TRIGGER} keep busy {run_id}",
        f"first while busy {run_id}",
        f"second while busy {run_id}",
    )
    for message in sent_messages:
        agent.send_message(message)
    for message in sent_messages:
        _wait_for_idle_after_turn(agent, _wait_for_submission(agent, message))
    return sent_messages


def _start_a_new_session_then_send(agent: GrokAgent, stub: GrokStubModelServer, run_id: str) -> tuple[str, ...]:
    """Send `/new` and a prompt to the session it starts, which must open in the agent's work dir."""
    first_message = f"first session prompt {run_id}"
    message = f"new session prompt {run_id}"
    _send_and_wait_for_turn(agent, first_message)
    agent.send_message("/new")
    _send_and_wait_for_turn(agent, message)
    new_session_meta = _read_session_meta(agent, _agent_session_id(agent))
    assert new_session_meta[SESSION_WORKSPACE_PATHS_KEY] == [os.path.realpath(agent.work_dir)], new_session_meta
    return (first_message, message)


def _approve_a_tool_card_with_enter(agent: GrokAgent, stub: GrokStubModelServer, run_id: str) -> tuple[str, ...]:
    """Press Enter on a tool's permission card; the selected row must approve the call once and record no grant."""
    message = f"{SLOW_TOOL_TRIGGER} approve once {run_id}"
    agent.send_message(message)
    wait_for(
        lambda: detect_gate_screen(capture_tmux_pane_contents(agent.tmux_target)) is GrokGateScreen.PERMISSION_CARD,
        timeout=_TURN_TIMEOUT_SECONDS,
        error_message="grok never showed the slow tool's permission card",
    )
    agent.press_key_chord("Enter")
    _wait_for_idle_after_turn(agent, _find_submitted_prompt_id(agent, message))
    grok_home = get_grok_home(_state_dir(agent))
    recorded_grants = sorted(str(path.relative_to(grok_home)) for path in grok_home.rglob("permission*.toml"))
    assert _is_tool_resolved(agent), _read_hook_log(agent)
    assert recorded_grants == [], recorded_grants
    return (message,)


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
@pytest.mark.parametrize(
    ("managed_config_text", "is_tool_approval_asked", "drive_agent"),
    [
        pytest.param("[ui]\nmultiline_default = true\n", False, _send_one_message, id="multiline_default"),
        pytest.param("[ui]\ncompact_mode = true\n", False, _cancel_a_held_turn_then_send, id="compact_mode"),
        pytest.param('[keys]\nvim = "all"\n', False, _press_escape_then_send, id="vim_keys"),
        pytest.param('[ui]\nscreen_mode = "minimal"\n', False, _send_one_message, id="screen_mode"),
        pytest.param(
            '[ui]\nfollow_up_behavior = "steer"\n', False, _send_two_messages_during_a_turn, id="follow_up_behavior"
        ),
        pytest.param(
            "[ui]\ncombine_queued_prompts = true\n",
            False,
            _send_two_messages_during_a_turn,
            id="combine_queued_prompts",
        ),
        pytest.param(
            '[hints]\nnew_session_worktree_mode = "always"\n',
            False,
            _start_a_new_session_then_send,
            id="new_session_worktree_mode",
        ),
        pytest.param(
            '[ui]\ndefault_selected_permission = "allow_command_always"\n',
            True,
            _approve_a_tool_card_with_enter,
            id="default_selected_permission",
        ),
        pytest.param(
            '[sandbox]\nprofile = "workspace"\n', False, _send_one_message_outside_a_sandbox, id="sandbox_profile"
        ),
    ],
)
def test_mngr_drives_grok_whose_managed_config_sets_a_pinned_key_against_it(
    pinned_grok_binary: Path,
    grok_stub_server: GrokStubModelServer,
    hermetic_stub_grok_config: GrokAgentConfig,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
    managed_config_text: str,
    is_tool_approval_asked: bool,
    drive_agent: Callable[[GrokAgent, GrokStubModelServer, str], tuple[str, ...]],
) -> None:
    run_id = get_short_random_string()
    agent_id = AgentId.generate()
    work_dir = tmp_path / "project"
    init_git_repo(work_dir, initial_commit=True)
    grok_config = (
        _asking_before_the_slow_tool(hermetic_stub_grok_config)
        if is_tool_approval_asked
        else hermetic_stub_grok_config
    )
    managed_config = _upload_managed_config(tmp_path, temp_mngr_ctx, agent_id, managed_config_text)

    with _running_grok_agent(
        temp_mngr_ctx, grok_config, work_dir, agent_id=agent_id, upload_files=(managed_config,)
    ) as agent:
        sent_messages = drive_agent(agent, grok_stub_server, run_id)
        submitted_tails = _read_submitted_tails(agent)

    failure_context = (
        f"pinned grok {read_pinned_grok_version()}; mngr's config.toml outranks this managed_config.toml:\n"
        f"{managed_config_text}Submissions: {submitted_tails}"
    )
    assert [submitted_tails.count(normalized_prompt_tail(message)) for message in sent_messages] == [1] * len(
        sent_messages
    ), failure_context
    assert [_count_turn_requests_ending_on(grok_stub_server, message) for message in sent_messages] == [1] * len(
        sent_messages
    ), failure_context


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
@pytest.mark.parametrize(
    ("settings_overrides", "is_feedback_tool_offered"),
    [
        pytest.param({}, False, id="mngr_s_pin"),
        pytest.param({"features__extend": {"send_feedback_tool": True}}, True, id="turned_on"),
    ],
)
def test_the_model_is_offered_grok_s_feedback_tool_only_when_settings_overrides_turn_it_on(
    pinned_grok_binary: Path,
    grok_stub_server: GrokStubModelServer,
    hermetic_stub_grok_config: GrokAgentConfig,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
    settings_overrides: dict[str, Any],
    is_feedback_tool_offered: bool,
) -> None:
    grok_config = hermetic_stub_grok_config.model_copy_update(
        to_update(
            hermetic_stub_grok_config.field_ref().settings_overrides,
            {**hermetic_stub_grok_config.settings_overrides, **settings_overrides},
        )
    )

    with _running_grok_agent(temp_mngr_ctx, grok_config, tmp_path / "project") as agent:
        _send_and_wait_for_turn(agent, f"which tools {get_short_random_string()}")

    offered_tool_names = {
        name
        for record in grok_stub_server.get_request_records()
        if isinstance(record.body, Mapping)
        for name in get_offered_tool_names(record.body)
    }
    assert "Shell" in offered_tool_names, offered_tool_names
    assert (_FEEDBACK_TOOL_NAME in offered_tool_names) is is_feedback_tool_offered, (
        f"grok {read_pinned_grok_version()} offered {sorted(offered_tool_names)} under "
        "grok_config.build_config_toml's [features] send_feedback_tool"
    )


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
def test_grok_variables_in_the_agent_environment_do_not_outrank_the_keys_mngr_writes(
    pinned_grok_binary: Path,
    hermetic_stub_grok_config: GrokAgentConfig,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    run_id = get_short_random_string()
    grok_config = hermetic_stub_grok_config.model_copy_update(
        to_update(
            hermetic_stub_grok_config.field_ref().env,
            (
                *hermetic_stub_grok_config.env,
                *(f"{name}={value}" for name, value in _OUTRANKING_GROK_ENVIRONMENT.items()),
            ),
        )
    )

    with _running_grok_agent(temp_mngr_ctx, grok_config, tmp_path / "project") as agent:
        header_row = _read_header_row(agent)
        _type_into_pane(agent, "/remote")
        _wait_for_footer_first_hint(agent, "Enter:send")
        _press_enter(agent)
        _wait_for_pane_words(agent, _REMOTE_CONTROL_OFF_NOTICE)
        grok_process = _find_agent_grok_process(agent)
        outranking_names_in_grok_environment = sorted(set(grok_process.environ()) & set(_OUTRANKING_GROK_ENVIRONMENT))
        _send_and_wait_for_turn(agent, f"a turn before a stray Ctrl+C {run_id}")
        is_idle_after_the_turn = poll_until(
            lambda: is_idle_and_empty(capture_tmux_pane_contents(agent.tmux_target)), timeout=_TURN_TIMEOUT_SECONDS
        )
        _send_tmux_keys(agent, "C-c")
        is_quit_armed = poll_until(
            lambda: has_press_again_hint(capture_tmux_pane_contents(agent.tmux_target)),
            timeout=_SETTLED_CANCEL_TIMEOUT_SECONDS,
        )
        is_quit_hint_lapsed = poll_until(
            lambda: not has_press_again_hint(capture_tmux_pane_contents(agent.tmux_target)),
            timeout=_QUIT_HINT_LAPSE_BOUND_SECONDS,
        )
        is_grok_running = grok_process.is_running()

    assert is_grok_running, "grok quit after its turn ended"
    assert _SANDBOX_HEADER_TAG not in header_row, header_row
    assert (is_idle_after_the_turn, is_quit_armed, is_quit_hint_lapsed) == (True, True, True), (
        f"(idle after the turn, one Ctrl+C armed quit, its hint lapsed within {_QUIT_HINT_LAPSE_BOUND_SECONDS}s)"
    )
    assert outranking_names_in_grok_environment == []


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
def test_send_refuses_the_commands_that_switch_grok_s_input_or_open_its_settings(
    pinned_grok_binary: Path,
    hermetic_stub_grok_config: GrokAgentConfig,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    message = f"a message after the refused commands {get_short_random_string()}"
    refused_commands = ("/multiline", "/ML", "/compact-mode", "/minimal", "/vim-mode all", "/settings", "/config")

    with _running_grok_agent(temp_mngr_ctx, hermetic_stub_grok_config, tmp_path / "project") as agent:
        for command in refused_commands:
            with pytest.raises(GrokCommandRefusedError):
                agent.send_message(command)
        pane_after_the_refusals = capture_tmux_pane_contents(agent.tmux_target)
        _send_and_wait_for_turn(agent, message)
        submitted_tails = _read_submitted_tails(agent)
        _type_into_pane(agent, "/ML")
        _wait_for_pane_words(agent, "/ML")
        _press_enter(agent)
        _wait_for_pane_matching(
            agent, lambda pane: _MULTILINE_BORDER_END in pane, "the multiline mode grok's /ML command switches to"
        )

    assert is_idle_and_empty(pane_after_the_refusals), pane_after_the_refusals
    assert submitted_tails == [normalized_prompt_tail(message)]


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
def test_two_ctrl_d_presses_quit_grok_and_mngr_refuses_to_press_ctrl_d(
    pinned_grok_binary: Path,
    hermetic_stub_grok_config: GrokAgentConfig,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    with _running_grok_agent(temp_mngr_ctx, hermetic_stub_grok_config, tmp_path / "project") as agent:
        _send_and_wait_for_turn(agent, f"a turn before Ctrl+D {get_short_random_string()}")
        _wait_for_pane_matching(agent, is_idle_and_empty, "an idle, empty composer")
        grok_process = _find_agent_grok_process(agent)
        with pytest.raises(GrokKeyRefusedError, match=re.escape("Ctrl+D quits grok")):
            agent.press_key_chord("C-d")
        pane_after_the_refusal = capture_tmux_pane_contents(agent.tmux_target)
        _send_tmux_keys(agent, "C-d")
        pane_after_one_press = _wait_for_pane_matching(agent, has_press_again_hint, "the press-again hint")
        _send_tmux_keys(agent, "C-d")
        is_grok_gone = poll_until(lambda: not grok_process.is_running(), timeout=_SETTLED_CANCEL_TIMEOUT_SECONDS)

    assert is_idle_and_empty(pane_after_the_refusal), pane_after_the_refusal
    assert _footer_first_hint(pane_after_one_press).startswith("Ctrl+d:"), pane_after_one_press
    assert is_grok_gone, f"two Ctrl+D presses did not quit pinned grok {read_pinned_grok_version()}"


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
def test_an_empty_model_reply_keeps_the_turn_in_flight_through_grok_s_retry(
    pinned_grok_binary: Path,
    grok_stub_server: GrokStubModelServer,
    hermetic_stub_grok_config: GrokAgentConfig,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    grok_stub_server.set_scenario(GrokStubScenario(empty_prompt_reply_attempt_count=NonNegativeInt(1)))
    message = f"{EMPTY_REPLY_TRIGGER} answer after one retry {get_short_random_string()}"

    with _running_grok_agent(
        temp_mngr_ctx,
        hermetic_stub_grok_config,
        tmp_path / "project",
    ) as agent:
        prompt_id = _send_and_wait_for_turn(agent, message)
        hook_log = _read_hook_log(agent)

    turn_replies = [
        record.chat_reply.kind
        for record in grok_stub_server.get_request_records()
        if record.chat_reply is not None
        and record.chat_reply.kind != GrokStubReplyKind.SIDE_CALL
        and message in find_last_user_text(get_chat_messages(record.body))
    ]
    assert turn_replies == [GrokStubReplyKind.EMPTY, GrokStubReplyKind.REPLY]
    assert _hook_events_of_turn(hook_log, _agent_session_id(agent), prompt_id) == ["user_prompt_submit", "stop"]
    assert hook_log.count(" active:on") == 1
    assert hook_log.count(" active:off") == 1


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
def test_a_five_line_message_typed_with_send_keys_arrives_as_one_prompt(
    pinned_grok_binary: Path,
    hermetic_stub_grok_config: GrokAgentConfig,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    agent_id = AgentId.generate()
    probe_hooks, probe_log_path = _upload_payload_probe_hooks(tmp_path, temp_mngr_ctx, agent_id, ("UserPromptSubmit",))
    run_id = get_short_random_string()
    message = "\n".join(f"five line probe {run_id} line {line_number}" for line_number in range(1, 6))
    assert len(message) < LONG_MESSAGE_THRESHOLD

    with _running_grok_agent(
        temp_mngr_ctx,
        hermetic_stub_grok_config,
        tmp_path / "project",
        agent_id=agent_id,
        upload_files=(probe_hooks,),
    ) as agent:
        _send_and_wait_for_turn(agent, message)

    assert [payload["prompt"] for payload in _read_probe_payloads(probe_log_path, "user_prompt_submit")] == [message]


def _describe_transcript_line(line: Mapping[str, Any]) -> tuple[Any, ...]:
    """A transcript line's role and, per content part, its text or the name and argument names of its tool call."""
    if "role" not in line:
        return tuple(line.items())
    parts = [
        part["text"] if part["type"] == "text" else (part["type"], part["name"], tuple(sorted(part["input"])))
        for part in line["message"]["content"]
    ]
    return (line["role"], *parts)


def _parse_jsonl(text: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in text.splitlines()]


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
def test_grok_s_transcript_holds_a_turn_s_messages_when_its_stop_hook_runs_in_the_file_mngr_looks_for(
    pinned_grok_binary: Path,
    hermetic_stub_grok_config: GrokAgentConfig,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    agent_id = AgentId.generate()
    probe_hooks, probe_log_path = _upload_transcript_probe_hooks(
        tmp_path, temp_mngr_ctx, agent_id, ("UserPromptSubmit", "Stop")
    )
    run_id = get_short_random_string()
    prompts = [
        f"plain turn {run_id}",
        f"{TOOL_CALL_TRIGGER} tool turn {run_id}",
        f"{FOREGROUND_SUBAGENT_TRIGGER} subagent turn {run_id}",
    ]

    with _running_grok_agent(
        temp_mngr_ctx,
        hermetic_stub_grok_config,
        tmp_path / "project",
        agent_id=agent_id,
        upload_files=(probe_hooks,),
    ) as agent:
        for prompt in prompts:
            _send_and_wait_for_turn(agent, prompt)
        state_dir = _state_dir(agent)
        session_id = _agent_session_id(agent)
        (child_session_id,) = _read_ended_subagent_session_ids(agent)
        transcript_path = find_root_transcript_path(state_dir, session_id)
        assert transcript_path is not None
        transcript_text = transcript_path.read_text()
        child_transcript_text = (transcript_path.parent / "subagents" / f"{child_session_id}.jsonl").read_text()
        transcript_events = _read_transcript_events(agent)
        raw_entries = read_raw_transcript_entries(state_dir)
        common_records = read_common_transcript_records(state_dir)

    failure_context = f"pinned grok {read_pinned_grok_version()}; grok's transcript:\n{transcript_text}"
    root_fires = [
        fire for fire in read_complete_jsonl_records(probe_log_path) if fire["payload"]["sessionId"] == session_id
    ]
    stops = [fire for fire in root_fires if fire["payload"].get("reason") == "end_turn"]
    submits = [fire for fire in root_fires if fire["payload"]["hookEventName"] == "user_prompt_submit"]
    assert len(stops) == len(submits) == len(prompts), failure_context
    assert {Path(stop["payload"]["transcriptPath"]).resolve() for stop in stops} == {transcript_path.resolve()}, (
        f"grok_hook.py and grok_transcript_streamer.py look a session's transcript up with TRANSCRIPT_GLOB_FORMAT; "
        f"it found {transcript_path}. {failure_context}"
    )

    # A turn's messages are all in the file when its Stop hook runs, and the next prompt's hook sees it unchanged.
    assert [_parse_jsonl(stop["transcript"])[-1]["message"]["content"][-1]["text"] for stop in stops] == [
        stop["payload"]["lastAssistantMessage"] for stop in stops
    ], failure_context
    assert [submit["transcript"] or "" for submit in submits] == ["", *(stop["transcript"] for stop in stops[:-1])], (
        failure_context
    )
    assert stops[-1]["transcript"] == transcript_text, failure_context
    stop_sizes = [len(stop["transcript"].encode()) for stop in stops]
    assert [
        (event["type"], event["transcript_size"])
        for event in transcript_events
        if event["type"] in ("user_prompt", "turn_end")
    ] == [
        ("user_prompt", 0),
        ("turn_end", stop_sizes[0]),
        ("user_prompt", stop_sizes[0]),
        ("turn_end", stop_sizes[1]),
        ("user_prompt", stop_sizes[1]),
        ("turn_end", stop_sizes[2]),
    ], failure_context

    # One line per finished message, with text and tool_use parts.
    assert [_describe_transcript_line(line) for line in _parse_jsonl(transcript_text)] == [
        ("user", f"<user_query>\n{prompts[0]}\n</user_query>"),
        ("assistant", stops[0]["payload"]["lastAssistantMessage"]),
        ("user", f"<user_query>\n{prompts[1]}\n</user_query>"),
        ("assistant", ("tool_use", "Shell", ("command", "description"))),
        ("assistant", stops[1]["payload"]["lastAssistantMessage"]),
        ("user", f"<user_query>\n{prompts[2]}\n</user_query>"),
        ("assistant", ("tool_use", "Task", ("description", "prompt", "subagent_type"))),
        ("assistant", stops[2]["payload"]["lastAssistantMessage"]),
    ], failure_context
    child_lines = _parse_jsonl(child_transcript_text)
    child_prompt_line, child_reply_line = (_describe_transcript_line(line) for line in child_lines[:-1])
    assert child_prompt_line == ("user", f"<user_query>\n{SUBAGENT_PROMPT}\n</user_query>"), child_transcript_text
    assert child_reply_line[0] == "assistant" and "STUB_CHILD_REPLY" in child_reply_line[1], child_transcript_text
    assert child_lines[-1] == {"type": "turn_ended", "status": "success"}, child_transcript_text

    # mngr streams each of those lines once and converts them.
    assert [entry["record"] for entry in raw_entries if entry["session_id"] == session_id and "record" in entry] == (
        _parse_jsonl(transcript_text)
    )
    assert [entry["record"] for entry in raw_entries if entry["session_id"] == child_session_id] == child_lines
    agent_steps = [record for record in common_records if record.get("source") == "agent"]
    tool_calls = [call for step in agent_steps for call in step.get("tool_calls", [])]
    assert [(call["function_name"], call.get("extra")) for call in tool_calls] == [("Shell", None), ("Task", None)]
    assert [
        (result["source_call_id"], result["extra"].get("subagent_session_id"), result["extra"].get("subagent_type"))
        for record in common_records
        if record["type"] == "observation"
        for result in record["results"]
    ] == [
        (tool_calls[0]["tool_call_id"], None, None),
        (tool_calls[1]["tool_call_id"], child_session_id, "general-purpose"),
    ]
    assert [
        (step["extra"]["finish_reason"], sorted(step["metrics"]), step["model_name"])
        for step in agent_steps
        if step["extra"].get("prompt_id") is not None
    ] == [("end_turn", ["cached_tokens", "completion_tokens", "extra", "prompt_tokens"], "stub")] * 3
    assert [
        (record["source"], record["message"], record["extra"].get("finish_reason"))
        for record in common_records
        if record.get("extra", {}).get("is_sidechain")
    ] == [("user", SUBAGENT_PROMPT, None), ("agent", child_reply_line[1], "success")]


def _read_tool_call_ids(transcript_text: str) -> list[str]:
    """The id of each `tool_use` part in a grok transcript, in order."""
    return [
        part["id"]
        for line in _parse_jsonl(transcript_text)
        for part in line.get("message", {}).get("content", [])
        if part["type"] == "tool_use"
    ]


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
def test_a_tool_s_result_hook_names_its_call_in_the_transcript_and_carries_its_result(
    pinned_grok_binary: Path,
    hermetic_stub_grok_config: GrokAgentConfig,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    agent_id = AgentId.generate()
    probe_hooks, probe_log_path = _upload_payload_probe_hooks(
        tmp_path, temp_mngr_ctx, agent_id, ("PostToolUse", "PostToolUseFailure", "SubagentStart")
    )
    run_id = get_short_random_string()
    prompts = [
        f"{TOOL_CALL_TRIGGER} tool turn {run_id}",
        f"{UNDISPATCHABLE_TOOL_TRIGGER} undispatchable call {run_id}",
        f"{SUBAGENT_TOOL_TRIGGER} subagent tool turn {run_id}",
    ]

    with _running_grok_agent(
        temp_mngr_ctx,
        hermetic_stub_grok_config,
        tmp_path / "project",
        agent_id=agent_id,
        upload_files=(probe_hooks,),
    ) as agent:
        for prompt in prompts:
            _send_and_wait_for_turn(agent, prompt)
        state_dir = _state_dir(agent)
        session_id = _agent_session_id(agent)
        (child_session_id,) = _read_ended_subagent_session_ids(agent)
        transcript_path = find_root_transcript_path(state_dir, session_id)
        assert transcript_path is not None
        transcript_text = transcript_path.read_text()
        transcript_events = _read_transcript_events(agent)
        common_records = read_common_transcript_records(state_dir)

    failure_context = f"pinned grok {read_pinned_grok_version()}; grok's transcript:\n{transcript_text}"
    payloads = [record["payload"] for record in read_complete_jsonl_records(probe_log_path)]
    root_results = [
        payload
        for payload in payloads
        if payload["hookEventName"] in ("post_tool_use", "post_tool_use_failure")
        and payload["sessionId"] == session_id
    ]
    shell_result, failed_dispatch, spawn_result = root_results

    # grok_hook.py records a result under its toolUseId, the id of the call in grok's transcript.
    assert [payload["toolUseId"] for payload in root_results] == _read_tool_call_ids(transcript_text), failure_context
    assert (
        shell_result["hookEventName"],
        shell_result["toolName"],
        shell_result["toolResult"]["type"],
        shell_result["toolResultTruncated"],
        type(shell_result["durationMs"]),
    ) == ("post_tool_use", "run_terminal_command", "Bash", False, int), failure_context
    assert failed_dispatch["hookEventName"] == "post_tool_use_failure", failure_context
    assert isinstance(failed_dispatch["error"], str) and failed_dispatch["error"] != "", failure_context
    assert "toolResult" not in failed_dispatch, failure_context

    # A spawn's result names the subagent session, and a subagent's own result names its session and type.
    (subagent_start,) = [payload for payload in payloads if payload["hookEventName"] == "subagent_start"]
    assert spawn_result["toolName"] == "spawn_subagent", failure_context
    assert spawn_result["toolResult"]["success"]["agentId"] == subagent_start["subagentId"] == child_session_id, (
        failure_context
    )
    (child_result,) = [payload for payload in payloads if payload["sessionId"] == child_session_id]
    assert (child_result["hookEventName"], child_result["subagentType"] != "", child_result["toolUseId"] != "") == (
        "post_tool_use",
        True,
        True,
    ), failure_context

    # mngr's transcript: each top-level call's result right after the step that made it in the root session's lane
    # (a subagent's own steps can land between its Task call and that call's result), and each prompt timed when it
    # was submitted.
    root_records = [record for record in common_records if _read_record_session_id(record) == session_id]
    root_observations = [record for record in root_records if record["type"] == "observation"]
    assert [
        (record["results"][0]["source_call_id"], record["results"][0]["extra"]["is_error"])
        for record in root_observations
    ] == [
        (shell_result["toolUseId"], False),
        (failed_dispatch["toolUseId"], True),
        (spawn_result["toolUseId"], False),
    ], failure_context
    shell_observation_result = root_observations[0]["results"][0]
    assert (shell_observation_result["content"], shell_observation_result["extra"]["exit_code"]) == (
        shell_result["toolResult"]["output_for_prompt"],
        shell_result["toolResult"]["exit_code"],
    ), failure_context
    assert root_observations[1]["results"][0]["content"] == failed_dispatch["error"], failure_context
    for observation in root_observations:
        call_step_index = next(
            index
            for index, record in enumerate(root_records)
            if any(
                call["tool_call_id"] == observation["results"][0]["source_call_id"]
                for call in record.get("tool_calls", [])
            )
        )
        assert root_records[call_step_index + 1] is observation, failure_context
    user_steps = [record for record in common_records if record["type"] == "step" and record["source"] == "user"]
    assert [step["timestamp"] for step in user_steps if "prompt_id" in step["extra"]] == [
        event["timestamp"] for event in transcript_events if event["type"] == "user_prompt"
    ], failure_context


def _read_record_session_id(record: Mapping[str, Any]) -> str | None:
    """The session whose lane a common record is in (a step's own, an observation's results'), or None for the header."""
    extra = record["results"][0]["extra"] if record["type"] == "observation" else record.get("extra", {})
    return extra.get("session_id")


def _read_tool_call_ids_of_steps(records: Sequence[Mapping[str, Any]]) -> list[str]:
    """The id of each tool call of the common records' steps, in order."""
    return [call["tool_call_id"] for record in records for call in record.get("tool_calls", ())]


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
def test_a_tool_call_s_line_holds_its_call_as_the_tool_starts_and_gets_the_message_s_text_later(
    pinned_grok_binary: Path,
    hermetic_stub_grok_config: GrokAgentConfig,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    message = f"{SLOW_TOOL_TRIGGER} {NARRATED_TOOL_CALL_TRIGGER} slow narrated tool {get_short_random_string()}"

    # The agent has no hooks file but mngr's: grok writes a starting call's line only before a PreToolUse hook.
    with _running_grok_agent(temp_mngr_ctx, hermetic_stub_grok_config, tmp_path / "project") as agent:
        state_dir = _state_dir(agent)
        session_id = _agent_session_id(agent)
        agent.send_message(message)
        prompt_id = _find_submitted_prompt_id(agent, message)
        wait_for(
            lambda: len(_read_tool_call_ids_of_steps(read_common_transcript_records(state_dir))) > 0,
            timeout=_TURN_TIMEOUT_SECONDS,
            error_message="the running tool's call never reached the common transcript",
        )
        records_while_the_tool_ran = read_common_transcript_records(state_dir)
        transcript_path = find_root_transcript_path(state_dir, session_id)
        assert transcript_path is not None
        transcript_text_while_the_tool_ran = transcript_path.read_text()
        hook_log_while_the_tool_ran = _read_hook_log(agent)
        _wait_for_idle_after_turn(agent, prompt_id)
        transcript_text = transcript_path.read_text()
        common_records = read_common_transcript_records(state_dir)

    failure_context = (
        f"pinned grok {read_pinned_grok_version()}; grok's transcript while the tool ran:\n"
        f"{transcript_text_while_the_tool_ran}\nand after the turn:\n{transcript_text}"
    )
    (tool_call_id,) = _read_tool_call_ids(transcript_text)

    # grok_hook.py's PreToolUse run is what grok writes the call's line for. common_transcript_convert.py takes the
    # call from that line and the text from the line grok writes later, and tells the two are one message by the
    # call's id.
    assert f" event=pre_tool_use session={session_id} " in hook_log_while_the_tool_ran, hook_log_while_the_tool_ran
    assert " event=post_tool_use " not in hook_log_while_the_tool_ran, hook_log_while_the_tool_ran
    assert _describe_transcript_line(_parse_jsonl(transcript_text_while_the_tool_ran)[-1]) == (
        "assistant",
        ("tool_use", "Shell", ("command", "description")),
    ), failure_context
    assert _describe_transcript_line(_parse_jsonl(transcript_text)[1]) == (
        "assistant",
        TOOL_CALL_NARRATION,
        ("tool_use", "Shell", ("command", "description")),
    ), failure_context
    assert _read_tool_call_ids(transcript_text_while_the_tool_ran) == [tool_call_id], failure_context

    # mngr's transcript holds the call while the tool runs, then the message's text, the call's result and the reply.
    assert [record["type"] for record in records_while_the_tool_ran[1:]] == ["step", "step"], failure_context
    call_step, *later_records, closing_step = common_records[2:]
    assert (call_step["message"], _read_tool_call_ids_of_steps(common_records)) == ("", [tool_call_id]), (
        failure_context
    )
    assert sorted(
        (record["type"], record.get("message"), read_common_record_extra(record).get("tool_call_ids"))
        for record in later_records
    ) == [("observation", None, None), ("step", TOOL_CALL_NARRATION, [tool_call_id])], failure_context
    assert [result["source_call_id"] for record in later_records for result in record.get("results", ())] == [
        tool_call_id
    ], failure_context
    assert closing_step["extra"]["finish_reason"] == "end_turn", failure_context


_REFUSAL_REASON: Final[str] = "POLICY_REFUSED: the guard refuses this command"


def _upload_refusing_hook(tmp_path: Path, mngr_ctx: MngrContext, agent_id: AgentId) -> UploadFileSpec:
    """A `refusing` hooks file, read after `probe`, whose PreToolUse hook refuses the TOOL_CALL_TRIGGER command as a
    workspace's guard does: exit 2, the reason on stderr and as the JSON `permissionDecisionReason`."""
    hook_path = tmp_path / "refusing_hook.py"
    write_executable_script(
        hook_path,
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        'payload = json.loads(sys.stdin.read() or "{}")\n'
        f'if {TOOL_CALL_MARKER_TEXT!r} in json.dumps(payload.get("toolInput")):\n'
        "    decision = {\n"
        '        "hookEventName": "PreToolUse",\n'
        '        "permissionDecision": "deny",\n'
        f'        "permissionDecisionReason": {_REFUSAL_REASON!r},\n'
        "    }\n"
        '    sys.stdout.write(json.dumps({"hookSpecificOutput": decision}))\n'
        f'    sys.stderr.write({_REFUSAL_REASON!r} + "\\n")\n'
        "    sys.exit(2)\n",
    )
    return _upload_extra_hooks_file(
        tmp_path, mngr_ctx, agent_id, "refusing", _build_hooks_file(str(hook_path), ("PreToolUse",))
    )


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
def test_a_call_a_hook_refuses_runs_no_result_hook_and_one_a_deny_rule_denies_runs_permission_denied(
    pinned_grok_binary: Path,
    grok_stub_server: GrokStubModelServer,
    hermetic_stub_grok_config: GrokAgentConfig,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    agent_id = AgentId.generate()
    probe_hooks, probe_log_path = _upload_payload_probe_hooks(
        tmp_path, temp_mngr_ctx, agent_id, ("PreToolUse", "PostToolUse", "PostToolUseFailure", "PermissionDenied")
    )
    settings_overrides = {
        **hermetic_stub_grok_config.settings_overrides,
        "permission": {"deny": [f"Read({READ_TARGET_FILENAME})"]},
    }
    grok_config = hermetic_stub_grok_config.model_copy_update(
        to_update(hermetic_stub_grok_config.field_ref().settings_overrides, settings_overrides)
    )
    work_dir = tmp_path / "project"
    work_dir.mkdir()
    (work_dir / READ_TARGET_FILENAME).write_text("read target contents\n")
    run_id = get_short_random_string()
    prompts = [f"{TOOL_CALL_TRIGGER} refused command {run_id}", f"{READ_FILE_TRIGGER} denied read {run_id}"]

    with _running_grok_agent(
        temp_mngr_ctx,
        grok_config,
        work_dir,
        agent_id=agent_id,
        upload_files=(probe_hooks, _upload_refusing_hook(tmp_path, temp_mngr_ctx, agent_id)),
    ) as agent:
        for prompt in prompts:
            _send_and_wait_for_turn(agent, prompt)
        state_dir = _state_dir(agent)
        transcript_path = find_root_transcript_path(state_dir, _agent_session_id(agent))
        assert transcript_path is not None
        transcript_text = transcript_path.read_text()
        common_records = read_common_transcript_records(state_dir)
        is_refused_command_run = (work_dir / TOOL_CALL_MARKER_FILENAME).exists()

    failure_context = f"pinned grok {read_pinned_grok_version()}; grok's transcript:\n{transcript_text}"
    payloads = [record["payload"] for record in read_complete_jsonl_records(probe_log_path)]
    refused_call_id, denied_call_id = _read_tool_call_ids(transcript_text)
    assert [(payload["hookEventName"], payload["toolName"], payload["toolUseId"]) for payload in payloads] == [
        ("pre_tool_use", "run_terminal_command", refused_call_id),
        ("pre_tool_use", "read_file", denied_call_id),
        ("permission_denied", "read_file", denied_call_id),
    ], failure_context
    assert not is_refused_command_run, failure_context

    # Neither refusal's reason is in a payload, though grok gives both to the model.
    tool_messages = [
        extract_message_text(get_chat_messages(record.body)[-1])
        for record in grok_stub_server.get_request_records()
        if record.chat_reply is not None and record.chat_reply.kind == GrokStubReplyKind.AFTER_TOOL
    ]
    assert [_REFUSAL_REASON in tool_messages[0], "Denied by permission policy" in tool_messages[1]] == [
        True,
        True,
    ], tool_messages
    assert _REFUSAL_REASON not in json.dumps(payloads), failure_context
    assert "Denied by permission policy" not in json.dumps(payloads), failure_context

    # mngr's transcript: a result with no content after each call's step, saying which of the two it is.
    assert [
        (result["source_call_id"], result["content"], result["extra"]["is_error"], sorted(result["extra"]))
        for record in common_records
        if record["type"] == "observation"
        for result in record["results"]
    ] == [
        (refused_call_id, None, True, ["is_error", "is_result_missing", "session_id", "tool_name"]),
        (denied_call_id, None, True, ["is_error", "is_permission_denied", "session_id", "tool_name"]),
    ], failure_context
    record_types = [record["type"] for record in common_records[1:]]
    assert record_types == ["step", "step", "observation", "step"] * 2, failure_context
    assert _read_tool_call_ids_of_steps(common_records) == [refused_call_id, denied_call_id], failure_context


def _find_turn_closing_step(agent: GrokAgent, prompt_id: str) -> dict[str, Any] | None:
    """The common-transcript step that says how the turn `prompt_id` ended, or None before mngr converts it."""
    return next(
        (
            record
            for record in read_common_transcript_records(_state_dir(agent))[1:]
            if record["extra"].get("prompt_id") == prompt_id and "finish_reason" in record["extra"]
        ),
        None,
    )


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
@pytest.mark.parametrize(
    ("trigger", "expected_error", "expected_details"),
    [
        (FAILED_REQUEST_TRIGGER, "invalid_request", "STUB_ERROR_400"),
        (RATE_LIMITED_REQUEST_TRIGGER, "rate_limit", "STUB_ERROR_429"),
    ],
)
def test_a_failed_turn_s_stop_failure_carries_its_error_and_its_details(
    pinned_grok_binary: Path,
    hermetic_stub_grok_config: GrokAgentConfig,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
    trigger: str,
    expected_error: str,
    expected_details: str,
) -> None:
    with _running_grok_agent(temp_mngr_ctx, hermetic_stub_grok_config, tmp_path / "project") as agent:
        session_id = _agent_session_id(agent)
        failed_prompt_id = _send_and_wait_for_failed_turn(agent, f"{trigger} failed turn {get_short_random_string()}")
        # Grok removes a failed turn's run marker before its StopFailure hook runs.
        wait_for(
            lambda: agent.probe_lifecycle().turn_end is not None
            and _find_turn_closing_step(agent, failed_prompt_id) is not None,
            timeout=_TURN_TIMEOUT_SECONDS,
            error_message="mngr recorded no end for the failed turn",
        )
        turn_end = agent.probe_lifecycle().turn_end
        closing_step = _find_turn_closing_step(agent, failed_prompt_id)
        hook_log = _read_hook_log(agent)

    failure_context = (
        f"pinned grok {read_pinned_grok_version()}; grok_hook.py's _handle_stop_failure reads the StopFailure "
        f"payload's `error` and `errorDetails`. Hook log:\n{hook_log}"
    )
    assert "stop_failure" in _hook_events_of_turn(hook_log, session_id, failed_prompt_id), failure_context
    assert turn_end is not None and (turn_end.kind, turn_end.native_type) == (
        TurnEndKind.FAILED,
        expected_error,
    ), failure_context
    assert closing_step is not None and closing_step["extra"]["finish_reason"] == expected_error, failure_context
    assert expected_details in closing_step["extra"].get("error_details", ""), failure_context


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
def test_usage_json_records_each_turn_under_its_prompt_id(
    pinned_grok_binary: Path,
    hermetic_stub_grok_config: GrokAgentConfig,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    run_id = get_short_random_string()
    cancelled_message = f"{SLOW_REPLY_TRIGGER} cancelled turn {run_id}"

    with _running_grok_agent(temp_mngr_ctx, hermetic_stub_grok_config, tmp_path / "project") as agent:
        completed_prompt_id = _send_and_wait_for_turn(agent, f"completed turn {run_id}")
        failed_prompt_id = _send_and_wait_for_failed_turn(agent, f"{FAILED_REQUEST_TRIGGER} failed turn {run_id}")
        subagent_prompt_id = _send_and_wait_for_turn(agent, f"{FOREGROUND_SUBAGENT_TRIGGER} subagent turn {run_id}")
        agent.send_message(cancelled_message)
        cancelled_prompt_id = _find_submitted_prompt_id(agent, cancelled_message)
        wait_for(
            lambda: "STUB_SLOW_REPLY" in capture_tmux_pane_contents(agent.tmux_target),
            timeout=_TURN_TIMEOUT_SECONDS,
            error_message="the slow reply never started streaming",
        )
        _wait_for_recorded_turn(agent, cancelled_prompt_id)
        agent.press_key_chord("C-c")
        _wait_for_idle_after_turn(agent, cancelled_prompt_id)
        shell_prompt_id = _send_and_wait_for_turn(agent, f"{BACKGROUND_SHELL_TRIGGER} background turn {run_id}")
        wake_prompt_id = _wait_for_ended_wake_turn(agent)
        (child_session_id,) = _read_ended_subagent_session_ids(agent)
        state_dir = _state_dir(agent)
        wait_for(
            lambda: wake_prompt_id in json.dumps(read_raw_transcript_entries(state_dir)),
            timeout=_TURN_TIMEOUT_SECONDS,
            error_message="the follow-up turn's end never reached the raw transcript",
        )
        usage_turns = _read_usage_turns(agent)
        raw_entries = read_raw_transcript_entries(state_dir)

    turn_ids = [turn["turnId"] for turn in usage_turns]
    failure_context = f"pinned grok {read_pinned_grok_version()}; usage.json turnIds: {turn_ids}"
    # Each owner's turnIds, with its id as `<id>` and the counters grok appends after it cut.
    turn_ids_by_owner_label: dict[str, list[str]] = {}
    for label, owner_id in (
        ("completed", completed_prompt_id),
        ("failed", failed_prompt_id),
        ("subagent turn", subagent_prompt_id),
        ("subagent", child_session_id),
        ("cancelled", cancelled_prompt_id),
        ("background shell turn", shell_prompt_id),
        ("follow-up turn", wake_prompt_id),
    ):
        turn_ids_by_owner_label[label] = [
            f"{turn_id.partition(owner_id)[0]}<id>" for turn_id in turn_ids if owner_id in turn_id
        ]
    assert turn_ids_by_owner_label == {
        "completed": ["<id>"],
        "failed": ["failed:<id>"],
        "subagent turn": ["<id>"],
        "subagent": ["usage:<id>"],
        "cancelled": ["<id>"],
        "background shell turn": ["<id>"],
        "follow-up turn": ["<id>"],
    }, (
        f"grok_transcript_streamer.py's _read_usage_entries takes a prompt's or subagent's usage from the entries "
        f"named `<id>`, `failed:<id>`, `usage:<id>` and `usage:<id>:…`. {failure_context}"
    )
    assert sum(len(owner_turn_ids) for owner_turn_ids in turn_ids_by_owner_label.values()) == len(turn_ids), (
        failure_context
    )
    completed_turn = next(turn for turn in usage_turns if turn["turnId"] == completed_prompt_id)
    for usage_count_field in common_transcript_convert.USAGE_COUNT_FIELDS:
        assert isinstance(completed_turn[usage_count_field], int), completed_turn
    assert completed_turn["primaryModelId"] == "stub", completed_turn

    usage_turn_ids_by_owner_id = {
        (entry["event"]["prompt_id"] if "event" in entry else entry["session_id"]): [
            turn["turnId"] for turn in entry["usage"]
        ]
        for entry in raw_entries
        if "usage" in entry
    }
    assert usage_turn_ids_by_owner_id == {
        completed_prompt_id: [completed_prompt_id],
        failed_prompt_id: [f"failed:{failed_prompt_id}"],
        subagent_prompt_id: [subagent_prompt_id],
        child_session_id: [turn_id for turn_id in turn_ids if child_session_id in turn_id],
        cancelled_prompt_id: [cancelled_prompt_id],
        shell_prompt_id: [shell_prompt_id],
        wake_prompt_id: [wake_prompt_id],
    }, failure_context


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
def test_a_send_after_text_left_in_the_composer_is_confirmed_by_the_prompt_it_joins(
    pinned_grok_binary: Path,
    hermetic_stub_grok_config: GrokAgentConfig,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    run_id = get_short_random_string()
    draft = f"draft left by a person {run_id}"
    message = f"short send {run_id}"

    with _running_grok_agent(temp_mngr_ctx, hermetic_stub_grok_config, tmp_path / "project") as agent:
        _type_into_pane(agent, draft)
        wait_for(
            lambda: composer_holds_text(capture_tmux_pane_contents(agent.tmux_target)),
            timeout=_TURN_TIMEOUT_SECONDS,
            error_message="the draft never showed in grok's composer",
        )
        with capture_loguru(level="DEBUG") as send_log:
            agent.send_message(message)
        _wait_for_idle_after_turn(agent, _find_submitted_prompt_id(agent, f"{draft}{message}"))

    assert "(confirmed by submissions-log)" in send_log.getvalue()


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
def test_a_send_without_ascii_letters_to_a_busy_grok_is_confirmed_by_its_queued_row(
    pinned_grok_binary: Path,
    hermetic_stub_grok_config: GrokAgentConfig,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    queued_message = "Исправь падающий тест\nи запусти его снова"
    queued_tail = normalized_prompt_tail(queued_message)

    with _running_grok_agent(temp_mngr_ctx, hermetic_stub_grok_config, tmp_path / "project") as agent:
        agent.send_message(f"{SLOW_REPLY_TRIGGER} keep busy {get_short_random_string()}")
        with capture_loguru(level="DEBUG") as send_log:
            agent.send_message(queued_message)
        tails_after_send = _read_submitted_tails(agent)
        _wait_for_idle_after_turn(agent, _wait_for_submission(agent, queued_message))

    assert "(confirmed by queued-row)" in send_log.getvalue()
    assert queued_tail not in tails_after_send


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
def test_a_new_command_send_is_confirmed_by_the_root_session_it_starts(
    pinned_grok_binary: Path,
    hermetic_stub_grok_config: GrokAgentConfig,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    with _running_grok_agent(temp_mngr_ctx, hermetic_stub_grok_config, tmp_path / "project") as agent:
        _send_and_wait_for_turn(agent, f"first session prompt {get_short_random_string()}")
        first_session_id = _agent_session_id(agent)
        with capture_loguru(level="DEBUG") as send_log:
            agent.send_message("/new")
        session_id_after_send = _agent_session_id(agent)

    assert "(confirmed by session-id)" in send_log.getvalue()
    assert session_id_after_send != first_session_id


def _build_two_model_stub_config(
    stub: GrokStubModelServer, build_hermetic_environment: Callable[[str], dict[str, str]]
) -> GrokAgentConfig:
    """The stub agent type with its model offering the efforts `low` and `high`, and a second model offering none."""
    stub_overrides = build_stub_custom_model_settings_overrides(stub.get_api_base_url())
    model_alias = stub_overrides["models"]["default"]
    stub_model = stub_overrides["model"][model_alias]
    overrides = {
        "models": {"default": model_alias, "default_reasoning_effort": "high"},
        "model": {
            model_alias: {**stub_model, "reasoning_efforts": [{"value": "low"}, {"value": "high"}]},
            _SECOND_STUB_MODEL_ALIAS: {**stub_model, "model": _SECOND_STUB_MODEL_ID, "name": "Stub Two"},
        },
    }
    stub_config = _build_hermetic_stub_grok_config(stub, build_hermetic_environment)
    return stub_config.model_copy_update(to_update(stub_config.field_ref().settings_overrides, overrides))


def _read_default_model_id(grok_config: GrokAgentConfig) -> str:
    """The API id of the model a grok config's settings overrides make the default."""
    overrides = grok_config.settings_overrides
    return overrides["model"][overrides["models"]["default"]]["model"]


def _wait_for_model_state(agent: GrokAgent, expected_model_state: Mapping[str, Any]) -> None:
    model_state_path = _state_dir(agent) / MODEL_STATE_FILENAME
    wait_for(
        lambda: model_state_path.is_file() and json.loads(model_state_path.read_text()) == expected_model_state,
        timeout=_TURN_TIMEOUT_SECONDS,
        error_message=f"model_state.json never read {dict(expected_model_state)}",
    )


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
def test_status_line_reports_the_model_alias_and_the_effort_and_confirms_their_switches(
    pinned_grok_binary: Path,
    grok_stub_server: GrokStubModelServer,
    build_hermetic_grok_agent_environment: Callable[[str], dict[str, str]],
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    grok_config = _build_two_model_stub_config(grok_stub_server, build_hermetic_grok_agent_environment)
    stub_model_alias = grok_config.settings_overrides["models"]["default"]

    with _running_grok_agent(temp_mngr_ctx, grok_config, tmp_path / "project") as agent:
        _wait_for_model_state(agent, {"model": stub_model_alias, "effort": "high", "fast": False})
        with capture_loguru(level="DEBUG") as effort_send_log:
            agent.send_message("/effort low")
        _wait_for_model_state(agent, {"model": stub_model_alias, "effort": "low", "fast": False})
        with capture_loguru(level="DEBUG") as model_send_log:
            agent.send_message(f"/model {_SECOND_STUB_MODEL_ALIAS}")
        _wait_for_model_state(agent, {"model": _SECOND_STUB_MODEL_ALIAS, "effort": None, "fast": False})
        pane = capture_tmux_pane_contents(agent.tmux_target)
        is_status_line_failure_logged = (_state_dir(agent) / _STATUS_LINE_LOG_RELATIVE_PATH).exists()

    assert "(confirmed by model-state)" in effort_send_log.getvalue()
    assert "(confirmed by model-state)" in model_send_log.getvalue()
    assert [prefix for prefix in _STATUS_LINE_ERROR_ROW_PREFIXES if prefix in pane] == []
    assert not is_status_line_failure_logged


def _build_session_name_failure_message(expected_title_description: str) -> str:
    return (
        f"pinned grok {read_pinned_grok_version()} never gave {expected_title_description} as the status line's "
        f"session_name, which grok_statusline.read_session_title reads"
    )


def _read_stub_session_title_answers(stub: GrokStubModelServer) -> list[str]:
    """The stub's answers to grok's session-title requests, in order."""
    return [
        record.chat_reply.text
        for record in stub.get_request_records()
        if record.chat_reply is not None
        and record.chat_reply.kind == GrokStubReplyKind.SIDE_CALL
        and any(
            _SESSION_TITLE_REQUEST_MARKER in extract_message_text(message)
            for message in get_chat_messages(record.body)
            if message.get("role") == "system"
        )
    ]


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
def test_status_line_session_name_is_the_generated_session_title_until_a_rename_replaces_it(
    pinned_grok_binary: Path,
    grok_stub_server: GrokStubModelServer,
    hermetic_stub_grok_config: GrokAgentConfig,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    manual_title = f"Renamed after title generation {get_short_random_string()}"

    with _running_grok_agent(temp_mngr_ctx, hermetic_stub_grok_config, tmp_path / "project") as agent:
        _send_and_wait_for_turn(agent, f"first prompt {get_short_random_string()}")
        _send_and_wait_for_turn(agent, f"second prompt {get_short_random_string()}")
        wait_for(
            lambda: read_session_title_in(_state_dir(agent)) in _read_stub_session_title_answers(grok_stub_server),
            timeout=_TURN_TIMEOUT_SECONDS,
            error_message=_build_session_name_failure_message("a generated title"),
        )
        agent.send_message(f"/rename {manual_title}")
        wait_for(
            lambda: read_session_title_in(_state_dir(agent)) == manual_title,
            timeout=_TURN_TIMEOUT_SECONDS,
            error_message=_build_session_name_failure_message("a `/rename`"),
        )
        _send_and_wait_for_turn(agent, f"third prompt {get_short_random_string()}")
        session_title_after_a_later_turn = read_session_title_in(_state_dir(agent))
        pane = capture_tmux_pane_contents(agent.tmux_target)
        is_status_line_failure_logged = (_state_dir(agent) / _STATUS_LINE_LOG_RELATIVE_PATH).exists()

    assert session_title_after_a_later_turn == manual_title, (
        f"pinned grok {read_pinned_grok_version()} replaced a `/rename` in session_name at a later turn"
    )
    assert [prefix for prefix in _STATUS_LINE_ERROR_ROW_PREFIXES if prefix in pane] == []
    assert not is_status_line_failure_logged


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
def test_a_tool_approved_on_its_permission_card_runs_as_running_and_takes_a_queued_message(
    pinned_grok_binary: Path,
    build_hermetic_grok_agent_environment: Callable[[str], dict[str, str]],
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    run_id = get_short_random_string()
    message = f"{SLOW_TOOL_TRIGGER} run the slow tool once approved {run_id}"
    queued_message = f"queued while the approved tool runs {run_id}"

    with running_grok_stub_model_server(GrokStubServerConfig(slow_tool_seconds=PositiveInt(30))) as stub:
        grok_config = _asking_before_the_slow_tool(
            _build_hermetic_stub_grok_config(stub, build_hermetic_grok_agent_environment)
        )
        with _running_grok_agent(temp_mngr_ctx, grok_config, tmp_path / "project") as agent:
            permissions_waiting_path = _state_dir(agent) / PERMISSIONS_WAITING_FILENAME
            agent.send_message(message)
            prompt_id = _find_submitted_prompt_id(agent, message)
            wait_for(
                lambda: permissions_waiting_path.exists()
                and detect_gate_screen(capture_tmux_pane_contents(agent.tmux_target))
                is GrokGateScreen.PERMISSION_CARD,
                timeout=_TURN_TIMEOUT_SECONDS,
                error_message="grok never showed the slow tool's permission card with permissions_waiting recorded",
            )
            readings_on_card = (agent.is_blocked_on_dialog(), agent.get_lifecycle_state())
            agent.press_key_chord("Enter")
            wait_for(
                lambda: _is_busy_composer_shown(capture_tmux_pane_contents(agent.tmux_target)),
                timeout=_TURN_TIMEOUT_SECONDS,
                error_message="grok's composer did not come back while the approved tool ran",
            )
            readings_while_tool_runs = (
                permissions_waiting_path.exists(),
                agent.is_blocked_on_dialog(),
                agent.get_lifecycle_state(),
            )
            with capture_loguru(level="DEBUG") as send_log:
                agent.send_message(queued_message)
            is_tool_running_after_send = not _is_tool_resolved(agent)
            _wait_for_idle_after_turn(agent, _wait_for_submission(agent, queued_message))
            approved_turn_events = _hook_events_of_turn(_read_hook_log(agent), _agent_session_id(agent), prompt_id)

    assert readings_on_card == (True, AgentLifecycleState.WAITING)
    assert readings_while_tool_runs == (True, False, AgentLifecycleState.RUNNING)
    assert is_tool_running_after_send
    assert "(confirmed by queued-row)" in send_log.getvalue()
    assert approved_turn_events == ["user_prompt_submit", "notification", "stop"]


def _is_waiting_on_task_output(agent: GrokAgent, stub: GrokStubModelServer) -> bool:
    """Whether the model has called the tool that blocks its turn on a background command's output."""
    return any(
        record.chat_reply is not None
        and record.chat_reply.tool_call is not None
        and record.chat_reply.tool_call.tool_name == TASK_OUTPUT_TOOL_NAME
        for record in stub.get_request_records()
    )


def _find_hook_log_line_index(hook_log: str, fragment: str) -> int:
    """The index of the one hook log line containing `fragment`."""
    (line_idx,) = [idx for idx, line in enumerate(hook_log.splitlines()) if fragment in line]
    return line_idx


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
def test_a_message_sent_while_the_turn_waits_on_a_foreground_subagent_queues_and_runs_after_that_turn(
    pinned_grok_binary: Path,
    grok_stub_server: GrokStubModelServer,
    hermetic_stub_grok_config: GrokAgentConfig,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    run_id = get_short_random_string()
    delegate_message = f"{FOREGROUND_SUBAGENT_TRIGGER} delegate in the foreground {run_id}"
    queued_message = f"queued while the foreground subagent runs {run_id}"
    grok_stub_server.set_scenario(GrokStubScenario(is_child_reply_slow=True))

    with _running_grok_agent(temp_mngr_ctx, hermetic_stub_grok_config, tmp_path / "project") as agent:
        agent.send_message(delegate_message)
        delegate_prompt_id = _find_submitted_prompt_id(agent, delegate_message)
        _wait_for_hook_log_containing(agent, " subagent:start")
        with capture_loguru(level="DEBUG") as send_log:
            agent.send_message(queued_message)
        is_subagent_running_after_send = " subagent:end" not in _read_hook_log(agent)
        tails_after_send = _read_submitted_tails(agent)
        queued_prompt_id = _wait_for_submission(agent, queued_message)
        _wait_for_idle_after_turn(agent, queued_prompt_id)
        hook_log = _read_hook_log(agent)
        submitted_tails = _read_submitted_tails(agent)

    session_id = _agent_session_id(agent)
    assert "(confirmed by queued-row)" in send_log.getvalue()
    assert is_subagent_running_after_send
    assert normalized_prompt_tail(queued_message) not in tails_after_send
    assert _hook_events_of_turn(hook_log, session_id, delegate_prompt_id) == [
        "user_prompt_submit",
        "subagent_start",
        "stop",
    ], hook_log
    assert (
        _find_hook_log_line_index(hook_log, " subagent:end")
        < _find_hook_log_line_index(hook_log, f" event=stop session={session_id} prompt={delegate_prompt_id} ")
        < _find_hook_log_line_index(
            hook_log, f" event=user_prompt_submit session={session_id} prompt={queued_prompt_id} "
        )
    ), hook_log
    assert submitted_tails == [normalized_prompt_tail(delegate_message), normalized_prompt_tail(queued_message)]


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
def test_a_message_sent_while_the_turn_waits_on_task_output_queues_and_runs_after_that_turn(
    pinned_grok_binary: Path,
    build_hermetic_grok_agent_environment: Callable[[str], dict[str, str]],
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    run_id = get_short_random_string()
    awaiting_message = f"{AWAITED_TASK_TRIGGER} wait for the background task {run_id}"
    queued_message = f"queued while the turn waits on task output {run_id}"

    with running_grok_stub_model_server(GrokStubServerConfig(background_shell_seconds=PositiveInt(30))) as stub:
        grok_config = _build_hermetic_stub_grok_config(stub, build_hermetic_grok_agent_environment)
        with _running_grok_agent(temp_mngr_ctx, grok_config, tmp_path / "project") as agent:
            agent.send_message(awaiting_message)
            awaiting_prompt_id = _find_submitted_prompt_id(agent, awaiting_message)
            wait_for(
                lambda: _is_waiting_on_task_output(agent, stub),
                timeout=_TURN_TIMEOUT_SECONDS,
                error_message="the turn never started waiting on the background task's output",
            )
            with capture_loguru(level="DEBUG") as send_log:
                agent.send_message(queued_message)
            tails_after_send = _read_submitted_tails(agent)
            is_command_running_after_send = not _is_background_shell_done(agent)
            queued_prompt_id = _wait_for_submission(agent, queued_message)
            is_command_done_at_queued_turn = _is_background_shell_done(agent)
            _wait_for_idle_after_turn(agent, queued_prompt_id)
            hook_log = _read_hook_log(agent)
            user_prompt_tails = [tail for tail in _read_submitted_tails(agent) if tail != AUTO_WAKE_TAIL_MARKER]
        after_wait_reply_count = len(_stub_requests_with_reply_kind(stub, GrokStubReplyKind.AFTER_TOOL))

    session_id = _agent_session_id(agent)
    assert "(confirmed by queued-row)" in send_log.getvalue()
    assert normalized_prompt_tail(queued_message) not in tails_after_send
    assert (is_command_running_after_send, is_command_done_at_queued_turn) == (True, True)
    assert after_wait_reply_count == 1
    assert _hook_events_of_turn(hook_log, session_id, awaiting_prompt_id) == ["user_prompt_submit", "stop"], hook_log
    assert user_prompt_tails == [normalized_prompt_tail(awaiting_message), normalized_prompt_tail(queued_message)]


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
@pytest.mark.parametrize(
    ("is_message_queued", "expected_turn_end"),
    [
        pytest.param(False, (TurnEndKind.INTERRUPTED, "user_interrupt"), id="alone"),
        pytest.param(True, (TurnEndKind.COMPLETED, "end_turn"), id="queued"),
    ],
)
def test_ctrl_c_pressed_through_mngr_cancels_a_turn_waiting_on_task_output_and_the_task_keeps_running(
    is_message_queued: bool,
    expected_turn_end: tuple[TurnEndKind, str],
    pinned_grok_binary: Path,
    build_hermetic_grok_agent_environment: Callable[[str], dict[str, str]],
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    run_id = get_short_random_string()
    awaiting_message = f"{AWAITED_TASK_TRIGGER} wait for the background task {run_id}"
    queued_message = f"queued while the turn waits on task output {run_id}"

    with running_grok_stub_model_server(GrokStubServerConfig(background_shell_seconds=PositiveInt(20))) as stub:
        grok_config = _build_hermetic_stub_grok_config(stub, build_hermetic_grok_agent_environment)
        with _running_grok_agent(temp_mngr_ctx, grok_config, tmp_path / "project") as agent:
            agent.send_message(awaiting_message)
            awaiting_prompt_id = _find_submitted_prompt_id(agent, awaiting_message)
            wait_for(
                lambda: _is_waiting_on_task_output(agent, stub)
                and not has_cancel_hint(capture_tmux_pane_contents(agent.tmux_target)),
                timeout=_TURN_TIMEOUT_SECONDS,
                error_message="grok never showed the turn waiting on the background task's output without Ctrl+c:cancel",
            )
            if is_message_queued:
                agent.send_message(queued_message)
            agent.press_key_chord("C-c")
            session_id = _agent_session_id(agent)
            _wait_for_hook_log_containing(
                agent, f"event=stop_cancelled session={session_id} prompt={awaiting_prompt_id} "
            )
            last_prompt_id = _wait_for_submission(agent, queued_message) if is_message_queued else awaiting_prompt_id
            is_command_running_after_the_cancel = not _is_background_shell_done(agent)
            _wait_for_idle_after_turn(agent, last_prompt_id)
            wait_for(
                lambda: is_idle_and_empty(capture_tmux_pane_contents(agent.tmux_target)),
                timeout=_TURN_TIMEOUT_SECONDS,
                error_message="grok did not return to an idle, empty composer after the Ctrl+C",
            )
            published_turn_end = agent.probe_lifecycle().turn_end
            wait_for(
                lambda: _is_background_shell_done(agent),
                timeout=_TURN_TIMEOUT_SECONDS,
                error_message="the background command never finished after the Ctrl+C",
            )
            hook_log = _read_hook_log(agent)

    failure_context = f"pinned grok {read_pinned_grok_version()}. Hook log:\n{hook_log}"
    assert _hook_events_of_turn(hook_log, session_id, awaiting_prompt_id) == [
        "user_prompt_submit",
        "stop_cancelled",
    ], failure_context
    assert is_command_running_after_the_cancel
    assert published_turn_end is not None and (published_turn_end.kind, published_turn_end.native_type) == (
        expected_turn_end
    ), failure_context
    if is_message_queued:
        assert _hook_events_of_turn(hook_log, session_id, last_prompt_id) == ["user_prompt_submit", "stop"], (
            failure_context
        )


def _read_terminal_statuses(agent: GrokAgent, task_id: str) -> list[str]:
    """The `status` in the front matter of each terminal file grok keeps for the task, e.g. `running`."""
    plugin_dir = _state_dir(agent) / GROK_PLUGIN_STATE_RELATIVE_PATH
    statuses = []
    for terminal_path in sorted(plugin_dir.glob(TERMINAL_FILE_GLOB_FORMAT.format(task_id=task_id))):
        lines = terminal_path.read_text().split("\n")
        assert lines[0] == "---", f"{terminal_path} opens with no front matter: {lines[:3]}"
        front_matter = lines[1 : lines.index("---", 1)]
        statuses.extend(
            value.strip() for key, _, value in (line.partition(":") for line in front_matter) if key == "status"
        )
    return statuses


def _read_background_shell_end_time(agent: GrokAgent) -> datetime:
    """When the stub's background command wrote its done file, its last act."""
    return datetime.fromtimestamp((agent.work_dir / BACKGROUND_SHELL_DONE_FILENAME).stat().st_mtime, timezone.utc)


def _has_activity_event_since(agent: GrokAgent, since: datetime) -> bool:
    """Whether the host's `mngr/activity` stream, which `mngr observe` follows, has an event stamped since `since`."""
    records = read_complete_jsonl_records(get_activity_events_path(agent.host.host_dir))
    return any(datetime.fromisoformat(record["timestamp"]) >= since for record in records)


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
def test_a_command_a_ctrl_c_leaves_running_holds_the_agent_running_background_until_grok_reports_it_ended(
    pinned_grok_binary: Path,
    build_hermetic_grok_agent_environment: Callable[[str], dict[str, str]],
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    awaiting_message = f"{AWAITED_TASK_TRIGGER} wait for the background task {get_short_random_string()}"

    with running_grok_stub_model_server(GrokStubServerConfig(background_shell_seconds=PositiveInt(15))) as stub:
        grok_config = _build_hermetic_stub_grok_config(stub, build_hermetic_grok_agent_environment)
        with _running_grok_agent(temp_mngr_ctx, grok_config, tmp_path / "project") as agent:
            agent.send_message(awaiting_message)
            awaiting_prompt_id = _find_submitted_prompt_id(agent, awaiting_message)
            wait_for(
                lambda: _is_waiting_on_task_output(agent, stub),
                timeout=_TURN_TIMEOUT_SECONDS,
                error_message="the turn never waited on the background command's output",
            )
            agent.press_key_chord("C-c")
            _wait_for_idle_after_turn(agent, awaiting_prompt_id)
            probe_after_the_cancel = agent.probe_lifecycle()
            is_command_running_after_the_cancel = not _is_background_shell_done(agent)
            task_ids = [
                task.name.removeprefix(BACKGROUND_TASK_NAME_PREFIX) for task in probe_after_the_cancel.background_tasks
            ]
            statuses_while_it_runs = [_read_terminal_statuses(agent, task_id) for task_id in task_ids]
            wait_for(
                lambda: _is_background_shell_done(agent),
                timeout=_TURN_TIMEOUT_SECONDS,
                error_message="the background command never finished after the Ctrl+C",
            )
            command_ended_at = _read_background_shell_end_time(agent)
            wait_for(
                lambda: _has_activity_event_since(agent, command_ended_at),
                timeout=_COMMAND_END_TO_ACTIVITY_EVENT_TIMEOUT_SECONDS,
                error_message="no mngr/activity event followed the background command's end",
            )
            probe_after_the_command = agent.probe_lifecycle()
            statuses_after_it_ended = [_read_terminal_statuses(agent, task_id) for task_id in task_ids]
            hook_log = _read_hook_log(agent)

    failure_context = f"pinned grok {read_pinned_grok_version()}. Hook log:\n{hook_log}"
    assert is_command_running_after_the_cancel
    assert (
        probe_after_the_cancel.state,
        [(task.kind, task.native_type) for task in probe_after_the_cancel.background_tasks],
    ) == (AgentLifecycleState.RUNNING_BACKGROUND, [(BackgroundTaskKind.SHELL, "bash")]), failure_context
    assert task_ids[0].isdecimal(), failure_context
    assert (statuses_while_it_runs, statuses_after_it_ended) == ([["running"]], [["succeeded"]]), failure_context
    assert " event=notification " in hook_log and " background_tasks-ended=1" in hook_log, failure_context
    assert (
        probe_after_the_command.state,
        probe_after_the_command.background_tasks,
        None
        if probe_after_the_command.turn_end is None
        else (probe_after_the_command.turn_end.kind, probe_after_the_command.turn_end.native_type),
    ) == (AgentLifecycleState.WAITING, (), (TurnEndKind.INTERRUPTED, "user_interrupt")), failure_context


def _is_reply_after_the_background_command_streaming(agent: GrokAgent, stub: GrokStubModelServer) -> bool:
    return len(_stub_requests_with_reply_kind(stub, GrokStubReplyKind.SLOW)) > 0


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
@pytest.mark.parametrize(
    ("cut_turn_trigger", "is_ready_to_send_now"),
    [
        pytest.param(
            f"{BACKGROUND_SHELL_TRIGGER} {SLOW_REPLY_TRIGGER}",
            _is_reply_after_the_background_command_streaming,
            id="streaming_reply",
        ),
        pytest.param(AWAITED_TASK_TRIGGER, _is_waiting_on_task_output, id="task_output_wait"),
    ],
)
def test_enter_pressed_through_mngr_sends_a_queued_message_now_and_the_agent_s_state_follows_it(
    cut_turn_trigger: str,
    is_ready_to_send_now: Callable[[GrokAgent, GrokStubModelServer], bool],
    pinned_grok_binary: Path,
    build_hermetic_grok_agent_environment: Callable[[str], dict[str, str]],
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    run_id = get_short_random_string()
    cut_message = f"{cut_turn_trigger} start the background command {run_id}"
    queued_message = f"{SLOW_REPLY_TRIGGER} queued then sent now {run_id}"

    with running_grok_stub_model_server(GrokStubServerConfig(background_shell_seconds=PositiveInt(33))) as stub:
        grok_config = _build_hermetic_stub_grok_config(stub, build_hermetic_grok_agent_environment)
        with _running_grok_agent(temp_mngr_ctx, grok_config, tmp_path / "project") as agent:
            agent.send_message(cut_message)
            cut_prompt_id = _find_submitted_prompt_id(agent, cut_message)
            wait_for(
                lambda: is_ready_to_send_now(agent, stub),
                timeout=_TURN_TIMEOUT_SECONDS,
                error_message="the turn never got past starting its background command",
            )
            with capture_loguru(level="DEBUG") as send_log:
                agent.send_message(queued_message)
            agent.press_key_chord("Enter")
            queued_prompt_id = _wait_for_submission(agent, queued_message)
            _wait_for_recorded_turn(agent, queued_prompt_id)
            probe_on_queued_turn = agent.probe_lifecycle()
            recorded_prompt_id_on_queued_turn = _read_recorded_root_prompt_id(agent)
            _wait_for_idle_after_turn(agent, queued_prompt_id)
            probe_after_queued_turn = agent.probe_lifecycle()
            is_command_running_after_queued_turn = not _is_background_shell_done(agent)
            wake_prompt_id = _wait_for_ended_wake_turn(agent)
            is_command_done_after_wake_turn = _is_background_shell_done(agent)
            probe_after_wake_turn = agent.probe_lifecycle()
            submitted_tails = _read_submitted_tails(agent)
            hook_log = _read_hook_log(agent)

    session_id = _agent_session_id(agent)
    failure_context = f"pinned grok {read_pinned_grok_version()}. Hook log:\n{hook_log}"
    assert "(confirmed by queued-row)" in send_log.getvalue()
    assert _hook_events_of_turn(hook_log, session_id, cut_prompt_id) == ["user_prompt_submit"], (
        f"grok reports no end for the turn a send-now cuts; {failure_context}"
    )
    assert _hook_events_of_turn(hook_log, session_id, queued_prompt_id) == ["user_prompt_submit", "stop"], (
        failure_context
    )
    assert _hook_events_of_turn(hook_log, session_id, wake_prompt_id) == ["stop"], failure_context
    assert submitted_tails == [
        normalized_prompt_tail(cut_message),
        normalized_prompt_tail(queued_message),
        AUTO_WAKE_TAIL_MARKER,
    ]
    assert f" turn-ended={cut_prompt_id}" in hook_log, failure_context
    assert (probe_on_queued_turn.state, probe_on_queued_turn.turn_end, recorded_prompt_id_on_queued_turn) == (
        AgentLifecycleState.RUNNING,
        None,
        queued_prompt_id,
    ), f"grok_hook.py's _sync_run_marker starts the queued message's turn at the cut turn's end; {failure_context}"
    assert (is_command_running_after_queued_turn, is_command_done_after_wake_turn) == (True, True)
    (shell_task,) = probe_after_queued_turn.background_tasks
    assert (
        probe_after_queued_turn.state,
        shell_task.kind,
        shell_task.native_type,
        None
        if probe_after_queued_turn.turn_end is None
        else (probe_after_queued_turn.turn_end.kind, probe_after_queued_turn.turn_end.native_type),
    ) == (
        AgentLifecycleState.RUNNING_BACKGROUND,
        BackgroundTaskKind.SHELL,
        "shell",
        (TurnEndKind.COMPLETED, "end_turn"),
    ), f"grok_hook.py's _handle_stop records the queued turn's backgroundTasks; {failure_context}"
    assert (probe_after_wake_turn.state, probe_after_wake_turn.background_tasks) == (AgentLifecycleState.WAITING, ())


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
def test_a_compact_sent_mid_turn_queues_and_runs_after_the_turn_under_its_own_run_marker(
    pinned_grok_binary: Path,
    grok_stub_server: GrokStubModelServer,
    hermetic_stub_grok_config: GrokAgentConfig,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    busy_message = f"{SLOW_REPLY_TRIGGER} keep busy {get_short_random_string()}"

    with _running_grok_agent(temp_mngr_ctx, hermetic_stub_grok_config, tmp_path / "project") as agent:
        agent.send_message(busy_message)
        busy_prompt_id = _find_submitted_prompt_id(agent, busy_message)
        _wait_for_recorded_turn(agent, busy_prompt_id)
        with capture_loguru(level="DEBUG") as send_log:
            agent.send_message("/compact")
        is_active_after_send = _is_active(agent)
        compaction_prompt_id = _wait_for_ended_wake_turn(agent)
        hook_log = _read_hook_log(agent)
        state_after_compaction = agent.get_lifecycle_state()
        after_message = f"after the compaction {get_short_random_string()}"
        _send_and_wait_for_turn(agent, after_message)
        transcript_events = _read_transcript_events(agent)
        common_records = read_common_transcript_records(_state_dir(agent))

    session_id = _agent_session_id(agent)
    failure_context = f"pinned grok {read_pinned_grok_version()}. Hook log:\n{hook_log}"
    assert "(confirmed by queued-row)" in send_log.getvalue()
    assert is_active_after_send
    assert _hook_events_of_turn(hook_log, session_id, busy_prompt_id) == ["user_prompt_submit", "stop"], (
        failure_context
    )
    assert _hook_events_of_turn(hook_log, session_id, compaction_prompt_id) == [
        "pre_compact",
        "post_compact",
    ], failure_context
    assert _find_hook_log_line_index(hook_log, f" turn-ended={busy_prompt_id}") <= _find_hook_log_line_index(
        hook_log, f" turn-started={compaction_prompt_id}"
    ), failure_context
    assert state_after_compaction == AgentLifecycleState.WAITING
    assert len(_stub_requests_with_reply_kind(grok_stub_server, GrokStubReplyKind.COMPACTION)) == 1
    assert [
        (event["phase"], event["source"], event["prompt_id"])
        for event in transcript_events
        if event["type"] == "compaction"
    ] == [("pre", "manual", compaction_prompt_id), ("post", "manual", compaction_prompt_id)], failure_context
    steps = [(record["source"], record["message"]) for record in common_records[1:]]
    compaction_step_index = steps.index(("system", "Context compaction performed"))
    assert steps[compaction_step_index - 2][1] == busy_message, steps
    assert steps[compaction_step_index + 1 : compaction_step_index + 3] == [
        ("system", busy_message),
        ("user", after_message),
    ], steps
    assert common_records[compaction_step_index + 1]["extra"]["trigger"] == "manual"


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
def test_a_model_switch_sent_mid_turn_takes_effect_within_the_turn_and_is_confirmed_by_model_state(
    pinned_grok_binary: Path,
    build_hermetic_grok_agent_environment: Callable[[str], dict[str, str]],
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    message = f"{SLOW_TOOL_TRIGGER} run the slow tool {get_short_random_string()}"
    agent_id = AgentId.generate()
    probe_hooks, probe_log_path = _upload_payload_probe_hooks(tmp_path, temp_mngr_ctx, agent_id, ("PreToolUse",))

    with running_grok_stub_model_server(GrokStubServerConfig(slow_tool_seconds=PositiveInt(25))) as stub:
        grok_config = _build_two_model_stub_config(stub, build_hermetic_grok_agent_environment)
        with _running_grok_agent(
            temp_mngr_ctx, grok_config, tmp_path / "project", agent_id=agent_id, upload_files=(probe_hooks,)
        ) as agent:
            agent.send_message(message)
            prompt_id = _find_submitted_prompt_id(agent, message)
            _wait_for_tool_start(probe_log_path)
            with capture_loguru(level="DEBUG") as send_log:
                agent.send_message(f"/model {_SECOND_STUB_MODEL_ALIAS}")
            is_tool_running_after_send = not _is_tool_resolved(agent)
            _wait_for_idle_after_turn(agent, prompt_id)
            turn_events = _hook_events_of_turn(_read_hook_log(agent), _agent_session_id(agent), prompt_id)
            message_events = read_complete_jsonl_records(_state_dir(agent) / _MESSAGE_EVENTS_RELATIVE_PATH)
            submitted_tails = _read_submitted_tails(agent)
        turn_reply_models = [
            (record.chat_reply.kind, record.chat_reply.model)
            for record in stub.get_request_records()
            if record.chat_reply is not None
            and record.chat_reply.kind in (GrokStubReplyKind.TOOL_CALL, GrokStubReplyKind.AFTER_TOOL)
        ]

    assert is_tool_running_after_send
    assert turn_reply_models == [
        (GrokStubReplyKind.TOOL_CALL, _read_default_model_id(grok_config)),
        (GrokStubReplyKind.AFTER_TOOL, _SECOND_STUB_MODEL_ID),
    ]
    assert turn_events == ["user_prompt_submit", "stop"]
    assert submitted_tails == [normalized_prompt_tail(message)]
    assert "(confirmed by model-state)" in send_log.getvalue()
    assert message_events == []
