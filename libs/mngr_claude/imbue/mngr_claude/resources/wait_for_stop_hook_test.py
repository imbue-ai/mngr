import importlib.resources
import json
import os
import shutil
import signal
import subprocess
from collections.abc import Generator
from contextlib import contextmanager
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from pathlib import Path
from typing import Any
from typing import Final
from urllib.parse import quote
from uuid import uuid4

import pytest

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.model_update import to_update
from imbue.mngr import resources as mngr_resources
from imbue.mngr.hosts.background_tasks import TURN_END_FILE_NAME
from imbue.mngr.primitives import BackgroundTaskKind
from imbue.mngr.primitives import TurnEnd
from imbue.mngr.primitives import TurnEndKind
from imbue.mngr.utils.polling import poll_until
from imbue.mngr.utils.testing import HOSTILE_NATIVE_TYPES
from imbue.mngr.utils.testing import read_background_task_records_in
from imbue.mngr.utils.testing import read_turn_end_in
from imbue.mngr_claude.compaction import parse_iso_timestamp
from imbue.mngr_claude.resources.testing import make_assistant_record
from imbue.mngr_claude.resources.testing import make_user_record
from imbue.mngr_claude.resources.testing import write_raw_transcript
from imbue.mngr_claude.testing import BACKGROUND_TASK_KIND_BY_CLAUDE_TASK_LABEL

_WAIT_FOR_STOP_HOOK_PATH: Final[Path] = Path(__file__).parent / "wait_for_stop_hook.sh"
_BACKGROUND_TASK_RECORD_LIB_NAME: Final[str] = "mngr_background_task_lib.sh"
_STREAM_TRANSCRIPT_PATH: Final[Path] = Path(__file__).parent / "stream_transcript.sh"
_HOOK_TIMEOUT_SECONDS: Final[float] = 30.0
# How long a test watches a hook that should be waiting before it lets the hook go on
_HOOK_HELD_SECONDS: Final[float] = 1.0
_REQUIRES_PROC = pytest.mark.skipif(
    not Path("/proc").is_dir(), reason="the hook finds its Claude process and the other stop hooks through /proc"
)
# Long enough that the race test can append a record while the hook waits to re-check
_SLOW_REQUEUE_RECHECK_DELAY_SECONDS: Final[float] = 2.0
# How far the test's clock and the hook's may read apart
_CLOCK_SLACK: Final[timedelta] = timedelta(seconds=30)


class _StopHook(FrozenModel):
    """One prepared stop-hook invocation and the files it reads and writes."""

    hook_input: str
    env: dict[str, str]
    transcript: Path
    active_marker: Path
    idle_since: Path
    activity_events: Path
    record_dir: Path


def _queue_operation(operation: str, content: str = "", timestamp: str = "2026-01-01T00:00:03.000Z") -> dict[str, Any]:
    return {"type": "queue-operation", "operation": operation, "timestamp": timestamp, "content": content}


def _stop_hook_summary() -> dict[str, Any]:
    return {"type": "system", "subtype": "stop_hook_summary", "hookCount": 1, "uuid": uuid4().hex}


def _prompt(text: str) -> dict[str, Any]:
    return make_user_record(uuid4().hex, text=text)


def _reply(text: str) -> dict[str, Any]:
    return make_assistant_record(uuid4().hex, text=text)


def _stop_hook_feedback() -> dict[str, Any]:
    # The record Claude Code writes as soon as a stop hook exits 2, shaped as Claude Code 2.1.305 writes it
    return {
        "type": "user",
        "message": {
            "role": "user",
            "content": "Stop hook feedback:\n[check_repo_root.sh]: Be sure to return to the repo root when you finish!\n",
        },
        "isMeta": True,
        "uuid": uuid4().hex,
    }


def _api_error(timestamp: str) -> dict[str, Any]:
    record = make_assistant_record(uuid4().hex, text="API Error: 529 Overloaded.", timestamp=timestamp)
    return {**record, "isApiErrorMessage": True, "error": "server_error"}


def _queued_prompt_dequeued_ahead_of_api_error(content: str) -> list[dict[str, Any]]:
    # Claude Code dequeues the next prompt as soon as the StopFailure hooks start,
    # writing the dequeue ahead of the older API-error record
    return [
        _queue_operation("enqueue", content, timestamp="2026-01-01T00:00:03.000Z"),
        _queue_operation("dequeue", timestamp="2026-01-01T00:00:05.031Z"),
        _api_error(timestamp="2026-01-01T00:00:05.000Z"),
    ]


def _install_shared_shell_lib(agent_state_dir: Path, lib_name: str) -> None:
    """Stage one of mngr's shared shell libraries in the agent's ``commands/`` dir."""
    commands_dir = agent_state_dir / "commands"
    commands_dir.mkdir(parents=True, exist_ok=True)
    (commands_dir / lib_name).write_text(importlib.resources.files(mngr_resources).joinpath(lib_name).read_text())


def _install_background_task_record_lib(agent_state_dir: Path) -> None:
    """Stage the shared background task record library where the hook sources it from.

    Host._ensure_shared_shell_libs writes it into the agent's ``commands/`` dir at
    provisioning time; this is that one file, so the hook under test writes records the
    way it does on a real agent rather than against a stand-in.
    """
    _install_shared_shell_lib(agent_state_dir, _BACKGROUND_TASK_RECORD_LIB_NAME)


def _prepare_stop_hook(
    tmp_path: Path,
    transcript_records: list[dict[str, Any]] | None,
    hook_event_name: str = "Stop",
    requeue_recheck_delay_seconds: float = 0.0,
    background_tasks: list[dict[str, Any]] | None = None,
    is_background_task_record_lib_installed: bool = True,
) -> _StopHook:
    """Set up the stop hook for the end of a turn that set the ``active`` marker.

    ``transcript_records`` is the session transcript the hook input points at; None
    sends no ``transcript_path``, as claude versions without the field do.

    ``is_background_task_record_lib_installed`` stages the shared background task record
    library into the agent's ``commands/`` dir the way ``Host._ensure_shared_shell_libs``
    does, which is the state every provisioned agent is in. Clearing it reproduces an agent
    provisioned before the library existed.
    """
    agent_state_dir = tmp_path / "agent_state"
    agent_state_dir.mkdir()
    host_dir = tmp_path / "host"
    host_dir.mkdir()
    (agent_state_dir / "active").touch()
    if is_background_task_record_lib_installed:
        _install_background_task_record_lib(agent_state_dir)
    transcript = tmp_path / "session.jsonl"
    hook_input: dict[str, Any] = {"hook_event_name": hook_event_name, "session_id": uuid4().hex}
    if transcript_records is not None:
        write_raw_transcript(transcript, transcript_records)
        hook_input["transcript_path"] = str(transcript)
    if background_tasks is not None:
        hook_input["background_tasks"] = background_tasks
    return _StopHook(
        hook_input=json.dumps(hook_input),
        env={
            **os.environ,
            "MAIN_CLAUDE_SESSION_ID": uuid4().hex,
            # Claude sets the session's project root for every hook; the test's own dir, never the runner's.
            "CLAUDE_PROJECT_DIR": str(tmp_path),
            "MNGR_AGENT_STATE_DIR": str(agent_state_dir),
            "MNGR_HOST_DIR": str(host_dir),
            "HOOK_MAX_WAIT": "0",
            "HOOK_FINAL_MESSAGE_MAX_WAIT": "0",
            "HOOK_REQUEUE_RECHECK_DELAY": str(requeue_recheck_delay_seconds),
        },
        transcript=transcript,
        active_marker=agent_state_dir / "active",
        idle_since=agent_state_dir / "idle_since",
        activity_events=host_dir / "events" / "mngr" / "activity" / "events.jsonl",
        record_dir=agent_state_dir / "background_tasks",
    )


