from pathlib import Path
from typing import Final

import pytest

from imbue.mngr.agents.agent_release_testing import send_expecting_success
from imbue.mngr.utils.testing import get_short_random_string
from imbue.mngr_claude.dialogs import INPUT_PROMPT_GLYPH
from imbue.mngr_claude.resources.stream_snapshot import convert_block_to_markdown
from imbue.mngr_claude.resources.stream_snapshot import extract_message_region
from imbue.mngr_claude.resources.stream_snapshot import extract_running_turn_message_region
from imbue.mngr_claude.resources.stream_snapshot import strip_ansi
from imbue.mngr_claude.testing import AGENT_DESTROY_TIMEOUT_SECONDS
from imbue.mngr_claude.testing import LocalLoginClaudeProfile
from imbue.mngr_claude.testing import TURN_PROGRESS_TIMEOUT_SECONDS
from imbue.mngr_claude.testing import capture_agent_pane_as_reply_stream
from imbue.mngr_claude.testing import created_agent
from imbue.mngr_claude.testing import drift_note
from imbue.mngr_claude.testing import send_keys_to_agent_pane
from imbue.mngr_claude.testing import start_held_tool_call
from imbue.mngr_claude.testing import wait_for_agent_pane
from imbue.mngr_claude.testing import wait_for_agent_to_stop_running

# A reply of a few hundred words streams for only a few seconds.
_PANE_POLL_INTERVAL_SECONDS: Final[float] = 0.1
_STREAM_CONSUMER: Final[str] = (
    "stream_snapshot.extract_message_region, which reads the reply claude is writing off its pane "
    "(_what_follows_block, _is_spinner_line, _is_queued_message_line, _wrap_run)"
)
_STREAM_BUFFER_CONSUMER: Final[str] = (
    "stream_snapshot.extract_running_turn_message_region, which reads the running turn's last reply "
    "off claude's pane for the stream buffer (_is_turn_boundary_line)"
)


def _markdown_of_region(region: tuple[list[str], bool] | None) -> str | None:
    if region is None:
        return None
    return "\n".join(convert_block_to_markdown(region[0]).lines)


def _reply_being_written(pane: str) -> str | None:
    """The markdown of the reply the reply stream reads off ``pane``, or None when it reads none."""
    return _markdown_of_region(extract_message_region(pane))


def _running_turns_last_reply(pane: str) -> str | None:
    """The markdown of the reply the stream buffer holds for ``pane``, or None when it holds none."""
    return _markdown_of_region(extract_running_turn_message_region(pane))


def _is_reading_reply_with_bare_url(pane: str, url: str) -> bool:
    reply = _reply_being_written(pane)
    return reply is not None and url in reply and f"]({url})" not in reply


def _is_showing_prompt_and_reply(pane: str, url: str) -> bool:
    """Whether ``pane`` shows ``url`` in both the prompt that asked for it and the reply that repeats it."""
    return strip_ansi(pane).count(url) >= 2


def _is_showing_message(pane: str, token: str) -> bool:
    """Whether ``pane`` draws a message carrying ``token`` among the conversation's rows (not in the input box)."""
    return any(
        row.lstrip().startswith(f"{INPUT_PROMPT_GLYPH} ") and token in row for row in strip_ansi(pane).split("\n")
    )


