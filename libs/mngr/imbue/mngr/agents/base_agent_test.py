"""Tests for BaseAgent lifecycle state detection and data methods."""

import fcntl
import json
import shlex
import subprocess
import sys
import threading
import time
from datetime import datetime
from datetime import timezone
from pathlib import Path
from typing import Any
from typing import ClassVar
from typing import Final
from uuid import uuid4

import psutil
import pytest

from imbue.mngr.agents.base_agent import BaseAgent
from imbue.mngr.agents.base_agent import SEND_COMMAND_TIMEOUT_SECONDS
from imbue.mngr.agents.base_agent import SendKeysAgent
from imbue.mngr.agents.base_agent import build_stderr_tee_redirect
from imbue.mngr.agents.base_agent import quote_agent_args
from imbue.mngr.agents.mock_host_test import HangingTmuxHost
from imbue.mngr.agents.mock_host_test import is_send_preflight_command
from imbue.mngr.cli.testing import create_test_agent
from imbue.mngr.config.data_types import AgentTypeConfig
from imbue.mngr.config.data_types import MngrConfig
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.errors import MessageLockTimeoutError
from imbue.mngr.errors import SendMessageError
from imbue.mngr.errors import UserInputError
from imbue.mngr.hosts.background_tasks import BACKGROUND_TASK_DIR_NAME
from imbue.mngr.hosts.background_tasks import build_lifecycle_probe_read_command
from imbue.mngr.hosts.background_tasks import parse_lifecycle_probe_reading
from imbue.mngr.hosts.common import PROCESS_TABLE_SNAPSHOT_COMMAND
from imbue.mngr.hosts.common import TMUX_PANES_SNAPSHOT_COMMAND
from imbue.mngr.hosts.common import get_agent_state_dir_path
from imbue.mngr.hosts.common import parse_tmux_pane_listings
from imbue.mngr.hosts.tmux import TmuxSessionTarget
from imbue.mngr.hosts.tmux import TmuxWindowTarget
from imbue.mngr.hosts.tmux import capture_tmux_pane_content
from imbue.mngr.interfaces.data_types import CommandResult
from imbue.mngr.interfaces.data_types import HostLifecycleSnapshot
from imbue.mngr.primitives import ActivitySource
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import AgentLifecycleState
from imbue.mngr.primitives import AgentName
from imbue.mngr.primitives import AgentTypeName
from imbue.mngr.primitives import BackgroundTask
from imbue.mngr.primitives import CommandString
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import InvalidName
from imbue.mngr.primitives import LifecycleProbeResult
from imbue.mngr.primitives import SESSION_TITLE_MAX_LENGTH
from imbue.mngr.providers.local.instance import LocalProviderInstance
from imbue.mngr.utils.polling import wait_for
from imbue.mngr.utils.testing import cleanup_tmux_session
from imbue.mngr.utils.testing import file_lock_held_by_another_process
from imbue.mngr.utils.testing import make_local_host_of_class
from imbue.mngr.utils.testing import poll_until_file_contains

# What a terminal wraps a paste in, so the program reading the pty can tell a paste from typing.
PASTE_START_MARKER: Final[bytes] = b"\x1b[200~"
PASTE_END_MARKER: Final[bytes] = b"\x1b[201~"
# How much of a paste a pty hands over in one read; a longer message spans several of them.
PTY_READ_CHUNK_BYTES: Final[int] = 4096

# A pane program that asks for bracketed paste and records every byte it is handed, up to the
# end of the first paste. Run with the path it writes what it received to.
BRACKETED_PASTE_READER_SCRIPT: Final[Path] = Path(__file__).with_name("_bracketed_paste_reader_script.py")


@pytest.fixture
def test_agent(
    local_provider: LocalProviderInstance,
    temp_work_dir: Path,
) -> BaseAgent:
    # SendKeysAgent (a BaseAgent subclass) so the send-keys methods are present for the
    # message-sending tests; all base-behavior tests are unaffected (it adds only send_message).
    return create_test_agent(
        local_provider,
        temp_work_dir,
        agent_config=None,
        agent_type=None,
        extra_data=None,
        agent_class=SendKeysAgent,
    )


@pytest.mark.tmux
def test_lifecycle_state_stopped_when_no_tmux_session(
    test_agent: BaseAgent,
) -> None:
    """Test that agent is STOPPED when there is no tmux session."""
    state = test_agent.get_lifecycle_state()
    assert state == AgentLifecycleState.STOPPED


def _create_running_agent(
    local_provider: LocalProviderInstance,
    temp_work_dir: Path,
    # unique sleep duration to avoid collisions with other tests
    sleep_duration: int,
) -> tuple[BaseAgent, str]:
    """Create an agent with a running tmux session and active file.

    Returns the agent and its tmux session name. Caller must clean up
    the session (e.g. with cleanup_tmux_session).
    """
    test_agent = create_test_agent(
        local_provider,
        temp_work_dir,
        agent_config=None,
        agent_type=None,
        extra_data=None,
        agent_class=BaseAgent,
    )
    session_name = f"{test_agent.mngr_ctx.config.prefix}{test_agent.name}"
    window_name = test_agent.mngr_ctx.config.tmux.primary_window_name

    # Create a tmux session and run the expected command. The primary window is
    # named to match production (and thus the agent's tmux_target), which targets
    # the window by name rather than the literal :0 index.
    test_agent.host.execute_idempotent_command(
        f"tmux new-session -d -s '{session_name}' -n '{window_name}' 'sleep {sleep_duration}'",
        timeout_seconds=5.0,
    )

    # Create the active file in the agent's state directory (signals RUNNING)
    agent_dir = local_provider.host_dir / "agents" / str(test_agent.id)
    active_file = agent_dir / "active"
    active_file.write_text("")

    return test_agent, session_name


@pytest.mark.tmux
def test_lifecycle_state_running_when_expected_process_exists(
    local_provider: LocalProviderInstance,
    temp_work_dir: Path,
) -> None:
    """Test that agent is RUNNING when tmux session exists with expected process and active file."""
    test_agent, session_name = _create_running_agent(local_provider, temp_work_dir, 847291)

    try:
        wait_for(
            lambda: test_agent.get_lifecycle_state() == AgentLifecycleState.RUNNING,
            error_message="Expected agent lifecycle state to be RUNNING",
        )
    finally:
        cleanup_tmux_session(session_name)


@pytest.mark.tmux
def test_probe_lifecycle_returns_live_process_pid(
    local_provider: LocalProviderInstance,
    temp_work_dir: Path,
) -> None:
    """A running agent yields RUNNING plus the live PID of its expected process, from one real probe."""
    test_agent, session_name = _create_running_agent(local_provider, temp_work_dir, 847293)

    try:
        wait_for(
            lambda: test_agent.probe_lifecycle().pid is not None,
            error_message="Expected the agent's main process PID to be discovered",
        )
        probe = test_agent.probe_lifecycle()
        assert probe.state == AgentLifecycleState.RUNNING
        assert probe.pid is not None
        # The PID is a live process whose name matches the expected process (sleep).
        process = psutil.Process(probe.pid)
        assert process.is_running()
        assert process.name() == test_agent.get_expected_process_name()
    finally:
        cleanup_tmux_session(session_name)


@pytest.mark.tmux
def test_is_running_true_when_tmux_session_running(
    local_provider: LocalProviderInstance,
    temp_work_dir: Path,
) -> None:
    """Test that is_running returns True when tmux session exists with expected process and active file."""
    test_agent, session_name = _create_running_agent(local_provider, temp_work_dir, 847293)

    try:
        wait_for(
            lambda: test_agent.is_running(),
            error_message="Expected is_running() to return True for running agent",
        )
    finally:
        cleanup_tmux_session(session_name)


@pytest.mark.tmux
def test_lifecycle_state_running_unknown_agent_type_when_different_process_exists(
    local_provider: LocalProviderInstance,
    temp_work_dir: Path,
) -> None:
    """Test that agent is RUNNING_UNKNOWN_AGENT_TYPE when tmux session exists with
    a different process and the agent type is not registered."""
    # Use a name that is deliberately NOT in the test-placeholder agent-type
    # registration, and pass is_type_registered=False so the create_test_agent
    # helper does not register it on the fly. That way check_agent_type_known
    # returns False and the lifecycle logic reports RUNNING_UNKNOWN_AGENT_TYPE
    # rather than REPLACED.
    unregistered_agent = create_test_agent(
        local_provider,
        temp_work_dir,
        agent_config=None,
        agent_type=AgentTypeName("lifecycle-unregistered-type"),
        extra_data=None,
        agent_class=BaseAgent,
        is_type_registered=False,
    )
    session_name = f"{unregistered_agent.mngr_ctx.config.prefix}{unregistered_agent.name}"
    window_name = unregistered_agent.mngr_ctx.config.tmux.primary_window_name

    # Create a tmux session with a different command (cat waits for input indefinitely).
    # The window is named to match the agent's tmux_target (which targets by name).
    unregistered_agent.host.execute_idempotent_command(
        f"tmux new-session -d -s '{session_name}' -n '{window_name}' 'cat'",
        timeout_seconds=5.0,
    )

    try:
        # There's a race condition where tmux spawns a shell first, then execs the command.
        # During that brief window, pane_current_command shows the shell, giving DONE.
        wait_for(
            lambda: unregistered_agent.get_lifecycle_state() == AgentLifecycleState.RUNNING_UNKNOWN_AGENT_TYPE,
            error_message="Expected agent lifecycle state to be RUNNING_UNKNOWN_AGENT_TYPE",
        )
    finally:
        # Clean up tmux session and all its processes
        cleanup_tmux_session(session_name)