def _run_prepared_stop_hook(
    hook: _StopHook,
    cwd: Path,
    hook_input: str | None = None,
    claude_stand_in: Path | None = None,
    bash_path: str = "bash",
    is_traced: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run the hook against an agent state dir the caller has already arranged.

    ``hook_input`` replaces the prepared payload, for a test that adds a field to it.

    ``claude_stand_in`` is a bash binary named ``claude`` to run the hook under, for a test
    that needs the hook to find its Claude process.

    ``bash_path`` is the bash that runs the hook, for a test of a bash other than the PATH's.

    ``is_traced`` runs the hook under ``bash -x``, for a test that reads the trace on stderr.
    """
    hook_command = [bash_path, *(["-x"] if is_traced else []), str(_WAIT_FOR_STOP_HOOK_PATH)]
    if claude_stand_in is not None:
        # A second command keeps bash from exec'ing the hook in place of the `claude` process.
        hook_command = [str(claude_stand_in), "-c", f'bash "{_WAIT_FOR_STOP_HOOK_PATH}"; exit $?']
    return subprocess.run(
        hook_command,
        input=hook.hook_input if hook_input is None else hook_input,
        capture_output=True,
        text=True,
        timeout=_HOOK_TIMEOUT_SECONDS,
        env=hook.env,
        cwd=cwd,
    )


def _send_payload(process: subprocess.Popen[str], hook: _StopHook) -> None:
    assert process.stdin is not None
    process.stdin.write(hook.hook_input)
    process.stdin.close()


@contextmanager
def _started_stop_hook(hook: _StopHook, cwd: Path) -> Generator[subprocess.Popen[str], None, None]:
    """Start the hook and hand it its payload, for a test that acts while the hook runs."""
    with subprocess.Popen(
        ["bash", str(_WAIT_FOR_STOP_HOOK_PATH)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=hook.env,
        cwd=cwd,
    ) as process:
        _send_payload(process, hook)
        yield process


def _wait_for_hook_to_succeed(process: subprocess.Popen[str]) -> str:
    """Wait for a started hook to exit 0, and return what it printed."""
    process.wait(timeout=_HOOK_TIMEOUT_SECONDS)
    assert process.stdout is not None and process.stderr is not None
    stdout, stderr = process.stdout.read(), process.stderr.read()
    assert process.returncode == 0, stderr
    return stdout


def _run_stop_hook_at_turn_end(
    tmp_path: Path,
    transcript_records: list[dict[str, Any]] | None,
    hook_event_name: str = "Stop",
    background_tasks: list[dict[str, Any]] | None = None,
    is_background_task_record_lib_installed: bool = True,
) -> _StopHook:
    hook = _prepare_stop_hook(
        tmp_path,
        transcript_records,
        hook_event_name,
        background_tasks=background_tasks,
        is_background_task_record_lib_installed=is_background_task_record_lib_installed,
    )
    result = _run_prepared_stop_hook(hook, tmp_path)
    assert result.returncode == 0, result.stderr
    return hook


def _assert_left_active(hook: _StopHook) -> None:
    assert hook.active_marker.exists()
    assert not hook.idle_since.exists()
    assert not hook.activity_events.exists()


def _assert_marked_idle(hook: _StopHook) -> None:
    assert not hook.active_marker.exists()
    assert hook.idle_since.exists()
    assert len(hook.activity_events.read_text().splitlines()) == 1


def _turn_end_after(hook: _StopHook) -> TurnEnd | None:
    return read_turn_end_in(hook.active_marker.parent)


def _with_transcript_streamer(tmp_path: Path, hook: _StopHook, final_reply: str | None) -> _StopHook:
    """Install the real raw-transcript streamer, so the hook's flush streams the session file.

    The session file moves under a Claude config dir, where the streamer looks for it, and
    the payload names ``final_reply`` as the turn's last assistant message, as Claude Code does;
    None leaves the field out.
    """
    agent_state_dir = hook.active_marker.parent
    commands_dir = agent_state_dir / "commands"
    commands_dir.mkdir(parents=True, exist_ok=True)
    streamer = commands_dir / _STREAM_TRANSCRIPT_PATH.name
    streamer.write_text(_STREAM_TRANSCRIPT_PATH.read_text())
    streamer.chmod(0o755)
    for lib_name in ("mngr_log.sh", "mngr_transcript_lib.sh", "mngr_common_transcript_lib.sh"):
        _install_shared_shell_lib(agent_state_dir, lib_name)
    session_id = uuid4().hex
    config_dir = tmp_path / "claude_config"
    session_file = config_dir / "projects" / "project" / f"{session_id}.jsonl"
    session_file.parent.mkdir(parents=True)
    hook.transcript.rename(session_file)
    (agent_state_dir / "claude_session_id_history").write_text(f"{session_id} startup\n")
    (agent_state_dir / "claude_session_id").write_text(f"{session_id}\n")
    hook_input = {**json.loads(hook.hook_input), "transcript_path": str(session_file)}
    if final_reply is not None:
        hook_input["last_assistant_message"] = final_reply
    return hook.model_copy_update(
        to_update(hook.field_ref().hook_input, json.dumps(hook_input)),
        to_update(hook.field_ref().env, {**hook.env, "CLAUDE_CONFIG_DIR": str(config_dir)}),
        to_update(hook.field_ref().transcript, session_file),
    )


def _with_env(hook: _StopHook, **overrides: str) -> _StopHook:
    return hook.model_copy_update(to_update(hook.field_ref().env, {**hook.env, **overrides}))


def _raw_transcript_of(hook: _StopHook) -> Path:
    return hook.active_marker.parent / "logs" / "claude_transcript" / "events.jsonl"


@pytest.mark.parametrize(
    "records_before_the_final_reply",
    [
        pytest.param([_prompt("go")], id="first_turn"),
        pytest.param([_prompt("go"), _reply("all done"), _prompt("go on")], id="earlier_turn_ended_on_the_same_reply"),
    ],
)
def test_stop_hook_flushes_the_transcript_only_once_the_final_reply_has_reached_it(
    tmp_path: Path, records_before_the_final_reply: list[dict[str, Any]]
) -> None:
    """Claude Code starts its stop hooks before the turn's last record is in the session file."""
    final_reply = _reply("all done")
    hook = _with_env(
        _with_transcript_streamer(tmp_path, _prepare_stop_hook(tmp_path, records_before_the_final_reply), "all done"),
        # The hook gives up on the reply no sooner than the test gives up on the hook
        HOOK_FINAL_MESSAGE_MAX_WAIT=str(int(_HOOK_TIMEOUT_SECONDS)),
    )
    raw_transcript = _raw_transcript_of(hook)
    with _started_stop_hook(hook, tmp_path) as process:
        is_flushed_without_the_reply = poll_until(
            raw_transcript.exists, timeout=_HOOK_HELD_SECONDS, poll_interval=0.01
        )
        is_marker_kept = hook.active_marker.exists()
        with hook.transcript.open("a") as transcript:
            transcript.write(json.dumps(final_reply) + "\n")
        _wait_for_hook_to_succeed(process)

    assert not is_flushed_without_the_reply
    assert is_marker_kept
    assert final_reply["uuid"] in raw_transcript.read_text()
    _assert_marked_idle(hook)


@pytest.mark.parametrize(
    ("hook_event_name", "final_reply", "transcript_records"),
    [
        pytest.param(
            "Stop",
            "all done",
            [_prompt("go"), _reply("all done"), _stop_hook_feedback()],
            id="the_feedback_of_a_stop_hook_that_blocked",
        ),
        pytest.param(
            "StopFailure",
            "API Error: 529 Overloaded.",
            [_prompt("hello"), *_queued_prompt_dequeued_ahead_of_api_error("next"), _prompt("next")],
            id="the_next_turn_a_failed_turn_end_let_start",
        ),
    ],
)
def test_stop_hook_finds_a_final_reply_that_later_records_follow(
    tmp_path: Path, hook_event_name: str, final_reply: str, transcript_records: list[dict[str, Any]]
) -> None:
    hook = _prepare_stop_hook(tmp_path, transcript_records, hook_event_name)
    hook_input = json.dumps({**json.loads(hook.hook_input), "last_assistant_message": final_reply})

    result = _run_prepared_stop_hook(hook, tmp_path, hook_input=hook_input)

    assert result.returncode == 0, result.stderr
    assert "the final reply did not reach the transcript" not in result.stderr


def test_stop_hook_waits_its_whole_bound_before_the_flush_when_the_payload_names_no_final_reply(
    tmp_path: Path,
) -> None:
    """Without the reply's text the hook cannot tell when the turn's last record has reached the session file."""
    final_reply = _reply("all done")
    hook = _with_env(
        _with_transcript_streamer(tmp_path, _prepare_stop_hook(tmp_path, [_prompt("go")]), None),
        # Leaves the test seconds to spare to write the reply once it has stopped watching the hook
        HOOK_FINAL_MESSAGE_MAX_WAIT=str(int(_HOOK_HELD_SECONDS) + 2),
    )
    raw_transcript = _raw_transcript_of(hook)
    with _started_stop_hook(hook, tmp_path) as process:
        is_flushed_without_the_reply = poll_until(
            raw_transcript.exists, timeout=_HOOK_HELD_SECONDS, poll_interval=0.01
        )
        with hook.transcript.open("a") as transcript:
            transcript.write(json.dumps(final_reply) + "\n")
        _wait_for_hook_to_succeed(process)

    assert not is_flushed_without_the_reply
    assert final_reply["uuid"] in raw_transcript.read_text()
    _assert_marked_idle(hook)


def _pauses_between_checks(tmp_path: Path, poll_schedule: str, final_message_max_wait_seconds: int) -> list[str]:
    """The pauses, in seconds, of a hook that waits out its whole bound for a final reply that never comes."""
    hook = _prepare_stop_hook(tmp_path, [_prompt("go")])
    _install_shared_shell_lib(hook.active_marker.parent, "mngr_common_transcript_lib.sh")
    hook = _with_env(
        hook, HOOK_POLL_SCHEDULE=poll_schedule, HOOK_FINAL_MESSAGE_MAX_WAIT=str(final_message_max_wait_seconds)
    )
    hook_input = json.dumps({**json.loads(hook.hook_input), "last_assistant_message": "never written"})

    result = _run_prepared_stop_hook(hook, tmp_path, hook_input=hook_input, is_traced=True)

    assert result.returncode == 0, result.stderr
    assert "the final reply did not reach the transcript" in result.stderr
    wait_call = " mngr_common_transcript_poll_wait "
    return [
        line.lstrip("+").removeprefix(wait_call)
        for line in result.stderr.splitlines()
        if line.lstrip("+").startswith(wait_call)
    ]


def test_stop_hook_checks_less_and_less_often_the_longer_it_waits(tmp_path: Path) -> None:
    # A bound counted in SECONDS can end a second early, as SECONDS ticks on the wall clock's whole seconds
    pauses = _pauses_between_checks(tmp_path, poll_schedule="50:200 200:400 400", final_message_max_wait_seconds=3)

    assert pauses[:6] == ["0.050"] * 4 + ["0.200"] * 2
    assert len(pauses) > 6 and set(pauses[6:]) == {"0.400"}


def test_stop_hook_never_pauses_past_the_second_its_wait_gives_up_at(tmp_path: Path) -> None:
    pauses = _pauses_between_checks(tmp_path, poll_schedule="5000", final_message_max_wait_seconds=2)

    assert pauses and set(pauses) <= {"1", "2"}
    assert sum(int(pause) for pause in pauses) <= 2


def test_stop_hook_stops_waiting_for_a_final_reply_that_never_reaches_the_transcript(tmp_path: Path) -> None:
    hook = _with_env(
        _with_transcript_streamer(tmp_path, _prepare_stop_hook(tmp_path, [_prompt("go")]), "never written"),
        HOOK_FINAL_MESSAGE_MAX_WAIT="1",
    )

    result = _run_prepared_stop_hook(hook, tmp_path)

    assert result.returncode == 0, result.stderr
    assert "the final reply did not reach the transcript" in result.stderr
    assert len(_raw_transcript_of(hook).read_text().splitlines()) == 1
    _assert_marked_idle(hook)


def _run_transcript_streamer_pass(hook: _StopHook) -> None:
    """Run one pass of the streamer ``_with_transcript_streamer`` installed, as its daemon does once a second."""
    result = subprocess.run(
        ["bash", str(hook.active_marker.parent / "commands" / _STREAM_TRANSCRIPT_PATH.name), "--single-pass"],
        capture_output=True,
        text=True,
        timeout=_HOOK_TIMEOUT_SECONDS,
        env=hook.env,
    )
    assert result.returncode == 0, result.stderr


_TURN_WITH_NO_BLOCK_BEFORE_IT: Final[tuple[dict[str, Any], ...]] = (_prompt("go"), _reply("done"))
_TURN_WITH_A_BLOCK_BEFORE_IT: Final[tuple[dict[str, Any], ...]] = (
    _prompt("go"),
    _stop_hook_feedback(),
    _stop_hook_summary(),
    _reply("done"),
)


@pytest.mark.parametrize(
    "records_of_the_turn",
    [
        pytest.param(_TURN_WITH_NO_BLOCK_BEFORE_IT, id="the_sessions_first_block"),
        pytest.param(_TURN_WITH_A_BLOCK_BEFORE_IT, id="a_block_earlier_in_the_session"),
    ],
)
def test_agent_reads_active_again_when_a_stop_hook_blocks_the_turn_end_after_this_hook_marked_it_idle(
    tmp_path: Path, records_of_the_turn: tuple[dict[str, Any], ...]
) -> None:
    """A stop hook this one did not wait for can still block the turn end, and no hook fires as claude goes back to work."""
    hook = _with_transcript_streamer(tmp_path, _prepare_stop_hook(tmp_path, list(records_of_the_turn)), "done")
    result = _run_prepared_stop_hook(hook, tmp_path)
    assert result.returncode == 0, result.stderr
    _assert_marked_idle(hook)

    with hook.transcript.open("a") as transcript:
        transcript.write(json.dumps(_stop_hook_feedback()) + "\n" + json.dumps(_stop_hook_summary()) + "\n")
    _run_transcript_streamer_pass(hook)

    assert hook.active_marker.exists()
    assert not hook.idle_since.exists()
    assert _turn_end_after(hook) is None
    reasons = [json.loads(line).get("reason") for line in hook.activity_events.read_text().splitlines()]
    assert reasons == [None, "stop_hook_block_heal"]


def test_agent_stays_idle_when_the_turn_ends_with_no_block_after_one_earlier_in_the_session(tmp_path: Path) -> None:
    hook = _with_transcript_streamer(
        tmp_path, _prepare_stop_hook(tmp_path, list(_TURN_WITH_A_BLOCK_BEFORE_IT)), "done"
    )
    result = _run_prepared_stop_hook(hook, tmp_path)
    assert result.returncode == 0, result.stderr

    with hook.transcript.open("a") as transcript:
        transcript.write(json.dumps(_stop_hook_summary()) + "\n")
    _run_transcript_streamer_pass(hook)

    _assert_marked_idle(hook)
    assert _turn_end_after(hook) is not None


def test_agent_stays_idle_when_the_stop_hook_cannot_count_the_blocks_after_an_earlier_turn_end_counted_fewer(
    tmp_path: Path,
) -> None:
    """A count from an earlier turn end does not describe this one, so the streamer must have none to go by."""
    hook = _with_transcript_streamer(
        tmp_path, _prepare_stop_hook(tmp_path, list(_TURN_WITH_A_BLOCK_BEFORE_IT)), "done"
    )
    (hook.active_marker.parent / "stop_hook_blocks_seen").write_text(f"0\n{hook.transcript.name}\n")
    payload_without_a_transcript = {
        key: value for key, value in json.loads(hook.hook_input).items() if key != "transcript_path"
    }
    result = _run_prepared_stop_hook(hook, tmp_path, hook_input=json.dumps(payload_without_a_transcript))
    assert result.returncode == 0, result.stderr

    with hook.transcript.open("a") as transcript:
        transcript.write(json.dumps(_stop_hook_summary()) + "\n")
    _run_transcript_streamer_pass(hook)

    _assert_marked_idle(hook)
    assert _turn_end_after(hook) is not None


def test_stop_hook_flushes_the_transcript_again_when_a_signal_cuts_its_first_flush_short(tmp_path: Path) -> None:
    """bash handles a signal as soon as the pass it is waiting on returns, which is before the converter's pass."""
    hook = _prepare_stop_hook(tmp_path, [_prompt("go"), _reply("done")])
    agent_state_dir = hook.active_marker.parent
    _install_shared_shell_lib(agent_state_dir, "mngr_common_transcript_lib.sh")
    commands_dir = agent_state_dir / "commands"
    pass_log = tmp_path / "flush_passes"
    release_file = tmp_path / "release"
    streamer = commands_dir / "stream_transcript.sh"
    streamer.write_text(f'echo stream >> "{pass_log}"\nuntil [ -e "{release_file}" ]; do sleep 0.05; done\n')
    converter = commands_dir / "common_transcript.sh"
    converter.write_text(f'echo convert >> "{pass_log}"\n')
    streamer.chmod(0o755)
    converter.chmod(0o755)
    with _started_stop_hook(hook, tmp_path) as process:
        is_first_pass_running = poll_until(pass_log.exists, timeout=_HOOK_TIMEOUT_SECONDS, poll_interval=0.01)
        process.send_signal(signal.SIGTERM)
        release_file.touch()
        _wait_for_hook_to_succeed(process)

    assert is_first_pass_running
    assert pass_log.read_text().split() == ["stream", "stream", "convert"]
    _assert_marked_idle(hook)


def _make_fake_claude(tmp_path: Path) -> Path:
    """Copy bash to a binary named ``claude``, the process name the hook knows its Claude process by."""
    fake_claude = tmp_path / "bin" / "claude"
    fake_claude.parent.mkdir()
    bash = shutil.which("bash")
    assert bash is not None
    shutil.copy(bash, fake_claude)
    return fake_claude


def _start_fake_claude_with_another_process(
    tmp_path: Path,
    hook: _StopHook,
    # The other process runs until this file exists
    release_file: Path,
    is_carrying_project_dir: bool,
    # A process started ahead of the hook waits, with the hook, for a line on stdin
    is_started_ahead_of_the_hook: bool,
) -> subprocess.Popen[str]:
    """Run the hook under a bash named ``claude`` that has one other child, as Claude has its other stop hooks."""
    fake_claude = _make_fake_claude(tmp_path)
    environment = "" if is_carrying_project_dir else "unset CLAUDE_PROJECT_DIR; "
    other_pid_file = tmp_path / "other_pid"
    script = (
        f'( {environment}exec bash -c \'until [ -e "$0" ]; do sleep 0.05; done\' "{release_file}" ) &\n'
        # Renamed into place, so the file a test waits for never exists without the pid in it
        f'echo $! > "{other_pid_file}.tmp" && mv "{other_pid_file}.tmp" "{other_pid_file}"\n'
        + ("read -r _\n" if is_started_ahead_of_the_hook else "")
        + f'bash "{_WAIT_FOR_STOP_HOOK_PATH}"; exit $?'
    )
    return subprocess.Popen(
        [str(fake_claude), "-c", script],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={**hook.env, "HOOK_MAX_WAIT": str(int(_HOOK_TIMEOUT_SECONDS))},
        cwd=tmp_path,
    )


def _seconds_since_process_started(pid: int) -> float:
    """How long ago the kernel started a process, read as the hook reads it."""
    start_ticks = int(Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].split()[19])
    uptime_seconds = float(Path("/proc/uptime").read_text().split()[0])
    return uptime_seconds - start_ticks / os.sysconf("SC_CLK_TCK")


