import json
from pathlib import Path
from typing import Any
from typing import Final
from uuid import uuid4

import pytest

from imbue.mngr.agents.agent_release_testing import AgentReleaseContext
from imbue.mngr.agents.agent_release_testing import agent_state_dir
from imbue.mngr.agents.agent_release_testing import send_expecting_success
from imbue.mngr.hosts.background_tasks import SESSION_TITLE_RELATIVE_PATH
from imbue.mngr.utils.polling import poll_until
from imbue.mngr.utils.testing import get_short_random_string
from imbue.mngr.utils.testing import read_session_title_in
from imbue.mngr_claude.dialogs import get_input_row
from imbue.mngr_claude.testing import AGENT_DESTROY_TIMEOUT_SECONDS
from imbue.mngr_claude.testing import LocalLoginClaudeProfile
from imbue.mngr_claude.testing import RAW_TRANSCRIPT_RELPATH
from imbue.mngr_claude.testing import SESSION_RECORD_TIMEOUT_SECONDS
from imbue.mngr_claude.testing import TURN_PROGRESS_TIMEOUT_SECONDS
from imbue.mngr_claude.testing import capture_agent_pane
from imbue.mngr_claude.testing import created_agent
from imbue.mngr_claude.testing import drift_note
from imbue.mngr_claude.testing import read_session_records
from imbue.mngr_claude.testing import send_keys_to_agent_pane
from imbue.mngr_claude.testing import wait_for_agent_pane
from imbue.mngr_claude.testing import wait_for_agent_prompt

_SESSION_TITLE_CONSUMER: Final[str] = (
    "stream_transcript.sh's _record_session_titles, which writes the current session's latest custom-title "
    f"record, else its latest ai-title record, to {SESSION_TITLE_RELATIVE_PATH}"
)
_PANE_TIMEOUT_SECONDS: Final[float] = 30.0
_LIST_TIMEOUT_SECONDS: Final[float] = 120.0
# Claude Code appends no ai-title record while this is set.
_TITLE_GENERATION_OFF_SWITCH: Final[str] = "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"
_TITLED_PROMPT: Final[str] = "In one short sentence, what is the capital of France?"


def _read_current_session_id(state_dir: Path) -> str:
    session_id_file = state_dir / "claude_session_id"
    return session_id_file.read_text().strip() if session_id_file.exists() else ""


def _read_title_records(state_dir: Path, record_type: str) -> list[dict[str, Any]]:
    """The records of ``record_type`` (e.g. ``custom-title``) in the agent's raw transcript."""
    raw_transcript = state_dir / RAW_TRANSCRIPT_RELPATH
    records = read_session_records(raw_transcript) if raw_transcript.exists() else []
    return [record for record in records if record.get("type") == record_type]


def _read_current_ai_title_records(state_dir: Path) -> list[dict[str, Any]]:
    """The current session's ``ai-title`` records in the agent's raw transcript, oldest first."""
    current_session_id = _read_current_session_id(state_dir)
    return [
        record
        for record in _read_title_records(state_dir, "ai-title")
        if record.get("sessionId") == current_session_id
    ]


def _read_newest_ai_title(state_dir: Path) -> str | None:
    """The ``aiTitle`` of the current session's newest ``ai-title`` record; None unless it is a non-empty string."""
    records = _read_current_ai_title_records(state_dir)
    newest_ai_title = records[-1].get("aiTitle") if records else None
    return newest_ai_title if isinstance(newest_ai_title, str) and newest_ai_title != "" else None


def _is_session_title_the_newest_ai_title(state_dir: Path) -> bool:
    newest_ai_title = _read_newest_ai_title(state_dir)
    return newest_ai_title is not None and read_session_title_in(state_dir) == newest_ai_title


def _listed_session_title(profile: LocalLoginClaudeProfile, ctx: AgentReleaseContext, agent_name: str) -> Any:
    listing = profile.run_mngr(ctx, "list", "--provider", "local", "--format", "json", timeout=_LIST_TIMEOUT_SECONDS)
    assert listing.returncode == 0, f"list failed:\n{listing.stdout}\n{listing.stderr}"
    return next(row for row in json.loads(listing.stdout)["agents"] if row["name"] == agent_name)["session_title"]