@pytest.mark.tmux
def test_lifecycle_state_done_when_no_process_in_pane(
    test_agent: BaseAgent,
) -> None:
    """Test that agent is DONE when tmux session exists but no process is running."""
    session_name = f"{test_agent.mngr_ctx.config.prefix}{test_agent.name}"
    window_name = test_agent.mngr_ctx.config.tmux.primary_window_name

    # Create a tmux session with the primary window named to match the agent's
    # tmux_target (which targets by name). The session's shell has no child
    # process, so the agent reports DONE.
    test_agent.host.execute_idempotent_command(
        f"tmux new-session -d -s '{session_name}' -n '{window_name}'",
        timeout_seconds=5.0,
    )

    # The tmux session now has a shell with no child processes (DONE state)
    try:
        # Poll for up to 5 seconds for the state to become DONE
        # There's a race condition where tmux may have brief child processes during init
        wait_for(
            lambda: test_agent.get_lifecycle_state() == AgentLifecycleState.DONE,
            error_message="Expected agent lifecycle state to be DONE",
        )
    finally:
        # Clean up tmux session and all its processes
        cleanup_tmux_session(session_name)


@pytest.mark.tmux
def test_lifecycle_state_waiting_when_no_active_file(
    test_agent: BaseAgent,
) -> None:
    """Test that agent is WAITING when tmux session exists with expected process but no active file."""
    session_name = f"{test_agent.mngr_ctx.config.prefix}{test_agent.name}"
    window_name = test_agent.mngr_ctx.config.tmux.primary_window_name

    # Create a tmux session and run the expected command. The primary window is
    # named to match the agent's tmux_target (which targets by name).
    test_agent.host.execute_idempotent_command(
        f"tmux new-session -d -s '{session_name}' -n '{window_name}' 'sleep 1000'",
        timeout_seconds=5.0,
    )

    # No active file is created, so agent should be WAITING

    try:
        # Poll for up to 5 seconds for the state to become WAITING
        wait_for(
            lambda: test_agent.get_lifecycle_state() == AgentLifecycleState.WAITING,
            error_message="Expected agent lifecycle state to be WAITING",
        )
    finally:
        # Clean up tmux session and all its processes
        cleanup_tmux_session(session_name)


@pytest.mark.tmux
def test_lifecycle_state_running_background_while_a_record_exists_whatever_it_says(
    test_agent: BaseAgent,
    local_provider: LocalProviderInstance,
) -> None:
    session_name = f"{test_agent.mngr_ctx.config.prefix}{test_agent.name}"
    window_name = test_agent.mngr_ctx.config.tmux.primary_window_name
    test_agent.host.execute_idempotent_command(
        f"tmux new-session -d -s '{session_name}' -n '{window_name}' 'sleep 1000'",
        timeout_seconds=5.0,
    )
    record_dir = local_provider.host_dir / "agents" / str(test_agent.id) / BACKGROUND_TASK_DIR_NAME

    try:
        wait_for(
            lambda: test_agent.get_lifecycle_state() == AgentLifecycleState.WAITING,
            error_message="Expected agent lifecycle state to be WAITING",
        )

        record_dir.mkdir(parents=True)
        (record_dir / "task-no-fields").write_text("")
        (record_dir / "task-unknown-field").write_text("pid:4821\n")
        probe_with_records = test_agent.probe_lifecycle()

        for record in record_dir.iterdir():
            record.unlink()
        probe_without_records = test_agent.probe_lifecycle()
    finally:
        cleanup_tmux_session(session_name)

    assert (probe_with_records.state, probe_with_records.background_tasks) == (
        AgentLifecycleState.RUNNING_BACKGROUND,
        (BackgroundTask(name="task-no-fields"), BackgroundTask(name="task-unknown-field")),
    )
    assert (probe_without_records.state, probe_without_records.background_tasks) == (AgentLifecycleState.WAITING, ())


@pytest.mark.tmux
def test_lifecycle_state_waiting_with_no_background_tasks_when_the_only_record_is_under_leases(
    test_agent: BaseAgent,
    local_provider: LocalProviderInstance,
) -> None:
    session_name = f"{test_agent.mngr_ctx.config.prefix}{test_agent.name}"
    window_name = test_agent.mngr_ctx.config.tmux.primary_window_name
    test_agent.host.execute_idempotent_command(
        f"tmux new-session -d -s '{session_name}' -n '{window_name}' 'sleep 1000'",
        timeout_seconds=5.0,
    )
    unread_dir = local_provider.host_dir / "agents" / str(test_agent.id) / "leases"

    try:
        wait_for(
            lambda: test_agent.get_lifecycle_state() == AgentLifecycleState.WAITING,
            error_message="Expected agent lifecycle state to be WAITING",
        )

        unread_dir.mkdir(parents=True)
        (unread_dir / "task-abc").write_text("seen:1767355200 kind:SHELL native_type:shell\n")
        probe = test_agent.probe_lifecycle()
    finally:
        cleanup_tmux_session(session_name)

    assert (probe.state, probe.background_tasks) == (AgentLifecycleState.WAITING, ())


@pytest.mark.tmux
def test_lifecycle_state_running_when_active_file_created(
    test_agent: BaseAgent,
    local_provider: LocalProviderInstance,
) -> None:
    """Test that agent transitions from WAITING to RUNNING when active file is created."""
    session_name = f"{test_agent.mngr_ctx.config.prefix}{test_agent.name}"
    window_name = test_agent.mngr_ctx.config.tmux.primary_window_name

    # Create a tmux session and run the expected command. The primary window is
    # named to match the agent's tmux_target (which targets by name).
    test_agent.host.execute_idempotent_command(
        f"tmux new-session -d -s '{session_name}' -n '{window_name}' 'sleep 1000'",
        timeout_seconds=5.0,
    )

    agent_dir = local_provider.host_dir / "agents" / str(test_agent.id)

    try:
        # First verify it's in WAITING state (no active file)
        wait_for(
            lambda: test_agent.get_lifecycle_state() == AgentLifecycleState.WAITING,
            error_message="Expected agent lifecycle state to be WAITING",
        )

        # Create the active file
        active_file = agent_dir / "active"
        active_file.write_text("")

        # Now verify it's in RUNNING state
        wait_for(
            lambda: test_agent.get_lifecycle_state() == AgentLifecycleState.RUNNING,
            error_message="Expected agent lifecycle state to be RUNNING after creating active file",
        )
    finally:
        # Clean up tmux session and all its processes
        cleanup_tmux_session(session_name)


def test_get_initial_message_returns_none_when_not_set(
    test_agent: BaseAgent,
) -> None:
    """Test that get_initial_message returns None when not set in data.json."""
    assert test_agent.get_initial_message() is None


def test_get_initial_message_returns_message_when_set(
    test_agent: BaseAgent,
    local_provider: LocalProviderInstance,
) -> None:
    """Test that get_initial_message returns the message when set in data.json."""
    agent_dir = local_provider.host_dir / "agents" / str(test_agent.id)
    data_path = agent_dir / "data.json"

    # Update data.json with initial_message
    data = json.loads(data_path.read_text())
    data["initial_message"] = "Hello from test"
    data_path.write_text(json.dumps(data, indent=2))

    assert test_agent.get_initial_message() == "Hello from test"


def test_get_resume_message_returns_none_when_not_set(
    test_agent: BaseAgent,
) -> None:
    """Test that get_resume_message returns None when not set in data.json."""
    assert test_agent.get_resume_message() is None


def test_get_resume_message_returns_message_when_set(
    test_agent: BaseAgent,
    local_provider: LocalProviderInstance,
) -> None:
    """Test that get_resume_message returns the message when set in data.json."""
    agent_dir = local_provider.host_dir / "agents" / str(test_agent.id)
    data_path = agent_dir / "data.json"

    # Update data.json with resume_message
    data = json.loads(data_path.read_text())
    data["resume_message"] = "Welcome back!"
    data_path.write_text(json.dumps(data, indent=2))

    assert test_agent.get_resume_message() == "Welcome back!"


def test_get_ready_timeout_seconds_returns_default_when_not_set(
    test_agent: BaseAgent,
) -> None:
    """get_ready_timeout_seconds falls back to MngrConfig.agent_ready_timeout when data.json omits it."""
    assert test_agent.get_ready_timeout_seconds() == MngrConfig.model_fields["agent_ready_timeout"].default


def test_get_ready_timeout_seconds_returns_value_when_set(
    test_agent: BaseAgent,
    local_provider: LocalProviderInstance,
) -> None:
    """Test that get_ready_timeout_seconds returns the value when set in data.json."""
    agent_dir = local_provider.host_dir / "agents" / str(test_agent.id)
    data_path = agent_dir / "data.json"

    # Update data.json with ready_timeout_seconds
    data = json.loads(data_path.read_text())
    data["ready_timeout_seconds"] = 2.5
    data_path.write_text(json.dumps(data, indent=2))

    assert test_agent.get_ready_timeout_seconds() == 2.5


def test_get_expected_process_name_uses_command_basename(
    test_agent: BaseAgent,
) -> None:
    """Test that get_expected_process_name returns the command basename."""
    # Default command is "sleep 1000" based on create_test_agent
    assert test_agent.get_expected_process_name() == "sleep"


def test_tmux_target_uses_exact_match_named_primary_window(
    test_agent: BaseAgent,
) -> None:
    """tmux_target should return a TmuxWindowTarget pinned to the named primary window.

    The window pin protects against additional windows (watchers, ttyd) routing
    target resolution to the wrong pane. Targeting by name (``tmux.primary_window_name``,
    default ``agent``) instead of ``:0`` keeps this correct regardless of the user's
    tmux ``base-index``. When rendered via as_shell_arg(), the leading ``=`` forces
    exact session-name matching; without it, tmux silently falls back to prefix
    matching and a query for ``mngr-foo`` would match a live session called
    ``mngr-foo-bar`` once ``mngr-foo`` is gone.
    """
    window_name = test_agent.mngr_ctx.config.tmux.primary_window_name
    assert window_name == "agent"
    target = test_agent.tmux_target
    assert isinstance(target, TmuxWindowTarget)
    assert target.session_name == test_agent.session_name
    assert target.window == window_name
    assert target.as_shell_arg() == f"={test_agent.session_name}:agent"


