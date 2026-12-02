from __future__ import annotations

import json
import shlex
from collections.abc import Sequence
from pathlib import Path
from typing import Final

import pytest

from imbue.mngr.agents.agent_release_testing import AgentReleaseContext
from imbue.mngr.agents.agent_release_testing import send_expecting_success
from imbue.mngr.utils.polling import poll_until
from imbue.mngr.utils.testing import get_short_random_string
from imbue.mngr_claude.testing import AGENT_DESTROY_TIMEOUT_SECONDS
from imbue.mngr_claude.testing import ClaudeReleaseProfile
from imbue.mngr_claude.testing import TURN_PROGRESS_TIMEOUT_SECONDS
from imbue.mngr_claude.testing import append_project_settings
from imbue.mngr_claude.testing import capture_agent_pane
from imbue.mngr_claude.testing import commit_hook_payload_saver
from imbue.mngr_claude.testing import created_agent
from imbue.mngr_claude.testing import drift_note
from imbue.mngr_claude.testing import read_saved_payloads
from imbue.mngr_claude.testing import start_held_tool_call
from imbue.mngr_claude.testing import wait_for_agent_to_stop_running

_BYPASS_PERMISSIONS_FLAG: Final[str] = "--dangerously-skip-permissions"
# The mode that asks before a tool runs, set explicitly so a different default cannot skip the request.
_DEFAULT_PERMISSION_MODE: Final[str] = "default"
_PLAN_PERMISSION_MODE: Final[str] = "plan"
_PERMISSION_REQUEST_EVENT: Final[str] = "PermissionRequest"
_NOTIFICATION_EVENT: Final[str] = "Notification"
_PERMISSION_PROMPT_NOTIFICATION_TYPE: Final[str] = "permission_prompt"
_AUTO_ALLOW_CONSUMER: Final[str] = "claude_config.build_permission_auto_allow_hooks_config"
_QUESTION_TOOL: Final[str] = "AskUserQuestion"
_QUESTION_PROMPT: Final[str] = (
    f'Call the {_QUESTION_TOOL} tool once, with one question "Pick one" (header "Pick") and two options '
    '"A" and "B". After I answer, reply with just DONE.'
)
_PLAN_APPROVAL_TOOL: Final[str] = "ExitPlanMode"
_PLAN_APPROVAL_PROMPT: Final[str] = (
    "Do not read or explore anything. Your plan is one line: create notes.txt containing the word hello. "
    f"Present that plan right now by calling the {_PLAN_APPROVAL_TOOL} tool."
)
_PERMISSION_MARKER_CONSUMER: Final[str] = (
    "claude_config.build_readiness_hooks_config, whose PermissionRequest hook on an auto-allow agent creates the "
    "permissions_waiting marker only for the tools its matcher names"
)
_PROMPT_NOTIFICATION_CONSUMER: Final[str] = (
    "claude_config.build_readiness_hooks_config, whose permission_prompt Notification hook on an auto-allow agent "
    "creates the permissions_waiting marker for a prompt the auto-allow hook leaves on screen"
)
_LIST_TIMEOUT_SECONDS: Final[float] = 120.0


class _AutoAllowClaudeReleaseProfile(ClaudeReleaseProfile):
    """A claude release profile whose agent asks for tool permission, which mngr's auto-allow hook grants."""

    permission_mode = _DEFAULT_PERMISSION_MODE

    def setup(self, tmp_path: Path) -> AgentReleaseContext:
        ctx = super().setup(tmp_path)
        append_project_settings(ctx, "\n[agent_types.claude]\nauto_allow_permissions = true\n")
        return ctx

    def create_extra_args(self, ctx: AgentReleaseContext) -> Sequence[str]:
        args = [arg for arg in super().create_extra_args(ctx) if arg != _BYPASS_PERMISSIONS_FLAG]
        return [*args, "--permission-mode", self.permission_mode]


class _PlanModeAutoAllowClaudeReleaseProfile(_AutoAllowClaudeReleaseProfile):
    """An auto-allow claude release profile whose agent starts in plan mode."""

    permission_mode = _PLAN_PERMISSION_MODE