@pytest.mark.release
@pytest.mark.harness_internals(harness="claude")
@pytest.mark.tmux
@pytest.mark.rsync
@pytest.mark.timeout(1500)
def test_claude_pane_tells_the_reply_being_written_from_a_finished_one(tmp_path: Path) -> None:
    """The reply stream reads a reply while claude writes it, over a queued message, and not once a tool call follows it.

    Nor does the stream buffer read the previous turn's reply as the running turn's.
    """
    profile = LocalLoginClaudeProfile()
    reason = profile.unavailable_reason()
    if reason is not None:
        pytest.skip(reason)

    ctx = profile.setup(tmp_path)
    agent_name = f"claude-stream-{get_short_random_string()}"
    drift = drift_note(ctx, "how claude draws its conversation")
    finished_url = f"https://example.com/{get_short_random_string()}"
    finished_prompt = f"Reply with exactly this one sentence and nothing else: The notes are at {finished_url} today."
    streamed_url = f"https://example.com/{get_short_random_string()}"
    streamed_prompt = (
        "Do not use any tools. Write about 500 words on the history of lighthouses, "
        f"starting with exactly this sentence: The map is at {streamed_url} today."
    )
    queued_token = f"QUEUED-{get_short_random_string()}"
    with created_agent(profile, ctx, agent_name, destroy_timeout=AGENT_DESTROY_TIMEOUT_SECONDS):
        send_expecting_success(profile, ctx, agent_name, finished_prompt)
        wait_for_agent_pane(
            ctx,
            agent_name,
            lambda pane: _is_showing_prompt_and_reply(pane, finished_url),
            capture=capture_agent_pane_as_reply_stream,
            timeout=TURN_PROGRESS_TIMEOUT_SECONDS,
            poll_interval=1.0,
            failure="claude never drew its reply to the first prompt",
        )
        wait_for_agent_to_stop_running(
            profile,
            ctx,
            timeout=TURN_PROGRESS_TIMEOUT_SECONDS,
            failure="the agent still reports RUNNING after it drew its reply to the first prompt",
        )

        # A finished reply stays on screen above the next turn's message and its running tool call.
        release = start_held_tool_call(profile, ctx, agent_name, tmp_path / "held-tool-running")
        held_pane = capture_agent_pane_as_reply_stream(ctx, agent_name)
        assert _is_showing_prompt_and_reply(held_pane, finished_url), (
            f"the previous turn's reply is not on the pane while the next turn's tool call runs:\n{held_pane}"
        )
        assert _reply_being_written(held_pane) is None, (
            f"a finished reply reads as the one being written while a tool call runs under it {drift}; "
            f"consumer: {_STREAM_CONSUMER}; pane:\n{held_pane}"
        )
        # The running turn may have written a message of its own above its tool call.
        assert finished_url not in (_running_turns_last_reply(held_pane) or ""), (
            f"the previous turn's reply reads as the running turn's while that turn's tool call runs {drift}; "
            f"consumer: {_STREAM_BUFFER_CONSUMER}; pane:\n{held_pane}"
        )
        release.touch()
        wait_for_agent_to_stop_running(
            profile,
            ctx,
            timeout=TURN_PROGRESS_TIMEOUT_SECONDS,
            failure="the agent still reports RUNNING after its held tool call was released",
        )

        send_expecting_success(profile, ctx, agent_name, streamed_prompt)
        wait_for_agent_pane(
            ctx,
            agent_name,
            lambda pane: _is_reading_reply_with_bare_url(pane, streamed_url),
            capture=capture_agent_pane_as_reply_stream,
            timeout=TURN_PROGRESS_TIMEOUT_SECONDS,
            poll_interval=_PANE_POLL_INTERVAL_SECONDS,
            failure=f"the reply claude was writing was never read off its pane with its bare URL intact {drift}; "
            f"consumer: {_STREAM_CONSUMER}",
        )

        # Typed while the reply streams, a message waits in claude's queue, drawn under the reply.
        send_keys_to_agent_pane(ctx, agent_name, f"Reply with just {queued_token}.", is_literal=True)
        send_keys_to_agent_pane(ctx, agent_name, "Enter", is_literal=False)
        queued_pane = wait_for_agent_pane(
            ctx,
            agent_name,
            lambda pane: _is_showing_message(pane, queued_token),
            capture=capture_agent_pane_as_reply_stream,
            timeout=TURN_PROGRESS_TIMEOUT_SECONDS,
            poll_interval=_PANE_POLL_INTERVAL_SECONDS,
            failure="claude never drew the message typed while it was writing its reply",
        )
        assert _is_reading_reply_with_bare_url(queued_pane, streamed_url), (
            f"the reply claude was writing is not read off the first pane to show a message queued under it {drift}; "
            f"consumer: {_STREAM_CONSUMER}; pane:\n{queued_pane}"
        )