@_REQUIRES_PROC
def test_stop_hook_keeps_the_agent_active_until_another_stop_hook_of_the_turn_end_exits(tmp_path: Path) -> None:
    hook = _prepare_stop_hook(tmp_path, [_prompt("go"), _reply("done")])
    release_file = tmp_path / "release"
    with _start_fake_claude_with_another_process(
        tmp_path, hook, release_file, is_carrying_project_dir=True, is_started_ahead_of_the_hook=False
    ) as process:
        _send_payload(process, hook)
        is_marked_idle_early = poll_until(
            lambda: not hook.active_marker.exists(), timeout=_HOOK_HELD_SECONDS, poll_interval=0.01
        )
        release_file.touch()
        stdout = _wait_for_hook_to_succeed(process)

    assert not is_marked_idle_early
    assert "all other stop hooks have finished" in stdout
    _assert_marked_idle(hook)


@_REQUIRES_PROC
@pytest.mark.parametrize(
    ("is_carrying_project_dir", "is_started_ahead_of_the_hook"),
    [
        pytest.param(False, False, id="a_bash_tool_task"),
        pytest.param(True, True, id="a_hook_left_running_by_an_earlier_event"),
    ],
)
def test_stop_hook_does_not_wait_for_a_process_that_is_not_a_stop_hook_of_the_turn_end(
    tmp_path: Path, is_carrying_project_dir: bool, is_started_ahead_of_the_hook: bool
) -> None:
    hook = _prepare_stop_hook(tmp_path, [_prompt("go"), _reply("done")])
    release_file = tmp_path / "release"
    other_pid_file = tmp_path / "other_pid"
    with _start_fake_claude_with_another_process(
        tmp_path, hook, release_file, is_carrying_project_dir, is_started_ahead_of_the_hook
    ) as process:
        try:
            if is_started_ahead_of_the_hook:
                # Claude starts the hooks of one event together; this one has been running for longer than they take
                assert poll_until(other_pid_file.exists, timeout=_HOOK_TIMEOUT_SECONDS, poll_interval=0.01)
                assert poll_until(
                    lambda: _seconds_since_process_started(int(other_pid_file.read_text())) > 1.5,
                    timeout=_HOOK_TIMEOUT_SECONDS,
                )
                assert process.stdin is not None
                process.stdin.write("\n")
            _send_payload(process, hook)
            # The fake claude's own pipes stay open until its other child exits, so only the hook's exit is awaited
            is_marked_idle = poll_until(hook.idle_since.exists, timeout=_HOOK_TIMEOUT_SECONDS, poll_interval=0.01)
            is_other_process_still_running = Path(f"/proc/{int(other_pid_file.read_text())}").is_dir()
        finally:
            release_file.touch()
        stdout = _wait_for_hook_to_succeed(process)

    assert is_marked_idle
    assert is_other_process_still_running
    assert "no other stop hooks found" in stdout
    _assert_marked_idle(hook)