@pytest.mark.tmux
def test_capture_pane_content_targets_requested_window(
    test_agent: BaseAgent,
) -> None:
    """capture_pane_content(window=...) should read the requested window, not window 0.

    The agent runs in window 0, but sessions can hold extra windows (watchers,
    ttyd, manually-opened terminals). Passing an explicit window must capture that
    window's pane rather than the agent's primary one.
    """
    session_name = test_agent.session_name
    window_name = test_agent.mngr_ctx.config.tmux.primary_window_name
    window_zero_marker = "WINDOW_ZERO_MARKER"
    window_one_marker = "WINDOW_ONE_MARKER"

    # Name the primary window so the default capture (which targets it by name) finds it.
    test_agent.host.execute_idempotent_command(
        f"tmux new-session -d -s '{session_name}' -n '{window_name}' -x 200 -y 24 'echo {window_zero_marker}; sleep 493827'",
        timeout_seconds=5.0,
    )
    try:
        session_target = TmuxSessionTarget(session_name=session_name)
        test_agent.host.execute_idempotent_command(
            f"tmux new-window -t {session_target.as_shell_arg()} -d 'echo {window_one_marker}; sleep 493827'",
            timeout_seconds=5.0,
        )

        def _default_capture_shows_window_zero() -> bool:
            content = test_agent.capture_pane_content() or ""
            return window_zero_marker in content

        wait_for(
            _default_capture_shows_window_zero,
            error_message=f"Expected default capture to contain {window_zero_marker!r}",
        )

        def _window_one_capture_shows_window_one() -> bool:
            content = test_agent.capture_pane_content(window=1) or ""
            return window_one_marker in content

        wait_for(
            _window_one_capture_shows_window_one,
            error_message=f"Expected window-1 capture to contain {window_one_marker!r}",
        )

        # Cross-check: window 1's content is distinct from the default (window 0) content.
        assert window_zero_marker not in (test_agent.capture_pane_content(window=1) or "")
        assert window_one_marker not in (test_agent.capture_pane_content() or "")
    finally:
        cleanup_tmux_session(session_name)


@pytest.mark.tmux
def test_send_tmux_literal_keys_short_message_with_leading_dash(
    test_agent: BaseAgent,
) -> None:
    """A message starting with `-` must round-trip through `tmux send-keys -l` to the pane.

    This is a regression test: without the `--` end-of-options separator, tmux's
    argv parser treats the leading dash as a flag and errors with
    `invalid flag --`, so the message never reaches the pane.
    """
    # The fixture builds a SendKeysAgent; narrow so the send-keys method is in view.
    assert isinstance(test_agent, SendKeysAgent)
    send_keys_agent: SendKeysAgent = test_agent
    session_name = f"{send_keys_agent.mngr_ctx.config.prefix}{send_keys_agent.name}"
    tmux_target = TmuxWindowTarget(session_name=session_name, window=0)
    message = "--model gemma --flag-leading-message"

    # `cat` echoes typed characters via the PTY's line discipline, so the
    # message becomes visible in the pane without needing to press Enter.
    send_keys_agent.host.execute_idempotent_command(
        f"tmux new-session -d -s '{session_name}' -x 200 -y 24 'cat'",
        timeout_seconds=5.0,
    )

    try:
        # If the bug is back, this raises SendMessageError with "invalid flag --".
        send_keys_agent._send_tmux_literal_keys(tmux_target, message)

        def _message_visible() -> bool:
            result = test_agent.host.execute_idempotent_command(
                f"tmux capture-pane -t {tmux_target.as_shell_arg()} -p",
                timeout_seconds=5.0,
            )
            return message in result.stdout

        wait_for(_message_visible, error_message=f"Expected pane to contain {message!r}")
    finally:
        cleanup_tmux_session(session_name)


def _start_echoing_pane(agent: SendKeysAgent) -> TmuxWindowTarget:
    """Start the agent's session with `cat` in its primary window, so whatever is typed shows on screen."""
    session_name = f"{agent.mngr_ctx.config.prefix}{agent.name}"
    window_name = agent.mngr_ctx.config.tmux.primary_window_name
    agent.host.execute_idempotent_command(
        f"tmux new-session -d -s '{session_name}' -n '{window_name}' -x 200 -y 24 'cat'",
        timeout_seconds=5.0,
    )
    return agent.tmux_target


def _wait_for_pane_line(agent: SendKeysAgent, expected_line: str) -> None:
    """Wait until the pane's last non-blank line is exactly ``expected_line``."""

    def _last_line() -> str:
        content = agent.capture_pane_content() or ""
        lines = [line for line in content.splitlines() if line.strip()]
        return lines[-1] if lines else ""

    wait_for(
        lambda: _last_line() == expected_line, error_message=f"Expected the pane to show exactly {expected_line!r}"
    )


@pytest.mark.tmux
@pytest.mark.parametrize("message", ["hello;", "a;b;", ";", "find . -exec echo {} \\;"])
def test_send_tmux_literal_keys_keeps_trailing_semicolon(test_agent: BaseAgent, message: str) -> None:
    """A short message ending in `;` must reach the pane with its `;`, not read by tmux as a command separator."""
    assert isinstance(test_agent, SendKeysAgent)
    send_keys_agent: SendKeysAgent = test_agent
    tmux_target = _start_echoing_pane(send_keys_agent)
    try:
        send_keys_agent._send_tmux_literal_keys(tmux_target, message)
        _wait_for_pane_line(send_keys_agent, message)
    finally:
        cleanup_tmux_session(tmux_target.session_name)


@pytest.mark.tmux
def test_press_key_chord_presses_semicolon_key(test_agent: BaseAgent) -> None:
    """Pressing the `;` key must type `;`, not hand tmux an empty command separator."""
    assert isinstance(test_agent, SendKeysAgent)
    send_keys_agent: SendKeysAgent = test_agent
    tmux_target = _start_echoing_pane(send_keys_agent)
    try:
        send_keys_agent.press_key_chord("x")
        send_keys_agent.press_key_chord(";")
        _wait_for_pane_line(send_keys_agent, "x;")
    finally:
        cleanup_tmux_session(tmux_target.session_name)


@pytest.mark.tmux
def test_send_tmux_literal_keys_long_message_arrives_as_one_bracketed_paste(
    test_agent: BaseAgent,
    tmp_path: Path,
) -> None:
    """A long message must reach the pane wrapped in bracketed-paste markers.

    Agent TUIs read their pty a few kilobytes at a time, and the markers are what tell one
    that those chunks are a single paste. A message delivered without them is read as loose
    keystrokes: Claude Code keeps only the final chunk, so an agent handed a brief larger
    than a read chunk acts on its tail and never sees the instructions it opens with.
    """
    # The fixture builds a SendKeysAgent; narrow so the send-keys method is in view.
    assert isinstance(test_agent, SendKeysAgent)
    send_keys_agent: SendKeysAgent = test_agent
    session_name = f"{send_keys_agent.mngr_ctx.config.prefix}{send_keys_agent.name}"
    tmux_target = TmuxWindowTarget(session_name=session_name, window=0)
    received_path = tmp_path / "received_from_pane"
    message = "brief-" + "z" * (PTY_READ_CHUNK_BYTES * 2)

    # Only a program that asks for bracketed paste is sent the markers, so the pane runs one
    # that does, and records every byte it is handed.
    reader_command = (
        f"{sys.executable} {shlex.quote(str(BRACKETED_PASTE_READER_SCRIPT))} {shlex.quote(str(received_path))}"
    )
    send_keys_agent.host.execute_idempotent_command(
        f"tmux new-session -d -s '{session_name}' -x 200 -y 24 {shlex.quote(reader_command)}",
        timeout_seconds=5.0,
    )

    try:
        wait_for(
            received_path.exists,
            error_message=f"Expected the pane's reader to start and create {received_path}",
        )
        send_keys_agent._send_tmux_literal_keys(tmux_target, message)

        def _paste_finished() -> bool:
            return PASTE_END_MARKER in received_path.read_bytes()

        wait_for(_paste_finished, error_message="Expected the pane to receive a bracketed-paste end marker")

        received = received_path.read_bytes()
        assert received.startswith(PASTE_START_MARKER)
        assert received.endswith(PASTE_END_MARKER)
        assert message.encode() in received
    finally:
        cleanup_tmux_session(session_name)


@pytest.mark.tmux
def test_send_tmux_literal_keys_leaves_copy_mode_before_typing(
    test_agent: BaseAgent,
) -> None:
    """A pane left in copy-mode is taken out of it by the same invocation that types the message."""
    assert isinstance(test_agent, SendKeysAgent)
    send_keys_agent: SendKeysAgent = test_agent
    session_name = f"{send_keys_agent.mngr_ctx.config.prefix}{send_keys_agent.name}"
    tmux_target = TmuxWindowTarget(session_name=session_name, window=0)
    target_arg = tmux_target.as_shell_arg()
    message = "typed past copy-mode 58213"
    send_keys_agent.host.execute_idempotent_command(
        f"tmux new-session -d -s '{session_name}' -x 200 -y 24 cat && tmux copy-mode -t {target_arg}",
        timeout_seconds=5.0,
    )

    def _pane_state() -> str:
        return send_keys_agent.host.execute_idempotent_command(
            f"tmux display-message -p -t {target_arg} '#{{pane_in_mode}}'", timeout_seconds=5.0
        ).stdout.strip()

    try:
        assert _pane_state() == "1"
        send_keys_agent._send_tmux_literal_keys(tmux_target, message)

        assert _pane_state() == "0"
        wait_for(
            lambda: message in (capture_tmux_pane_content(send_keys_agent.host, target_arg) or ""),
            error_message="Expected the message typed into the pane once copy-mode was left",
        )
    finally:
        cleanup_tmux_session(session_name)


