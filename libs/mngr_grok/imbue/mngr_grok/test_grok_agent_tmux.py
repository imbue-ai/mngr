import shutil
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Final

import pytest

from imbue.imbue_common.model_update import to_update
from imbue.mngr.api.create import create
from imbue.mngr.api.find import ensure_agent_started
from imbue.mngr.api.find import start_agents_locked
from imbue.mngr.api.providers import get_local_host
from imbue.mngr.api.testing import upgrade_agent
from imbue.mngr.api.upgrade import AgentUpgraded
from imbue.mngr.api.upgrade import UpgradePlan
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.errors import AgentInstallationError
from imbue.mngr.interfaces.host import CreateAgentOptions
from imbue.mngr.interfaces.host import HostLocation
from imbue.mngr.primitives import AgentLifecycleState
from imbue.mngr.primitives import AgentName
from imbue.mngr.primitives import AgentTypeName
from imbue.mngr.primitives import TransferMode
from imbue.mngr.utils.polling import wait_for
from imbue.mngr.utils.testing import capture_loguru
from imbue.mngr.utils.testing import get_short_random_string
from imbue.mngr.utils.testing import tmux_session_cleanup
from imbue.mngr_grok.grok_config import GROK_HOME_RELATIVE_PATH
from imbue.mngr_grok.grok_config import GROK_PLUGIN_STATE_RELATIVE_PATH
from imbue.mngr_grok.grok_config import ROOT_TURNS_RELATIVE_PATH
from imbue.mngr_grok.grok_config import SESSION_ID_RELATIVE_PATH
from imbue.mngr_grok.grok_sessions import GROK_SESSIONS_RELATIVE_PATH
from imbue.mngr_grok.grok_sessions import SESSION_META_FILENAME
from imbue.mngr_grok.plugin import GrokAgent
from imbue.mngr_grok.resources.grok_hook import ACTIVE_MARKER_FILENAME
from imbue.mngr_grok.resources.grok_hook import SESSION_STARTED_FILENAME
from imbue.mngr_grok.resources.grok_hook import SUBMISSIONS_LOG_FILENAME
from imbue.mngr_grok.resources.grok_hook import SYNC_RUN_FLAG
from imbue.mngr_grok.resources.grok_hook import normalized_prompt_tail
from imbue.mngr_grok.resources.testing import read_common_transcript_records
from imbue.mngr_grok.resources.testing import read_files_under
from imbue.mngr_grok.testing import GROK_1_0_100_REFUSAL
from imbue.mngr_grok.testing import GROK_1_0_100_VERSION_LINE
from imbue.mngr_grok.testing import put_executable_first_on_path
from imbue.mngr_grok.testing import put_version_printing_grok_first_on_path