@_REQUIRES_PROC
def test_stop_hook_clears_code_guardians_success_marker_when_the_shell_is_in_a_subfolder(tmp_path: Path) -> None:
    """code-guardian writes the marker at the project root, and Claude runs this hook wherever the agent last cd'd to.

    The hook reaches its post-completion step only under a Claude process, which it finds by
    process name, so it runs here under a copy of bash named ``claude``.
    """
    marker = tmp_path / ".reviewer" / "outputs" / "orchestrator_success"
    marker.parent.mkdir(parents=True)
    marker.write_text("deadbeef\n")
    subfolder = tmp_path / "libs" / "app"
    subfolder.mkdir(parents=True)
    fake_claude = _make_fake_claude(tmp_path)
    hook = _prepare_stop_hook(tmp_path, [_prompt("go"), _reply("done")])

    result = _run_prepared_stop_hook(hook, subfolder, claude_stand_in=fake_claude)

    assert result.returncode == 0, result.stderr
    assert "no other stop hooks found" in result.stdout
    assert not marker.exists()
    _assert_marked_idle(hook)


@pytest.mark.parametrize(
    "transcript_records",
    [
        pytest.param(
            [
                _stop_hook_summary(),
                _prompt("/welcome"),
                _queue_operation("enqueue", "what's on my reddit front page?"),
            ],
            id="prompt_queued",
        ),
        pytest.param(
            [_prompt("hello"), _queue_operation("enqueue", "next"), _queue_operation("enqueue", "/clear")],
            id="prompt_queued_ahead_of_a_slash_command",
        ),
    ],
)
def test_stop_hook_leaves_agent_active_when_a_queued_prompt_starts_the_next_turn(
    tmp_path: Path, transcript_records: list[dict[str, Any]]
) -> None:
    _assert_left_active(_run_stop_hook_at_turn_end(tmp_path, transcript_records))