# assemble_command tests


def test_assemble_command_uses_command_override(
    local_provider: LocalProviderInstance,
    temp_work_dir: Path,
) -> None:
    """Test that command_override takes highest priority."""
    config = AgentTypeConfig(command=CommandString("configured-cmd"))
    agent = create_test_agent(
        local_provider,
        temp_work_dir,
        agent_config=config,
        agent_type=None,
        extra_data=None,
        agent_class=BaseAgent,
    )

    result = agent.assemble_command(
        host=agent.host,
        agent_args=(),
        command_override=CommandString("override-cmd"),
    )
    assert result == CommandString("override-cmd")


def test_assemble_command_uses_config_command_when_no_override(
    local_provider: LocalProviderInstance,
    temp_work_dir: Path,
) -> None:
    """Test that agent_config.command is used when no command_override is given."""
    config = AgentTypeConfig(command=CommandString("configured-cmd"))
    agent = create_test_agent(
        local_provider,
        temp_work_dir,
        agent_config=config,
        agent_type=None,
        extra_data=None,
        agent_class=BaseAgent,
    )

    result = agent.assemble_command(
        host=agent.host,
        agent_args=(),
        command_override=None,
    )
    assert result == CommandString("configured-cmd")


def test_assemble_command_raises_when_no_base_and_no_args(
    local_provider: LocalProviderInstance,
    temp_work_dir: Path,
) -> None:
    """Test that assemble_command raises when neither override, config command, nor agent_args provide a base."""
    config = AgentTypeConfig()
    agent = create_test_agent(
        local_provider,
        temp_work_dir,
        agent_config=config,
        agent_type=AgentTypeName("generic"),
        extra_data=None,
        agent_class=BaseAgent,
    )

    with pytest.raises(UserInputError, match=r"has no command to run"):
        agent.assemble_command(
            host=agent.host,
            agent_args=(),
            command_override=None,
        )


def test_assemble_command_appends_cli_args(
    local_provider: LocalProviderInstance,
    temp_work_dir: Path,
) -> None:
    """Test that cli_args from config are appended to the command."""
    config = AgentTypeConfig(command=CommandString("my-cmd"), cli_args=("--flag", "value"))
    agent = create_test_agent(
        local_provider,
        temp_work_dir,
        agent_config=config,
        agent_type=None,
        extra_data=None,
        agent_class=BaseAgent,
    )

    result = agent.assemble_command(
        host=agent.host,
        agent_args=(),
        command_override=None,
    )
    assert result == CommandString("my-cmd --flag value")


def test_assemble_command_appends_agent_args(
    local_provider: LocalProviderInstance,
    temp_work_dir: Path,
) -> None:
    """Test that agent_args are appended to the command."""
    config = AgentTypeConfig(command=CommandString("my-cmd"))
    agent = create_test_agent(
        local_provider,
        temp_work_dir,
        agent_config=config,
        agent_type=None,
        extra_data=None,
        agent_class=BaseAgent,
    )

    result = agent.assemble_command(
        host=agent.host,
        agent_args=("--extra", "arg"),
        command_override=None,
    )
    assert result == CommandString("my-cmd --extra arg")


def test_quote_agent_args_quotes_special_chars_and_leaves_plain_args() -> None:
    """quote_agent_args wraps values needing escaping and leaves already-safe tokens untouched."""
    assert quote_agent_args(()) == ()
    assert quote_agent_args(("--flag", "value")) == ("--flag", "value")
    assert quote_agent_args(("--model", "Gemini 3.5 Flash (Medium)")) == (
        "--model",
        "'Gemini 3.5 Flash (Medium)'",
    )


def test_build_stderr_tee_redirect_copies_stderr_to_file_and_pane_and_keeps_exit_status(tmp_path: Path) -> None:
    """The redirect must leave stdout alone, land stderr in both places, and not mask the exit status."""
    log_path = tmp_path / "stderr.log"
    log_path.write_text("stale line from a previous launch\n")
    redirect = build_stderr_tee_redirect(shlex.quote(str(log_path)))
    command = f"{{ echo on-stdout-51937; echo on-stderr-51937 >&2; exit 37; }} {redirect}"

    result = subprocess.run(["bash", "-c", command], capture_output=True, text=True, timeout=30)

    assert result.returncode == 37
    assert result.stdout == "on-stdout-51937\n"
    assert poll_until_file_contains(log_path, "on-stderr-51937"), f"stderr never reached the file: {result!r}"
    assert log_path.read_text() == "on-stderr-51937\n"
    assert "on-stderr-51937" in result.stderr
    assert "on-stdout-51937" not in result.stderr


def test_assemble_command_shell_quotes_agent_args_with_special_chars(
    local_provider: LocalProviderInstance,
    temp_work_dir: Path,
) -> None:
    """agent_args with spaces/parens are shell-quoted so the command stays valid.

    Regression test: passing ``--model "Gemini 3.5 Flash (Medium)"`` used to splice
    the raw value into the shell-evaluated command, so bash word-split it and parsed
    ``(Medium)`` as a subshell ("syntax error near unexpected token `('").
    """
    config = AgentTypeConfig(command=CommandString("agy"))
    agent = create_test_agent(
        local_provider,
        temp_work_dir,
        agent_config=config,
        agent_type=None,
        extra_data=None,
        agent_class=BaseAgent,
    )

    result = agent.assemble_command(
        host=agent.host,
        agent_args=("--model", "Gemini 3.5 Flash (Medium)"),
        command_override=None,
    )
    assert result == CommandString("agy --model 'Gemini 3.5 Flash (Medium)'")
    # The model value must be a single shell token (no bare parens/spaces).
    assert "'Gemini 3.5 Flash (Medium)'" in str(result)


def test_assemble_command_appends_both_cli_and_agent_args(
    local_provider: LocalProviderInstance,
    temp_work_dir: Path,
) -> None:
    """Test that both cli_args and agent_args are appended in order."""
    config = AgentTypeConfig(command=CommandString("my-cmd"), cli_args=("--cli-flag",))
    agent = create_test_agent(
        local_provider,
        temp_work_dir,
        agent_config=config,
        agent_type=None,
        extra_data=None,
        agent_class=BaseAgent,
    )

    result = agent.assemble_command(
        host=agent.host,
        agent_args=("--agent-flag",),
        command_override=None,
    )
    assert result == CommandString("my-cmd --cli-flag --agent-flag")


# _read_data tests


def test_read_data_returns_empty_dict_when_no_data_file(
    test_agent: BaseAgent,
    local_provider: LocalProviderInstance,
) -> None:
    """Test that _read_data returns {} when data.json does not exist."""
    # Remove the data.json file
    data_path = local_provider.host_dir / "agents" / str(test_agent.id) / "data.json"
    data_path.unlink()

    result = test_agent._read_data()
    assert result == {}


# get_command tests


def test_get_command_returns_command_from_data(
    test_agent: BaseAgent,
) -> None:
    """Test that get_command returns the command stored in data.json."""
    # data.json was created with command="sleep 1000"
    assert test_agent.get_command() == CommandString("sleep 1000")


def test_get_command_returns_bash_when_no_command(
    test_agent: BaseAgent,
    local_provider: LocalProviderInstance,
) -> None:
    """Test that get_command returns 'bash' when no command is in data.json."""
    # Remove the command from data.json
    data_path = local_provider.host_dir / "agents" / str(test_agent.id) / "data.json"
    data = json.loads(data_path.read_text())
    del data["command"]
    data_path.write_text(json.dumps(data, indent=2))

    assert test_agent.get_command() == CommandString("bash")


# get_labels / set_labels tests


def test_get_labels_returns_empty_dict_by_default(
    test_agent: BaseAgent,
) -> None:
    """Test that get_labels returns an empty dict when none are set."""
    assert test_agent.get_labels() == {}


def test_set_and_get_labels(
    test_agent: BaseAgent,
) -> None:
    """Test that set_labels persists and get_labels retrieves them."""
    labels = {"env": "production", "team": "backend"}
    test_agent.set_labels(labels)

    result = test_agent.get_labels()
    assert result == labels


# get_created_branch_name tests


def test_get_created_branch_name_returns_none_by_default(
    test_agent: BaseAgent,
) -> None:
    """Test that get_created_branch_name returns None when not set."""
    assert test_agent.get_created_branch_name() is None


def test_get_created_branch_name_returns_value_when_set(
    test_agent: BaseAgent,
    local_provider: LocalProviderInstance,
) -> None:
    """Test that get_created_branch_name returns the branch name when set in data.json."""
    data_path = local_provider.host_dir / "agents" / str(test_agent.id) / "data.json"
    data = json.loads(data_path.read_text())
    data["created_branch_name"] = "feature/my-branch"
    data_path.write_text(json.dumps(data, indent=2))

    assert test_agent.get_created_branch_name() == "feature/my-branch"


# get_checked_out_branch_name tests


def test_get_checked_out_branch_name_reports_a_branch_we_did_not_create(
    test_agent: BaseAgent,
    local_provider: LocalProviderInstance,
) -> None:
    """The case created_branch_name deliberately cannot answer.

    An agent placed on a branch the user already had records no created branch (so
    teardown never deletes it), but still needs to say where its commits land.
    """
    data_path = local_provider.host_dir / "agents" / str(test_agent.id) / "data.json"
    data = json.loads(data_path.read_text())
    data["created_branch_name"] = None
    data["checked_out_branch_name"] = "already/mine"
    data_path.write_text(json.dumps(data, indent=2))

    assert test_agent.get_created_branch_name() is None
    assert test_agent.get_checked_out_branch_name() == "already/mine"


