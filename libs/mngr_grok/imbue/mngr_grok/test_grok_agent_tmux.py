import json
import shutil
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Final

import pluggy
import pytest
from click.testing import CliRunner

from imbue.imbue_common.model_update import to_update
from imbue.mngr.api.create import create
from imbue.mngr.api.providers import get_local_host
from imbue.mngr.api.testing import upgrade_agent
from imbue.mngr.api.upgrade import AgentUpgraded
from imbue.mngr.api.upgrade import UpgradePlan
from imbue.mngr.cli.start import start
from imbue.mngr.config.data_types import MngrContext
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
from imbue.mngr.utils.testing import write_executable_script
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
from imbue.mngr_grok.testing import put_executable_first_on_path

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

_GROK_FAILING_AT_LAUNCH_SCRIPT: Final[str] = "#!/bin/sh\necho 'grok: cannot start 4407' >&2\nexit 1\n"
_STANDIN_BIN_DIR_NAME: Final[str] = "standin-bin"

_MESSAGE: Final[str] = "hello from the grok stand-in 7731"
_HOOK_HANDLER_RELATIVE_PATH: Final[Path] = GROK_HOME_RELATIVE_PATH / "hooks" / "grok_hook.py"


def _is_last_line_a_sync_run_that_ended_activity(hook_log: str) -> bool:
    """Whether the hook log's last line is a `--sync-run` that switched the active marker off.

    The handler removes the marker before it appends its log line.
    """
    lines = hook_log.splitlines()
    return bool(lines) and f" event={SYNC_RUN_FLAG} " in lines[-1] and lines[-1].endswith(" active:off")


@contextmanager
def _created_standin_grok_agent(
    temp_mngr_ctx: MngrContext, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Generator[GrokAgent, None, None]:
    """A grok agent created as `mngr create` creates one, running the stand-in grok; its tmux session goes on exit."""
    put_executable_first_on_path(tmp_path / _STANDIN_BIN_DIR_NAME, monkeypatch, "grok", _STANDIN_GROK_SCRIPT)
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

        hook_log_path = state_dir / "logs" / "grok_hooks.log"
        wait_for(
            lambda: _is_last_line_a_sync_run_that_ended_activity(hook_log_path.read_text()),
            timeout=30.0,
            error_message="the grok turn never ended: no sync run logged the active marker going off",
        )
        assert not (state_dir / ACTIVE_MARKER_FILENAME).exists()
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
def test_start_exits_non_zero_for_a_grok_agent_whose_grok_exits_at_launch(
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    with _created_standin_grok_agent(temp_mngr_ctx, tmp_path, monkeypatch) as agent:
        agent.host.stop_agents([agent.id])
        write_executable_script(tmp_path / _STANDIN_BIN_DIR_NAME / "grok", _GROK_FAILING_AT_LAUNCH_SCRIPT)

        result = cli_runner.invoke(
            start, [str(agent.name), "--format", "json"], obj=plugin_manager, catch_exceptions=False
        )

        assert result.exit_code == 1, result.output
        data = json.loads(result.stdout.strip())
        assert data["started_agents"] == []
        assert data["failed_agents"] == [
            {
                "agent": str(agent.name),
                "error": f"grok's SessionStart hook did not run within {temp_mngr_ctx.config.agent_ready_timeout}s "
                "(the pane content is in the log)",
            }
        ]