@pytest.mark.release
@pytest.mark.harness_internals(harness="claude")
@pytest.mark.tmux
@pytest.mark.rsync
@pytest.mark.timeout(1200)
def test_claude_rename_becomes_the_agents_session_title(tmp_path: Path) -> None:
    """A ``/rename`` name becomes the agent's session_title in SESSION_TITLE_RELATIVE_PATH and ``mngr list``, with no model call.

    Pins the ``custom-title`` record claude appends to the session file for the name.
    """
    profile = LocalLoginClaudeProfile()
    reason = profile.unavailable_reason()
    if reason is not None:
        pytest.skip(reason)

    ctx = profile.setup(tmp_path)
    agent_name = f"claude-session-title-{get_short_random_string()}"
    title = f"Session title probe {uuid4().hex}"
    rename_command = f"/rename {title}"
    drift = drift_note(ctx, "the custom-title record claude appends for /rename")
    input_drift = drift_note(ctx, "claude's input row")
    with created_agent(profile, ctx, agent_name, destroy_timeout=AGENT_DESTROY_TIMEOUT_SECONDS):
        wait_for_agent_prompt(
            ctx,
            agent_name,
            failure=f"the agent never drew claude's input prompt {input_drift}; consumer: dialogs.has_input_prompt_line",
        )
        send_keys_to_agent_pane(ctx, agent_name, rename_command, is_literal=True)
        wait_for_agent_pane(
            ctx,
            agent_name,
            lambda pane: rename_command in (get_input_row(pane) or ""),
            capture=capture_agent_pane,
            timeout=_PANE_TIMEOUT_SECONDS,
            poll_interval=1.0,
            failure=f"the typed {rename_command!r} never reached claude's input row {input_drift}; consumer: "
            "dialogs.get_input_row",
        )
        send_keys_to_agent_pane(ctx, agent_name, "Enter", is_literal=False)

        state_dir = agent_state_dir(ctx.host_dir)
        assert poll_until(
            lambda: any(
                record.get("customTitle") == title and record.get("sessionId") == _read_current_session_id(state_dir)
                for record in _read_title_records(state_dir, "custom-title")
            ),
            timeout=SESSION_RECORD_TIMEOUT_SECONDS,
            poll_interval=1.0,
        ), (
            f"no custom-title record with customTitle {title!r} and the current session's sessionId "
            f"{_read_current_session_id(state_dir)!r} reached {RAW_TRANSCRIPT_RELPATH}; its custom-title records: "
            f"{_read_title_records(state_dir, 'custom-title')} {drift}; consumer: {_SESSION_TITLE_CONSUMER}"
        )
        assert poll_until(
            lambda: read_session_title_in(state_dir) == title,
            timeout=SESSION_RECORD_TIMEOUT_SECONDS,
            poll_interval=1.0,
        ), (
            f"{SESSION_TITLE_RELATIVE_PATH} holds {read_session_title_in(state_dir)!r}, not the /rename name {title!r} {drift}; "
            f"consumer: {_SESSION_TITLE_CONSUMER}"
        )
        listed_session_title = _listed_session_title(profile, ctx, agent_name)
        assert listed_session_title == title, (
            f"mngr list reports the session_title {listed_session_title!r}, not {title!r} from {SESSION_TITLE_RELATIVE_PATH}; "
            "consumer: BaseAgent.get_reported_session_title"
        )


@pytest.mark.release
@pytest.mark.harness_internals(harness="claude")
@pytest.mark.tmux
@pytest.mark.rsync
@pytest.mark.timeout(1500)
def test_claude_generated_title_becomes_the_agents_session_title(tmp_path: Path) -> None:
    """The title claude generates after the first prompt becomes the agent's session_title in ``mngr list``.

    Pins the ``ai-title`` record claude appends to the session file for the generated title.
    """
    profile = LocalLoginClaudeProfile()
    reason = profile.unavailable_reason()
    if reason is not None:
        pytest.skip(reason)

    profile_ctx = profile.setup(tmp_path)
    ctx = AgentReleaseContext(
        env={name: value for name, value in profile_ctx.env.items() if name != _TITLE_GENERATION_OFF_SWITCH},
        project_dir=profile_ctx.project_dir,
        host_dir=profile_ctx.host_dir,
        teardown=profile_ctx.teardown,
    )
    agent_name = f"claude-ai-title-{get_short_random_string()}"
    drift = drift_note(ctx, "the ai-title record claude appends after the first prompt")
    with created_agent(profile, ctx, agent_name, destroy_timeout=AGENT_DESTROY_TIMEOUT_SECONDS):
        send_expecting_success(profile, ctx, agent_name, _TITLED_PROMPT)

        state_dir = agent_state_dir(ctx.host_dir)
        assert poll_until(
            lambda: _read_newest_ai_title(state_dir) is not None,
            timeout=TURN_PROGRESS_TIMEOUT_SECONDS,
            poll_interval=1.0,
        ), (
            f"no ai-title record with a non-empty aiTitle and the current session's sessionId "
            f"{_read_current_session_id(state_dir)!r} reached {RAW_TRANSCRIPT_RELPATH} after the prompt "
            f"{_TITLED_PROMPT!r}; its ai-title records: {_read_title_records(state_dir, 'ai-title')} {drift}; "
            f"consumer: {_SESSION_TITLE_CONSUMER}"
        )
        assert poll_until(
            lambda: _is_session_title_the_newest_ai_title(state_dir),
            timeout=SESSION_RECORD_TIMEOUT_SECONDS,
            poll_interval=1.0,
        ), (
            f"{SESSION_TITLE_RELATIVE_PATH} holds {read_session_title_in(state_dir)!r}, not the newest aiTitle "
            f"{_read_newest_ai_title(state_dir)!r}; the current session's ai-title records: "
            f"{_read_current_ai_title_records(state_dir)} {drift}; consumer: {_SESSION_TITLE_CONSUMER}"
        )
        listed_session_title = _listed_session_title(profile, ctx, agent_name)
        newest_ai_title = _read_newest_ai_title(state_dir)
        assert listed_session_title == newest_ai_title, (
            f"mngr list reports the session_title {listed_session_title!r}, not the newest aiTitle {newest_ai_title!r} "
            f"from {SESSION_TITLE_RELATIVE_PATH}; consumer: BaseAgent.get_reported_session_title"
        )