def test_get_checked_out_branch_name_falls_back_for_a_record_written_before_the_field(
    test_agent: BaseAgent,
    local_provider: LocalProviderInstance,
) -> None:
    """A created branch is the only branch such a record ever knew."""
    data_path = local_provider.host_dir / "agents" / str(test_agent.id) / "data.json"
    data = json.loads(data_path.read_text())
    data.pop("checked_out_branch_name", None)
    data["created_branch_name"] = "mngr/legacy-agent"
    data_path.write_text(json.dumps(data, indent=2))

    assert test_agent.get_checked_out_branch_name() == "mngr/legacy-agent"


# get_is_start_on_boot / set_is_start_on_boot tests


def test_get_is_start_on_boot_returns_false_by_default(
    test_agent: BaseAgent,
) -> None:
    """Test that get_is_start_on_boot returns False by default."""
    assert test_agent.get_is_start_on_boot() is False


def test_set_and_get_is_start_on_boot(
    test_agent: BaseAgent,
) -> None:
    """Test that set_is_start_on_boot persists and get_is_start_on_boot retrieves it."""
    test_agent.set_is_start_on_boot(True)
    assert test_agent.get_is_start_on_boot() is True

    test_agent.set_is_start_on_boot(False)
    assert test_agent.get_is_start_on_boot() is False


# get_reported_url tests


def test_get_reported_url_returns_none_when_not_set(
    test_agent: BaseAgent,
) -> None:
    """Test that get_reported_url returns None when no url file exists."""
    assert test_agent.get_reported_url() is None


def test_get_reported_url_returns_url_when_set(
    test_agent: BaseAgent,
    local_provider: LocalProviderInstance,
) -> None:
    """Test that get_reported_url returns the URL from the status file."""
    status_dir = local_provider.host_dir / "agents" / str(test_agent.id) / "status"
    status_dir.mkdir(parents=True, exist_ok=True)
    (status_dir / "url").write_text("https://example.com/agent\n")

    assert test_agent.get_reported_url() == "https://example.com/agent"


def test_get_reported_session_title_returns_none_when_not_set(
    test_agent: BaseAgent,
) -> None:
    assert test_agent.get_reported_session_title() is None


@pytest.mark.parametrize(
    ("file_content", "expected_session_title"),
    [
        (b"Fix the login bug", "Fix the login bug"),
        (b"  Fix the login bug \n", "Fix the login bug"),
        (b'Rename "auth" \\ cleanup\nsecond line\n', 'Rename "auth" \\ cleanup'),
        (b"", None),
        (b"   \n", None),
        ("Fix \x1b[31mlogin\x1b[0m\tbug\u2028now".encode(), "Fix \ufffd[31mlogin\ufffd[0m\ufffdbug\ufffdnow"),
        (b"caf\xc3", "caf\ufffd"),
        (b"x" * (SESSION_TITLE_MAX_LENGTH + 1), "x" * SESSION_TITLE_MAX_LENGTH),
        (b"x" * (SESSION_TITLE_MAX_LENGTH - 1) + b" yz", "x" * (SESSION_TITLE_MAX_LENGTH - 1)),
    ],
    ids=[
        "bare",
        "padded",
        "first-line-only",
        "empty",
        "blank",
        "control-characters",
        "invalid-utf-8",
        "longer-than-the-cap",
        "cut-at-a-space",
    ],
)
def test_get_reported_session_title_returns_the_stripped_first_line(
    test_agent: BaseAgent,
    local_provider: LocalProviderInstance,
    file_content: bytes,
    expected_session_title: str | None,
) -> None:
    status_dir = local_provider.host_dir / "agents" / str(test_agent.id) / "status"
    status_dir.mkdir(parents=True, exist_ok=True)
    (status_dir / "session_title").write_bytes(file_content)

    assert test_agent.get_reported_session_title() == expected_session_title


# get_reported_start_time tests


def test_get_reported_start_time_returns_none_when_not_set(
    test_agent: BaseAgent,
) -> None:
    """Test that get_reported_start_time returns None when no start_time file exists."""
    assert test_agent.get_reported_start_time() is None


def test_get_reported_start_time_returns_datetime_when_set(
    test_agent: BaseAgent,
    local_provider: LocalProviderInstance,
) -> None:
    """Test that get_reported_start_time returns a datetime from the status file."""
    status_dir = local_provider.host_dir / "agents" / str(test_agent.id) / "status"
    status_dir.mkdir(parents=True, exist_ok=True)
    start_time = datetime(2025, 6, 15, 12, 30, 0, tzinfo=timezone.utc)
    (status_dir / "start_time").write_text(start_time.isoformat() + "\n")

    result = test_agent.get_reported_start_time()
    assert result is not None
    assert result == start_time


# get_reported_activity_time / record_activity tests


def test_get_reported_activity_time_returns_none_when_no_activity(
    test_agent: BaseAgent,
) -> None:
    """Test that get_reported_activity_time returns None when no activity recorded."""
    assert test_agent.get_reported_activity_time(ActivitySource.USER) is None


def test_record_activity_and_get_reported_activity_time(
    test_agent: BaseAgent,
) -> None:
    """Test that record_activity writes a file and get_reported_activity_time reads its mtime."""
    before = datetime.now(timezone.utc)
    test_agent.record_activity(ActivitySource.USER)

    result = test_agent.get_reported_activity_time(ActivitySource.USER)
    assert result is not None
    # mtime should be approximately now (within a few seconds)
    delta = (result - before).total_seconds()
    assert -2.0 <= delta <= 5.0


def test_record_activity_writes_json_with_expected_fields(
    test_agent: BaseAgent,
    local_provider: LocalProviderInstance,
) -> None:
    """Test that record_activity writes JSON containing time, agent_id, and agent_name."""
    test_agent.record_activity(ActivitySource.PROCESS)

    activity_path = local_provider.host_dir / "agents" / str(test_agent.id) / "activity" / "process"
    content = json.loads(activity_path.read_text())
    assert "time" in content
    assert content["agent_id"] == str(test_agent.id)
    assert content["agent_name"] == str(test_agent.name)
    assert isinstance(content["time"], int)


# get_plugin_data / set_plugin_data tests


def test_get_plugin_data_returns_empty_dict_when_not_set(
    test_agent: BaseAgent,
) -> None:
    """Test that get_plugin_data returns {} when no plugin data is set."""
    assert test_agent.get_plugin_data("my-plugin") == {}


def test_set_and_get_plugin_data(
    test_agent: BaseAgent,
) -> None:
    """Test that set_plugin_data persists and get_plugin_data retrieves it."""
    plugin_data = {"key1": "value1", "nested": {"a": 1}}
    test_agent.set_plugin_data("my-plugin", plugin_data)

    result = test_agent.get_plugin_data("my-plugin")
    assert result == plugin_data


def test_plugin_data_is_isolated_per_plugin(
    test_agent: BaseAgent,
) -> None:
    """Test that plugin data for different plugins is independent."""
    test_agent.set_plugin_data("plugin-a", {"a": 1})
    test_agent.set_plugin_data("plugin-b", {"b": 2})

    assert test_agent.get_plugin_data("plugin-a") == {"a": 1}
    assert test_agent.get_plugin_data("plugin-b") == {"b": 2}
    assert test_agent.get_plugin_data("plugin-c") == {}


# get_reported_plugin_file / set_reported_plugin_file / list_reported_plugin_files tests


def test_set_and_get_reported_plugin_file(
    test_agent: BaseAgent,
) -> None:
    """Test that set_reported_plugin_file writes and get_reported_plugin_file reads."""
    test_agent.set_reported_plugin_file("my-plugin", "config.json", '{"hello": "world"}')

    result = test_agent.get_reported_plugin_file("my-plugin", "config.json")
    assert result == '{"hello": "world"}'


def test_get_reported_plugin_file_raises_when_not_found(
    test_agent: BaseAgent,
) -> None:
    """Test that get_reported_plugin_file raises FileNotFoundError for missing files."""
    with pytest.raises(FileNotFoundError):
        test_agent.get_reported_plugin_file("nonexistent-plugin", "missing.txt")


def test_list_reported_plugin_files_returns_empty_when_none(
    test_agent: BaseAgent,
) -> None:
    """Test that list_reported_plugin_files returns [] when no files exist."""
    assert test_agent.list_reported_plugin_files("nonexistent-plugin") == []


def test_list_reported_plugin_files_returns_filenames(
    test_agent: BaseAgent,
) -> None:
    """Test that list_reported_plugin_files returns the names of files for a plugin."""
    test_agent.set_reported_plugin_file("my-plugin", "file1.txt", "content1")
    test_agent.set_reported_plugin_file("my-plugin", "file2.json", "content2")

    result = sorted(test_agent.list_reported_plugin_files("my-plugin"))
    assert result == ["file1.txt", "file2.json"]


# get_env_vars / set_env_vars / get_env_var / set_env_var tests


def test_get_env_vars_returns_empty_dict_when_not_set(
    test_agent: BaseAgent,
) -> None:
    """Test that get_env_vars returns {} when no environment file exists."""
    assert test_agent.get_env_vars() == {}


def test_set_and_get_env_vars(
    test_agent: BaseAgent,
) -> None:
    """Test that set_env_vars persists and get_env_vars retrieves them."""
    env = {"API_KEY": "secret123", "DEBUG": "true"}
    test_agent.set_env_vars(env)

    result = test_agent.get_env_vars()
    assert result == env


def test_get_env_var_returns_value_when_set(
    test_agent: BaseAgent,
) -> None:
    """Test that get_env_var returns the value for a specific key."""
    test_agent.set_env_vars({"FOO": "bar", "BAZ": "qux"})

    assert test_agent.get_env_var("FOO") == "bar"
    assert test_agent.get_env_var("BAZ") == "qux"


def test_get_env_var_returns_none_when_not_set(
    test_agent: BaseAgent,
) -> None:
    """Test that get_env_var returns None for a key that does not exist."""
    assert test_agent.get_env_var("NONEXISTENT") is None