# A stand-in `grok`: one session kept in the grok home's session store, a composer and footer drawn the way the
# pinned grok draws them under tmux, mngr's provisioned hooks run for SessionStart, UserPromptSubmit and Stop, and a
# turn under the session's run marker that stays in flight until `$MNGR_AGENT_STATE_DIR/standin_release_turn` exists.
# Like grok, it starts no session for a `--session-id` already in the store, and stays open.
_STANDIN_GROK_SCRIPT: Final[str] = r"""#!/usr/bin/env python3
import json
import os
import re
import select
import signal
import subprocess
import sys
import termios
import tty
import uuid

HOOK_EVENT_NAMES = {"session_start": "SessionStart", "user_prompt_submit": "UserPromptSubmit", "stop": "Stop"}
FOOTER_TAIL_HINTS = "Shift+Tab:mode  │  Ctrl+x:shortcuts"
BUSY_FOOTER = "Shift+Tab:mode  │  Ctrl+c:cancel  │  Ctrl+x:shortcuts"


def read_session_flag_and_id(arguments):
    for flag in ("--session-id", "--resume"):
        if flag in arguments:
            return flag, arguments[arguments.index(flag) + 1]
    raise SystemExit("the stand-in grok needs --session-id or --resume")


if sys.argv[1:] == ["--version"]:
    os.write(sys.stdout.fileno(), b"grok 2.0.9 (0000000, public 1.0.100) [unified]\n")
    raise SystemExit(0)

grok_home = os.environ["GROK_HOME"]
release_path = os.path.join(os.environ["MNGR_AGENT_STATE_DIR"], "standin_release_turn")
session_flag, session_id = read_session_flag_and_id(sys.argv[1:])
work_dir = os.getcwd()
project_name = re.sub(r"[^A-Za-z0-9]+", "-", os.path.realpath(work_dir)).strip("-")
transcript_dir = os.path.join(grok_home, "agent-host", "projects", project_name, "agent-transcripts", session_id)
transcript_path = os.path.join(transcript_dir, session_id + ".jsonl")
store_dir = os.path.join(grok_home, "agent-host", "sessions", session_id)
meta_path = os.path.join(store_dir, "meta.json")
run_marker_path = os.path.join(store_dir, "grok-started-run")
is_session_in_store = os.path.exists(meta_path)
if session_flag == "--session-id" and is_session_in_store:
    os.write(sys.stdout.fileno(), ("Session creation failed: Session ID %s is already in use.\n" % session_id).encode())
    signal.pause()
    raise SystemExit(1)
if not is_session_in_store:
    os.makedirs(store_dir, exist_ok=True)
    with open(meta_path, "w") as meta_file:
        json.dump({"schemaVersion": 1, "sessionId": session_id, "workspacePaths": [os.path.realpath(work_dir)]}, meta_file)
state = {"text": "", "prompt": "", "prompt_id": None, "transcript_lines": [], "is_running": True}


def write_transcript(role, text):
    state["transcript_lines"].append({"role": role, "message": {"content": [{"type": "text", "text": text}]}})
    os.makedirs(transcript_dir, exist_ok=True)
    with open(transcript_path + ".tmp", "w") as transcript_file:
        transcript_file.write("".join(json.dumps(line) + "\n" for line in state["transcript_lines"]))
    os.replace(transcript_path + ".tmp", transcript_path)


def run_hooks(event_name, fields):
    hooks_dir = os.path.join(grok_home, "hooks")
    with open(os.path.join(hooks_dir, "mngr.json")) as hooks_file:
        hooks_config = json.load(hooks_file)
    payload = dict(fields, hookEventName=event_name, sessionId=session_id, cwd=work_dir)
    for matcher in hooks_config["hooks"].get(HOOK_EVENT_NAMES[event_name], []):
        for hook in matcher["hooks"]:
            command_path = os.path.join(hooks_dir, hook["command"])
            subprocess.run([command_path], input=json.dumps(payload).encode(), cwd=work_dir, check=True, timeout=30)


def render():
    columns, rows = os.get_terminal_size(sys.stdout.fileno())
    is_busy = state["prompt_id"] is not None
    text = state["text"]
    if text:
        footer = ("Enter:queue" if is_busy else "Enter:send") + "  │  Opt+Enter:newline  │  " + FOOTER_TAIL_HINTS
    elif is_busy:
        footer = BUSY_FOOTER
    else:
        footer = FOOTER_TAIL_HINTS
    box_width = columns - 6
    lines = [""] * (rows - 7)
    lines.append("   ⠋ Responding… 1.0s" if is_busy else "")
    lines.append("")
    lines.append("  ╭" + "─" * box_width + "╮")
    lines.append("  │ ❯ " + text[: box_width - 3].ljust(box_width - 3) + "│")
    lines.append("  ╰" + "─" * box_width + "╯")
    lines.append("")
    lines.append("  " + footer + "   [unified]")
    os.write(sys.stdout.fileno(), ("\x1b[H\x1b[2J" + "\r\n".join(lines)).encode())


def submit():
    prompt_id = str(uuid.uuid4())
    prompt = state["text"]
    state["text"] = ""
    state["prompt"] = prompt
    with open(run_marker_path, "w") as run_marker_file:
        run_marker_file.write(prompt_id)
    run_hooks("user_prompt_submit", {"promptId": prompt_id, "prompt": prompt})
    state["prompt_id"] = prompt_id


def finish_turn():
    os.remove(release_path)
    prompt_id = state["prompt_id"]
    write_transcript("user", "<user_query>\n%s\n</user_query>" % state["prompt"])
    write_transcript("assistant", "stand-in reply")
    run_hooks("stop", {"promptId": prompt_id, "reason": "end_turn", "stopHookActive": False, "backgroundTasks": []})
    os.remove(run_marker_path)
    state["prompt_id"] = None


def handle_key(character):
    if character in ("\r", "\n"):
        if state["text"] and state["prompt_id"] is None:
            submit()
    elif character == "\x7f":
        state["text"] = state["text"][:-1]
    elif character == "\x11":
        state["is_running"] = False
    elif character.isprintable():
        state["text"] += character
    else:
        pass


terminal_fd = sys.stdin.fileno()
saved_terminal_attributes = termios.tcgetattr(terminal_fd)
tty.setraw(terminal_fd)
try:
    run_hooks("session_start", {"source": "new"})
    render()
    while state["is_running"]:
        readable, _, _ = select.select([terminal_fd], [], [], 0.1)
        if readable:
            for character in os.read(terminal_fd, 4096).decode("utf-8", "replace"):
                handle_key(character)
            render()
        if state["prompt_id"] is not None and os.path.exists(release_path):
            finish_turn()
            render()
finally:
    termios.tcsetattr(terminal_fd, termios.TCSADRAIN, saved_terminal_attributes)
"""