@pytest.mark.parametrize(
    "transcript_records",
    [
        pytest.param([_prompt("hello")], id="no_queued_prompt"),
        pytest.param(
            [_prompt("hello"), _queue_operation("enqueue", "also this"), _queue_operation("remove", "also this")],
            id="queued_prompt_injected_into_this_turn",
        ),
        pytest.param(
            [_prompt("hello"), _queue_operation("enqueue", "next"), _stop_hook_summary(), _queue_operation("dequeue")],
            id="queued_prompt_dequeued_into_this_turn",
        ),
        pytest.param(
            [_queue_operation("enqueue", "stranded"), _stop_hook_summary(), _prompt("hello")],
            id="enqueue_stranded_by_an_earlier_turn",
        ),
        pytest.param(
            [_prompt("hello"), _queue_operation("enqueue", "next"), _queue_operation("popAll", "next")],
            id="queued_prompt_pulled_back_into_the_editor",
        ),
        pytest.param([_prompt("hello"), _queue_operation("enqueue", "/clear")], id="slash_command_queued"),
        pytest.param(
            [_prompt("hello"), _queue_operation("enqueue", "/compact keep the plan")],
            id="slash_command_queued_with_args",
        ),
        pytest.param(None, id="no_transcript_path"),
    ],
)
def test_stop_hook_marks_agent_idle_when_no_prompt_is_queued(
    tmp_path: Path, transcript_records: list[dict[str, Any]] | None
) -> None:
    _assert_marked_idle(_run_stop_hook_at_turn_end(tmp_path, transcript_records))


def test_stop_hook_stamps_the_idle_time_in_utc_in_a_shell_that_keeps_another_zone(tmp_path: Path) -> None:
    """Parsed here by the reader that consumes idle_since in production."""
    hook = _with_env(_prepare_stop_hook(tmp_path, [_prompt("hello"), _reply("done")]), TZ="Asia/Tokyo")
    started_at = datetime.now(timezone.utc)

    result = _run_prepared_stop_hook(hook, tmp_path)

    assert result.returncode == 0, result.stderr
    (activity_event,) = [json.loads(line) for line in hook.activity_events.read_text().splitlines()]
    for stamp in (hook.idle_since.read_text(), activity_event["timestamp"]):
        stamped_at = parse_iso_timestamp(stamp)
        assert stamped_at is not None
        assert abs(stamped_at - started_at) <= _CLOCK_SLACK


def test_stop_hook_leaves_agent_active_when_another_stop_hook_blocked_the_turn_end(tmp_path: Path) -> None:
    transcript_records = [_prompt("hello"), _reply("done"), _stop_hook_feedback()]

    _assert_left_active(_run_stop_hook_at_turn_end(tmp_path, transcript_records))


@pytest.mark.parametrize(
    "transcript_records",
    [
        pytest.param(
            [
                _prompt("hello"),
                _reply("done"),
                _stop_hook_feedback(),
                _stop_hook_summary(),
                _reply("back at the root"),
            ],
            id="block_answered_by_the_continuation_that_is_now_ending",
        ),
        pytest.param(
            [_prompt("hello"), _stop_hook_feedback(), _stop_hook_summary(), _prompt("next"), _reply("ok")],
            id="block_from_an_earlier_turn",
        ),
        pytest.param([_prompt("Stop hook feedback: is this a block?"), _reply("no")], id="prompt_quoting_the_prefix"),
    ],
)
def test_stop_hook_marks_agent_idle_when_no_stop_hook_blocked_this_turn_end(
    tmp_path: Path, transcript_records: list[dict[str, Any]]
) -> None:
    _assert_marked_idle(_run_stop_hook_at_turn_end(tmp_path, transcript_records))


