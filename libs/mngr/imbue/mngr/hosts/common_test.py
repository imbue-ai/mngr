import os
import shlex
import shutil
import subprocess
import sys
import time
import types
from collections.abc import Sequence
from datetime import timezone
from pathlib import Path
from typing import ClassVar
from typing import Final
from typing import cast
from uuid import uuid4

import psutil
import pytest

from imbue.mngr.api.testing import FakeHost
from imbue.mngr.config.agent_class_registry import register_agent_class
from imbue.mngr.config.agent_class_registry import reset_agent_class_registry
from imbue.mngr.config.data_types import AgentTypeConfig
from imbue.mngr.config.data_types import MngrConfig
from imbue.mngr.hosts.common import PROCESS_TABLE_SNAPSHOT_COMMAND
from imbue.mngr.hosts.common import TMUX_PANES_SNAPSHOT_COMMAND
from imbue.mngr.hosts.common import add_safe_directory_on_remote
from imbue.mngr.hosts.common import build_agent_id_carrier_pids_command
from imbue.mngr.hosts.common import build_orphaned_agent_helper_pids_command
from imbue.mngr.hosts.common import build_ssh_transport_command
from imbue.mngr.hosts.common import build_terminate_pids_command
from imbue.mngr.hosts.common import check_agent_type_known
from imbue.mngr.hosts.common import classify_waiting_reason
from imbue.mngr.hosts.common import copy_on_host
from imbue.mngr.hosts.common import determine_lifecycle_probe_result
from imbue.mngr.hosts.common import find_agent_session_name
from imbue.mngr.hosts.common import get_descendant_pids
from imbue.mngr.hosts.common import get_descendant_process_names
from imbue.mngr.hosts.common import get_ssh_known_hosts_file
from imbue.mngr.hosts.common import parse_tmux_pane_listings
from imbue.mngr.hosts.common import resolve_alternate_process_name_prefixes
from imbue.mngr.hosts.common import resolve_expected_process_name
from imbue.mngr.hosts.common import symlink_on_host
from imbue.mngr.hosts.common import timestamp_to_datetime
from imbue.mngr.interfaces.agent import AgentInterface
from imbue.mngr.interfaces.host import OnlineHostInterface
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import AgentLifecycleState
from imbue.mngr.primitives import AgentTypeName
from imbue.mngr.primitives import CommandString
from imbue.mngr.primitives import LifecycleProbeResult
from imbue.mngr.primitives import WaitingReason
from imbue.mngr.utils.polling import wait_for
from imbue.mngr.utils.testing import write_executable_script


def test_timestamp_to_datetime_returns_none_for_none() -> None:
    assert timestamp_to_datetime(None) is None


def test_timestamp_to_datetime_converts_valid_timestamp() -> None:
    result = timestamp_to_datetime(1700000000)
    assert result is not None
    assert result.tzinfo == timezone.utc
    assert result.year == 2023


def test_timestamp_to_datetime_returns_none_for_invalid() -> None:
    result = timestamp_to_datetime(-99999999999999)
    assert result is None


def test_timestamp_to_datetime_returns_none_past_the_end_of_time() -> None:
    """A timestamp too large for the platform's time_t raises OverflowError, not ValueError."""
    assert timestamp_to_datetime(99999999999999999999) is None


def test_lifecycle_stopped_when_no_tmux_info() -> None:
    assert (
        determine_lifecycle_probe_result(
            None,
            False,
            is_blocked_on_dialog=False,
            expected_process_name="claude",
            ps_output="",
        ).state
        == AgentLifecycleState.STOPPED
    )


def test_lifecycle_stopped_when_malformed_tmux_info() -> None:
    assert (
        determine_lifecycle_probe_result(
            "bad",
            False,
            is_blocked_on_dialog=False,
            expected_process_name="claude",
            ps_output="",
        ).state
        == AgentLifecycleState.STOPPED
    )


def test_lifecycle_done_when_pane_dead() -> None:
    assert (
        determine_lifecycle_probe_result(
            "1|bash|123",
            False,
            is_blocked_on_dialog=False,
            expected_process_name="claude",
            ps_output="",
        ).state
        == AgentLifecycleState.DONE
    )


def test_lifecycle_running_when_command_matches_and_active() -> None:
    assert (
        determine_lifecycle_probe_result(
            "0|claude|123",
            True,
            is_blocked_on_dialog=False,
            expected_process_name="claude",
            ps_output="",
        ).state
        == AgentLifecycleState.RUNNING
    )


def test_lifecycle_waiting_when_command_matches_and_not_active() -> None:
    assert (
        determine_lifecycle_probe_result(
            "0|claude|123",
            False,
            is_blocked_on_dialog=False,
            expected_process_name="claude",
            ps_output="",
        ).state
        == AgentLifecycleState.WAITING
    )


def test_lifecycle_running_when_descendant_matches() -> None:
    ps_output = "100 1 init\n200 123 bash\n300 200 claude\n"
    assert (
        determine_lifecycle_probe_result(
            "0|bash|123",
            True,
            is_blocked_on_dialog=False,
            expected_process_name="claude",
            ps_output=ps_output,
        ).state
        == AgentLifecycleState.RUNNING
    )


def test_lifecycle_done_when_non_shell_descendant_but_foreground_is_shell_known_type() -> None:
    """A known-type agent whose process is gone but whose pane has dropped to a shell
    prompt is DONE, even with a non-shell descendant still running.

    Every real claude agent keeps mngr's own in-pane helpers (transcript streamers,
    background-task script -- each a `sleep` loop) running as descendants. After the
    agent process is killed (ctrl-c / crash / OOM shed) those linger, so a non-shell
    descendant must NOT be read as "replaced by another program" when the foreground
    is a shell. Only a non-shell *foreground* means a real replacement.
    """
    ps_output = "200 123 python3\n"
    assert (
        determine_lifecycle_probe_result(
            "0|bash|123",
            True,
            is_blocked_on_dialog=False,
            expected_process_name="claude",
            ps_output=ps_output,
        ).state
        == AgentLifecycleState.DONE
    )


def test_lifecycle_done_when_shell_only() -> None:
    assert (
        determine_lifecycle_probe_result(
            "0|bash|123",
            True,
            is_blocked_on_dialog=False,
            expected_process_name="claude",
            ps_output="",
        ).state
        == AgentLifecycleState.DONE
    )


def test_lifecycle_replaced_when_unknown_command_and_pane_not_shell() -> None:
    """REPLACED when pane_current_command is unknown and pane PID's own process is not a shell."""
    ps_output = "123 1 python3\n"
    assert (
        determine_lifecycle_probe_result(
            "0|python3|123",
            True,
            is_blocked_on_dialog=False,
            expected_process_name="claude",
            ps_output=ps_output,
        ).state
        == AgentLifecycleState.REPLACED
    )


def test_lifecycle_replaced_when_unknown_command_and_pane_pid_not_in_ps() -> None:
    """REPLACED when pane_current_command is unknown and pane PID is not found in ps."""
    assert (
        determine_lifecycle_probe_result(
            "0|python3|123",
            True,
            is_blocked_on_dialog=False,
            expected_process_name="claude",
            ps_output="",
        ).state
        == AgentLifecycleState.REPLACED
    )


def test_lifecycle_done_when_modified_process_title_and_pane_is_shell() -> None:
    """DONE when tmux reports a modified title (e.g. version string) but pane PID is a shell.

    Claude Code sets its process title to its version (e.g. "2.1.73"), which tmux
    reports as pane_current_command. After claude exits, the shell prompt returns
    but tmux may briefly still report the stale title. The pane PID's own comm
    from ps ("bash") is the authoritative source.
    """
    ps_output = "123 1 bash\n"
    assert (
        determine_lifecycle_probe_result(
            "0|2.1.73|123",
            False,
            is_blocked_on_dialog=False,
            expected_process_name="claude",
            ps_output=ps_output,
        ).state
        == AgentLifecycleState.DONE
    )


