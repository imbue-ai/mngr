from __future__ import annotations

from pathlib import Path
from typing import Final

import pytest

from imbue.mngr.agents.agent_release_testing import agent_state_dir
from imbue.mngr.agents.agent_release_testing import send_expecting_success
from imbue.mngr.hosts.background_tasks import BACKGROUND_TASK_DIR_NAME
from imbue.mngr.primitives import BackgroundTask
from imbue.mngr.primitives import BackgroundTaskKind
from imbue.mngr.utils.testing import get_short_random_string
from imbue.mngr.utils.testing import read_background_task_records_in
from imbue.mngr_claude.testing import AGENT_DESTROY_TIMEOUT_SECONDS
from imbue.mngr_claude.testing import BACKGROUND_SLEEP_PROMPT
from imbue.mngr_claude.testing import BACKGROUND_SLEEP_SECONDS
from imbue.mngr_claude.testing import ClaudeReleaseProfile
from imbue.mngr_claude.testing import created_agent
from imbue.mngr_claude.testing import drift_note
from imbue.mngr_claude.testing import held_tool_command
from imbue.mngr_claude.testing import wait_for_turn_to_end

_RECORD_CONSUMER: Final[str] = (
    "wait_for_stop_hook.sh's write_background_task_records, which records each entry of the Stop payload's "
    "background_tasks and normalises its `type` label to a BackgroundTaskKind"
)


def _read_records_a_turn_leaves(tmp_path: Path, prompt: str) -> tuple[tuple[BackgroundTask, ...], str]:
    """Run ``prompt`` as a fresh agent's turn; return the records standing once it ends and a drift note for them."""
    profile = ClaudeReleaseProfile()
    reason = profile.unavailable_reason()
    if reason is not None:
        pytest.skip(reason)

    ctx = profile.setup(tmp_path)
    agent_name = f"claude-task-kind-{get_short_random_string()}"
    drift = drift_note(ctx, "the background_tasks entries of claude's Stop payload")
    with created_agent(profile, ctx, agent_name, destroy_timeout=AGENT_DESTROY_TIMEOUT_SECONDS):
        send_expecting_success(profile, ctx, agent_name, prompt)
        wait_for_turn_to_end(profile, ctx, prompt, drift)
        records = read_background_task_records_in(agent_state_dir(ctx.host_dir) / BACKGROUND_TASK_DIR_NAME)
    return records, drift


@pytest.mark.release
@pytest.mark.harness_internals(harness="claude")
@pytest.mark.tmux
@pytest.mark.rsync
@pytest.mark.timeout(1500)
def test_claude_records_a_backgrounded_command_as_shell_work(tmp_path: Path) -> None:
    """A turn that leaves a backgrounded Bash command running ends with one SHELL record of native type `shell`."""
    records, drift = _read_records_a_turn_leaves(tmp_path, BACKGROUND_SLEEP_PROMPT)

    assert [(record.kind, record.native_type, record.last_seen_at is not None) for record in records] == [
        (BackgroundTaskKind.SHELL, "shell", True)
    ], (
        f"the turn that backgrounded `sleep {BACKGROUND_SLEEP_SECONDS}` left the records {records} {drift}; "
        f"consumer: {_RECORD_CONSUMER}"
    )


@pytest.mark.release
@pytest.mark.harness_internals(harness="claude")
@pytest.mark.tmux
@pytest.mark.rsync
@pytest.mark.timeout(1500)
def test_claude_records_a_backgrounded_subagent_as_subagent_work(tmp_path: Path) -> None:
    """A turn that leaves a backgrounded subagent running ends with one SUBAGENT record of native type `subagent`."""
    # Nothing creates the release path, so the command holds the subagent until the Bash tool times it out.
    held_command = held_tool_command(tmp_path / "subagent-started", tmp_path / "subagent-release")
    records, drift = _read_records_a_turn_leaves(
        tmp_path,
        "Use the Agent tool once, with subagent_type general-purpose, run_in_background set to true, and this "
        f"prompt: 'Use the Bash tool to run exactly: {held_command}. Then reply with just DONE.' "
        "Do not wait for the subagent or check on it, and then reply with just OK.",
    )

    assert [(record.kind, record.native_type, record.last_seen_at is not None) for record in records] == [
        (BackgroundTaskKind.SUBAGENT, "subagent", True)
    ], f"the turn that backgrounded a subagent left the records {records} {drift}; consumer: {_RECORD_CONSUMER}"