def test_stop_failure_hook_marks_agent_idle_even_after_a_block(tmp_path: Path) -> None:
    transcript_records = [_prompt("hello"), _stop_hook_feedback(), _api_error(timestamp="2026-01-01T00:00:05.000Z")]

    _assert_marked_idle(_run_stop_hook_at_turn_end(tmp_path, transcript_records, hook_event_name="StopFailure"))


def test_stop_failure_hook_leaves_agent_active_when_the_queued_prompt_already_started(tmp_path: Path) -> None:
    transcript_records = [_prompt("hello"), *_queued_prompt_dequeued_ahead_of_api_error("next")]

    _assert_left_active(_run_stop_hook_at_turn_end(tmp_path, transcript_records, hook_event_name="StopFailure"))


@pytest.mark.parametrize(
    "transcript_records",
    [
        pytest.param([_prompt("hello"), _api_error(timestamp="2026-01-01T00:00:05.000Z")], id="no_queued_prompt"),
        pytest.param(
            [_prompt("hello"), *_queued_prompt_dequeued_ahead_of_api_error("/clear")], id="slash_command_queued"
        ),
        pytest.param(
            [
                _queue_operation("enqueue", "next", timestamp="2026-01-01T00:00:03.000Z"),
                _stop_hook_summary(),
                _queue_operation("dequeue", timestamp="2026-01-01T00:00:04.000Z"),
                _api_error(timestamp="2026-01-01T00:00:05.000Z"),
            ],
            id="failed_turn_was_the_queued_prompt",
        ),
    ],
)
def test_stop_failure_hook_marks_agent_idle_when_no_prompt_was_queued(
    tmp_path: Path, transcript_records: list[dict[str, Any]]
) -> None:
    _assert_marked_idle(_run_stop_hook_at_turn_end(tmp_path, transcript_records, hook_event_name="StopFailure"))


def test_stop_hook_marks_agent_idle_when_the_turn_a_stop_failure_started_ends(tmp_path: Path) -> None:
    transcript_records = [_prompt("hello"), *_queued_prompt_dequeued_ahead_of_api_error("next"), _prompt("next")]

    _assert_marked_idle(_run_stop_hook_at_turn_end(tmp_path, transcript_records))


def test_stop_hook_restores_the_marker_when_the_enqueue_lands_after_the_clear(tmp_path: Path) -> None:
    hook = _prepare_stop_hook(
        tmp_path, [_prompt("hello")], requeue_recheck_delay_seconds=_SLOW_REQUEUE_RECHECK_DELAY_SECONDS
    )
    with _started_stop_hook(hook, tmp_path) as process:
        # UserPromptSubmit touched the marker just before the clear removed it; the
        # prompt's enqueue record reaches the transcript only afterwards
        assert poll_until(lambda: not hook.active_marker.exists(), timeout=_HOOK_TIMEOUT_SECONDS, poll_interval=0.01)
        with hook.transcript.open("a") as transcript:
            transcript.write(json.dumps(_queue_operation("enqueue", "sent just before the clear")) + "\n")
        _wait_for_hook_to_succeed(process)

    _assert_left_active(hook)
    assert _turn_end_after(hook) is None


def test_stop_hook_records_the_background_work_the_turn_leaves_running(tmp_path: Path) -> None:
    hook = _run_stop_hook_at_turn_end(
        tmp_path,
        [_prompt("hello"), _reply("done")],
        background_tasks=[{"task_id": "abc-123"}, {"task_id": "def/456"}],
    )

    record_names = sorted(path.name for path in hook.record_dir.iterdir())
    assert record_names == ["task-abc-123", "task-def_456"]


def test_stop_hook_writes_a_record_mngr_reads_as_seen_at_the_turn_end(tmp_path: Path) -> None:
    """Parsed here by the reader that consumes it in production, so the two halves are pinned together."""
    started_at = datetime.now(timezone.utc)
    hook = _run_stop_hook_at_turn_end(
        tmp_path,
        [_prompt("hello"), _reply("done")],
        background_tasks=[{"task_id": "abc-123"}],
    )

    records = read_background_task_records_in(hook.record_dir)

    assert [(record.name, record.started_at) for record in records] == [("task-abc-123", None)]
    assert records[0].last_seen_at is not None
    assert abs(records[0].last_seen_at - started_at) <= _CLOCK_SLACK
    line = (hook.record_dir / "task-abc-123").read_text()
    assert [token.partition(":")[0] for token in line.split()] == ["seen", "kind"]


def test_stop_hook_leaves_the_turn_signal_alone_when_the_background_task_record_library_is_missing(
    tmp_path: Path,
) -> None:
    """An agent provisioned before the library existed must still reach the end of its turn.

    The library is written at provisioning time, so an older agent simply has no writer. It
    writes no records and loses nothing else: the marker still clears, which is what anything
    waiting on this agent is watching.
    """
    hook = _run_stop_hook_at_turn_end(
        tmp_path,
        [_prompt("hello"), _reply("done")],
        background_tasks=[{"task_id": "abc-123"}],
        is_background_task_record_lib_installed=False,
    )

    assert not hook.record_dir.exists()
    assert not hook.active_marker.exists()


def test_stop_hook_writes_no_records_when_no_background_work_is_in_flight(tmp_path: Path) -> None:
    hook = _run_stop_hook_at_turn_end(tmp_path, [_prompt("hello"), _reply("done")], background_tasks=[])

    assert not hook.record_dir.exists()


def test_stop_hook_drops_records_for_work_that_has_since_finished(tmp_path: Path) -> None:
    hook = _prepare_stop_hook(tmp_path, [_prompt("hello"), _reply("done")], background_tasks=[])
    hook.record_dir.mkdir()
    (hook.record_dir / "task-stale").write_text("until:1\n")

    result = _run_prepared_stop_hook(hook, tmp_path)

    assert result.returncode == 0, result.stderr
    assert list(hook.record_dir.iterdir()) == []


def test_stop_failure_hook_clears_its_records_because_the_payload_omits_the_task_set(tmp_path: Path) -> None:
    hook = _prepare_stop_hook(
        tmp_path, [_prompt("hello"), _api_error(timestamp="2026-01-01T00:00:05.000Z")], hook_event_name="StopFailure"
    )
    hook.record_dir.mkdir()
    (hook.record_dir / "task-still-running").write_text("seen:1792575895 kind:SHELL native_type:shell\n")
    someone_elses = hook.record_dir / "mngr-long-build"
    someone_elses.write_text("pid:4821\n")

    result = _run_prepared_stop_hook(hook, tmp_path)

    assert result.returncode == 0, result.stderr
    assert [path.name for path in hook.record_dir.iterdir()] == ["mngr-long-build"]
    assert someone_elses.read_text() == "pid:4821\n"
    _assert_marked_idle(hook)