def test_lifecycle_running_unknown_when_non_shell_descendant_and_unknown_type() -> None:
    ps_output = "200 123 python3\n"
    assert (
        determine_lifecycle_probe_result(
            "0|bash|123",
            True,
            is_blocked_on_dialog=False,
            expected_process_name="claude",
            ps_output=ps_output,
            is_agent_type_known=False,
        ).state
        == AgentLifecycleState.RUNNING_UNKNOWN_AGENT_TYPE
    )


def test_lifecycle_running_unknown_when_pane_not_shell_and_unknown_type() -> None:
    ps_output = "123 1 python3\n"
    assert (
        determine_lifecycle_probe_result(
            "0|python3|123",
            True,
            is_blocked_on_dialog=False,
            expected_process_name="claude",
            ps_output=ps_output,
            is_agent_type_known=False,
        ).state
        == AgentLifecycleState.RUNNING_UNKNOWN_AGENT_TYPE
    )


def test_lifecycle_running_unknown_when_pane_pid_not_in_ps_and_unknown_type() -> None:
    assert (
        determine_lifecycle_probe_result(
            "0|python3|123",
            True,
            is_blocked_on_dialog=False,
            expected_process_name="claude",
            ps_output="",
            is_agent_type_known=False,
        ).state
        == AgentLifecycleState.RUNNING_UNKNOWN_AGENT_TYPE
    )


def test_lifecycle_replaced_when_non_shell_foreground_and_known_type() -> None:
    """A known-type agent with a non-shell process in the *foreground* (pane comm is
    not a shell) is genuinely REPLACED -- distinct from a non-shell *descendant* under
    a shell prompt, which is DONE (see the test above)."""
    ps_output = "123 1 python3\n"
    assert (
        determine_lifecycle_probe_result(
            "0|python3|123",
            True,
            is_blocked_on_dialog=False,
            expected_process_name="claude",
            ps_output=ps_output,
            is_agent_type_known=True,
        ).state
        == AgentLifecycleState.REPLACED
    )


def test_lifecycle_replaced_when_non_shell_foreground_child_and_known_type() -> None:
    """A known-type agent whose pane shell has a non-shell *foreground* child is
    REPLACED, not DONE.

    This is the common takeover shape: the pane's root process is still the shell
    (so its ps comm is a shell), but another program runs in the foreground -- e.g.
    a window deliberately held by `sleep infinity && claude`, or a user who ctrl-c'd
    the agent and launched something else. tmux reports the foreground child as
    pane_current_command, which is what distinguishes this from a pane sitting at a
    bare prompt with only *background* helpers left (DONE, see above). Messaging
    treats DONE as revivable and tears the session down, so misreading this as DONE
    would destroy the occupying program.
    """
    ps_output = "123 1 bash\n200 123 sleep\n"
    assert (
        determine_lifecycle_probe_result(
            "0|sleep|123",
            True,
            is_blocked_on_dialog=False,
            expected_process_name="claude",
            ps_output=ps_output,
            is_agent_type_known=True,
        ).state
        == AgentLifecycleState.REPLACED
    )


def test_lifecycle_done_when_shell_and_unknown_type() -> None:
    """Unknown type does not affect DONE state (shell in pane means agent exited)."""
    assert (
        determine_lifecycle_probe_result(
            "0|bash|123",
            True,
            is_blocked_on_dialog=False,
            expected_process_name="claude",
            ps_output="",
            is_agent_type_known=False,
        ).state
        == AgentLifecycleState.DONE
    )


def test_lifecycle_waiting_when_modified_title_and_expected_in_descendants() -> None:
    """WAITING when tmux reports version string but claude is running as descendant."""
    ps_output = "123 1 bash\n456 123 claude\n"
    assert (
        determine_lifecycle_probe_result(
            "0|2.1.73|123",
            False,
            is_blocked_on_dialog=False,
            expected_process_name="claude",
            ps_output=ps_output,
        ).state
        == AgentLifecycleState.WAITING
    )


def test_pid_is_claude_descendant_when_running() -> None:
    """The returned PID is the descendant whose comm matches the expected process."""
    ps_output = "100 1 init\n200 123 bash\n300 200 claude\n"
    probe = determine_lifecycle_probe_result(
        "0|bash|123",
        True,
        is_blocked_on_dialog=False,
        expected_process_name="claude",
        ps_output=ps_output,
    )
    assert probe.state == AgentLifecycleState.RUNNING
    assert probe.pid == 300


def test_pid_is_pane_pid_when_process_runs_directly_in_pane() -> None:
    """When claude is the pane's own top process (not under a shell), its PID is the pane PID."""
    ps_output = "123 1 claude\n"
    probe = determine_lifecycle_probe_result(
        "0|claude|123",
        True,
        is_blocked_on_dialog=False,
        expected_process_name="claude",
        ps_output=ps_output,
    )
    assert probe.state == AgentLifecycleState.RUNNING
    assert probe.pid == 123


def test_pid_found_when_title_modified_and_claude_is_descendant() -> None:
    """A modified tmux title still yields the claude PID from the ps tree (WAITING here)."""
    ps_output = "123 1 bash\n456 123 claude\n"
    probe = determine_lifecycle_probe_result(
        "0|2.1.73|123",
        False,
        is_blocked_on_dialog=False,
        expected_process_name="claude",
        ps_output=ps_output,
    )
    assert probe.state == AgentLifecycleState.WAITING
    assert probe.pid == 456


# Under gVisor, ps lists a process that is exiting mid-read with pid 0. Here that is the
# agent's short-lived `wc`: taken as a real pid it makes pid 1 -- an ancestor of the
# agent's own pane -- look like a descendant of the pane.
_PS_OUTPUT_WITH_EXITING_PROCESS_AT_PID_ZERO = (
    "1 0 sh\n69 1 tmux:\n123 69 bash\n456 123 claude\n789 456 bash\n0 789 wc\n900 0 python3\n"
)


def test_lifecycle_probe_ignores_an_exiting_process_listed_with_pid_zero() -> None:
    """A process reachable from the pane only through a pid-0 line is not the agent's: the probe is DONE."""
    probe = determine_lifecycle_probe_result(
        "0|bash|123",
        False,
        is_blocked_on_dialog=False,
        expected_process_name="python3",
        ps_output=_PS_OUTPUT_WITH_EXITING_PROCESS_AT_PID_ZERO,
    )
    assert probe.state == AgentLifecycleState.DONE
    assert probe.pid is None


def test_lifecycle_probe_terminates_when_the_parent_links_form_a_cycle_through_the_pane() -> None:
    probe = determine_lifecycle_probe_result(
        "0|bash|123",
        False,
        is_blocked_on_dialog=False,
        expected_process_name="claude",
        ps_output="123 300 bash\n200 123 sleep\n300 200 sleep\n",
    )
    assert probe.state == AgentLifecycleState.DONE
    assert probe.pid is None


def test_pid_none_when_stopped() -> None:
    probe = determine_lifecycle_probe_result(
        None,
        False,
        is_blocked_on_dialog=False,
        expected_process_name="claude",
        ps_output="",
    )
    assert probe.state == AgentLifecycleState.STOPPED
    assert probe.pid is None


def test_pid_none_when_done() -> None:
    probe = determine_lifecycle_probe_result(
        "1|bash|123",
        False,
        is_blocked_on_dialog=False,
        expected_process_name="claude",
        ps_output="",
    )
    assert probe.state == AgentLifecycleState.DONE
    assert probe.pid is None