@pytest.mark.release
@pytest.mark.harness_internals(harness="claude")
@pytest.mark.tmux
@pytest.mark.rsync
@pytest.mark.timeout(1500)
def test_claude_auto_allowed_agent_runs_a_tool_that_needs_permission(tmp_path: Path) -> None:
    """With auto_allow_permissions, an agent outside bypass mode runs a tool that needs permission, unattended."""
    profile = _AutoAllowClaudeReleaseProfile()
    reason = profile.unavailable_reason()
    if reason is not None:
        pytest.skip(reason)

    ctx = profile.setup(tmp_path)
    dump_dir = tmp_path / "permission-request-payloads"
    commit_hook_payload_saver(ctx.project_dir, dump_dir, (_PERMISSION_REQUEST_EVENT,), "*")
    tool_marker = tmp_path / "permitted-tool-ran"
    agent_name = f"claude-autoallow-{get_short_random_string()}"
    drift = drift_note(ctx, "the permission request hook")
    with created_agent(profile, ctx, agent_name, destroy_timeout=AGENT_DESTROY_TIMEOUT_SECONDS):
        send_expecting_success(
            profile,
            ctx,
            agent_name,
            f"Use the Bash tool to run exactly: touch {shlex.quote(str(tool_marker))}. Then reply with just DONE.",
        )

        assert poll_until(
            lambda: any(payload.get("tool_name") == "Bash" for payload in read_saved_payloads(dump_dir)),
            timeout=TURN_PROGRESS_TIMEOUT_SECONDS,
            poll_interval=1.0,
        ), (
            f"claude raised no {_PERMISSION_REQUEST_EVENT} hook event for the Bash tool outside bypass mode {drift}; "
            f"tool_names seen: {[p.get('tool_name') for p in read_saved_payloads(dump_dir)]}; "
            f"the Bash command ran anyway: {tool_marker.exists()}; "
            f"consumer: {_AUTO_ALLOW_CONSUMER}"
        )

        assert poll_until(tool_marker.exists, timeout=TURN_PROGRESS_TIMEOUT_SECONDS, poll_interval=1.0), (
            f"the Bash call that needed permission never ran, so claude did not take mngr's allow decision {drift}; "
            f"pane:\n{capture_agent_pane(ctx, agent_name)}\nconsumer: {_AUTO_ALLOW_CONSUMER}"
        )
        wait_for_agent_to_stop_running(
            profile,
            ctx,
            timeout=TURN_PROGRESS_TIMEOUT_SECONDS,
            failure=f"the auto-allowed turn never ended {drift}; consumer: {_AUTO_ALLOW_CONSUMER}",
        )


def _read_state_and_waiting_reason(
    profile: ClaudeReleaseProfile, ctx: AgentReleaseContext, agent_name: str
) -> tuple[str, str | None]:
    """The agent's ``state`` and ``plugin.claude.waiting_reason`` as ``mngr list`` publishes them."""
    listing = profile.run_mngr(ctx, "list", "--provider", "local", "--format", "json", timeout=_LIST_TIMEOUT_SECONDS)
    assert listing.returncode == 0, f"mngr list failed:\n{listing.stdout}\n{listing.stderr}"
    (listed_agent,) = [agent for agent in json.loads(listing.stdout)["agents"] if agent["name"] == agent_name]
    return listed_agent["state"], listed_agent["plugin"].get("claude", {}).get("waiting_reason")


def _wait_for_permission_request(dump_dir: Path, tool_name: str, drift: str) -> None:
    """Wait until claude has raised a ``PermissionRequest`` hook event for ``tool_name``."""
    assert poll_until(
        lambda: any(payload.get("tool_name") == tool_name for payload in read_saved_payloads(dump_dir)),
        timeout=TURN_PROGRESS_TIMEOUT_SECONDS,
        poll_interval=1.0,
    ), (
        f"claude raised no {_PERMISSION_REQUEST_EVENT} hook event naming the {tool_name} tool outside bypass mode "
        f"{drift}; tool_names seen: {[p.get('tool_name') for p in read_saved_payloads(dump_dir)]}; "
        f"consumer: {_PERMISSION_MARKER_CONSUMER}"
    )


def _wait_for_agent_to_wait_on_permissions_for_tool(
    profile: ClaudeReleaseProfile,
    ctx: AgentReleaseContext,
    agent_name: str,
    dump_dir: Path,
    tool_name: str,
    drift: str,
) -> None:
    """Wait until claude has asked permission for ``tool_name`` and ``mngr list`` reads WAITING on PERMISSIONS."""
    _wait_for_permission_request(dump_dir, tool_name, drift)
    assert poll_until(
        lambda: _read_state_and_waiting_reason(profile, ctx, agent_name) == ("WAITING", "PERMISSIONS"),
        timeout=TURN_PROGRESS_TIMEOUT_SECONDS,
        poll_interval=1.0,
    ), (
        f"with a {tool_name} request left to the person on an auto-allow agent, mngr list read "
        f"{_read_state_and_waiting_reason(profile, ctx, agent_name)} {drift}; "
        f"pane:\n{capture_agent_pane(ctx, agent_name)}\nconsumer: {_PERMISSION_MARKER_CONSUMER}"
    )