def _record_lines_after_a_turn_end(
    tmp_path: Path, hook_event_name: str, background_tasks: list[dict[str, Any]]
) -> dict[str, tuple[str, ...]]:
    """Each record's kind and native_type tokens, after a turn end that found one stale record."""
    hook = _prepare_stop_hook(
        tmp_path,
        [_prompt("hello"), _reply("done")],
        hook_event_name=hook_event_name,
        background_tasks=background_tasks,
    )
    hook.record_dir.mkdir()
    (hook.record_dir / "task-stale").write_text("seen:1 kind:SHELL native_type:shell\n")

    result = _run_prepared_stop_hook(hook, tmp_path)

    assert result.returncode == 0, result.stderr
    return {path.name: tuple(path.read_text().split()[1:3]) for path in hook.record_dir.iterdir()}


def test_stop_failure_hook_records_a_task_set_its_payload_carries_as_a_stop_does(tmp_path: Path) -> None:
    background_tasks = [
        {"id": "bg-shell", "type": "shell", "status": "running"},
        {"id": "bg-agent", "type": "subagent", "status": "pending"},
        {"id": "bg-done", "type": "shell", "status": "completed"},
    ]
    (tmp_path / "stop").mkdir()
    (tmp_path / "stop_failure").mkdir()

    after_stop = _record_lines_after_a_turn_end(tmp_path / "stop", "Stop", background_tasks)
    after_stop_failure = _record_lines_after_a_turn_end(tmp_path / "stop_failure", "StopFailure", background_tasks)

    assert after_stop == {
        "task-bg-agent": ("kind:SUBAGENT", "native_type:subagent"),
        "task-bg-shell": ("kind:SHELL", "native_type:shell"),
    }
    assert after_stop_failure == after_stop


def test_stop_hook_leaves_alone_a_record_it_did_not_write(tmp_path: Path) -> None:
    """The record directory is the agent's, and a record under another prefix is another writer's to remove."""
    hook = _prepare_stop_hook(tmp_path, [_prompt("hello"), _reply("done")], background_tasks=[])
    hook.record_dir.mkdir()
    (hook.record_dir / "task-stale").write_text("until:1\n")
    someone_elses = hook.record_dir / "mngr-long-build"
    someone_elses.write_text("pid:4821\n")

    result = _run_prepared_stop_hook(hook, tmp_path)

    assert result.returncode == 0, result.stderr
    assert [path.name for path in hook.record_dir.iterdir()] == ["mngr-long-build"]
    assert someone_elses.read_text() == "pid:4821\n"


def test_stop_hook_records_every_kind_of_background_task_claude_reports(tmp_path: Path) -> None:
    """The entry shape Claude Code sends: the id field is `id`, and the type label is in `type`."""
    kind_by_label = BACKGROUND_TASK_KIND_BY_CLAUDE_TASK_LABEL
    hook = _run_stop_hook_at_turn_end(
        tmp_path,
        [_prompt("hello"), _reply("done")],
        background_tasks=[
            {"id": f"t{index:02d}", "type": label, "status": "running", "description": f"a {label} task"}
            for index, label in enumerate(kind_by_label)
        ],
    )

    assert [
        (record.name, record.kind, record.native_type) for record in read_background_task_records_in(hook.record_dir)
    ] == [(f"task-t{index:02d}", kind, label) for index, (label, kind) in enumerate(kind_by_label.items())]


def test_stop_hook_writes_a_task_label_exactly_as_claude_sent_it(tmp_path: Path) -> None:
    hook = _run_stop_hook_at_turn_end(
        tmp_path,
        [_prompt("hello"), _reply("done")],
        background_tasks=[
            {"id": f"t{index:02d}", "type": label, "status": "running"}
            for index, label in enumerate(HOSTILE_NATIVE_TYPES)
        ],
    )

    written = [
        (hook.record_dir / f"task-t{index:02d}").read_text().split(" ", 1)[1]
        for index in range(len(HOSTILE_NATIVE_TYPES))
    ]
    assert written == [
        f"kind:{BACKGROUND_TASK_KIND_BY_CLAUDE_TASK_LABEL.get(label, BackgroundTaskKind.OTHER)} "
        f"native_type:{quote(label, safe='')}\n"
        for label in HOSTILE_NATIVE_TYPES
    ]


def test_stop_hook_records_a_task_without_a_type_as_other_work(tmp_path: Path) -> None:
    hook = _run_stop_hook_at_turn_end(
        tmp_path,
        [_prompt("hello"), _reply("done")],
        background_tasks=[
            {"id": "a-labelled", "type": "shell", "status": "running"},
            {"id": "b-typeless", "status": "running"},
        ],
    )

    assert [
        (record.name, record.kind, record.native_type) for record in read_background_task_records_in(hook.record_dir)
    ] == [
        ("task-a-labelled", BackgroundTaskKind.SHELL, "shell"),
        ("task-b-typeless", BackgroundTaskKind.OTHER, ""),
    ]


def test_stop_hook_does_not_record_a_task_that_names_no_id(tmp_path: Path) -> None:
    hook = _run_stop_hook_at_turn_end(
        tmp_path,
        [_prompt("hello"), _reply("done")],
        background_tasks=[
            {"type": "shell", "status": "running"},
            {"id": "named", "type": "shell", "status": "running"},
        ],
    )

    assert [
        (record.name, record.kind, record.native_type) for record in read_background_task_records_in(hook.record_dir)
    ] == [("task-named", BackgroundTaskKind.SHELL, "shell")]


def test_stop_hook_does_not_record_a_schedule(tmp_path: Path) -> None:
    """No writer records ``session_crons`` yet."""
    hook = _prepare_stop_hook(
        tmp_path,
        [_prompt("hello"), _reply("done")],
        background_tasks=[{"id": "bg-1", "type": "shell", "status": "running", "description": "a task"}],
    )
    hook_input = json.loads(hook.hook_input)
    hook_input["session_crons"] = [
        {"id": "dfc9c3e2", "schedule": "41 16 23 10 *", "recurring": False, "prompt": "say hi"},
        {"id": "hourly", "schedule": "0 * * * *", "recurring": True, "prompt": "poll"},
    ]

    result = _run_prepared_stop_hook(hook, tmp_path, hook_input=json.dumps(hook_input))

    assert result.returncode == 0, result.stderr
    assert sorted(path.name for path in hook.record_dir.iterdir()) == ["task-bg-1"]


def test_stop_hook_marks_the_turn_over_even_when_the_records_cannot_be_written(tmp_path: Path) -> None:
    """Writing records runs ahead of the marker clear, so it must not be able to stop it.

    The hook runs under `set -e`, and the agent's record directory is ordinary state that
    anything may have left in a shape the hook cannot clear. Were that failure to abort
    the hook, the `active` marker would never be removed and the agent would read RUNNING
    for the rest of its life -- a worse outcome than writing no records at all. A
    directory under a record's own name is the shape no `rm -f` can clear, at any uid.
    """
    hook = _prepare_stop_hook(tmp_path, [_prompt("hello"), _reply("done")], background_tasks=[])
    (hook.record_dir / "task-unclearable").mkdir(parents=True)

    result = _run_prepared_stop_hook(hook, tmp_path)

    assert result.returncode == 0, result.stderr
    _assert_marked_idle(hook)