def test_pid_none_when_replaced() -> None:
    """A non-shell foreground is REPLACED and carries no main PID."""
    ps_output = "123 1 python3\n"
    probe = determine_lifecycle_probe_result(
        "0|python3|123",
        True,
        is_blocked_on_dialog=False,
        expected_process_name="claude",
        ps_output=ps_output,
    )
    assert probe.state == AgentLifecycleState.REPLACED
    assert probe.pid is None


# macOS ps, whose comm is argv[0]: the agent and its pane's shell are each listed by full path.
_MACOS_PS_OUTPUT_WITH_THE_AGENT_LISTED_BY_FULL_PATH: Final[str] = (
    "12434     1 tmux\n"
    "12435 12434 /bin/zsh\n"
    "12939 12435 bash\n"
    "12950 12435 /Users/alice/.local/bin/claude\n"
    "12964 12939 bash\n"
    "13739 12939 sleep\n"
    "14435 12964 sleep\n"
    "14451 12950 /bin/zsh\n"
    "84131 12950 caffeinate\n"
)

# The same macOS pane once the agent has exited: only mngr's in-pane helpers remain under the shell.
_MACOS_PS_OUTPUT_AFTER_THE_AGENT_EXITED: Final[str] = (
    "12434     1 tmux\n"
    "12435 12434 /bin/zsh\n"
    "12939 12435 bash\n"
    "12964 12939 bash\n"
    "13739 12939 sleep\n"
    "14435 12964 sleep\n"
)

# Linux ps, whose comm is the executable's file name cut to 15 characters, for programs launched by full path:
# /usr/local/bin/claude and /usr/local/bin/my-very-long-agent-name.
_LINUX_PS_OUTPUT_WITH_PROGRAMS_LAUNCHED_BY_FULL_PATH: Final[str] = (
    "      1       0 bash\n"
    "      9       1 bash\n"
    "     11       9 bash\n"
    "     12       9 my-very-long-ag\n"
    "     13       9 claude\n"
    "     14      11 sleep\n"
)


def test_lifecycle_running_when_macos_ps_lists_the_agent_by_its_full_path() -> None:
    probe = determine_lifecycle_probe_result(
        "0|2.1.321|12435",
        True,
        is_blocked_on_dialog=False,
        expected_process_name="claude",
        ps_output=_MACOS_PS_OUTPUT_WITH_THE_AGENT_LISTED_BY_FULL_PATH,
    )
    assert probe.state == AgentLifecycleState.RUNNING
    assert probe.pid == 12950


@pytest.mark.parametrize(
    ("expected_process_name", "expected_state", "expected_pid"),
    [
        ("claude", AgentLifecycleState.RUNNING, 13),
        ("codex", AgentLifecycleState.REPLACED, None),
    ],
    ids=["the-agent", "another-program"],
)
def test_lifecycle_reads_linux_ps_names_of_programs_launched_by_full_path(
    expected_process_name: str, expected_state: AgentLifecycleState, expected_pid: int | None
) -> None:
    probe = determine_lifecycle_probe_result(
        "0|claude|9",
        True,
        is_blocked_on_dialog=False,
        expected_process_name=expected_process_name,
        ps_output=_LINUX_PS_OUTPUT_WITH_PROGRAMS_LAUNCHED_BY_FULL_PATH,
    )
    assert probe.state == expected_state
    assert probe.pid == expected_pid


@pytest.mark.parametrize(
    "agent_comm",
    [
        "claude",
        "/Users/alice/.local/bin/claude",
        "/Volumes/Work Disk/bin/claude",
        "./claude",
    ],
    ids=["plain-name", "full-path", "full-path-with-a-space", "relative-path"],
)
def test_lifecycle_waiting_when_the_agent_comm_is_its_name_or_a_path_to_it(agent_comm: str) -> None:
    probe = determine_lifecycle_probe_result(
        "0|2.1.321|123",
        False,
        is_blocked_on_dialog=False,
        expected_process_name="claude",
        ps_output=f"123 1 /bin/zsh\n456 123 {agent_comm}\n",
    )
    assert probe.state == AgentLifecycleState.WAITING
    assert probe.pid == 456


@pytest.mark.parametrize(
    ("foreground_command", "other_program_comm"),
    [
        ("vim", "/usr/bin/vim"),
        ("node", "/opt/claude/bin/node"),
        ("node", "/Users/alice/claude code/bin/node"),
        ("claude helper", "/Applications/Tools/claude helper"),
        ("claude-wrapper", "/usr/local/bin/claude-wrapper"),
    ],
    ids=[
        "full-path",
        "directory-named-as-the-agent",
        "directory-starting-with-the-agent-name-and-a-space",
        "file-starting-with-the-agent-name-and-a-space",
        "file-starting-with-the-agent-name",
    ],
)
@pytest.mark.parametrize(
    ("is_agent_type_known", "expected_state"),
    [
        (True, AgentLifecycleState.REPLACED),
        (False, AgentLifecycleState.RUNNING_UNKNOWN_AGENT_TYPE),
    ],
    ids=["known-type", "unknown-type"],
)
def test_lifecycle_replaced_when_another_program_holds_the_pane_whatever_its_comm_looks_like(
    foreground_command: str,
    other_program_comm: str,
    is_agent_type_known: bool,
    expected_state: AgentLifecycleState,
) -> None:
    probe = determine_lifecycle_probe_result(
        f"0|{foreground_command}|12435",
        True,
        is_blocked_on_dialog=False,
        expected_process_name="claude",
        ps_output=f"{_MACOS_PS_OUTPUT_AFTER_THE_AGENT_EXITED}12950 12435 {other_program_comm}\n",
        is_agent_type_known=is_agent_type_known,
    )
    assert probe.state == expected_state
    assert probe.pid is None


def test_lifecycle_done_when_macos_pane_is_back_at_a_shell_listed_by_full_path() -> None:
    probe = determine_lifecycle_probe_result(
        "0|zsh|12435",
        False,
        is_blocked_on_dialog=False,
        expected_process_name="claude",
        ps_output=_MACOS_PS_OUTPUT_AFTER_THE_AGENT_EXITED,
    )
    assert probe.state == AgentLifecycleState.DONE
    assert probe.pid is None


@pytest.mark.parametrize(
    ("tmux_info", "is_agent_type_known", "expected_state"),
    [
        ("0|2.1.321|12435", True, AgentLifecycleState.REPLACED),
        ("0|zsh|12435", False, AgentLifecycleState.RUNNING_UNKNOWN_AGENT_TYPE),
    ],
    ids=["known-type-with-a-stale-foreground", "unknown-type"],
)
def test_lifecycle_does_not_count_a_shell_listed_by_full_path_as_a_shell(
    tmux_info: str, is_agent_type_known: bool, expected_state: AgentLifecycleState
) -> None:
    probe = determine_lifecycle_probe_result(
        tmux_info,
        False,
        is_blocked_on_dialog=False,
        expected_process_name="claude",
        ps_output="12435 12434 /bin/zsh\n14451 12435 /bin/zsh\n",
        is_agent_type_known=is_agent_type_known,
    )
    assert probe.state == expected_state


_NPM_CODEX_BINARY_PATH: Final[str] = (
    "/usr/local/lib/node_modules/@openai/codex/node_modules/@openai/codex-darwin-arm64"
    "/vendor/aarch64-apple-darwin/bin/codex"
)

# macOS ps for a codex that its npm launcher runs as a child.
_MACOS_PS_OUTPUT_WITH_CODEX_UNDER_ITS_NODE_LAUNCHER: Final[str] = (
    "31445 29240 /bin/zsh\n"
    "32042 31445 bash\n"
    "32067 32042 bash\n"
    "32837 31445 node\n"
    f"32838 32837 {_NPM_CODEX_BINARY_PATH}\n"
    "33806 32067 sleep\n"
)

