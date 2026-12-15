from __future__ import annotations

import shlex
from collections.abc import Mapping
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from typing import Final

import pytest

from imbue.mngr.agents.agent_release_testing import send_expecting_success
from imbue.mngr.utils.testing import get_short_random_string
from imbue.mngr_claude.testing import AGENT_DESTROY_TIMEOUT_SECONDS
from imbue.mngr_claude.testing import ClaudeReleaseProfile
from imbue.mngr_claude.testing import build_payload_saving_command
from imbue.mngr_claude.testing import commit_project_claude_settings
from imbue.mngr_claude.testing import created_agent
from imbue.mngr_claude.testing import drift_note
from imbue.mngr_claude.testing import read_saved_payloads
from imbue.mngr_claude.testing import read_session_records
from imbue.mngr_claude.testing import wait_for_native_session_file
from imbue.mngr_claude.testing import wait_for_turn_to_end

_TURN_PROMPT: Final[str] = "Reply with just OK."
_STOP_EVENT: Final[str] = "Stop"
# Longer than mngr's own stop hook runs, so a hook that did not wait for this one has cleared the marker by its end.
_OTHER_STOP_HOOK_SECONDS: Final[int] = 8
_FINAL_REPLY_CONSUMER: Final[str] = (
    "wait_for_stop_hook.sh's is_final_message_in_transcript, which holds the transcript flush until the session "
    "file's last assistant record carries the payload's last_assistant_message"
)
_OTHER_STOP_HOOKS_CONSUMER: Final[str] = (
    "wait_for_stop_hook.sh's list_other_stop_hooks, which takes the other stop hooks of a turn end to be the "
    "Claude process's children that carry CLAUDE_PROJECT_DIR and started when it did"
)


def _final_reply_as_the_stop_hook_reads_it(records: Sequence[Mapping[str, Any]]) -> str:
    """The text blocks of the session file's last assistant record, joined by newlines and trimmed."""
    last_assistant_record = [record for record in records if record.get("type") == "assistant"][-1]
    content = (last_assistant_record.get("message") or {}).get("content") or []
    return "\n".join(
        block["text"] for block in content if isinstance(block, dict) and block.get("type") == "text"
    ).strip()


def _mngr_stop_hook_runs(records: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """The attachment records claude wrote for runs of mngr's own stop hook, which carry what it printed.

    The hook names itself on stdout where it finds its Claude process, and on stderr where it cannot (a host
    without /proc).
    """
    attachments = [record.get("attachment") or {} for record in records]
    return [
        attachment
        for attachment in attachments
        if attachment.get("hookEvent") == _STOP_EVENT
        and any("wait_for_stop_hook:" in str(attachment.get(stream)) for stream in ("stdout", "stderr"))
    ]


@pytest.mark.release
@pytest.mark.harness_internals(harness="claude")
@pytest.mark.tmux
@pytest.mark.rsync
@pytest.mark.timeout(1500)
def test_claude_turn_end_gives_the_stop_hook_its_final_reply_and_its_sibling_hooks(tmp_path: Path) -> None:
    """mngr's stop hook finds the turn's final reply in the session file and waits for the project's own stop hook.

    Pins that the Stop payload's ``last_assistant_message`` is the text of the session file's last assistant
    record, and that claude starts every stop hook of a turn end together, as its own children, with
    ``CLAUDE_PROJECT_DIR`` in their environment.
    """
    profile = ClaudeReleaseProfile()
    reason = profile.unavailable_reason()
    if reason is not None:
        pytest.skip(reason)

    ctx = profile.setup(tmp_path)
    dump_dir = tmp_path / "stop-payloads"
    dump_dir.mkdir()
    marker_report = tmp_path / "marker-when-the-other-stop-hook-ended"
    other_stop_hook = (
        f"{build_payload_saving_command(dump_dir)}; sleep {_OTHER_STOP_HOOK_SECONDS}; "
        'if [ -e "$MNGR_AGENT_STATE_DIR/active" ]; then echo kept; else echo cleared; fi '
        f"> {shlex.quote(str(marker_report))}"
    )
    commit_project_claude_settings(
        ctx.project_dir,
        {"hooks": {_STOP_EVENT: [{"hooks": [{"type": "command", "command": other_stop_hook}]}]}},
        "Add a slow Stop hook that saves its stdin",
    )
    agent_name = f"claude-stophooks-{get_short_random_string()}"
    drift = drift_note(ctx, "the turn end's Stop hooks")
    with created_agent(profile, ctx, agent_name, destroy_timeout=AGENT_DESTROY_TIMEOUT_SECONDS):
        send_expecting_success(profile, ctx, agent_name, _TURN_PROMPT)
        wait_for_turn_to_end(profile, ctx, _TURN_PROMPT, drift)
        records = read_session_records(wait_for_native_session_file(ctx))
        stop_payloads = read_saved_payloads(dump_dir)
        marker_when_the_other_stop_hook_ended = marker_report.read_text().strip()

    final_reply = _final_reply_as_the_stop_hook_reads_it(records)
    assert final_reply and [payload.get("last_assistant_message") for payload in stop_payloads] == [final_reply], (
        f"the {_STOP_EVENT} payload's last_assistant_message is not the text of the session file's last assistant "
        f"record ({final_reply!r}) {drift}: {[p.get('last_assistant_message') for p in stop_payloads]}; "
        f"consumer: {_FINAL_REPLY_CONSUMER}"
    )
    (mngr_stop_hook_run,) = _mngr_stop_hook_runs(records)
    assert "the final reply did not reach the transcript" not in str(mngr_stop_hook_run.get("stderr")), (
        f"mngr's stop hook did not find the turn's final reply in the session file {drift}: "
        f"{mngr_stop_hook_run.get('stderr')!r}; consumer: {_FINAL_REPLY_CONSUMER}"
    )

    # The hook finds its Claude process and the other stop hooks through /proc, which only Linux has.
    if Path("/proc").is_dir():
        assert "all other stop hooks have finished" in str(mngr_stop_hook_run.get("stdout")), (
            f"mngr's stop hook did not find the project's stop hook running beside it {drift}: "
            f"{mngr_stop_hook_run.get('stdout')!r}; consumer: {_OTHER_STOP_HOOKS_CONSUMER}"
        )
        assert marker_when_the_other_stop_hook_ended == "kept", (
            f"the agent stopped reporting RUNNING while the project's stop hook was still running {drift}; "
            f"consumer: {_OTHER_STOP_HOOKS_CONSUMER}"
        )