def test_stop_hook_does_not_record_a_task_that_reports_a_terminal_status(tmp_path: Path) -> None:
    """A task with a terminal status is not recorded, though Claude Code documents the list as in-flight only."""
    hook = _run_stop_hook_at_turn_end(
        tmp_path,
        [_prompt("hello"), _reply("done")],
        background_tasks=[
            {"id": "still-running", "status": "running"},
            {"id": "queued", "status": "pending"},
            {"id": "paused-task", "status": "paused"},
            {"id": "unknown-to-us"},
            {"id": "finished", "status": "completed"},
            {"id": "broke", "status": "failed"},
            {"id": "stopped", "status": "cancelled"},
            {"id": "slain", "status": "killed"},
        ],
    )

    assert sorted(path.name for path in hook.record_dir.iterdir()) == [
        "task-paused-task",
        "task-queued",
        "task-still-running",
        "task-unknown-to-us",
    ]


def test_stop_hook_records_a_completed_turn_end_as_it_marks_the_agent_idle(tmp_path: Path) -> None:
    started_at = datetime.now(timezone.utc)

    hook = _run_stop_hook_at_turn_end(tmp_path, [_prompt("hello"), _reply("done")])

    _assert_marked_idle(hook)
    turn_end = _turn_end_after(hook)
    assert turn_end is not None
    assert (turn_end.kind, turn_end.native_type) == (TurnEndKind.COMPLETED, "")
    assert abs(turn_end.ended_at - started_at) <= _CLOCK_SLACK


def test_stop_failure_hook_records_a_failed_turn_end_named_by_the_payload_error(tmp_path: Path) -> None:
    hook = _prepare_stop_hook(
        tmp_path, [_prompt("hello"), _api_error(timestamp="2026-01-01T00:00:05.000Z")], hook_event_name="StopFailure"
    )
    hook_input = {**json.loads(hook.hook_input), "error": "model_not_found"}

    result = _run_prepared_stop_hook(hook, tmp_path, hook_input=json.dumps(hook_input))

    assert result.returncode == 0, result.stderr
    _assert_marked_idle(hook)
    turn_end = _turn_end_after(hook)
    assert turn_end is not None
    assert (turn_end.kind, turn_end.native_type) == (TurnEndKind.FAILED, "model_not_found")


def test_stop_failure_hook_takes_a_payload_error_of_several_lines_as_one_field(tmp_path: Path) -> None:
    """The hook reads the payload's fields in one pass, ahead of the background tasks the payload lists."""
    error = "overloaded: retry later\nrequest 42\n"
    hook = _prepare_stop_hook(
        tmp_path, [_prompt("hello"), _api_error(timestamp="2026-01-01T00:00:05.000Z")], hook_event_name="StopFailure"
    )
    hook_input = {**json.loads(hook.hook_input), "error": error}

    result = _run_prepared_stop_hook(hook, tmp_path, hook_input=json.dumps(hook_input))

    assert result.returncode == 0, result.stderr
    _assert_marked_idle(hook)
    turn_end_line = (hook.active_marker.parent / TURN_END_FILE_NAME).read_text()
    assert turn_end_line.split(" ", 1)[1] == f"kind:FAILED native_type:{quote(error, safe='')}\n"
    assert read_background_task_records_in(hook.record_dir) == ()
    assert "the final reply did not reach the transcript" not in result.stderr


def _find_bash_whose_printf_assigns_its_last_output_when_it_prints_nothing() -> str | None:
    """Path of a bash whose ``printf -v`` assigns its previous output when ``%b`` prints nothing, or None."""
    # macOS keeps its stock bash 3.2 at /bin/bash, whatever bash the PATH names first
    for candidate in ("bash", "/bin/bash"):
        resolved = shutil.which(candidate)
        if resolved is None:
            continue
        probe = subprocess.run(
            [resolved, "-c", "printf -v earlier '%b' earlier; printf -v probed '%b' ''; [ -n \"$probed\" ]"],
            capture_output=True,
            timeout=_HOOK_TIMEOUT_SECONDS,
        )
        if probe.returncode == 0:
            return resolved
    return None


@pytest.mark.parametrize(
    ("hook_event_name", "transcript_records", "expected_turn_end_kind"),
    [
        pytest.param("Stop", None, TurnEndKind.COMPLETED, id="no_transcript_path"),
        pytest.param(
            "StopFailure",
            [_prompt("hello"), _api_error(timestamp="2026-01-01T00:00:05.000Z")],
            TurnEndKind.FAILED,
            id="no_error_and_no_final_reply",
        ),
    ],
)
def test_stop_hook_reads_a_field_its_payload_lacks_as_empty_under_a_bash_whose_printf_reuses_its_last_output(
    tmp_path: Path,
    hook_event_name: str,
    transcript_records: list[dict[str, Any]] | None,
    expected_turn_end_kind: TurnEndKind,
) -> None:
    """Such a bash unsets the first field's variable, and gives a later one the text of the field before it."""
    bash_path = _find_bash_whose_printf_assigns_its_last_output_when_it_prints_nothing()
    if bash_path is None:
        pytest.skip("every bash found here assigns the empty string when printf -v prints nothing")
    hook = _prepare_stop_hook(tmp_path, transcript_records, hook_event_name)

    result = _run_prepared_stop_hook(hook, tmp_path, bash_path=bash_path)

    assert result.returncode == 0, result.stderr
    _assert_marked_idle(hook)
    turn_end = _turn_end_after(hook)
    assert turn_end is not None
    assert (turn_end.kind, turn_end.native_type) == (expected_turn_end_kind, "")
    assert "the final reply did not reach the transcript" not in result.stderr


@pytest.mark.parametrize(
    ("transcript_records", "hook_event_name"),
    [
        pytest.param([_prompt("hello"), _queue_operation("enqueue", "next")], "Stop", id="queued_prompt"),
        pytest.param([_prompt("hello"), _reply("done"), _stop_hook_feedback()], "Stop", id="blocked_by_a_stop_hook"),
        pytest.param(
            [_prompt("hello"), *_queued_prompt_dequeued_ahead_of_api_error("next")],
            "StopFailure",
            id="queued_prompt_after_a_failure",
        ),
    ],
)
def test_stop_hook_records_no_turn_end_while_the_agent_keeps_working(
    tmp_path: Path, transcript_records: list[dict[str, Any]], hook_event_name: str
) -> None:
    hook = _run_stop_hook_at_turn_end(tmp_path, transcript_records, hook_event_name=hook_event_name)

    _assert_left_active(hook)
    assert _turn_end_after(hook) is None


def test_stop_hook_records_no_turn_end_and_still_marks_the_agent_idle_without_the_library(tmp_path: Path) -> None:
    hook = _run_stop_hook_at_turn_end(
        tmp_path, [_prompt("hello"), _reply("done")], is_background_task_record_lib_installed=False
    )

    _assert_marked_idle(hook)
    assert _turn_end_after(hook) is None