# macOS ps for a codex that its npm launcher became in place.
_MACOS_PS_OUTPUT_WITH_CODEX_IN_PLACE_OF_ITS_NODE_LAUNCHER: Final[str] = (
    "28752 29240 /bin/zsh\n"
    "29295 28752 bash\n"
    "29323 29295 bash\n"
    f"30730 28752 {_NPM_CODEX_BINARY_PATH}\n"
    "33866 29323 sleep\n"
)

# macOS ps for an agy started by full path.
_MACOS_PS_OUTPUT_WITH_AGY_STARTED_BY_FULL_PATH: Final[str] = (
    "25872 24066 /bin/zsh\n26704 25872 bash\n26713 25872 /Users/alice/bin/agy\n"
)

# macOS ps for an agy started by name while its updater, a child it starts by full path, runs.
_MACOS_PS_OUTPUT_WITH_AGY_AND_ITS_UPDATER_CHILD: Final[str] = (
    "64514 64513 /bin/zsh\n65121 64514 bash\n65132 64514 agy\n65527 65132 /Users/alice/.local/bin/agy\n"
)

# macOS ps for a pi binary that a wrapper script started by full path.
_MACOS_PS_OUTPUT_WITH_PI_UNDER_A_WRAPPER_SCRIPT: Final[str] = (
    "44526  6721 /bin/zsh\n44590 44526 /bin/sh\n44592 44590 tee\n44643 44590 /opt/pi/pi\n"
)

# macOS ps for an opencode server and client that its launch script started by full path.
_MACOS_PS_OUTPUT_WITH_OPENCODE_UNDER_ITS_LAUNCH_SCRIPT: Final[str] = (
    " 3703     1 /bin/zsh\n"
    " 4269  3703 bash\n"
    " 4281  4269 /Users/alice/.opencode/bin/opencode\n"
    " 4393  4269 bash\n"
    " 4394  4269 /Users/alice/.opencode/bin/opencode\n"
    " 9956  4393 sleep\n"
)

# macOS ps for a grok that re-executed itself by full path under its launch script.
_MACOS_PS_OUTPUT_WITH_GROK_RE_EXECUTED_BY_FULL_PATH: Final[str] = (
    "46273 25600 /bin/zsh\n"
    "46888 46273 bash\n"
    "46902 46888 bash\n"
    "46927 46888 /Users/alice/.grok/bin/grok\n"
    "46959 46902 python3\n"
    "46984 46902 bash\n"
    "47008 46902 sleep\n"
)


@pytest.mark.parametrize(
    ("tmux_info", "ps_output", "expected_process_name", "expected_pid"),
    [
        ("0|node|31445", _MACOS_PS_OUTPUT_WITH_CODEX_UNDER_ITS_NODE_LAUNCHER, "codex", 32838),
        ("0|codex|28752", _MACOS_PS_OUTPUT_WITH_CODEX_IN_PLACE_OF_ITS_NODE_LAUNCHER, "codex", 30730),
        ("0|zsh|25872", _MACOS_PS_OUTPUT_WITH_AGY_STARTED_BY_FULL_PATH, "agy", 26713),
        ("0|agy|64514", _MACOS_PS_OUTPUT_WITH_AGY_AND_ITS_UPDATER_CHILD, "agy", 65132),
        ("0|bash|44526", _MACOS_PS_OUTPUT_WITH_PI_UNDER_A_WRAPPER_SCRIPT, "pi", 44643),
        ("0|bash|3703", _MACOS_PS_OUTPUT_WITH_OPENCODE_UNDER_ITS_LAUNCH_SCRIPT, "opencode", 4281),
        ("0|bash|46273", _MACOS_PS_OUTPUT_WITH_GROK_RE_EXECUTED_BY_FULL_PATH, "grok", 46927),
    ],
    ids=[
        "codex-under-its-node-launcher",
        "codex-in-place-of-its-node-launcher",
        "agy-suspended-under-its-shell",
        "agy-with-its-updater-child",
        "pi-under-a-wrapper-script",
        "opencode-under-its-launch-script",
        "grok-re-executed-under-its-launch-script",
    ],
)
def test_lifecycle_waiting_under_the_pid_of_an_agent_as_macos_ps_lists_each_harness(
    tmux_info: str, ps_output: str, expected_process_name: str, expected_pid: int
) -> None:
    probe = determine_lifecycle_probe_result(
        tmux_info,
        False,
        is_blocked_on_dialog=False,
        expected_process_name=expected_process_name,
        ps_output=ps_output,
    )
    assert probe.state == AgentLifecycleState.WAITING
    assert probe.pid == expected_pid


# Linux ps for a grok 2.0.9 that re-executed itself; `comm` holds the first 15 characters of agent-host-2.0.9-linux-aarch64.
_LINUX_PS_OUTPUT_WITH_GROK_RE_EXECUTED_FROM_ITS_VERSIONED_FILE: Final[str] = (
    "    371       1 tmux: server\n    372     371 bash\n  11962     372 agent-host-2.0.\n  12292   11962 sh\n"
)


@pytest.mark.parametrize(
    ("ps_output", "alternate_process_name_prefixes", "expected_state", "expected_pid"),
    [
        (
            _LINUX_PS_OUTPUT_WITH_GROK_RE_EXECUTED_FROM_ITS_VERSIONED_FILE,
            ("agent-host-",),
            AgentLifecycleState.WAITING,
            11962,
        ),
        (_LINUX_PS_OUTPUT_WITH_GROK_RE_EXECUTED_FROM_ITS_VERSIONED_FILE, (), AgentLifecycleState.DONE, None),
        (
            "372 371 bash\n375 372 /home/user/.grok/downloads/agent-host-2.0.9-linux-aarch64\n",
            ("agent-host-",),
            AgentLifecycleState.WAITING,
            375,
        ),
        ("372 371 bash\n375 372 my-agent-host-2.0.\n", ("agent-host-",), AgentLifecycleState.DONE, None),
    ],
    ids=["declared-prefix", "undeclared-prefix", "path-to-a-file-with-a-declared-prefix", "prefix-inside-the-name"],
)
def test_lifecycle_takes_a_process_under_another_name_for_the_agent_only_when_a_declared_prefix_starts_it(
    ps_output: str,
    alternate_process_name_prefixes: tuple[str, ...],
    expected_state: AgentLifecycleState,
    expected_pid: int | None,
) -> None:
    probe = determine_lifecycle_probe_result(
        "0|bash|372",
        False,
        is_blocked_on_dialog=False,
        expected_process_name="grok",
        ps_output=ps_output,
        alternate_process_name_prefixes=alternate_process_name_prefixes,
    )
    assert probe.state == expected_state
    assert probe.pid == expected_pid


@pytest.mark.parametrize(
    ("ps_output", "expected_pid"),
    [(None, None), ("4242 1 agent-host-2.0.\n", 4242)],
    ids=["without-a-process-table", "with-a-process-table"],
)
def test_lifecycle_waiting_when_tmux_reports_a_name_with_an_alternate_prefix_in_the_foreground(
    ps_output: str | None, expected_pid: int | None
) -> None:
    probe = determine_lifecycle_probe_result(
        "0|agent-host-2.0.|4242",
        False,
        is_blocked_on_dialog=False,
        expected_process_name="grok",
        ps_output=ps_output,
        alternate_process_name_prefixes=("agent-host-",),
    )
    assert probe == LifecycleProbeResult(state=AgentLifecycleState.WAITING, pid=expected_pid)