@pytest.mark.release
@pytest.mark.harness_internals(harness="claude")
@pytest.mark.tmux
@pytest.mark.rsync
@pytest.mark.timeout(1500)
def test_claude_auto_allowed_agent_reads_running_through_an_allowed_tool_and_waiting_on_a_question(
    tmp_path: Path,
) -> None:
    """With auto_allow_permissions, a tool the hook allowed runs under RUNNING, and a question reads WAITING on PERMISSIONS.

    Pins that claude raises ``PermissionRequest`` for both under the tool's name, runs a hook group whose matcher
    names tools only for those tools, keeps a question on screen whatever a hook answers, and sends a
    ``permission_prompt`` notification for the question it left on screen.
    """
    profile = _AutoAllowClaudeReleaseProfile()
    reason = profile.unavailable_reason()
    if reason is not None:
        pytest.skip(reason)

    ctx = profile.setup(tmp_path)
    dump_dir = tmp_path / "permission-request-payloads"
    commit_hook_payload_saver(ctx.project_dir, dump_dir, (_PERMISSION_REQUEST_EVENT, _NOTIFICATION_EVENT), "*")
    agent_name = f"claude-autoallow-{get_short_random_string()}"
    drift = drift_note(ctx, "the permission request and notification hooks")
    with created_agent(profile, ctx, agent_name, destroy_timeout=AGENT_DESTROY_TIMEOUT_SECONDS):
        tool_release = start_held_tool_call(profile, ctx, agent_name, tmp_path / "allowed-tool-running")
        _wait_for_permission_request(dump_dir, "Bash", drift)
        reading_during_allowed_tool = _read_state_and_waiting_reason(profile, ctx, agent_name)
        tool_release.touch()
        assert reading_during_allowed_tool == ("RUNNING", None), (
            f"while a Bash call that mngr's hook allowed was running, mngr list read {reading_during_allowed_tool} "
            f"{drift}; pane:\n{capture_agent_pane(ctx, agent_name)}\nconsumer: {_PERMISSION_MARKER_CONSUMER}"
        )
        wait_for_agent_to_stop_running(
            profile,
            ctx,
            timeout=TURN_PROGRESS_TIMEOUT_SECONDS,
            failure=f"the auto-allowed turn never ended {drift}; consumer: {_AUTO_ALLOW_CONSUMER}",
        )

        send_expecting_success(profile, ctx, agent_name, _QUESTION_PROMPT)
        _wait_for_agent_to_wait_on_permissions_for_tool(profile, ctx, agent_name, dump_dir, _QUESTION_TOOL, drift)
        assert poll_until(
            lambda: any(
                payload.get("notification_type") == _PERMISSION_PROMPT_NOTIFICATION_TYPE
                for payload in read_saved_payloads(dump_dir)
            ),
            timeout=TURN_PROGRESS_TIMEOUT_SECONDS,
            poll_interval=1.0,
        ), (
            f"claude sent no {_NOTIFICATION_EVENT} hook event of type {_PERMISSION_PROMPT_NOTIFICATION_TYPE} for a "
            f"question left on screen {drift}; notification types seen: "
            f"{[p.get('notification_type') for p in read_saved_payloads(dump_dir)]}; "
            f"consumer: {_PROMPT_NOTIFICATION_CONSUMER}"
        )


@pytest.mark.release
@pytest.mark.harness_internals(harness="claude")
@pytest.mark.tmux
@pytest.mark.rsync
@pytest.mark.timeout(1500)
def test_claude_auto_allowed_agent_reads_waiting_on_a_plan_approval(tmp_path: Path) -> None:
    """With auto_allow_permissions, an agent asking the person to approve its plan reads WAITING on PERMISSIONS.

    Pins that claude raises ``PermissionRequest`` for a plan approval under the name ``_PLAN_APPROVAL_TOOL`` and
    keeps the approval on screen whatever a hook answers.
    """
    profile = _PlanModeAutoAllowClaudeReleaseProfile()
    reason = profile.unavailable_reason()
    if reason is not None:
        pytest.skip(reason)

    ctx = profile.setup(tmp_path)
    dump_dir = tmp_path / "permission-request-payloads"
    commit_hook_payload_saver(ctx.project_dir, dump_dir, (_PERMISSION_REQUEST_EVENT,), "*")
    agent_name = f"claude-autoallow-{get_short_random_string()}"
    drift = drift_note(ctx, "the permission request hook")
    with created_agent(profile, ctx, agent_name, destroy_timeout=AGENT_DESTROY_TIMEOUT_SECONDS):
        send_expecting_success(profile, ctx, agent_name, _PLAN_APPROVAL_PROMPT)
        _wait_for_agent_to_wait_on_permissions_for_tool(profile, ctx, agent_name, dump_dir, _PLAN_APPROVAL_TOOL, drift)