def test_set_env_var_adds_to_existing(
    test_agent: BaseAgent,
) -> None:
    """Test that set_env_var adds a new variable without clobbering existing ones."""
    test_agent.set_env_vars({"EXISTING": "value"})
    test_agent.set_env_var("NEW_KEY", "new_value")

    assert test_agent.get_env_var("EXISTING") == "value"
    assert test_agent.get_env_var("NEW_KEY") == "new_value"


def test_set_env_var_overwrites_existing_key(
    test_agent: BaseAgent,
) -> None:
    """Test that set_env_var overwrites an existing variable."""
    test_agent.set_env_vars({"KEY": "old"})
    test_agent.set_env_var("KEY", "new")

    assert test_agent.get_env_var("KEY") == "new"


# runtime_seconds tests


def test_runtime_seconds_returns_none_when_no_start_time(
    test_agent: BaseAgent,
) -> None:
    """Test that runtime_seconds returns None when no start time is reported."""
    assert test_agent.runtime_seconds is None


def test_runtime_seconds_returns_positive_value_when_start_time_set(
    test_agent: BaseAgent,
    local_provider: LocalProviderInstance,
) -> None:
    """Test that runtime_seconds returns a positive value when start time is in the past."""
    status_dir = local_provider.host_dir / "agents" / str(test_agent.id) / "status"
    status_dir.mkdir(parents=True, exist_ok=True)
    # Set start time to 60 seconds ago
    start_time = datetime(2020, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
    (status_dir / "start_time").write_text(start_time.isoformat())

    result = test_agent.runtime_seconds
    assert result is not None
    # Should be at least a few years worth of seconds (the start time is in 2020)
    assert result > 100_000


# _send_tmux_literal_keys tests


class _StubHost:
    """Minimal stub for testing _send_tmux_literal_keys without real tmux.

    Records execute_command and write_text_file calls for assertion.
    """

    def __init__(
        self,
        command_results: list[CommandResult] | None = None,
        is_local: bool = False,
        pane_id: str | None = None,
    ) -> None:
        # The agent pane's recorded ID, as `tmux show-options` would answer. None models a
        # session created before mngr recorded one, where tmux answers `invalid option:`.
        self.pane_id = pane_id
        default_result = CommandResult(success=True, stdout="", stderr="")
        self._command_results = list(command_results) if command_results else []
        self._default_result = default_result
        self.executed_commands: list[str] = []
        self.executed_command_timeouts: list[object] = []
        self.written_files: list[tuple[Path, str]] = []
        self.host_dir = Path("/tmp/stub-host")
        self.is_local = is_local

    def _execute_command(self, command: str, **kwargs: object) -> CommandResult:
        self.executed_commands.append(command)
        self.executed_command_timeouts.append(kwargs.get("timeout_seconds"))
        if command.startswith("tmux show-options"):
            if self.pane_id is None:
                return CommandResult(success=False, stdout="", stderr="invalid option: @mngr_agent_pane")
            return CommandResult(success=True, stdout=f"{self.pane_id}\n", stderr="")
        if is_send_preflight_command(command):
            return self._default_result
        if self._command_results:
            return self._command_results.pop(0)
        return self._default_result

    @property
    def sent_commands(self) -> list[str]:
        """Executed commands with send preflight filtered out.

        Assertions about "what this send did" mean the send, not the pane resolution and
        mode-clearing that precede every one of them.
        """
        return [c for c in self.executed_commands if not is_send_preflight_command(c)]

    def execute_idempotent_command(self, command: str, **kwargs: object) -> CommandResult:
        return self._execute_command(command, **kwargs)

    def execute_stateful_command(self, command: str, **kwargs: object) -> CommandResult:
        return self._execute_command(command, **kwargs)

    def read_lifecycle_snapshot(self) -> HostLifecycleSnapshot | None:
        panes_result = self._execute_command(TMUX_PANES_SNAPSHOT_COMMAND)
        if not panes_result.success:
            return None
        ps_result = self._execute_command(PROCESS_TABLE_SNAPSHOT_COMMAND)
        return HostLifecycleSnapshot(
            panes=parse_tmux_pane_listings(panes_result.stdout),
            ps_output=ps_result.stdout if ps_result.success else None,
        )

    def write_text_file(self, path: Path, content: str, **kwargs: object) -> None:
        self.written_files.append((path, content))

    def read_text_file(self, path: Path, **kwargs: object) -> str:
        raise FileNotFoundError(path)


def _create_named_agent_with_stub_host(
    temp_mngr_ctx: MngrContext,
    stub: _StubHost,
    name: AgentName,
    cls: type[SendKeysAgent] = SendKeysAgent,
    **kwargs: Any,
) -> SendKeysAgent:
    """Create an agent with a stub host for command recording.

    Uses model_construct to bypass Pydantic validation so the stub host
    (which does not implement the full OnlineHostInterface) can be used.
    Accepts a cls parameter to create subclass instances and **kwargs
    for additional fields defined on those subclasses.
    """
    return cls.model_construct(
        id=AgentId.generate(),
        name=name,
        agent_type=AgentTypeName("generic"),
        work_dir=Path("/tmp/stub-work"),
        create_time=datetime.now(timezone.utc),
        host_id=HostId.generate(),
        host=stub,
        mngr_ctx=temp_mngr_ctx,
        agent_config=AgentTypeConfig(command=CommandString("sleep 1000")),
        **kwargs,
    )


def _create_agent_with_stub_host(
    temp_mngr_ctx: MngrContext,
    stub: _StubHost,
    cls: type[SendKeysAgent] = SendKeysAgent,
    **kwargs: Any,
) -> SendKeysAgent:
    # Default to SendKeysAgent so the send-keys methods (_send_tmux_literal_keys /
    # _send_message_simple) are available; it is a BaseAgent for every other test.
    return _create_named_agent_with_stub_host(temp_mngr_ctx, stub, AgentName("stub-agent"), cls, **kwargs)


def test_send_tmux_literal_keys_short_message_uses_send_keys(
    temp_mngr_ctx: MngrContext,
) -> None:
    """Short messages should use tmux send-keys -l."""
    stub = _StubHost()
    agent = _create_agent_with_stub_host(temp_mngr_ctx, stub)

    agent._send_tmux_literal_keys(TmuxWindowTarget(session_name="mngr-test", window=0), "hello")

    assert len(stub.sent_commands) == 1
    assert "send-keys" in stub.sent_commands[0]
    assert "-l" in stub.sent_commands[0]
    assert len(stub.written_files) == 0


def test_send_tmux_literal_keys_leaves_pane_modes_in_the_same_tmux_invocation(
    temp_mngr_ctx: MngrContext,
) -> None:
    """Leaving copy-mode rides along with the typing rather than costing a process spawn of its own."""
    stub = _StubHost(pane_id="%7")
    agent = _create_agent_with_stub_host(temp_mngr_ctx, stub)

    agent._send_tmux_literal_keys(TmuxWindowTarget(session_name="mngr-test", window=0), "hello")

    assert stub.executed_commands[1:] == [
        "tmux if-shell -F -t %7 '#{pane_in_mode}' 'copy-mode -q -t %7' \\; send-keys -t %7 -l -- hello"
    ]


def test_send_tmux_literal_keys_long_message_uses_load_buffer(
    temp_mngr_ctx: MngrContext,
) -> None:
    """Messages >= 1024 chars should use write_text_file + load-buffer + paste-buffer."""
    stub = _StubHost()
    agent = _create_agent_with_stub_host(temp_mngr_ctx, stub)

    long_message = "x" * 1024
    agent._send_tmux_literal_keys(TmuxWindowTarget(session_name="mngr-test", window=0), long_message)

    # Should write the file
    assert len(stub.written_files) == 1
    assert stub.written_files[0][1] == long_message

    # Then load, leave any mode and paste in one tmux invocation, and clean up
    assert len(stub.sent_commands) == 2
    load_and_paste = stub.sent_commands[0]
    assert load_and_paste.index("load-buffer -b") < load_and_paste.index("copy-mode -q")
    assert load_and_paste.index("copy-mode -q") < load_and_paste.index("paste-buffer -p -b")
    assert "delete-buffer" in stub.sent_commands[1]
    assert "rm -f" in stub.sent_commands[1]


@pytest.mark.flaky
def test_send_tmux_literal_keys_long_message_raises_on_load_or_paste_failure(
    temp_mngr_ctx: MngrContext,
) -> None:
    """A failed load-buffer/paste-buffer invocation raises SendMessageError and still cleans up."""
    stub = _StubHost(
        command_results=[
            CommandResult(success=False, stdout="", stderr="paste failed"),
        ]
    )
    agent = _create_agent_with_stub_host(temp_mngr_ctx, stub)

    with pytest.raises(SendMessageError, match="load-buffer/paste-buffer failed: paste failed"):
        agent._send_tmux_literal_keys(TmuxWindowTarget(session_name="mngr-test", window=0), "x" * 1024)
    assert "delete-buffer" in stub.sent_commands[-1]


def test_send_tmux_literal_keys_short_message_raises_on_send_keys_failure(
    temp_mngr_ctx: MngrContext,
) -> None:
    """send-keys failure should raise SendMessageError."""
    stub = _StubHost(
        command_results=[
            CommandResult(success=False, stdout="", stderr="command too long"),
        ]
    )
    agent = _create_agent_with_stub_host(temp_mngr_ctx, stub)

    with pytest.raises(SendMessageError, match="send-keys failed"):
        agent._send_tmux_literal_keys(TmuxWindowTarget(session_name="mngr-test", window=0), "hello")


# Unnamed-primary-window migration tests (pre-upgrade in-flight agents)


def test_migrate_unnamed_primary_window_renames_lowest_index_window(
    temp_mngr_ctx: MngrContext,
) -> None:
    """The migration guards on has-session and renames the session's lowest-index window by name."""
    stub = _StubHost(command_results=[CommandResult(success=True, stdout="", stderr="")])
    agent = _create_agent_with_stub_host(temp_mngr_ctx, stub)

    is_migrated = agent._migrate_unnamed_primary_window()

    assert is_migrated is True
    assert len(stub.sent_commands) == 1
    command = stub.sent_commands[0]
    session_target = TmuxSessionTarget(session_name=agent.session_name).as_shell_arg()
    # Guarded by has-session so a missing session is a no-op.
    assert f"tmux has-session -t {session_target}" in command
    # Selects the lowest window index (robust to base-index and extra windows) ...
    assert f"tmux list-windows -t {session_target} -F '#I'" in command
    assert "sort -n | head -n 1" in command
    # ... and renames that window to the configured primary window name.
    assert "tmux rename-window -t" in command
    assert temp_mngr_ctx.config.tmux.primary_window_name in command


def _lifecycle_snapshot_results(session_name: str, window_name: str) -> list[CommandResult]:
    """The host's pane and process reads for one session whose window runs the stub agent's ``bash`` as pid 12345."""
    return [
        CommandResult(
            success=True, stdout=f"{session_name}::MNGR::::MNGR::{window_name}::MNGR::0|bash|12345\n", stderr=""
        ),
        CommandResult(success=True, stdout="12345 1 bash\n", stderr=""),
    ]


def test_probe_lifecycle_migrates_an_unnamed_primary_window_then_rereads(
    temp_mngr_ctx: MngrContext,
) -> None:
    """A session whose primary window lacks the configured name gets it renamed, then is read again."""
    primary_window_name = temp_mngr_ctx.config.tmux.primary_window_name
    agent_session_name = temp_mngr_ctx.config.agent_session_name(AgentName("stub-agent"))
    stub = _StubHost(
        command_results=[
            # The pre-upgrade primary window was auto-named after its command.
            *_lifecycle_snapshot_results(agent_session_name, "bash"),
            # The one-shot migration rename succeeds.
            CommandResult(success=True, stdout="", stderr=""),
            *_lifecycle_snapshot_results(agent_session_name, primary_window_name),
        ]
    )
    agent = _create_agent_with_stub_host(temp_mngr_ctx, stub)

    probe = agent.probe_lifecycle()

    assert probe == LifecycleProbeResult(state=AgentLifecycleState.WAITING, pid=12345)
    assert "list-panes -a" in stub.sent_commands[0]
    assert "rename-window" in stub.sent_commands[2]
    assert "list-panes -a" in stub.sent_commands[3]


def test_probe_lifecycle_skips_migration_when_the_primary_window_is_named(
    temp_mngr_ctx: MngrContext,
) -> None:
    """A correctly-named session resolves from the first read and never issues a rename."""
    primary_window_name = temp_mngr_ctx.config.tmux.primary_window_name
    agent_session_name = temp_mngr_ctx.config.agent_session_name(AgentName("stub-agent"))
    stub = _StubHost(command_results=_lifecycle_snapshot_results(agent_session_name, primary_window_name))
    agent = _create_agent_with_stub_host(temp_mngr_ctx, stub)

    probe = agent.probe_lifecycle()

    assert probe == LifecycleProbeResult(state=AgentLifecycleState.WAITING, pid=12345)
    assert not any("rename-window" in command for command in stub.sent_commands)


class _AgentListedUnderAnotherName(SendKeysAgent):
    """An agent whose ``stub-agent`` process is also listed under names starting ``stub-agent-file-``."""

    fixed_process_name: ClassVar[str | None] = "stub-agent"
    alternate_process_name_prefixes: ClassVar[tuple[str, ...]] = ("stub-agent-file-",)


def test_probe_lifecycle_finds_the_agent_process_under_a_name_with_an_alternate_prefix_of_its_class(
    temp_mngr_ctx: MngrContext,
) -> None:
    primary_window_name = temp_mngr_ctx.config.tmux.primary_window_name
    agent_session_name = temp_mngr_ctx.config.agent_session_name(AgentName("stub-agent"))
    stub = _StubHost(
        command_results=[
            CommandResult(
                success=True,
                stdout=f"{agent_session_name}::MNGR::::MNGR::{primary_window_name}::MNGR::0|bash|12345\n",
                stderr="",
            ),
            CommandResult(success=True, stdout="12345 1 bash\n12346 12345 stub-agent-file-1.2.\n", stderr=""),
        ]
    )
    agent = _create_agent_with_stub_host(temp_mngr_ctx, stub, _AgentListedUnderAnotherName)

    assert agent.probe_lifecycle() == LifecycleProbeResult(state=AgentLifecycleState.WAITING, pid=12346)


def test_probe_lifecycle_is_unknown_when_the_lifecycle_snapshot_cannot_be_read(
    temp_mngr_ctx: MngrContext,
) -> None:
    """A host whose tmux panes could not be listed says nothing about the agent, so it is neither STOPPED nor DONE."""
    stub = _StubHost(command_results=[CommandResult(success=False, stdout="", stderr="")])
    agent = _create_agent_with_stub_host(temp_mngr_ctx, stub)

    assert agent.probe_lifecycle() == LifecycleProbeResult(state=AgentLifecycleState.UNKNOWN)


@pytest.mark.parametrize(
    ("work_state_result", "expected_probe"),
    (
        pytest.param(
            CommandResult(success=True, stdout="ACTIVE=\n", stderr=""),
            LifecycleProbeResult(state=AgentLifecycleState.WAITING, pid=12345),
            id="read_reports_no_turn",
        ),
        pytest.param(
            CommandResult(success=False, stdout="", stderr="timed out"),
            LifecycleProbeResult(state=AgentLifecycleState.UNKNOWN),
            id="read_failed",
        ),
    ),
)
def test_probe_lifecycle_separates_a_work_state_read_that_answered_from_one_that_failed(
    temp_mngr_ctx: MngrContext,
    work_state_result: CommandResult,
    expected_probe: LifecycleProbeResult,
) -> None:
    """The same live agent: a read that answered settles the state, a read that failed does not.

    Taking a failed read for "no turn marker" would settle a working agent at WAITING, the one
    state that tells every consumer the user is the next mover -- ``mngr notify`` announces it
    finished, a default ``mngr wait`` ends, and the gate every workspace backup runs first
    stops counting the chat as running.
    """
    primary_window_name = temp_mngr_ctx.config.tmux.primary_window_name
    agent_session_name = temp_mngr_ctx.config.agent_session_name(AgentName("stub-agent"))
    stub = _StubHost(
        command_results=[
            *_lifecycle_snapshot_results(agent_session_name, primary_window_name),
            work_state_result,
        ]
    )
    agent = _create_agent_with_stub_host(temp_mngr_ctx, stub)

    assert agent.probe_lifecycle() == expected_probe


def test_agent_name_rejects_slash() -> None:
    """AgentName must reject names containing '/' to prevent path issues."""
    with pytest.raises(InvalidName):
        AgentName("foo/bar")


# _send_message_simple tests


def test_send_message_simple_sends_keys_and_enter(
    temp_mngr_ctx: MngrContext,
) -> None:
    """_send_message_simple should send keys then send Enter."""
    stub = _StubHost()
    agent = _create_agent_with_stub_host(temp_mngr_ctx, stub)

    agent._send_message_simple(TmuxWindowTarget(session_name="mngr-test", window=0), "hello")

    assert len(stub.sent_commands) == 2
    assert "send-keys" in stub.sent_commands[0]
    assert "-l" in stub.sent_commands[0]
    assert "Enter" in stub.sent_commands[1]


def test_send_message_simple_raises_on_enter_failure(
    temp_mngr_ctx: MngrContext,
) -> None:
    """_send_message_simple should raise when Enter fails."""
    stub = _StubHost(
        command_results=[
            CommandResult(success=True, stdout="", stderr=""),
            CommandResult(success=False, stdout="", stderr="enter failed"),
        ]
    )
    agent = _create_agent_with_stub_host(temp_mngr_ctx, stub)

    with pytest.raises(SendMessageError, match="send-keys Enter failed"):
        agent._send_message_simple(TmuxWindowTarget(session_name="mngr-test", window=0), "hello")


# press_key_chord tests


def test_send_targets_the_recorded_pane_and_leaves_copy_mode(
    temp_mngr_ctx: MngrContext,
) -> None:
    """A send resolves the agent's own pane and clears any mode before typing.

    Both halves matter and neither is visible in the result. `session:window` resolves to
    whichever pane is ACTIVE, so one split delivers the message into another shell with no error
    at all; and a pane sitting in copy-mode swallows send-keys entirely while paste-buffer still
    lands, which is how a message ends up pasted into the input box with its Enter eaten.
    """
    stub = _StubHost(pane_id="%7")
    agent = _create_named_agent_with_stub_host(temp_mngr_ctx, stub, AgentName("pane-target"))
    agent.press_key_chord("M-q")

    commands = stub.executed_commands
    assert any("show-options" in c and "@mngr_agent_pane" in c for c in commands)
    assert any(c.startswith("tmux if-shell -F") and "copy-mode -q" in c for c in commands)
    # The send goes to the pane ID, not to session:window.
    send_command = next(c for c in commands if "send-keys" in c)
    assert "%7" in send_command


def test_send_falls_back_to_the_window_target_on_an_older_session(
    temp_mngr_ctx: MngrContext,
) -> None:
    """A session created before the pane ID was recorded keeps working.

    tmux answers `invalid option:` and exits non-zero, which is the signal to use the target
    mngr has always used -- so rolling this out does not strand agents that are already running.
    """
    stub = _StubHost(pane_id=None)
    agent = _create_named_agent_with_stub_host(temp_mngr_ctx, stub, AgentName("pane-fallback"))
    agent.press_key_chord("M-q")

    send_command = next(c for c in stub.executed_commands if "send-keys" in c)
    assert ":agent" in send_command


def test_press_key_chord_sends_tmux_key(
    temp_mngr_ctx: MngrContext,
) -> None:
    """press_key_chord issues a single tmux send-keys with the key token (NOT -l literal)."""
    # A non-local host skips the message-lock filesystem path; exercise only the send.
    stub = _StubHost(is_local=False)
    agent = _create_agent_with_stub_host(temp_mngr_ctx, stub)

    agent.press_key_chord("M-q")

    assert len(stub.sent_commands) == 1
    command = stub.sent_commands[0]
    assert "send-keys" in command
    assert "M-q" in command
    assert "-l" not in command


def test_press_key_chord_raises_on_failure(
    temp_mngr_ctx: MngrContext,
) -> None:
    """A failed send-keys surfaces as SendMessageError naming the key."""
    stub = _StubHost(command_results=[CommandResult(success=False, stdout="", stderr="no session")], is_local=False)
    agent = _create_agent_with_stub_host(temp_mngr_ctx, stub)

    with pytest.raises(SendMessageError, match="send-keys M-q failed"):
        agent.press_key_chord("M-q")


def test_press_key_chord_holds_message_lock(
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    """On a local host the chord runs through the per-agent message.lock (serializing sends)."""
    stub = _StubHost(is_local=True)
    stub.host_dir = tmp_path
    agent = _create_agent_with_stub_host(temp_mngr_ctx, stub)

    agent.press_key_chord("M-q")

    lock_path = get_agent_state_dir_path(tmp_path, agent.id) / "message.lock"
    assert lock_path.exists()
    assert len(stub.sent_commands) == 1
    assert "send-keys" in stub.sent_commands[0]


# _write_data tests


def test_write_data_persists_to_file(
    test_agent: BaseAgent,
    local_provider: LocalProviderInstance,
) -> None:
    """_write_data should persist data to data.json."""
    data = test_agent._read_data()
    data["custom_field"] = "custom_value"
    test_agent._write_data(data)

    # Read back and verify
    result = test_agent._read_data()
    assert result["custom_field"] == "custom_value"


# Bounded message lock and send commands


def _make_local_stub_agent(temp_mngr_ctx: MngrContext, host_dir: Path) -> tuple[SendKeysAgent, Path]:
    """An agent on a local stub host, with the path of its message lock."""
    stub = _StubHost(is_local=True)
    stub.host_dir = host_dir
    agent = _create_agent_with_stub_host(temp_mngr_ctx, stub)
    return agent, get_agent_state_dir_path(host_dir, agent.id) / "message.lock"


def _is_flock_free(lock_path: Path) -> bool:
    with open(lock_path) as probe_handle:
        try:
            fcntl.flock(probe_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        fcntl.flock(probe_handle.fileno(), fcntl.LOCK_UN)
        return True


def test_message_lock_with_a_timeout_takes_a_free_lock_and_releases_it(
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    agent, lock_path = _make_local_stub_agent(temp_mngr_ctx, tmp_path)

    with agent._message_lock(timeout_seconds=5.0):
        is_free_while_held = _is_flock_free(lock_path)

    assert is_free_while_held is False
    assert _is_flock_free(lock_path) is True


def test_message_lock_with_a_timeout_raises_when_another_process_holds_it(
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    agent, lock_path = _make_local_stub_agent(temp_mngr_ctx, tmp_path)
    is_body_entered = False

    with file_lock_held_by_another_process(lock_path, temp_mngr_ctx.concurrency_group):
        started_at = time.monotonic()
        with pytest.raises(MessageLockTimeoutError, match="busy"):
            with agent._message_lock(timeout_seconds=0.5):
                is_body_entered = True
        elapsed_seconds = time.monotonic() - started_at

    assert is_body_entered is False
    assert 0.5 <= elapsed_seconds < 5.0


def test_message_lock_without_a_timeout_waits_for_the_holder_to_release_it(
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    agent, lock_path = _make_local_stub_agent(temp_mngr_ctx, tmp_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    acquired = threading.Event()

    def enter_lock() -> None:
        with agent._message_lock():
            acquired.set()

    with open(lock_path, "w") as holder_handle:
        fcntl.flock(holder_handle.fileno(), fcntl.LOCK_EX)
        waiter = threading.Thread(target=enter_lock, daemon=True)
        waiter.start()
        is_acquired_while_held = acquired.wait(timeout=1.0)
        fcntl.flock(holder_handle.fileno(), fcntl.LOCK_UN)

    assert is_acquired_while_held is False
    assert acquired.wait(timeout=5.0) is True
    waiter.join(timeout=5.0)


@pytest.mark.parametrize("message", ["short message", "x" * 1024], ids=["send_keys", "paste_buffer"])
def test_send_message_bounds_every_host_command(
    temp_mngr_ctx: MngrContext,
    message: str,
) -> None:
    stub = _StubHost(is_local=False)
    agent = _create_agent_with_stub_host(temp_mngr_ctx, stub)

    agent.send_message(message)

    assert len(stub.executed_command_timeouts) >= 3
    assert set(stub.executed_command_timeouts) == {SEND_COMMAND_TIMEOUT_SECONDS}


def test_press_key_chord_bounds_every_host_command(temp_mngr_ctx: MngrContext) -> None:
    stub = _StubHost(is_local=False)
    agent = _create_agent_with_stub_host(temp_mngr_ctx, stub)

    agent.press_key_chord("M-q")

    assert len(stub.executed_command_timeouts) == 3
    assert set(stub.executed_command_timeouts) == {SEND_COMMAND_TIMEOUT_SECONDS}


def test_send_message_fails_within_its_command_timeouts_when_tmux_hangs(
    local_provider: LocalProviderInstance,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
) -> None:
    host = make_local_host_of_class(local_provider, HangingTmuxHost)
    agent = SendKeysAgent.model_construct(
        id=AgentId.generate(),
        name=AgentName(f"hanging-tmux-{uuid4().hex}"),
        agent_type=AgentTypeName("generic"),
        work_dir=tmp_path,
        create_time=datetime.now(timezone.utc),
        host_id=host.id,
        host=host,
        mngr_ctx=temp_mngr_ctx,
        agent_config=AgentTypeConfig(command=CommandString("sleep 1000")),
        send_command_timeout_seconds=1.0,
    )

    started_at = time.monotonic()
    with pytest.raises(SendMessageError, match="tmux send-keys failed: no output"):
        agent.send_message("hello")

    assert time.monotonic() - started_at < 15.0


def _read_work_state(agent: BaseAgent) -> tuple[bool, str]:
    """Whether the agent's real work-state read found a turn, and the record lines it returned."""
    result = agent.host.execute_idempotent_command(
        build_lifecycle_probe_read_command(str(agent._get_agent_dir())), timeout_seconds=5.0
    )
    assert result.success, result.stderr
    reading = parse_lifecycle_probe_reading(result.stdout)
    return reading.is_active, reading.raw_background_tasks


@pytest.mark.parametrize(
    "record_dir_shape",
    [
        pytest.param("absent", id="no_working_dir"),
        pytest.param("empty", id="empty_working_dir"),
    ],
)
def test_work_state_reports_the_active_marker_whatever_shape_the_record_dir_is_in(
    test_agent: BaseAgent, record_dir_shape: str
) -> None:
    """The marker must survive a record read that finds nothing to read."""
    agent_dir = get_agent_state_dir_path(test_agent.host.host_dir, test_agent.id)
    if record_dir_shape == "empty":
        (agent_dir / BACKGROUND_TASK_DIR_NAME).mkdir(parents=True)

    assert _read_work_state(test_agent) == (False, "")

    (agent_dir / "active").write_text("")

    assert _read_work_state(test_agent) == (True, "")


def test_work_state_reads_the_records_alongside_the_marker(test_agent: BaseAgent) -> None:
    """One read answers both questions the lifecycle decision asks of the agent's state dir."""
    agent_dir = get_agent_state_dir_path(test_agent.host.host_dir, test_agent.id)
    record_dir = agent_dir / BACKGROUND_TASK_DIR_NAME
    record_dir.mkdir(parents=True)
    (record_dir / "task-one").write_text("until:2000000000\n")
    (record_dir / "task-two").write_text("pid:4821\n")
    (agent_dir / "active").write_text("")

    assert _read_work_state(test_agent) == (True, "task-one\tuntil:2000000000\ntask-two\tpid:4821")


@pytest.mark.parametrize(
    "unreadable_record_shape",
    [
        pytest.param("dangling_symlink", id="record_cleared_mid_read"),
        pytest.param("directory", id="record_name_taken_by_a_directory"),
    ],
)
def test_work_state_keeps_the_records_around_one_the_read_cannot_read(
    test_agent: BaseAgent, unreadable_record_shape: str
) -> None:
    """A path the glob yielded but the read cannot read a line from must cost only itself.

    Otherwise the scan loses every record sorted after the bad one and the agent reads WAITING
    while its work is in flight. Both shapes reach the read: a record disappears between the
    shell expanding the glob and the read reaching it, because the stop hook clears the record
    directory at each turn end; and a directory under a record's name is what a writer leaves
    when it cannot remove one. awk survives the first on its own, and dies on the second with
    an i/o error, so the scan hands it regular files alone.
    """
    agent_dir = get_agent_state_dir_path(test_agent.host.host_dir, test_agent.id)
    record_dir = agent_dir / BACKGROUND_TASK_DIR_NAME
    record_dir.mkdir(parents=True)
    (record_dir / "task-a").write_text("until:2000000000\n")
    if unreadable_record_shape == "directory":
        (record_dir / "task-b").mkdir()
    else:
        (record_dir / "task-b").symlink_to(record_dir / "already-gone")
    (record_dir / "task-c").write_text("pid:4821\n")

    assert _read_work_state(test_agent) == (False, "task-a\tuntil:2000000000\ntask-c\tpid:4821")