def test_descendant_names_keep_a_path_whole_and_any_other_comm_as_its_first_word() -> None:
    ps_output = "100 1 bash\n200 100 /Applications/Some App/tool\n300 100 tmux: server\n400 100 /bin/zsh\n"
    assert get_descendant_process_names("100", ps_output) == ["/Applications/Some App/tool", "tmux:", "/bin/zsh"]


def test_descendant_names_returns_empty_for_no_children() -> None:
    ps_output = "100 1 init\n200 1 sshd\n"
    result = get_descendant_process_names("999", ps_output)
    assert result == []


def test_descendant_names_finds_direct_children() -> None:
    ps_output = "100 1 init\n200 100 bash\n300 100 sshd\n"
    result = get_descendant_process_names("100", ps_output)
    assert set(result) == {"bash", "sshd"}


def test_descendant_names_finds_nested_children() -> None:
    ps_output = "100 1 init\n200 100 bash\n300 200 claude\n400 300 node\n"
    result = get_descendant_process_names("100", ps_output)
    assert result == ["bash", "claude", "node"]


def test_descendant_names_ignores_an_exiting_process_listed_with_pid_zero() -> None:
    result = get_descendant_process_names("123", _PS_OUTPUT_WITH_EXITING_PROCESS_AT_PID_ZERO)
    assert result == ["claude", "bash"]


def test_descendant_names_visits_each_process_once_when_the_parent_links_form_a_cycle() -> None:
    ps_output = "100 300 init\n200 100 bash\n300 200 sleep\n"
    result = get_descendant_process_names("100", ps_output)
    assert result == ["bash", "sleep"]


def test_descendant_pids_returns_empty_for_no_children() -> None:
    assert get_descendant_pids("999", "100 1 init\n200 1 sshd\n") == []


def test_descendant_pids_finds_the_whole_tree_and_nothing_outside_it() -> None:
    ps_output = "100 1 bash\n200 100 claude\n300 200 node\n400 100 tee\n500 1 sshd\n600 500 bash\n"
    assert get_descendant_pids("100", ps_output) == ["200", "400", "300"]


def test_descendant_pids_keeps_a_comm_with_spaces() -> None:
    assert get_descendant_pids("100", "100 1 bash\n200 100 tmux: server\n") == ["200"]


def test_descendant_pids_ignores_an_exiting_process_listed_with_pid_zero() -> None:
    assert get_descendant_pids("100", "100 1 bash\n0 100 sleep\n200 100 claude\n") == ["200"]


def test_descendant_pids_visits_each_process_once_when_the_parent_links_form_a_cycle() -> None:
    assert get_descendant_pids("100", "100 300 init\n200 100 bash\n300 200 sleep\n") == ["200", "300"]


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("/usr/bin/my-agent --flag", "my-agent"),
        ("sleep", "sleep"),
        ("( /usr/bin/script.sh session ) &", "script.sh"),
    ],
    ids=["path-with-args", "bare-command", "subshell-wrapped"],
)
def test_resolve_expected_process_name_falls_back_to_the_command_basename(command: str, expected: str) -> None:
    """Without a fixed name on the class, the listing expects what a loaded agent of the type expects."""
    config = MngrConfig.model_construct(agent_types={})
    assert resolve_expected_process_name("custom", CommandString(command), config) == expected


class _FixedProcessNameAgent(AgentInterface):
    """An agent class that always runs as one process, whatever its launch command."""

    fixed_process_name: ClassVar[str | None] = "codex"
    alternate_process_name_prefixes: ClassVar[tuple[str, ...]] = ("codex-file-",)


@pytest.mark.parametrize(
    ("agent_type", "agent_types"),
    [
        ("codex", {}),
        ("my-codex", {AgentTypeName("my-codex"): AgentTypeConfig.model_construct(parent_type=AgentTypeName("codex"))}),
    ],
    ids=["registered-type", "custom-type-with-that-parent"],
)
def test_resolve_expected_process_name_reads_the_registered_class_fixed_name(
    agent_type: str, agent_types: dict[AgentTypeName, AgentTypeConfig]
) -> None:
    """A listing that knows only the type gets the name a loaded agent of the class reports, not the
    launch command's first word (a codex agent's command starts with a backgrounded subshell)."""
    try:
        register_agent_class("codex", _FixedProcessNameAgent)
        config = MngrConfig.model_construct(agent_types=agent_types)
        result = resolve_expected_process_name(
            agent_type, CommandString("( bash codex_background_tasks.sh ) & codex --remote"), config
        )
    finally:
        reset_agent_class_registry()

    assert result == "codex"


def test_resolve_alternate_process_name_prefixes_reads_the_registered_class_of_a_custom_types_parent() -> None:
    custom_config = AgentTypeConfig.model_construct(parent_type=AgentTypeName("codex"))
    config = MngrConfig.model_construct(agent_types={AgentTypeName("my-codex"): custom_config})
    try:
        register_agent_class("codex", _FixedProcessNameAgent)
        result = resolve_alternate_process_name_prefixes("my-codex", config)
    finally:
        reset_agent_class_registry()

    assert result == ("codex-file-",)


def test_resolve_alternate_process_name_prefixes_is_empty_for_a_type_with_no_registered_class() -> None:
    assert resolve_alternate_process_name_prefixes("custom", MngrConfig.model_construct(agent_types={})) == ()


def test_check_agent_type_known_for_registered_type() -> None:
    try:
        register_agent_class("claude", type("FakeClaudeAgent", (), {}))
        config = MngrConfig.model_construct(agent_types={})
        assert check_agent_type_known("claude", config) is True
    finally:
        reset_agent_class_registry()


def test_check_agent_type_known_for_unregistered_type() -> None:
    config = MngrConfig.model_construct(agent_types={})
    assert check_agent_type_known("totally-unknown-type-xyz", config) is False


def test_check_agent_type_known_for_custom_type_with_registered_parent() -> None:
    try:
        register_agent_class("claude", type("FakeClaudeAgent", (), {}))
        custom_config = AgentTypeConfig.model_construct(parent_type=AgentTypeName("claude"))
        config = MngrConfig.model_construct(agent_types={AgentTypeName("my-claude"): custom_config})
        assert check_agent_type_known("my-claude", config) is True
    finally:
        reset_agent_class_registry()


def test_check_agent_type_known_for_custom_type_with_unregistered_parent() -> None:
    custom_config = AgentTypeConfig.model_construct(parent_type=AgentTypeName("totally-unknown-parent-xyz"))
    config = MngrConfig.model_construct(agent_types={AgentTypeName("my-custom"): custom_config})
    assert check_agent_type_known("my-custom", config) is False