_MESSAGE: Final[str] = "hello from the grok stand-in 7731"
_HOOK_HANDLER_RELATIVE_PATH: Final[Path] = GROK_HOME_RELATIVE_PATH / "hooks" / "grok_hook.py"


@contextmanager
def _created_standin_grok_agent(
    temp_mngr_ctx: MngrContext, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Generator[GrokAgent, None, None]:
    """A grok agent created as `mngr create` creates one, running the stand-in grok; its tmux session goes on exit."""
    put_executable_first_on_path(tmp_path / "standin-bin", monkeypatch, "grok", _STANDIN_GROK_SCRIPT)
    bash_path = shutil.which("bash")
    assert bash_path is not None
    monkeypatch.setenv("SHELL", bash_path)
    monkeypatch.setenv("MNGR_GROK_SUPERVISOR_POLL_SECONDS", "1")
    work_dir = tmp_path / "project"
    work_dir.mkdir()
    mngr_ctx = temp_mngr_ctx.model_copy_update(to_update(temp_mngr_ctx.field_ref().is_auto_approve, True))
    local_host = get_local_host(mngr_ctx)
    agent_name = AgentName(f"grok-standin-{get_short_random_string()}")

    with tmux_session_cleanup(f"{mngr_ctx.config.prefix}{agent_name}"):
        result = create(
            source_location=HostLocation(host=local_host, path=work_dir),
            target_host=local_host,
            agent_options=CreateAgentOptions(
                name=agent_name, agent_type=AgentTypeName("grok"), transfer_mode=TransferMode.NONE
            ),
            mngr_ctx=mngr_ctx,
        )
        assert isinstance(result.agent, GrokAgent)
        yield result.agent


@pytest.mark.tmux
def test_grok_agent_confirms_a_message_and_reports_its_turn(
    temp_mngr_ctx: MngrContext, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _created_standin_grok_agent(temp_mngr_ctx, tmp_path, monkeypatch) as agent:
        state_dir = agent._get_agent_dir()
        assert (state_dir / SESSION_STARTED_FILENAME).is_file()
        assert not (state_dir / ACTIVE_MARKER_FILENAME).exists()

        with capture_loguru(level="DEBUG") as log_output:
            agent.send_message(_MESSAGE)

        assert "Message submitted successfully (confirmed by submissions-log)" in log_output.getvalue()
        assert (
            f" {normalized_prompt_tail(_MESSAGE)}\n"
            in (state_dir / GROK_PLUGIN_STATE_RELATIVE_PATH / SUBMISSIONS_LOG_FILENAME).read_text()
        )
        assert (state_dir / ACTIVE_MARKER_FILENAME).is_file()

        (state_dir / "standin_release_turn").touch()

        wait_for(
            lambda: not (state_dir / ACTIVE_MARKER_FILENAME).exists(),
            timeout=30.0,
            error_message="the grok turn never ended: the active marker is still present",
        )
        hook_log_lines = (state_dir / "logs" / "grok_hooks.log").read_text().splitlines()
        assert f" event={SYNC_RUN_FLAG} " in hook_log_lines[-1] and hook_log_lines[-1].endswith(" active:off")
        assert list((state_dir / ROOT_TURNS_RELATIVE_PATH).iterdir()) == []
        steps = read_common_transcript_records(state_dir)[1:]
        assert [(step["source"], step["message"], step["extra"].get("finish_reason")) for step in steps] == [
            ("user", _MESSAGE, None),
            ("agent", "stand-in reply", "end_turn"),
        ]


@pytest.mark.tmux
@pytest.mark.rsync
def test_upgrade_restarts_a_grok_agent_onto_the_new_hook_handler_and_waits_for_its_session(
    temp_mngr_ctx: MngrContext, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _created_standin_grok_agent(temp_mngr_ctx, tmp_path, monkeypatch) as agent:
        state_dir = agent._get_agent_dir()
        hook_handler_path = state_dir / _HOOK_HANDLER_RELATIVE_PATH
        created_hook_handler = hook_handler_path.read_text()
        hook_handler_path.write_text(created_hook_handler + "\n# an older handler 7731\n")
        session_started_before = (state_dir / SESSION_STARTED_FILENAME).stat().st_mtime_ns
        session_id_before = (state_dir / SESSION_ID_RELATIVE_PATH).read_text()

        # The stand-in runs as python3, not grok, so mngr reads the agent as DONE and only a forced upgrade restarts it.
        outcome = upgrade_agent(
            agent, agent.host, is_forced=True, is_dry_run=False, is_caller=False, mngr_ctx=agent.mngr_ctx
        )

        assert isinstance(outcome, AgentUpgraded)
        assert (outcome.plan, outcome.prior_state, outcome.changed_paths) == (
            UpgradePlan.RESTART_INTERRUPTING,
            AgentLifecycleState.DONE,
            (_HOOK_HANDLER_RELATIVE_PATH,),
        )
        assert hook_handler_path.read_text() == created_hook_handler
        assert (state_dir / SESSION_STARTED_FILENAME).stat().st_mtime_ns != session_started_before
        assert (state_dir / SESSION_ID_RELATIVE_PATH).read_text() == session_id_before
        assert (state_dir / GROK_SESSIONS_RELATIVE_PATH / session_id_before.strip() / SESSION_META_FILENAME).is_file()

        with capture_loguru(level="DEBUG") as log_output:
            agent.send_message(_MESSAGE)

        assert "Message submitted successfully (confirmed by submissions-log)" in log_output.getvalue()


@pytest.mark.tmux
def test_start_refuses_a_stopped_grok_agent_once_the_host_s_grok_is_1_x_and_changes_nothing(
    temp_mngr_ctx: MngrContext, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _created_standin_grok_agent(temp_mngr_ctx, tmp_path, monkeypatch) as agent:
        state_dir = agent._get_agent_dir()
        agent.host.stop_agents([agent.id])
        files_before = read_files_under(state_dir)
        invocation_log_path = put_version_printing_grok_first_on_path(
            monkeypatch, tmp_path / "grok-1-x", GROK_1_0_100_VERSION_LINE
        )

        with pytest.raises(AgentInstallationError) as start_error_info:
            start_agents_locked(agent.host, [agent.id], is_restart=False)
        with pytest.raises(AgentInstallationError) as message_start_error_info:
            ensure_agent_started(agent, agent.host, is_start_desired=True)

        assert str(start_error_info.value) == GROK_1_0_100_REFUSAL
        assert str(message_start_error_info.value) == GROK_1_0_100_REFUSAL
        assert agent.get_lifecycle_state() == AgentLifecycleState.STOPPED
        assert read_files_under(state_dir) == files_before
        assert invocation_log_path.read_text() == "--version\n--version\n"