def _get_safe_directories() -> list[str]:
    """Read safe.directory entries from the global gitconfig.

    Reads from ``~/.gitconfig`` in the fake HOME (created by the
    ``setup_git_config`` fixture via ``isolate_git``).
    """
    result = subprocess.run(
        ["git", "config", "--global", "--get-all", "safe.directory"],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return []
    return result.stdout.strip().splitlines()


def test_add_safe_directory_on_remote_adds_entry_for_non_local_host(setup_git_config: None) -> None:
    """Test that add_safe_directory_on_remote writes to gitconfig for non-local hosts."""
    host = cast(OnlineHostInterface, FakeHost(is_local=False))
    target_path = Path("/some/agent/workdir")

    add_safe_directory_on_remote(host, target_path)

    safe_dirs = _get_safe_directories()
    assert str(target_path) in safe_dirs


def test_add_safe_directory_on_remote_is_noop_for_local_host(setup_git_config: None) -> None:
    """Test that add_safe_directory_on_remote does nothing for local hosts."""
    host = cast(OnlineHostInterface, FakeHost(is_local=True))
    target_path = Path("/some/agent/workdir")

    add_safe_directory_on_remote(host, target_path)

    safe_dirs = _get_safe_directories()
    assert str(target_path) not in safe_dirs


def test_symlink_on_host_symlinks_even_when_source_absent(local_host: OnlineHostInterface, tmp_path: Path) -> None:
    """symlink_on_host creates a (dangling) symlink to a not-yet-existing source, and a write goes through it."""
    source = tmp_path / "real" / "tok"
    dest = tmp_path / "agent" / "tok"

    symlink_on_host(local_host, source, dest, ensure_source_parent=True)

    assert dest.is_symlink()
    assert Path(os.readlink(dest)) == source
    # Dangling: source not created yet; ensure_source_parent created the shared parent dir.
    assert not dest.exists()
    assert source.parent.is_dir()
    # A write through the dangling symlink creates the source (the write-through property).
    dest.write_text("tok-data")
    assert source.read_text() == "tok-data"


def test_copy_on_host_copies_existing_source(local_host: OnlineHostInterface, tmp_path: Path) -> None:
    source = tmp_path / "real" / "tok"
    source.parent.mkdir(parents=True)
    source.write_text("secret")
    dest = tmp_path / "agent" / "tok"

    result = copy_on_host(local_host, source, dest)

    assert result is True
    assert not dest.is_symlink()
    assert dest.read_text() == "secret"
    assert (dest.stat().st_mode & 0o777) == 0o600


def test_copy_on_host_skips_when_source_absent(local_host: OnlineHostInterface, tmp_path: Path) -> None:
    source = tmp_path / "real" / "missing"
    dest = tmp_path / "agent" / "tok"

    result = copy_on_host(local_host, source, dest)

    assert result is False
    assert not dest.exists()


def test_build_ssh_transport_command_with_known_hosts_uses_strict_checking() -> None:
    result = build_ssh_transport_command(
        key_path=Path("/tmp/test_key"),
        port=2222,
        known_hosts_file=Path("/tmp/known_hosts"),
    )
    assert "ssh" in result
    assert "-i /tmp/test_key" in result
    assert "-p 2222" in result
    # Double-quoted for ssh: UserKnownHostsFile is a whitespace-separated list.
    assert "-o UserKnownHostsFile='\"/tmp/known_hosts\"'" in result
    assert "-o StrictHostKeyChecking=yes" in result
    assert "-o IdentitiesOnly=yes" in result
    assert "-o IdentityAgent=none" in result


def test_build_ssh_transport_command_without_known_hosts_uses_strict_checking() -> None:
    result = build_ssh_transport_command(
        key_path=Path("/tmp/test_key"),
        port=22,
        known_hosts_file=None,
    )
    assert "-o StrictHostKeyChecking=yes" in result
    assert "-o IdentitiesOnly=yes" in result
    assert "-o IdentityAgent=none" in result
    assert "UserKnownHostsFile" not in result


def test_build_ssh_transport_command_quotes_key_path_with_spaces() -> None:
    result = build_ssh_transport_command(
        key_path=Path("/path with spaces/key"),
        port=22,
        known_hosts_file=None,
    )
    assert "'/path with spaces/key'" in result


def test_build_ssh_transport_command_quotes_known_hosts_path_with_spaces() -> None:
    result = build_ssh_transport_command(
        key_path=Path("/tmp/key"),
        port=22,
        known_hosts_file=Path("/path with spaces/known_hosts"),
    )
    # The shell is the first parser: the option must survive its split as one
    # argument.
    parsed = shlex.split(result)
    option = next(arg for arg in parsed if arg.startswith("UserKnownHostsFile="))

    # ssh is the second, and splits on whitespace itself, so the value it sees
    # has to carry its own quotes.
    assert option == 'UserKnownHostsFile="/path with spaces/known_hosts"', option


def _make_host_with_known_hosts(known_hosts_file: str | None) -> OnlineHostInterface:
    """Create a minimal host-like object with the connector data needed for get_ssh_known_hosts_file."""
    data: dict[str, str] = {}
    if known_hosts_file is not None:
        data["ssh_known_hosts_file"] = known_hosts_file
    pyinfra_host = types.SimpleNamespace(data=data)
    connector = types.SimpleNamespace(host=pyinfra_host)
    return cast(OnlineHostInterface, types.SimpleNamespace(connector=connector))


def test_get_ssh_known_hosts_file_returns_path_when_configured() -> None:
    host = _make_host_with_known_hosts("/tmp/known_hosts")
    result = get_ssh_known_hosts_file(host)
    assert result == Path("/tmp/known_hosts")


def test_get_ssh_known_hosts_file_returns_none_when_not_configured() -> None:
    host = _make_host_with_known_hosts(None)
    result = get_ssh_known_hosts_file(host)
    assert result is None


def test_get_ssh_known_hosts_file_returns_none_for_dev_null() -> None:
    host = _make_host_with_known_hosts("/dev/null")
    result = get_ssh_known_hosts_file(host)
    assert result is None


# classify_waiting_reason tests


@pytest.mark.parametrize(
    "is_active, is_blocked, expected",
    [
        # Idle (turn over): END_OF_TURN regardless of a stranded permission marker.
        (False, False, WaitingReason.END_OF_TURN),
        (False, True, WaitingReason.END_OF_TURN),
        # In a turn: PERMISSIONS only while genuinely blocked, else actively running.
        (True, True, WaitingReason.PERMISSIONS),
        (True, False, None),
    ],
)
def test_classify_waiting_reason(is_active: bool, is_blocked: bool, expected: WaitingReason | None) -> None:
    """The shared gating rule behind every agent plugin's waiting_reason field
    generator: PERMISSIONS is gated on is_active, so a stranded permission marker
    (active absent) never yields PERMISSIONS."""
    assert classify_waiting_reason(is_active, is_blocked) == expected


@pytest.mark.parametrize(
    ("is_active", "is_blocked", "expected"),
    [
        # An agent in a turn is RUNNING only while it is making progress.
        (True, False, AgentLifecycleState.RUNNING),
        (True, True, AgentLifecycleState.WAITING),
        # Out of a turn it is WAITING either way; a stranded block marker cannot change that.
        (False, False, AgentLifecycleState.WAITING),
        (False, True, AgentLifecycleState.WAITING),
    ],
)
def test_blocked_on_dialog_reports_waiting(is_active: bool, is_blocked: bool, expected: AgentLifecycleState) -> None:
    probe = determine_lifecycle_probe_result(
        "0|claude|123",
        is_active,
        is_blocked_on_dialog=is_blocked,
        expected_process_name="claude",
        ps_output="",
    )
    assert probe.state == expected


def test_blocked_on_dialog_keeps_the_pid() -> None:
    """The pid is populated for RUNNING and WAITING alike, so a block must not drop it."""
    ps_output = "123 1 bash\n456 123 claude\n"
    probe = determine_lifecycle_probe_result(
        "0|claude|123",
        True,
        is_blocked_on_dialog=True,
        expected_process_name="claude",
        ps_output=ps_output,
    )
    assert probe.state == AgentLifecycleState.WAITING
    assert probe.pid == 456


def test_blocked_on_dialog_has_no_default() -> None:
    """The signal is required, so a caller cannot silently omit it."""
    with pytest.raises(TypeError):
        determine_lifecycle_probe_result(  # ty: ignore[missing-argument]
            "0|claude|123",
            True,
            expected_process_name="claude",
            ps_output="",
        )


@pytest.mark.parametrize(
    ("tmux_info", "expected"),
    [
        # No session, and a pane whose process has exited, need no process table to settle.
        (None, LifecycleProbeResult(state=AgentLifecycleState.STOPPED)),
        ("1|bash|4242", LifecycleProbeResult(state=AgentLifecycleState.DONE)),
        # tmux's own report of the foreground settles a live pane, though without a PID.
        ("0|claude|4242", LifecycleProbeResult(state=AgentLifecycleState.WAITING)),
        # A shell foreground may hide the agent below it, which only the process table could show.
        ("0|bash|4242", LifecycleProbeResult(state=AgentLifecycleState.UNKNOWN)),
    ],
)
def test_lifecycle_without_a_process_table_settles_only_what_tmux_shows(
    tmux_info: str | None, expected: LifecycleProbeResult
) -> None:
    probe = determine_lifecycle_probe_result(
        tmux_info,
        is_active=False,
        is_blocked_on_dialog=False,
        expected_process_name="claude",
        ps_output=None,
    )
    assert probe == expected


def test_lifecycle_snapshot_finds_an_agents_session_by_its_id_stamp_before_its_name() -> None:
    """A renamed agent's session carries its id under the new name, while a stale session may hold the old name."""
    agent_id = AgentId.generate()
    panes = parse_tmux_pane_listings(
        f"mngr-renamed::MNGR::{agent_id}::MNGR::agent::MNGR::0|claude|4242\n"
        "mngr-original::MNGR::::MNGR::agent::MNGR::0|bash|4343\n"
    )

    assert find_agent_session_name(panes, agent_id, "mngr-original") == "mngr-renamed"
    assert find_agent_session_name(panes, AgentId.generate(), "mngr-original") == "mngr-original"
    assert find_agent_session_name(panes, AgentId.generate(), "mngr-gone") is None


def _write_fake_program(bin_dir: Path, name: str, body: str) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    write_executable_script(bin_dir / name, f"#!/bin/sh\n{body}\n")


def _run_snapshot_command(command: str, path_dir: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["/bin/sh", "-c", command],
        env={"PATH": str(path_dir)},
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_process_table_snapshot_reads_a_host_without_ps_but_not_one_whose_ps_fails(tmp_path: Path) -> None:
    """Minimal images ship no ps, so they list no processes; a ps that is there but fails says nothing."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()

    without_ps = _run_snapshot_command(PROCESS_TABLE_SNAPSHOT_COMMAND, bin_dir)

    assert without_ps.returncode == 0, without_ps.stderr
    assert without_ps.stdout == ""

    _write_fake_program(bin_dir, "ps", "exit 1")

    assert _run_snapshot_command(PROCESS_TABLE_SNAPSHOT_COMMAND, bin_dir).returncode != 0


@pytest.mark.parametrize(
    ("tmux_stderr", "is_readable"),
    [
        ("no server running on /tmp/tmux-501/default", True),
        ("error connecting to /tmp/tmux-501/default (No such file or directory)", True),
        ("lost server", False),
    ],
)
def test_tmux_panes_snapshot_reads_a_host_without_a_tmux_server_but_not_one_whose_tmux_fails(
    tmux_stderr: str, is_readable: bool, tmp_path: Path
) -> None:
    """No tmux server means no sessions, so its agents read STOPPED; any other tmux failure says nothing."""
    bin_dir = tmp_path / "bin"
    _write_fake_program(bin_dir, "tmux", f"echo {shlex.quote(tmux_stderr)} >&2\nexit 1")

    run = _run_snapshot_command(TMUX_PANES_SNAPSHOT_COMMAND, bin_dir)

    assert (run.returncode == 0) == is_readable, run.stderr
    if is_readable:
        assert parse_tmux_pane_listings(run.stdout) == ()


def test_tmux_panes_snapshot_reads_a_host_without_tmux_as_having_no_panes(tmp_path: Path) -> None:
    """A host with no tmux binary has no tmux sessions, so its agents read STOPPED rather than unreadable."""
    empty_bin_dir = tmp_path / "bin"
    empty_bin_dir.mkdir()

    run = _run_snapshot_command(TMUX_PANES_SNAPSHOT_COMMAND, empty_bin_dir)

    assert run.returncode == 0, run.stderr
    assert parse_tmux_pane_listings(run.stdout) == ()


_SCANNING_USER_UID: Final[int] = 50731
_OTHER_USER_UID: Final[int] = 50732


def _write_orphan_scan_programs(bin_dir: Path, ps_lines: list[str]) -> None:
    """A fake ``ps`` listing ``ps_lines`` and a fake ``id`` naming the scanning user, beside the real ``awk``."""
    _write_fake_program(bin_dir, "ps", "printf '%s\\n' " + " ".join(shlex.quote(line) for line in ps_lines))
    _write_fake_program(bin_dir, "id", f"echo {_SCANNING_USER_UID}")
    awk_path = shutil.which("awk")
    assert awk_path is not None
    (bin_dir / "awk").symlink_to(awk_path)


@pytest.mark.parametrize(
    ("ps_line", "is_selected"),
    [
        pytest.param(
            "  4101     1 {uid} bash             bash {agent_dir}/commands/claude_background_tasks.sh mngr-fx agent",
            True,
            id="supervisor-under-pid-1",
        ),
        pytest.param(
            "  4102     1 {uid} ttyd             ttyd -p 0 -a -I {agent_dir}/commands/ttyd/index.html bash",
            True,
            id="ttyd-under-pid-1",
        ),
        pytest.param(
            "  4103     1 {uid} sh               sh {agent_dir}/commands/helper.sh",
            True,
            id="sh-helper-under-pid-1",
        ),
        pytest.param(
            "  4104  4100 {uid} bash             bash {agent_dir}/commands/claude_background_tasks.sh mngr-fx agent",
            False,
            id="supervisor-with-a-live-parent",
        ),
        pytest.param(
            "  4105     1 {other_uid} bash             "
            "bash {agent_dir}/commands/claude_background_tasks.sh mngr-fx agent",
            False,
            id="another-users-supervisor",
        ),
        pytest.param(
            "  4106     1 {uid} bash             bash -c . {agent_dir}/env; sleep 1",
            False,
            id="shell-naming-only-the-agent-dir",
        ),
        pytest.param(
            "  4107     1 {uid} tmux             tmux new-session -d -s mngr-fx bash {agent_dir}/commands/launch.sh",
            False,
            id="tmux-server",
        ),
        pytest.param(
            "  4108     1 {uid} Code Helper (Ren /Applications/Visual Studio Code.app/Contents/Frameworks/"
            "Code Helper (Renderer).app/Contents/MacOS/Code Helper (Renderer) {agent_dir}/commands/notes.txt",
            False,
            id="vscode-helper",
        ),
        pytest.param(
            "  4109     1 {uid} Cursor           /Applications/Cursor.app/Contents/MacOS/Cursor "
            "{agent_dir}/commands/notes.txt",
            False,
            id="cursor",
        ),
        pytest.param(
            "  4110     1 {uid} TextEdit         /System/Applications/TextEdit.app/Contents/MacOS/TextEdit "
            "{agent_dir}/commands/notes.txt",
            False,
            id="textedit",
        ),
        pytest.param(
            "  4111     1 {uid} bash             "
            "bash {other_agent_dir}/commands/claude_background_tasks.sh mngr-other agent",
            False,
            id="another-agents-supervisor",
        ),
        pytest.param(
            "  4112     1 {uid} sh Helper        /Applications/X.app/Contents/MacOS/sh Helper "
            "{agent_dir}/commands/notes.txt",
            False,
            id="app-whose-name-starts-with-sh",
        ),
        pytest.param(
            "  4113     1 {uid} ttyd Helper      /Applications/X.app/Contents/MacOS/ttyd Helper "
            "{agent_dir}/commands/notes.txt",
            False,
            id="app-whose-name-starts-with-ttyd",
        ),
    ],
)
def test_orphaned_agent_helper_pids_command_selects_only_the_agents_helpers_under_pid_1(
    ps_line: str, is_selected: bool, tmp_path: Path
) -> None:
    """Only the user's own ttyd, bash and sh under pid 1 whose arguments name the agent's commands dir are selected."""
    agent_id = AgentId.generate()
    line = ps_line.format(
        uid=_SCANNING_USER_UID,
        other_uid=_OTHER_USER_UID,
        agent_dir=f"/Users/fx/.mngr/agents/{agent_id}",
        other_agent_dir=f"/Users/fx/.mngr/agents/{AgentId.generate()}",
    )
    bin_dir = tmp_path / "bin"
    _write_orphan_scan_programs(bin_dir, [line])

    run = _run_snapshot_command(build_orphaned_agent_helper_pids_command(agent_id), bin_dir)

    assert run.stderr == ""
    assert run.stdout.split() == ([line.split()[0]] if is_selected else [])


@pytest.mark.parametrize("failing_program", ["ps", "awk"])
def test_orphaned_agent_helper_pids_command_reports_a_failing_ps_or_awk_on_stderr(
    failing_program: str, tmp_path: Path
) -> None:
    """A ps or awk that fails without a message still leaves stderr, which the cleanup records as a failure."""
    bin_dir = tmp_path / "bin"
    _write_orphan_scan_programs(bin_dir, [])
    (bin_dir / failing_program).unlink()
    _write_fake_program(bin_dir, failing_program, "exit 3")

    run = _run_snapshot_command(build_orphaned_agent_helper_pids_command(AgentId.generate()), bin_dir)

    assert failing_program in run.stderr
    assert run.stdout == ""


_REQUIRES_LINUX_PROC: Final = pytest.mark.skipif(
    sys.platform != "linux", reason="the scan reads /proc/<pid>/environ, which only Linux has"
)


def _spawn_orphan(shell_script: str, env: dict[str, str]) -> int:
    """Run ``shell_script``, which backgrounds one process and prints its pid, and answer that pid.

    The shell exits at once, so the process is nobody's child here: when it dies it is reaped, and
    ``kill -0`` stops finding it, as for a process of an agent that mngr did not start itself.
    """
    completed = subprocess.run(["sh", "-c", shell_script], env=env, capture_output=True, text=True, check=True)
    return int(completed.stdout.strip())


def _kill_orphan(pid: int) -> None:
    try:
        os.kill(pid, 9)
    except ProcessLookupError:
        pass


def _agent_environment(agent_id: AgentId) -> dict[str, str]:
    """The environment of an mngr started from the agent's own: every process it starts carries the id."""
    return {**os.environ, "MNGR_AGENT_ID": str(agent_id)}


def _scan_under_two_shells(agent_id: AgentId) -> subprocess.CompletedProcess[str]:
    """Run the scan for ``agent_id`` under two shells that both carry the id and both hold the scan in their arguments.

    A shell that hands a command on (a login shell over SSH) waits for the one that runs it, and only the
    latter is the command's ``$$``. The outer shell here has a command of its own to run afterwards, so
    that it cannot exec the inner one in its place.
    """
    command = build_agent_id_carrier_pids_command(agent_id, uuid4())
    return subprocess.run(
        ["sh", "-c", f"sh -c {shlex.quote(command)}; exit $?"],
        env=_agent_environment(agent_id),
        capture_output=True,
        text=True,
        timeout=30,
    )


def _run_terminate_pids_command(
    pids: Sequence[int], grace_seconds: float
) -> tuple[subprocess.CompletedProcess[str], float]:
    """Run the kill of ``pids`` and answer its result and the seconds it took."""
    started_at = time.monotonic()
    completed = subprocess.run(
        ["sh", "-c", build_terminate_pids_command([str(pid) for pid in pids], grace_seconds)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    return completed, time.monotonic() - started_at


@_REQUIRES_LINUX_PROC
def test_agent_id_carrier_scan_finds_a_leftover_process_but_none_of_the_processes_running_the_scan() -> None:
    agent_id = AgentId.generate()
    leftover_pid = _spawn_orphan("sleep 58391 >/dev/null 2>&1 & echo $!", _agent_environment(agent_id))
    try:
        scan = _scan_under_two_shells(agent_id)
    finally:
        _kill_orphan(leftover_pid)

    assert scan.stderr == ""
    assert scan.stdout.split() == [str(leftover_pid)]


@_REQUIRES_LINUX_PROC
def test_agent_id_carrier_scan_finds_nothing_when_only_its_own_processes_carry_the_id() -> None:
    scan = _scan_under_two_shells(AgentId.generate())

    assert scan.stderr == ""
    assert scan.stdout == ""


@_REQUIRES_LINUX_PROC
def test_agent_id_carrier_scan_leaves_out_a_scan_of_its_own_id_only() -> None:
    # Another scan for the same agent, still running, is some other mngr's: its shell carries the id and
    # is not one of this scan's processes, so it is found like any other process of the agent.
    agent_id = AgentId.generate()
    # One process that keeps another scan's id in its arguments for as long as it runs.
    other_scan_stand_in = f"{shlex.quote(sys.executable)} -c 'import signal; signal.pause()' SCAN_ID={uuid4().hex}"
    other_pid = _spawn_orphan(f"{other_scan_stand_in} >/dev/null 2>&1 & echo $!", _agent_environment(agent_id))
    try:
        scan = _scan_under_two_shells(agent_id)
    finally:
        _kill_orphan(other_pid)

    assert scan.stdout.split() == [str(other_pid)]


def test_terminate_pids_command_does_not_wait_for_processes_that_are_already_gone() -> None:
    gone_pid = _spawn_orphan("sleep 58392 >/dev/null 2>&1 & echo $!", dict(os.environ))
    _kill_orphan(gone_pid)
    wait_for(lambda: not psutil.pid_exists(gone_pid), error_message="the stand-in process did not exit")
    grace_seconds = 20.0

    completed, elapsed_seconds = _run_terminate_pids_command([gone_pid], grace_seconds)

    assert elapsed_seconds < grace_seconds / 2
    assert "no such process" in completed.stderr.lower()


def test_terminate_pids_command_ends_its_grace_as_soon_as_the_processes_exit() -> None:
    pid = _spawn_orphan("sleep 58393 >/dev/null 2>&1 & echo $!", dict(os.environ))
    grace_seconds = 20.0

    try:
        completed, elapsed_seconds = _run_terminate_pids_command([pid], grace_seconds)
        is_left = psutil.pid_exists(pid)
    finally:
        _kill_orphan(pid)

    assert elapsed_seconds < grace_seconds / 2
    assert completed.stderr == ""
    assert not is_left


def test_terminate_pids_command_kills_a_process_that_ignores_sigterm_once_the_grace_has_passed() -> None:
    # It prints its own pid, so the pid is only known once SIGTERM is ignored.
    stubborn_pid = _spawn_orphan(
        "sh -c 'trap \"\" TERM; echo $$; exec sleep 58394 >/dev/null 2>&1' &", dict(os.environ)
    )
    yielding_pid = _spawn_orphan("sleep 58395 >/dev/null 2>&1 & echo $!", dict(os.environ))
    grace_seconds = 0.5

    try:
        completed, elapsed_seconds = _run_terminate_pids_command([stubborn_pid, yielding_pid], grace_seconds)
        is_yielding_left = psutil.pid_exists(yielding_pid)
        wait_for(lambda: not psutil.pid_exists(stubborn_pid), error_message="SIGKILL did not end the process")
    finally:
        _kill_orphan(stubborn_pid)
        _kill_orphan(yielding_pid)

    assert elapsed_seconds >= grace_seconds
    assert completed.stderr == ""
    assert not is_yielding_left
