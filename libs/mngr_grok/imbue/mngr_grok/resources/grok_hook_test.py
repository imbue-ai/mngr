import io
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from pathlib import Path
from typing import Any
from typing import Final
from urllib.parse import quote
from uuid import uuid4

import pytest
from pydantic import Field

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.mngr.agents.tui_utils import NORMALIZED_PROBE_MAX_LENGTH
from imbue.mngr.agents.tui_utils import build_normalized_message_probe
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.hosts.background_tasks import BACKGROUND_TASK_DIR_NAME
from imbue.mngr.hosts.background_tasks import TURN_END_FILE_NAME
from imbue.mngr.primitives import AgentLifecycleState
from imbue.mngr.primitives import BackgroundTaskKind
from imbue.mngr.utils.testing import HOSTILE_NATIVE_TYPES
from imbue.mngr.utils.testing import file_lock_held_by_another_process
from imbue.mngr.utils.testing import read_background_task_records_in
from imbue.mngr.utils.testing import read_turn_end_in
from imbue.mngr_grok.resources import grok_hook
from imbue.mngr_grok.resources.testing import HOOK_FIXTURES_DIR
from imbue.mngr_grok.resources.testing import apply_session_fixture_step
from imbue.mngr_grok.resources.testing import read_complete_jsonl_records
from imbue.mngr_grok.resources.testing import read_files_under
from imbue.mngr_grok.resources.testing import read_session_fixture

_SCRIPT_PATH: Final[Path] = Path(__file__).parent / "grok_hook.py"
_EVENT_DETAIL_KEY_BY_EVENT: Final[Mapping[str, str]] = {
    "session_start": "source",
    "stop": "reason",
    "session_end": "reason",
    "notification": "notificationType",
    "pre_tool_use": "toolName",
    "post_tool_use": "toolName",
}
_TIMESTAMP_PATTERN: Final[re.Pattern[str]] = re.compile(r"\A\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{9}Z\Z")
_TERMINAL_STATUS_PATTERN: Final[re.Pattern[str]] = re.compile(r"^status: *(?P<status>\S+)", re.MULTILINE)
# How far the test's clock and the hook's may read apart
_CLOCK_SLACK: Final[timedelta] = timedelta(seconds=30)
_HOLD_LOCK_SCRIPT: Final[str] = (
    "import fcntl, sys\n"
    "lock_file = open(sys.argv[1], 'a')\n"
    "fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)\n"
    "print('locked', flush=True)\n"
    "sys.stdin.read()\n"
)


class _HookFixture(FrozenModel):
    """A captured hook sequence and the short labels its step descriptions use."""

    label_by_id: dict[str, str] = Field(description="Short labels for the session, subagent and prompt ids")
    steps: tuple[dict[str, Any], ...] = Field(description="Hook payloads and run-marker changes in order")


class _HookTarget(FrozenModel):
    """The agent state directory and host directory one replay writes to."""

    state_dir: Path = Field(description="The agent's MNGR_AGENT_STATE_DIR")
    host_dir: Path = Field(description="The host's MNGR_HOST_DIR")


def _load_fixture(name: str) -> _HookFixture:
    records = read_complete_jsonl_records(HOOK_FIXTURES_DIR / f"{name}.jsonl")
    header = records[0]
    assert (header["kind"], header["binary"]) == ("labels", "grok 2.0.13")
    assert {record["kind"] for record in records[1:]} <= {"hook", "run_marker", "terminal_file"}
    label_by_id = {**header["sessions"], **header["prompts"], **header.get("tasks", {})}
    return _HookFixture(label_by_id=label_by_id, steps=tuple(records[1:]))


def _make_target(temp_host_dir: Path) -> _HookTarget:
    state_dir = temp_host_dir / "agents" / f"agent-{uuid4().hex}"
    state_dir.mkdir(parents=True)
    return _HookTarget(state_dir=state_dir, host_dir=temp_host_dir)


def _plugin_dir(target: _HookTarget) -> Path:
    return target.state_dir / "plugin" / "grok"


def _handler_environ(target: _HookTarget, extra_env: Mapping[str, str]) -> dict[str, str]:
    return {"MNGR_AGENT_STATE_DIR": str(target.state_dir), "MNGR_HOST_DIR": str(target.host_dir), **extra_env}


def _run_handler(target: _HookTarget, arguments: Sequence[str], stdin_text: str, extra_env: Mapping[str, str]) -> None:
    """Run one invocation in-process and require that it logged no error, since main() swallows every exception."""
    log_line_count_before = len(_hook_log_lines(target))
    exit_code = grok_hook.main(
        ["grok_hook.py", *arguments], io.BytesIO(stdin_text.encode()), _handler_environ(target, extra_env), ()
    )
    assert exit_code == 0
    added_log_lines = _hook_log_lines(target)[log_line_count_before:]
    assert not any(" error:" in line for line in added_log_lines), added_log_lines


def _run_handler_process(
    target: _HookTarget, arguments: Sequence[str], stdin_text: str, extra_env: Mapping[str, str]
) -> float:
    """Run the script as grok runs it; returns the wall time of the process."""
    started_at = time.monotonic()
    result = subprocess.run(
        [str(_SCRIPT_PATH), *arguments],
        input=stdin_text,
        env={**os.environ, **_handler_environ(target, extra_env)},
        capture_output=True,
        text=True,
        timeout=10,
    )
    elapsed_seconds = time.monotonic() - started_at
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    return elapsed_seconds


def _hook_step(payload: Mapping[str, Any]) -> dict[str, Any]:
    return {"kind": "hook", "payload": dict(payload)}


def _run_marker_step(session_id: str, prompt_id: str | None) -> dict[str, Any]:
    """grok writes the session's run marker for `prompt_id`, or removes it for None."""
    return {"kind": "run_marker", "sessionId": session_id, "promptId": prompt_id}


def _sync_run_step(session_id: str) -> dict[str, Any]:
    """The transcript streamer's `--sync-run` call for the session."""
    return {"kind": "sync_run", "sessionId": session_id}


def _with_a_sync_run_after_each_marker_change(steps: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The steps as they run when the streamer's poll lands right after every change of a run marker."""
    synced_steps: list[dict[str, Any]] = []
    for step in steps:
        synced_steps.append(dict(step))
        if step["kind"] == "run_marker":
            synced_steps.append(_sync_run_step(step["sessionId"]))
    return synced_steps


def _run_marker_path(target: _HookTarget, session_id: str) -> Path:
    return _plugin_dir(target) / grok_hook.RUN_MARKER_PATH_FORMAT.format(session_id=session_id)


def _run_step(target: _HookTarget, step: Mapping[str, Any]) -> None:
    if step["kind"] == "sync_run":
        _run_handler(target, [grok_hook.SYNC_RUN_FLAG, step["sessionId"]], "", {})
    elif step["kind"] == "run_marker":
        marker_path = _run_marker_path(target, step["sessionId"])
        if step["promptId"] is None:
            marker_path.unlink()
        else:
            marker_path.parent.mkdir(parents=True, exist_ok=True)
            marker_path.write_text(step["promptId"])
    elif step["kind"] == "terminal_file":
        terminal_path = _plugin_dir(target) / "home" / step["path"]
        terminal_path.parent.mkdir(parents=True, exist_ok=True)
        terminal_path.write_text(step["text"])
    else:
        _run_handler(target, [], json.dumps(step["payload"]), {})


def _label(value: str, fixture: _HookFixture) -> str:
    return fixture.label_by_id.get(value, value)


def _describe_step(step: Mapping[str, Any], fixture: _HookFixture) -> str:
    if step["kind"] == "sync_run":
        return f"{_label(step['sessionId'], fixture)} {grok_hook.SYNC_RUN_FLAG}"
    if step["kind"] == "run_marker":
        marker_word = "-" if step["promptId"] is None else _label(step["promptId"], fixture)
        return f"{_label(step['sessionId'], fixture)} run-marker {marker_word}"
    if step["kind"] == "terminal_file":
        status_match = _TERMINAL_STATUS_PATTERN.search(step["text"])
        status = "-" if status_match is None else status_match.group("status")
        return f"{_label(step['taskId'], fixture)} terminal-file {status}"
    payload = step["payload"]
    event = payload["hookEventName"]
    words = [_label(payload["sessionId"], fixture), event]
    detail_key = _EVENT_DETAIL_KEY_BY_EVENT.get(event)
    if event == "subagent_start":
        words.append(_label(payload["subagentId"], fixture))
    elif detail_key is not None and detail_key in payload:
        words.append(payload[detail_key])
    else:
        pass
    if "promptId" in payload and event != "subagent_start":
        words.append(_label(payload["promptId"], fixture))
    if payload.get("stopHookActive") is True:
        words.append("again")
    return " ".join(words)


def _visible_names(directory: Path) -> list[str]:
    return sorted(path.name for path in directory.glob("*") if not path.name.startswith("."))


def _file_lines(path: Path) -> list[str]:
    return path.read_text().splitlines()


def _describe_subagent_marks(marks: Sequence[str]) -> str:
    if "ended" in marks:
        return "(ended)"
    return "(bg)" if "background" in marks else ""


def _describe_marker_state(target: _HookTarget, fixture: _HookFixture) -> str:
    plugin_dir = _plugin_dir(target)
    turns = [
        f"{_label(name, fixture)}:{_label(_file_lines(plugin_dir / 'turns' / name)[0], fixture)}"
        for name in _visible_names(plugin_dir / "turns")
    ]
    subagents = [
        _label(name, fixture) + _describe_subagent_marks(_file_lines(plugin_dir / "subagents" / name)[1:])
        for name in _visible_names(plugin_dir / "subagents")
    ]
    record_names = [
        "task-" + _label(name[len("task-") :], fixture)
        for name in _visible_names(target.state_dir / "background_tasks")
    ]
    words = ["active" if (target.state_dir / "active").exists() else "idle"]
    words.extend([f"turns={','.join(turns)}"] if turns else [])
    words.extend([f"subagents={','.join(subagents)}"] if subagents else [])
    words.extend([f"records={','.join(record_names)}"] if record_names else [])
    words.extend(["permissions-waiting"] if (target.state_dir / "permissions_waiting").exists() else [])
    return " ".join(words)


def _replay(target: _HookTarget, fixture: _HookFixture, steps: Sequence[Mapping[str, Any]]) -> list[tuple[str, str]]:
    observed: list[tuple[str, str]] = []
    for step in steps:
        _run_step(target, step)
        observed.append((_describe_step(step, fixture), _describe_marker_state(target, fixture)))
    return observed


def _record_names_in(state: str) -> set[str]:
    """The record names a `_describe_marker_state` line lists, e.g. `{"task-T1"}`."""
    record_words = [word for word in state.split(" ") if word.startswith("records=")]
    return set(record_words[0].removeprefix("records=").split(",")) if record_words else set()


def _count_expected_activity_events(observed: Sequence[tuple[str, str]]) -> int:
    """One per flip of `active`, and one per `task_complete` notification that dropped a record."""
    states = ["idle"] + [state for _, state in observed]
    activity = [state.split(" ")[0] for state in states]
    flip_count = sum(1 for previous, current in zip(activity, activity[1:], strict=False) if previous != current)
    drop_count = sum(
        1
        for (description, state), previous_state in zip(observed, states, strict=False)
        if description.endswith(" notification task_complete")
        and _record_names_in(state) < _record_names_in(previous_state)
    )
    return flip_count + drop_count


def _activity_events(target: _HookTarget) -> list[dict[str, Any]]:
    return read_complete_jsonl_records(target.host_dir / "events" / "mngr" / "activity" / "events.jsonl")


def _transcript_events(target: _HookTarget) -> list[dict[str, Any]]:
    return read_complete_jsonl_records(_plugin_dir(target) / grok_hook.TRANSCRIPT_EVENTS_FILENAME)


def _read_plugin_files_but_the_transcript_events(target: _HookTarget) -> dict[str, bytes]:
    plugin_files = read_files_under(_plugin_dir(target))
    return {name: content for name, content in plugin_files.items() if name != grok_hook.TRANSCRIPT_EVENTS_FILENAME}


def _hook_log_lines(target: _HookTarget) -> list[str]:
    log_path = target.state_dir / "logs" / "grok_hooks.log"
    return log_path.read_text().splitlines() if log_path.exists() else []


def _hook_log_outcomes(target: _HookTarget) -> list[str]:
    """What follows `prompt=<id>` on each line of the hook log."""
    return [line.split(" prompt=", 1)[1].split(" ", 1)[1] for line in _hook_log_lines(target)]


def _steps_through(fixture: _HookFixture, last_description: str) -> list[dict[str, Any]]:
    """The fixture's steps up to and including the first one described as `last_description`."""
    descriptions = [_describe_step(step, fixture) for step in fixture.steps]
    return [dict(step) for step in fixture.steps[: descriptions.index(last_description) + 1]]


def _payload_of(fixture: _HookFixture, description: str) -> dict[str, Any]:
    for step in fixture.steps:
        if step["kind"] == "hook" and _describe_step(step, fixture) == description:
            return dict(step["payload"])
    raise AssertionError(f"no step {description!r} in the fixture")


def _id_of(fixture: _HookFixture, label: str) -> str:
    return next(value for value, value_label in fixture.label_by_id.items() if value_label == label)


def _turn_start_steps(fixture: _HookFixture, prompt_label: str) -> list[dict[str, Any]]:
    """The root session's run marker for the prompt, then that prompt's captured `UserPromptSubmit`."""
    user_prompt = _payload_of(fixture, f"R user_prompt_submit {prompt_label}")
    return [_run_marker_step(user_prompt["sessionId"], user_prompt["promptId"]), _hook_step(user_prompt)]


def _turn_end_steps(fixture: _HookFixture) -> list[dict[str, Any]]:
    """The root session's run marker going, then the streamer's sync."""
    root_id = _id_of(fixture, "R")
    return [_run_marker_step(root_id, None), _sync_run_step(root_id)]


def _without_keys(payload: Mapping[str, Any], removed_keys: Sequence[str]) -> dict[str, Any]:
    return {name: value for name, value in payload.items() if name not in removed_keys}


_SESSION_ID_KEYS: Final = ("sessionId", "session_id")
_PROMPT_ID_KEYS: Final = ("promptId", "prompt_id")
_FROM_A_SUBAGENT: Final = {"subagentType": "general-purpose", "subagent_type": "general-purpose"}


def _as_subagent_payload(payload: Mapping[str, Any], subagent_id: str) -> dict[str, Any]:
    """The payload as the subagent session `subagent_id` sends it."""
    return {**payload, "sessionId": subagent_id, "session_id": subagent_id, **_FROM_A_SUBAGENT}


# Replays of the captured sequences, with the streamer's --sync-run call right after every change of a run marker.

_PLAIN_EXPECTED: Final = (
    ("R session_start new", "idle"),
    ("R run-marker p1", "idle"),
    ("R --sync-run", "active turns=R:p1"),
    ("R user_prompt_submit p1", "active turns=R:p1"),
    ("R stop end_turn p1", "active turns=R:p1"),
    ("R run-marker -", "active turns=R:p1"),
    ("R --sync-run", "idle"),
    ("R notification idle_prompt", "idle"),
    ("R session_end shutdown", "idle"),
    ("R stop shutdown", "idle"),
)

_TOOL_EXPECTED: Final = (
    ("R session_start new", "idle"),
    ("R run-marker p1", "idle"),
    ("R --sync-run", "active turns=R:p1"),
    ("R user_prompt_submit p1", "active turns=R:p1"),
    ("R pre_tool_use run_terminal_command", "active turns=R:p1"),
    ("R post_tool_use run_terminal_command", "active turns=R:p1"),
    ("R stop end_turn p1", "active turns=R:p1"),
    ("R run-marker -", "active turns=R:p1"),
    ("R --sync-run", "idle"),
    ("R stop shutdown", "idle"),
    ("R session_end shutdown", "idle"),
)

_FG_SUBAGENT_EXPECTED: Final = (
    ("R session_start new", "idle"),
    ("R run-marker p1", "idle"),
    ("R --sync-run", "active turns=R:p1"),
    ("R user_prompt_submit p1", "active turns=R:p1"),
    ("R stop end_turn p1", "active turns=R:p1"),
    ("R run-marker -", "active turns=R:p1"),
    ("R --sync-run", "idle"),
    ("R run-marker p2", "idle"),
    ("R --sync-run", "active turns=R:p2"),
    ("R user_prompt_submit p2", "active turns=R:p2"),
    ("R pre_tool_use run_terminal_command", "active turns=R:p2"),
    ("R post_tool_use run_terminal_command", "active turns=R:p2"),
    ("R stop end_turn p2", "active turns=R:p2"),
    ("R run-marker -", "active turns=R:p2"),
    ("R --sync-run", "idle"),
    ("R run-marker p3", "idle"),
    ("R --sync-run", "active turns=R:p3"),
    ("R user_prompt_submit p3", "active turns=R:p3"),
    ("R pre_tool_use run_terminal_command", "active turns=R:p3"),
    ("R post_tool_use run_terminal_command", "active turns=R:p3"),
    ("R stop end_turn p3", "active turns=R:p3"),
    ("R run-marker -", "active turns=R:p3"),
    ("R --sync-run", "idle"),
    ("R run-marker p4", "idle"),
    ("R --sync-run", "active turns=R:p4"),
    ("R user_prompt_submit p4", "active turns=R:p4"),
    ("R pre_tool_use spawn_subagent", "active turns=R:p4"),
    ("R subagent_start C1", "active turns=R:p4 subagents=C1"),
    ("C1 user_prompt_submit C1.p1", "active turns=R:p4 subagents=C1"),
    ("C1 subagent_stop C1.p1", "active turns=R:p4 subagents=C1"),
    ("C1 session_end shutdown", "active turns=R:p4"),
    ("R post_tool_use spawn_subagent", "active turns=R:p4"),
    ("R stop end_turn p4", "active turns=R:p4"),
    ("R run-marker -", "active turns=R:p4"),
    ("R --sync-run", "idle"),
    ("R session_end shutdown", "idle"),
    ("R stop shutdown", "idle"),
    ("R session_start load", "idle"),
    ("R run-marker p5", "idle"),
    ("R --sync-run", "active turns=R:p5"),
    ("R user_prompt_submit p5", "active turns=R:p5"),
    ("R stop end_turn p5", "active turns=R:p5"),
    ("R run-marker -", "active turns=R:p5"),
    ("R --sync-run", "idle"),
    ("R session_end shutdown", "idle"),
    ("R stop shutdown", "idle"),
)

_BGSUBAGENT_EXPECTED: Final = (
    ("R session_start new", "idle"),
    ("R run-marker p1", "idle"),
    ("R --sync-run", "active turns=R:p1"),
    ("R user_prompt_submit p1", "active turns=R:p1"),
    ("R pre_tool_use spawn_subagent", "active turns=R:p1"),
    ("R post_tool_use spawn_subagent", "active turns=R:p1"),
    ("R subagent_start C1", "active turns=R:p1 subagents=C1"),
    ("C1 user_prompt_submit C1.p1", "active turns=R:p1 subagents=C1"),
    ("R stop end_turn p1", "active turns=R:p1 subagents=C1(bg) records=task-C1"),
    ("R run-marker -", "active turns=R:p1 subagents=C1(bg) records=task-C1"),
    ("R --sync-run", "idle subagents=C1(bg) records=task-C1"),
    ("C1 subagent_stop C1.p1", "idle subagents=C1(bg) records=task-C1"),
    ("C1 session_end shutdown", "idle subagents=C1(ended) records=task-C1"),
    ("R run-marker wake-C1", "idle subagents=C1(ended) records=task-C1"),
    ("R --sync-run", "active turns=R:wake-C1 subagents=C1(ended) records=task-C1"),
    ("R stop end_turn wake-C1", "active turns=R:wake-C1 subagents=C1(ended) records=task-C1"),
    ("R run-marker -", "active turns=R:wake-C1 subagents=C1(ended) records=task-C1"),
    ("R --sync-run", "idle"),
    ("R session_end shutdown", "idle"),
    ("R stop shutdown", "idle"),
)

_BGSUBAGENT_BUSY_ROOT_EXPECTED: Final = (
    ("R session_start new", "idle"),
    ("R run-marker p1", "idle"),
    ("R --sync-run", "active turns=R:p1"),
    ("R user_prompt_submit p1", "active turns=R:p1"),
    ("R pre_tool_use spawn_subagent", "active turns=R:p1"),
    ("R post_tool_use spawn_subagent", "active turns=R:p1"),
    ("R subagent_start C1", "active turns=R:p1 subagents=C1"),
    ("C1 user_prompt_submit C1.p1", "active turns=R:p1 subagents=C1"),
    ("R stop end_turn p1", "active turns=R:p1 subagents=C1(bg) records=task-C1"),
    ("R run-marker -", "active turns=R:p1 subagents=C1(bg) records=task-C1"),
    ("R --sync-run", "idle subagents=C1(bg) records=task-C1"),
    ("R user_prompt_submit p2", "idle subagents=C1(bg) records=task-C1"),
    ("R run-marker p2", "idle subagents=C1(bg) records=task-C1"),
    ("R --sync-run", "active turns=R:p2 subagents=C1(bg) records=task-C1"),
    ("C1 subagent_stop C1.p1", "active turns=R:p2 subagents=C1(bg) records=task-C1"),
    ("C1 session_end shutdown", "active turns=R:p2 subagents=C1(ended) records=task-C1"),
    ("R stop end_turn p2", "active turns=R:p2 subagents=C1(ended) records=task-C1"),
    ("R run-marker -", "active turns=R:p2 subagents=C1(ended) records=task-C1"),
    ("R --sync-run", "idle"),
    ("R run-marker wake-C1", "idle"),
    ("R --sync-run", "active turns=R:wake-C1"),
    ("R stop end_turn wake-C1", "active turns=R:wake-C1"),
    ("R run-marker -", "active turns=R:wake-C1"),
    ("R --sync-run", "idle"),
    ("R stop shutdown", "idle"),
    ("R session_end shutdown", "idle"),
)

_BGSHELL_EXPECTED: Final = (
    ("R session_start new", "idle"),
    ("R run-marker p1", "idle"),
    ("R --sync-run", "active turns=R:p1"),
    ("R user_prompt_submit p1", "active turns=R:p1"),
    ("R pre_tool_use run_terminal_command", "active turns=R:p1"),
    ("R post_tool_use run_terminal_command", "active turns=R:p1 records=task-469933"),
    ("R stop end_turn p1", "active turns=R:p1 records=task-469933"),
    ("R run-marker -", "active turns=R:p1 records=task-469933"),
    ("R --sync-run", "idle records=task-469933"),
    ("R run-marker wake-T1", "idle records=task-469933"),
    ("R --sync-run", "active turns=R:wake-T1 records=task-469933"),
    ("R notification task_complete", "active turns=R:wake-T1 records=task-469933"),
    ("R stop end_turn wake-T1", "active turns=R:wake-T1"),
    ("R run-marker -", "active turns=R:wake-T1"),
    ("R --sync-run", "idle"),
    ("R stop shutdown", "idle"),
    ("R session_end shutdown", "idle"),
)

_AWAIT_CANCEL_EXPECTED: Final = (
    ("R session_start new", "idle"),
    ("R run-marker p1", "idle"),
    ("R --sync-run", "active turns=R:p1"),
    ("R user_prompt_submit p1", "active turns=R:p1"),
    ("R pre_tool_use run_terminal_command", "active turns=R:p1"),
    ("T1 terminal-file running", "active turns=R:p1"),
    ("R post_tool_use run_terminal_command", "active turns=R:p1 records=task-T1"),
    ("R pre_tool_use get_command_or_subagent_output", "active turns=R:p1 records=task-T1"),
    ("R run-marker -", "active turns=R:p1 records=task-T1"),
    ("R --sync-run", "idle records=task-T1"),
    ("R stop_cancelled p1", "idle records=task-T1"),
    ("T1 terminal-file running", "idle records=task-T1"),
    ("T1 terminal-file succeeded", "idle records=task-T1"),
    ("R notification task_complete", "idle"),
    ("R run-marker p2", "idle"),
    ("R --sync-run", "active turns=R:p2"),
    ("R user_prompt_submit p2", "active turns=R:p2"),
    ("R stop end_turn p2", "active turns=R:p2"),
    ("R run-marker -", "active turns=R:p2"),
    ("R --sync-run", "idle"),
    ("R session_end shutdown", "idle"),
    ("R stop shutdown", "idle"),
)

_INTERRUPT_EXPECTED: Final = (
    ("R session_start new", "idle"),
    ("R run-marker p1", "idle"),
    ("R --sync-run", "active turns=R:p1"),
    ("R user_prompt_submit p1", "active turns=R:p1"),
    ("R run-marker -", "active turns=R:p1"),
    ("R --sync-run", "idle"),
    ("R stop_cancelled p1", "idle"),
    ("R run-marker p2", "idle"),
    ("R --sync-run", "active turns=R:p2"),
    ("R user_prompt_submit p2", "active turns=R:p2"),
    ("R pre_tool_use run_terminal_command", "active turns=R:p2"),
    ("R run-marker -", "active turns=R:p2"),
    ("R --sync-run", "idle"),
    ("R stop_cancelled p2", "idle"),
    ("R run-marker p3", "idle"),
    ("R --sync-run", "active turns=R:p3"),
    ("R user_prompt_submit p3", "active turns=R:p3"),
    ("R stop end_turn p3", "active turns=R:p3"),
    ("R run-marker -", "active turns=R:p3"),
    ("R --sync-run", "idle"),
    ("R stop shutdown", "idle"),
    ("R session_end shutdown", "idle"),
)

_SEND_NOW_EXPECTED: Final = (
    ("R session_start new", "idle"),
    ("R run-marker p1", "idle"),
    ("R --sync-run", "active turns=R:p1"),
    ("R user_prompt_submit p1", "active turns=R:p1"),
    ("R run-marker -", "active turns=R:p1"),
    ("R --sync-run", "idle"),
    ("R run-marker p2", "idle"),
    ("R --sync-run", "active turns=R:p2"),
    ("R user_prompt_submit p2", "active turns=R:p2"),
    ("R stop end_turn p2", "active turns=R:p2"),
    ("R run-marker -", "active turns=R:p2"),
    ("R --sync-run", "idle"),
    ("R session_end shutdown", "idle"),
    ("R stop shutdown", "idle"),
)

_QUEUED_EXPECTED: Final = (
    ("R session_start new", "idle"),
    ("R run-marker p1", "idle"),
    ("R --sync-run", "active turns=R:p1"),
    ("R user_prompt_submit p1", "active turns=R:p1"),
    ("R stop end_turn p1", "active turns=R:p1"),
    ("R run-marker -", "active turns=R:p1"),
    ("R --sync-run", "idle"),
    ("R run-marker p2", "idle"),
    ("R --sync-run", "active turns=R:p2"),
    ("R user_prompt_submit p2", "active turns=R:p2"),
    ("R stop end_turn p2", "active turns=R:p2"),
    ("R run-marker -", "active turns=R:p2"),
    ("R --sync-run", "idle"),
    ("R session_end shutdown", "idle"),
    ("R stop shutdown", "idle"),
)

_STOP_BLOCK_EXPECTED: Final = (
    ("R session_start new", "idle"),
    ("R run-marker p1", "idle"),
    ("R --sync-run", "active turns=R:p1"),
    ("R user_prompt_submit p1", "active turns=R:p1"),
    ("R stop end_turn p1", "active turns=R:p1"),
    ("R stop end_turn p1 again", "active turns=R:p1"),
    ("R run-marker -", "active turns=R:p1"),
    ("R --sync-run", "idle"),
    ("R run-marker p2", "idle"),
    ("R --sync-run", "active turns=R:p2"),
    ("R user_prompt_submit p2", "active turns=R:p2"),
    ("R pre_tool_use run_terminal_command", "active turns=R:p2"),
    ("R post_tool_use run_terminal_command", "active turns=R:p2 records=task-585165"),
    ("R stop end_turn p2", "active turns=R:p2 records=task-585165"),
    ("R stop end_turn p2 again", "active turns=R:p2 records=task-585165"),
    ("R run-marker -", "active turns=R:p2 records=task-585165"),
    ("R --sync-run", "idle records=task-585165"),
    ("R run-marker wake-T1", "idle records=task-585165"),
    ("R --sync-run", "active turns=R:wake-T1 records=task-585165"),
    ("R notification task_complete", "active turns=R:wake-T1 records=task-585165"),
    ("R stop end_turn wake-T1", "active turns=R:wake-T1"),
    ("R stop end_turn wake-T1 again", "active turns=R:wake-T1"),
    ("R run-marker -", "active turns=R:wake-T1"),
    ("R --sync-run", "idle"),
    ("R stop shutdown", "idle"),
    ("R session_end shutdown", "idle"),
)

_IDLE_PROMPT_EXPECTED: Final = (
    ("R session_start new", "idle"),
    ("R run-marker p1", "idle"),
    ("R --sync-run", "active turns=R:p1"),
    ("R user_prompt_submit p1", "active turns=R:p1"),
    ("R stop end_turn p1", "active turns=R:p1"),
    ("R run-marker -", "active turns=R:p1"),
    ("R --sync-run", "idle"),
    ("R notification idle_prompt", "idle"),
    ("R run-marker p2", "idle"),
    ("R --sync-run", "active turns=R:p2"),
    ("R user_prompt_submit p2", "active turns=R:p2"),
    ("R stop end_turn p2", "active turns=R:p2"),
    ("R run-marker -", "active turns=R:p2"),
    ("R --sync-run", "idle"),
    ("R run-marker p3", "idle"),
    ("R --sync-run", "active turns=R:p3"),
    ("R user_prompt_submit p3", "active turns=R:p3"),
    ("R stop end_turn p3", "active turns=R:p3"),
    ("R run-marker -", "active turns=R:p3"),
    ("R --sync-run", "idle"),
    ("R notification idle_prompt", "idle"),
    ("R run-marker p4", "idle"),
    ("R --sync-run", "active turns=R:p4"),
    ("R user_prompt_submit p4", "active turns=R:p4"),
    ("R run-marker -", "active turns=R:p4"),
    ("R --sync-run", "idle"),
    ("R stop_cancelled p4", "idle"),
    ("R notification idle_prompt", "idle"),
    ("R stop shutdown", "idle"),
    ("R session_end shutdown", "idle"),
)

_CANCEL_BEFORE_REPLY_EXPECTED: Final = (
    ("R session_start new", "idle"),
    ("R run-marker p1", "idle"),
    ("R --sync-run", "active turns=R:p1"),
    ("R user_prompt_submit p1", "active turns=R:p1"),
    ("R run-marker -", "active turns=R:p1"),
    ("R --sync-run", "idle"),
    ("R stop_cancelled p1", "idle"),
    ("R run-marker p2", "idle"),
    ("R --sync-run", "active turns=R:p2"),
    ("R user_prompt_submit p2", "active turns=R:p2"),
    ("R stop end_turn p2", "active turns=R:p2"),
    ("R run-marker -", "active turns=R:p2"),
    ("R --sync-run", "idle"),
    ("R stop shutdown", "idle"),
    ("R session_end shutdown", "idle"),
)

_FAILED_TURN_EXPECTED: Final = (
    ("R session_start new", "idle"),
    ("R run-marker p1", "idle"),
    ("R --sync-run", "active turns=R:p1"),
    ("R user_prompt_submit p1", "active turns=R:p1"),
    ("R run-marker -", "active turns=R:p1"),
    ("R --sync-run", "idle"),
    ("R notification agent_error p1", "idle"),
    ("R stop_failure p1", "idle"),
    ("R run-marker p2", "idle"),
    ("R --sync-run", "active turns=R:p2"),
    ("R user_prompt_submit p2", "active turns=R:p2"),
    ("R stop end_turn p2", "active turns=R:p2"),
    ("R run-marker -", "active turns=R:p2"),
    ("R --sync-run", "idle"),
    ("R stop shutdown", "idle"),
    ("R session_end shutdown", "idle"),
)

_FAILED_WAKE_EXPECTED: Final = (
    ("R session_start new", "idle"),
    ("R run-marker p1", "idle"),
    ("R --sync-run", "active turns=R:p1"),
    ("R user_prompt_submit p1", "active turns=R:p1"),
    ("R pre_tool_use run_terminal_command", "active turns=R:p1"),
    ("R post_tool_use run_terminal_command", "active turns=R:p1 records=task-533558"),
    ("R stop end_turn p1", "active turns=R:p1 records=task-533558"),
    ("R run-marker -", "active turns=R:p1 records=task-533558"),
    ("R --sync-run", "idle records=task-533558"),
    ("R run-marker wake-T1", "idle records=task-533558"),
    ("R --sync-run", "active turns=R:wake-T1 records=task-533558"),
    ("R notification task_complete", "active turns=R:wake-T1 records=task-533558"),
    ("R run-marker -", "active turns=R:wake-T1 records=task-533558"),
    ("R --sync-run", "idle records=task-533558"),
    ("R notification agent_error wake-T1", "idle records=task-533558"),
    ("R stop_failure wake-T1", "idle records=task-533558"),
    ("R stop shutdown", "idle records=task-533558"),
    ("R session_end shutdown", "idle"),
)

_COMPACT_EXPECTED: Final = (
    ("R session_start new", "idle"),
    ("R run-marker p1", "idle"),
    ("R --sync-run", "active turns=R:p1"),
    ("R user_prompt_submit p1", "active turns=R:p1"),
    ("R stop end_turn p1", "active turns=R:p1"),
    ("R run-marker -", "active turns=R:p1"),
    ("R --sync-run", "idle"),
    ("R run-marker compact1", "idle"),
    ("R --sync-run", "active turns=R:compact1"),
    ("R pre_compact compact1", "active turns=R:compact1"),
    ("R post_compact compact1", "active turns=R:compact1"),
    ("R run-marker -", "active turns=R:compact1"),
    ("R --sync-run", "idle"),
    ("R run-marker p2", "idle"),
    ("R --sync-run", "active turns=R:p2"),
    ("R user_prompt_submit p2", "active turns=R:p2"),
    ("R stop end_turn p2", "active turns=R:p2"),
    ("R run-marker -", "active turns=R:p2"),
    ("R --sync-run", "idle"),
    ("R session_end shutdown", "idle"),
    ("R stop shutdown", "idle"),
)

_NEW_SESSION_EXPECTED: Final = (
    ("R session_start new", "idle"),
    ("R run-marker p1", "idle"),
    ("R --sync-run", "active turns=R:p1"),
    ("R user_prompt_submit p1", "active turns=R:p1"),
    ("R stop end_turn p1", "active turns=R:p1"),
    ("R run-marker -", "active turns=R:p1"),
    ("R --sync-run", "idle"),
    ("R2 session_start new", "idle"),
    ("R2 run-marker p2", "idle"),
    ("R2 --sync-run", "active turns=R2:p2"),
    ("R2 user_prompt_submit p2", "active turns=R2:p2"),
    ("R2 stop end_turn p2", "active turns=R2:p2"),
    ("R2 run-marker -", "active turns=R2:p2"),
    ("R2 --sync-run", "idle"),
    ("R stop shutdown", "idle"),
    ("R session_end shutdown", "idle"),
    ("R2 stop shutdown", "idle"),
    ("R2 session_end shutdown", "idle"),
    ("R session_start load", "idle"),
    ("R run-marker p3", "idle"),
    ("R --sync-run", "active turns=R:p3"),
    ("R user_prompt_submit p3", "active turns=R:p3"),
    ("R stop end_turn p3", "active turns=R:p3"),
    ("R run-marker -", "active turns=R:p3"),
    ("R --sync-run", "idle"),
    ("R session_end shutdown", "idle"),
    ("R stop shutdown", "idle"),
)

_STOP_GATE_CANCEL_EXPECTED: Final = (
    ("R session_start new", "idle"),
    ("R run-marker p1", "idle"),
    ("R --sync-run", "active turns=R:p1"),
    ("R user_prompt_submit p1", "active turns=R:p1"),
    ("R stop end_turn p1", "active turns=R:p1"),
    ("R run-marker -", "active turns=R:p1"),
    ("R --sync-run", "idle"),
    ("R stop_cancelled p1", "idle"),
    ("R run-marker p2", "idle"),
    ("R --sync-run", "active turns=R:p2"),
    ("R user_prompt_submit p2", "active turns=R:p2"),
    ("R stop end_turn p2", "active turns=R:p2"),
    ("R run-marker -", "active turns=R:p2"),
    ("R --sync-run", "idle"),
    ("R session_end shutdown", "idle"),
    ("R stop shutdown", "idle"),
)


@pytest.mark.parametrize(
    ("fixture_name", "expected"),
    [
        pytest.param("plain", _PLAIN_EXPECTED, id="plain"),
        pytest.param("tool", _TOOL_EXPECTED, id="tool"),
        pytest.param("fg_subagent", _FG_SUBAGENT_EXPECTED, id="foreground_subagent"),
        pytest.param("bgsubagent", _BGSUBAGENT_EXPECTED, id="background_subagent_idle_parent"),
        pytest.param("bgsubagent_busy_root", _BGSUBAGENT_BUSY_ROOT_EXPECTED, id="background_subagent_busy_parent"),
        pytest.param("bgshell", _BGSHELL_EXPECTED, id="background_shell"),
        pytest.param("await_cancel", _AWAIT_CANCEL_EXPECTED, id="ctrl_c_during_a_wait_on_a_background_shell"),
        pytest.param("interrupt", _INTERRUPT_EXPECTED, id="interrupt"),
        pytest.param("send_now", _SEND_NOW_EXPECTED, id="send_now"),
        pytest.param("queued", _QUEUED_EXPECTED, id="queued_message"),
        pytest.param("stop_block", _STOP_BLOCK_EXPECTED, id="blocking_stop"),
        pytest.param("idle_prompt", _IDLE_PROMPT_EXPECTED, id="idle_prompt"),
        pytest.param("cancel_before_reply", _CANCEL_BEFORE_REPLY_EXPECTED, id="ctrl_c_before_the_first_reply"),
        pytest.param("failed_turn", _FAILED_TURN_EXPECTED, id="failed_turn"),
        pytest.param("failed_wake", _FAILED_WAKE_EXPECTED, id="failed_wake_turn"),
        pytest.param("compact", _COMPACT_EXPECTED, id="compaction"),
        pytest.param("new_session", _NEW_SESSION_EXPECTED, id="new_session"),
        pytest.param("stop_gate_cancel", _STOP_GATE_CANCEL_EXPECTED, id="ctrl_c_during_a_stop_hook"),
    ],
)
def test_replayed_capture_leaves_the_expected_markers_after_every_step(
    fixture_name: str, expected: Sequence[tuple[str, str]], temp_host_dir: Path
) -> None:
    fixture = _load_fixture(fixture_name)
    target = _make_target(temp_host_dir)
    steps = _with_a_sync_run_after_each_marker_change(fixture.steps)

    observed = _replay(target, fixture, steps)

    assert observed == list(expected)
    assert len(_activity_events(target)) == _count_expected_activity_events(observed)
    assert len(_hook_log_lines(target)) == len([step for step in steps if step["kind"] in ("hook", "sync_run")])


# Replays without the streamer: each hook brings its session's turn in line with the run marker.

_HOOKS_ONLY_PLAIN_EXPECTED: Final = (
    ("R session_start new", "idle"),
    ("R run-marker p1", "idle"),
    ("R user_prompt_submit p1", "active turns=R:p1"),
    ("R stop end_turn p1", "active turns=R:p1"),
    ("R run-marker -", "active turns=R:p1"),
    ("R notification idle_prompt", "idle"),
    ("R session_end shutdown", "idle"),
    ("R stop shutdown", "idle"),
)

_HOOKS_ONLY_BGSUBAGENT_EXPECTED: Final = (
    ("R session_start new", "idle"),
    ("R run-marker p1", "idle"),
    ("R user_prompt_submit p1", "active turns=R:p1"),
    ("R pre_tool_use spawn_subagent", "active turns=R:p1"),
    ("R post_tool_use spawn_subagent", "active turns=R:p1"),
    ("R subagent_start C1", "active turns=R:p1 subagents=C1"),
    ("C1 user_prompt_submit C1.p1", "active turns=R:p1 subagents=C1"),
    ("R stop end_turn p1", "active turns=R:p1 subagents=C1(bg) records=task-C1"),
    ("R run-marker -", "active turns=R:p1 subagents=C1(bg) records=task-C1"),
    ("C1 subagent_stop C1.p1", "active turns=R:p1 subagents=C1(bg) records=task-C1"),
    ("C1 session_end shutdown", "idle subagents=C1(ended) records=task-C1"),
    ("R run-marker wake-C1", "idle subagents=C1(ended) records=task-C1"),
    ("R stop end_turn wake-C1", "active turns=R:wake-C1 subagents=C1(ended) records=task-C1"),
    ("R run-marker -", "active turns=R:wake-C1 subagents=C1(ended) records=task-C1"),
    ("R session_end shutdown", "idle"),
    ("R stop shutdown", "idle"),
)

_HOOKS_ONLY_BGSUBAGENT_BUSY_ROOT_EXPECTED: Final = (
    ("R session_start new", "idle"),
    ("R run-marker p1", "idle"),
    ("R user_prompt_submit p1", "active turns=R:p1"),
    ("R pre_tool_use spawn_subagent", "active turns=R:p1"),
    ("R post_tool_use spawn_subagent", "active turns=R:p1"),
    ("R subagent_start C1", "active turns=R:p1 subagents=C1"),
    ("C1 user_prompt_submit C1.p1", "active turns=R:p1 subagents=C1"),
    ("R stop end_turn p1", "active turns=R:p1 subagents=C1(bg) records=task-C1"),
    ("R run-marker -", "active turns=R:p1 subagents=C1(bg) records=task-C1"),
    ("R user_prompt_submit p2", "idle subagents=C1(bg) records=task-C1"),
    ("R run-marker p2", "idle subagents=C1(bg) records=task-C1"),
    ("C1 subagent_stop C1.p1", "idle subagents=C1(bg) records=task-C1"),
    ("C1 session_end shutdown", "active turns=R:p2 subagents=C1(ended) records=task-C1"),
    ("R stop end_turn p2", "active turns=R:p2 subagents=C1(ended) records=task-C1"),
    ("R run-marker -", "active turns=R:p2 subagents=C1(ended) records=task-C1"),
    ("R run-marker wake-C1", "active turns=R:p2 subagents=C1(ended) records=task-C1"),
    ("R stop end_turn wake-C1", "active turns=R:wake-C1"),
    ("R run-marker -", "active turns=R:wake-C1"),
    ("R stop shutdown", "idle"),
    ("R session_end shutdown", "idle"),
)

_HOOKS_ONLY_BGSHELL_EXPECTED: Final = (
    ("R session_start new", "idle"),
    ("R run-marker p1", "idle"),
    ("R user_prompt_submit p1", "active turns=R:p1"),
    ("R pre_tool_use run_terminal_command", "active turns=R:p1"),
    ("R post_tool_use run_terminal_command", "active turns=R:p1 records=task-469933"),
    ("R stop end_turn p1", "active turns=R:p1 records=task-469933"),
    ("R run-marker -", "active turns=R:p1 records=task-469933"),
    ("R run-marker wake-T1", "active turns=R:p1 records=task-469933"),
    ("R notification task_complete", "active turns=R:wake-T1 records=task-469933"),
    ("R stop end_turn wake-T1", "active turns=R:wake-T1"),
    ("R run-marker -", "active turns=R:wake-T1"),
    ("R stop shutdown", "idle"),
    ("R session_end shutdown", "idle"),
)

_HOOKS_ONLY_AWAIT_CANCEL_EXPECTED: Final = (
    ("R session_start new", "idle"),
    ("R run-marker p1", "idle"),
    ("R user_prompt_submit p1", "active turns=R:p1"),
    ("R pre_tool_use run_terminal_command", "active turns=R:p1"),
    ("T1 terminal-file running", "active turns=R:p1"),
    ("R post_tool_use run_terminal_command", "active turns=R:p1 records=task-T1"),
    ("R pre_tool_use get_command_or_subagent_output", "active turns=R:p1 records=task-T1"),
    ("R run-marker -", "active turns=R:p1 records=task-T1"),
    ("R stop_cancelled p1", "idle records=task-T1"),
    ("T1 terminal-file running", "idle records=task-T1"),
    ("T1 terminal-file succeeded", "idle records=task-T1"),
    ("R notification task_complete", "idle"),
    ("R run-marker p2", "idle"),
    ("R user_prompt_submit p2", "active turns=R:p2"),
    ("R stop end_turn p2", "active turns=R:p2"),
    ("R run-marker -", "active turns=R:p2"),
    ("R session_end shutdown", "idle"),
    ("R stop shutdown", "idle"),
)

_HOOKS_ONLY_INTERRUPT_EXPECTED: Final = (
    ("R session_start new", "idle"),
    ("R run-marker p1", "idle"),
    ("R user_prompt_submit p1", "active turns=R:p1"),
    ("R run-marker -", "active turns=R:p1"),
    ("R stop_cancelled p1", "idle"),
    ("R run-marker p2", "idle"),
    ("R user_prompt_submit p2", "active turns=R:p2"),
    ("R pre_tool_use run_terminal_command", "active turns=R:p2"),
    ("R run-marker -", "active turns=R:p2"),
    ("R stop_cancelled p2", "idle"),
    ("R run-marker p3", "idle"),
    ("R user_prompt_submit p3", "active turns=R:p3"),
    ("R stop end_turn p3", "active turns=R:p3"),
    ("R run-marker -", "active turns=R:p3"),
    ("R stop shutdown", "idle"),
    ("R session_end shutdown", "idle"),
)

_HOOKS_ONLY_SEND_NOW_EXPECTED: Final = (
    ("R session_start new", "idle"),
    ("R run-marker p1", "idle"),
    ("R user_prompt_submit p1", "active turns=R:p1"),
    ("R run-marker -", "active turns=R:p1"),
    ("R run-marker p2", "active turns=R:p1"),
    ("R user_prompt_submit p2", "active turns=R:p2"),
    ("R stop end_turn p2", "active turns=R:p2"),
    ("R run-marker -", "active turns=R:p2"),
    ("R session_end shutdown", "idle"),
    ("R stop shutdown", "idle"),
)

_HOOKS_ONLY_QUEUED_EXPECTED: Final = (
    ("R session_start new", "idle"),
    ("R run-marker p1", "idle"),
    ("R user_prompt_submit p1", "active turns=R:p1"),
    ("R stop end_turn p1", "active turns=R:p1"),
    ("R run-marker -", "active turns=R:p1"),
    ("R run-marker p2", "active turns=R:p1"),
    ("R user_prompt_submit p2", "active turns=R:p2"),
    ("R stop end_turn p2", "active turns=R:p2"),
    ("R run-marker -", "active turns=R:p2"),
    ("R session_end shutdown", "idle"),
    ("R stop shutdown", "idle"),
)

_HOOKS_ONLY_FAILED_TURN_EXPECTED: Final = (
    ("R session_start new", "idle"),
    ("R run-marker p1", "idle"),
    ("R user_prompt_submit p1", "active turns=R:p1"),
    ("R run-marker -", "active turns=R:p1"),
    ("R notification agent_error p1", "idle"),
    ("R stop_failure p1", "idle"),
    ("R run-marker p2", "idle"),
    ("R user_prompt_submit p2", "active turns=R:p2"),
    ("R stop end_turn p2", "active turns=R:p2"),
    ("R run-marker -", "active turns=R:p2"),
    ("R stop shutdown", "idle"),
    ("R session_end shutdown", "idle"),
)

_HOOKS_ONLY_FAILED_WAKE_EXPECTED: Final = (
    ("R session_start new", "idle"),
    ("R run-marker p1", "idle"),
    ("R user_prompt_submit p1", "active turns=R:p1"),
    ("R pre_tool_use run_terminal_command", "active turns=R:p1"),
    ("R post_tool_use run_terminal_command", "active turns=R:p1 records=task-533558"),
    ("R stop end_turn p1", "active turns=R:p1 records=task-533558"),
    ("R run-marker -", "active turns=R:p1 records=task-533558"),
    ("R run-marker wake-T1", "active turns=R:p1 records=task-533558"),
    ("R notification task_complete", "active turns=R:wake-T1 records=task-533558"),
    ("R run-marker -", "active turns=R:wake-T1 records=task-533558"),
    ("R notification agent_error wake-T1", "idle records=task-533558"),
    ("R stop_failure wake-T1", "idle records=task-533558"),
    ("R stop shutdown", "idle records=task-533558"),
    ("R session_end shutdown", "idle"),
)

_HOOKS_ONLY_COMPACT_EXPECTED: Final = (
    ("R session_start new", "idle"),
    ("R run-marker p1", "idle"),
    ("R user_prompt_submit p1", "active turns=R:p1"),
    ("R stop end_turn p1", "active turns=R:p1"),
    ("R run-marker -", "active turns=R:p1"),
    ("R run-marker compact1", "active turns=R:p1"),
    ("R pre_compact compact1", "active turns=R:compact1"),
    ("R post_compact compact1", "active turns=R:compact1"),
    ("R run-marker -", "active turns=R:compact1"),
    ("R run-marker p2", "active turns=R:compact1"),
    ("R user_prompt_submit p2", "active turns=R:p2"),
    ("R stop end_turn p2", "active turns=R:p2"),
    ("R run-marker -", "active turns=R:p2"),
    ("R session_end shutdown", "idle"),
    ("R stop shutdown", "idle"),
)


@pytest.mark.parametrize(
    ("fixture_name", "expected"),
    [
        pytest.param("plain", _HOOKS_ONLY_PLAIN_EXPECTED, id="plain"),
        pytest.param("bgsubagent", _HOOKS_ONLY_BGSUBAGENT_EXPECTED, id="background_subagent_idle_parent"),
        pytest.param(
            "bgsubagent_busy_root", _HOOKS_ONLY_BGSUBAGENT_BUSY_ROOT_EXPECTED, id="background_subagent_busy_parent"
        ),
        pytest.param("bgshell", _HOOKS_ONLY_BGSHELL_EXPECTED, id="background_shell"),
        pytest.param(
            "await_cancel", _HOOKS_ONLY_AWAIT_CANCEL_EXPECTED, id="ctrl_c_during_a_wait_on_a_background_shell"
        ),
        pytest.param("interrupt", _HOOKS_ONLY_INTERRUPT_EXPECTED, id="interrupt"),
        pytest.param("send_now", _HOOKS_ONLY_SEND_NOW_EXPECTED, id="send_now"),
        pytest.param("queued", _HOOKS_ONLY_QUEUED_EXPECTED, id="queued_message"),
        pytest.param("failed_turn", _HOOKS_ONLY_FAILED_TURN_EXPECTED, id="failed_turn"),
        pytest.param("failed_wake", _HOOKS_ONLY_FAILED_WAKE_EXPECTED, id="failed_wake_turn"),
        pytest.param("compact", _HOOKS_ONLY_COMPACT_EXPECTED, id="compaction"),
    ],
)
def test_replayed_capture_without_the_streamer_brings_each_turn_in_line_at_the_next_hook(
    fixture_name: str, expected: Sequence[tuple[str, str]], temp_host_dir: Path
) -> None:
    fixture = _load_fixture(fixture_name)
    target = _make_target(temp_host_dir)

    observed = _replay(target, fixture, fixture.steps)

    assert observed == list(expected)
    assert len(_activity_events(target)) == _count_expected_activity_events(observed)


# The run marker.


def test_a_run_with_no_prompt_submit_is_logged_as_a_submission_once_it_ends(temp_host_dir: Path) -> None:
    fixture = _load_fixture("bgshell")
    target = _make_target(temp_host_dir)
    submissions_log_path = _plugin_dir(target) / grok_hook.SUBMISSIONS_LOG_FILENAME
    root_id = _id_of(fixture, "R")
    wake_prompt_id = _id_of(fixture, "wake-T1")

    _replay(target, fixture, _steps_through(fixture, "R notification task_complete"))
    turn_lines_during_the_wake_turn = _file_lines(_plugin_dir(target) / "turns" / root_id)
    submitted_prompt_ids_during_the_wake_turn = [line.partition(" ")[0] for line in _file_lines(submissions_log_path)]
    _replay(target, fixture, _turn_end_steps(fixture))

    assert turn_lines_during_the_wake_turn == [wake_prompt_id, grok_hook.AUTO_WAKE_TAIL_MARKER]
    assert submitted_prompt_ids_during_the_wake_turn == [_id_of(fixture, "p1")]
    assert _file_lines(submissions_log_path)[1:] == [f"{wake_prompt_id} {grok_hook.AUTO_WAKE_TAIL_MARKER}"]


def test_a_prompt_submitted_with_no_run_marker_is_logged_without_starting_a_turn(temp_host_dir: Path) -> None:
    fixture = _load_fixture("plain")
    target = _make_target(temp_host_dir)
    user_prompt = _payload_of(fixture, "R user_prompt_submit p1")

    _run_step(target, _hook_step(user_prompt))

    assert _describe_marker_state(target, fixture) == "idle"
    assert [line.partition(" ")[0] for line in _file_lines(_plugin_dir(target) / "submissions.log")] == [
        user_prompt["promptId"]
    ]
    assert _hook_log_outcomes(target) == ["prompt:submitted-without-a-run"]


_QUEUED_SUBMIT_WITH_NO_MARKER_EXPECTED: Final = (
    ("R session_start new", "idle"),
    ("R run-marker p1", "idle"),
    ("R user_prompt_submit p1", "active turns=R:p1"),
    ("R stop end_turn p1", "active turns=R:p1"),
    ("R run-marker -", "active turns=R:p1"),
    ("R user_prompt_submit p2", "idle"),
    ("R run-marker p2", "idle"),
    ("R stop end_turn p2", "active turns=R:p2"),
    ("R run-marker -", "active turns=R:p2"),
    ("R --sync-run", "idle"),
)

_QUEUED_SUBMIT_WITH_THE_PREVIOUS_MARKER_EXPECTED: Final = (
    ("R session_start new", "idle"),
    ("R run-marker p1", "idle"),
    ("R user_prompt_submit p1", "active turns=R:p1"),
    ("R stop end_turn p1", "active turns=R:p1"),
    ("R user_prompt_submit p2", "active turns=R:p1"),
    ("R run-marker -", "active turns=R:p1"),
    ("R run-marker p2", "active turns=R:p1"),
    ("R stop end_turn p2", "active turns=R:p2"),
    ("R run-marker -", "active turns=R:p2"),
    ("R --sync-run", "idle"),
)


@pytest.mark.parametrize(
    ("marker_changes_before_the_submit", "expected"),
    [
        pytest.param(1, _QUEUED_SUBMIT_WITH_NO_MARKER_EXPECTED, id="no_marker"),
        pytest.param(0, _QUEUED_SUBMIT_WITH_THE_PREVIOUS_MARKER_EXPECTED, id="the_previous_run_s_marker"),
    ],
)
def test_a_queued_prompt_submitted_before_grok_writes_its_run_marker_starts_its_turn_at_the_next_hook(
    marker_changes_before_the_submit: int, expected: Sequence[tuple[str, str]], temp_host_dir: Path
) -> None:
    fixture = _load_fixture("queued")
    target = _make_target(temp_host_dir)
    root_id = _id_of(fixture, "R")
    queued_prompt = _payload_of(fixture, "R user_prompt_submit p2")
    queued_run_steps = [_run_marker_step(root_id, None), _run_marker_step(root_id, queued_prompt["promptId"])]
    queued_run_steps.insert(marker_changes_before_the_submit, _hook_step(queued_prompt))
    steps = [
        _hook_step(_payload_of(fixture, "R session_start new")),
        *_turn_start_steps(fixture, "p1"),
        _hook_step(_payload_of(fixture, "R stop end_turn p1")),
        *queued_run_steps,
        _hook_step(_payload_of(fixture, "R stop end_turn p2")),
        *_turn_end_steps(fixture),
    ]

    observed = _replay(target, fixture, steps)

    assert observed == list(expected)
    assert _hook_log_outcomes(target)[3].split(" ")[-1] == "prompt:submitted-without-a-run"
    assert _file_lines(_plugin_dir(target) / grok_hook.SUBMISSIONS_LOG_FILENAME) == [
        f"{payload['promptId']} {grok_hook.normalized_prompt_tail(payload['prompt'])}"
        for payload in (_payload_of(fixture, "R user_prompt_submit p1"), queued_prompt)
    ]
    assert _turn_end_word(target) == "COMPLETED/end_turn"


_PROMPT_QUEUED_BEHIND_A_COMPACT_EXPECTED: Final = (
    ("R session_start new", "idle"),
    ("R run-marker p1", "idle"),
    ("R user_prompt_submit p1", "active turns=R:p1"),
    ("R stop end_turn p1", "active turns=R:p1"),
    ("R run-marker -", "active turns=R:p1"),
    ("R run-marker compact1", "active turns=R:p1"),
    ("R --sync-run", "active turns=R:compact1"),
    ("R user_prompt_submit p2", "active turns=R:compact1"),
    ("R run-marker -", "active turns=R:compact1"),
    ("R --sync-run", "idle"),
    ("R run-marker p2", "idle"),
    ("R stop end_turn p2", "active turns=R:p2"),
    ("R run-marker -", "active turns=R:p2"),
    ("R --sync-run", "idle"),
)


def test_a_prompt_submitted_before_the_run_ahead_of_it_ends_starts_its_turn_under_its_own_submission(
    temp_host_dir: Path,
) -> None:
    fixture = _load_fixture("compact")
    target = _make_target(temp_host_dir)
    root_id = _id_of(fixture, "R")
    compact_prompt_id = _id_of(fixture, "compact1")
    queued_prompt = _payload_of(fixture, "R user_prompt_submit p2")
    steps = [
        _hook_step(_payload_of(fixture, "R session_start new")),
        *_turn_start_steps(fixture, "p1"),
        _hook_step(_payload_of(fixture, "R stop end_turn p1")),
        _run_marker_step(root_id, None),
        _run_marker_step(root_id, compact_prompt_id),
        _sync_run_step(root_id),
        _hook_step(queued_prompt),
        _run_marker_step(root_id, None),
        _sync_run_step(root_id),
        _run_marker_step(root_id, queued_prompt["promptId"]),
        _hook_step(_payload_of(fixture, "R stop end_turn p2")),
        *_turn_end_steps(fixture),
    ]

    observed = _replay(target, fixture, steps)

    assert observed == list(_PROMPT_QUEUED_BEHIND_A_COMPACT_EXPECTED)
    assert _file_lines(_plugin_dir(target) / grok_hook.SUBMISSIONS_LOG_FILENAME) == [
        *(
            f"{payload['promptId']} {grok_hook.normalized_prompt_tail(payload['prompt'])}"
            for payload in (_payload_of(fixture, "R user_prompt_submit p1"), queued_prompt)
        ),
        f"{compact_prompt_id} {grok_hook.AUTO_WAKE_TAIL_MARKER}",
    ]
    assert _turn_end_word(target) == "COMPLETED/end_turn"


def test_a_run_marker_listed_as_stale_names_no_run_until_grok_replaces_it(temp_host_dir: Path) -> None:
    fixture = _load_fixture("plain")
    target = _make_target(temp_host_dir)
    root_id = _id_of(fixture, "R")
    stale_prompt_id = f"stale-{uuid4().hex}"
    _plugin_dir(target).mkdir(parents=True)
    (_plugin_dir(target) / grok_hook.STALE_RUNS_FILENAME).write_text(f"other-session x\n{root_id} {stale_prompt_id}\n")
    steps = [
        _run_marker_step(root_id, stale_prompt_id),
        _sync_run_step(root_id),
        _hook_step(_payload_of(fixture, "R session_start new")),
        *_turn_start_steps(fixture, "p1"),
    ]

    observed = [state for _, state in _replay(target, fixture, steps)]

    assert observed == ["idle", "idle", "idle", "idle", "active turns=R:p1"]


def test_a_run_marker_a_root_session_leaves_at_its_end_names_no_run_afterwards(temp_host_dir: Path) -> None:
    fixture = _load_fixture("plain")
    target = _make_target(temp_host_dir)
    root_id = _id_of(fixture, "R")
    steps = [
        _hook_step(_payload_of(fixture, "R session_start new")),
        *_turn_start_steps(fixture, "p1"),
        _hook_step(_payload_of(fixture, "R session_end shutdown")),
        _sync_run_step(root_id),
        _hook_step(_payload_of(fixture, "R notification idle_prompt")),
    ]

    observed = [state for _, state in _replay(target, fixture, steps)]

    assert observed == ["idle", "idle", "active turns=R:p1", "idle", "idle", "idle"]
    assert _file_lines(_plugin_dir(target) / grok_hook.STALE_RUNS_FILENAME) == [f"{root_id} {_id_of(fixture, 'p1')}"]


@pytest.mark.parametrize("marker_text", ["", "\n", "two words", "x" * 300])
def test_a_run_marker_that_holds_no_prompt_id_names_no_run(marker_text: str, temp_host_dir: Path) -> None:
    fixture = _load_fixture("plain")
    target = _make_target(temp_host_dir)
    root_id = _id_of(fixture, "R")
    marker_path = _run_marker_path(target, root_id)
    marker_path.parent.mkdir(parents=True)
    marker_path.write_text(marker_text)

    _run_step(target, _sync_run_step(root_id))

    assert _describe_marker_state(target, fixture) == "idle"
    assert _hook_log_outcomes(target) == ["in-line"]


def test_a_run_marker_s_prompt_id_is_read_with_or_without_a_newline(temp_host_dir: Path) -> None:
    fixture = _load_fixture("plain")
    target = _make_target(temp_host_dir)
    root_id = _id_of(fixture, "R")
    marker_path = _run_marker_path(target, root_id)
    marker_path.parent.mkdir(parents=True)
    marker_path.write_text(_id_of(fixture, "p1") + "\n")

    _run_step(target, _sync_run_step(root_id))

    assert _describe_marker_state(target, fixture) == "active turns=R:p1"


# Subagent edge cases, built from captured payloads.


def test_stop_snapshot_prunes_a_lost_subagent_and_never_recreates_an_ended_one(temp_host_dir: Path) -> None:
    fixture = _load_fixture("bgsubagent")
    target = _make_target(temp_host_dir)
    stop_listing_child = _payload_of(fixture, "R stop end_turn p1")
    stop_with_empty_snapshot = {**stop_listing_child, "backgroundTasks": []}
    stale_snapshot_wake_stop = {
        **_payload_of(fixture, "R stop end_turn wake-C1"),
        "backgroundTasks": stop_listing_child["backgroundTasks"],
    }
    steps = [
        _hook_step(_payload_of(fixture, "R session_start new")),
        *_turn_start_steps(fixture, "p1"),
        _hook_step(_payload_of(fixture, "R subagent_start C1")),
        _hook_step(stop_with_empty_snapshot),
        _hook_step(_payload_of(fixture, "R subagent_start C1")),
        _hook_step(stop_listing_child),
        *_turn_end_steps(fixture),
        _hook_step(_payload_of(fixture, "C1 session_end shutdown")),
        _hook_step(stale_snapshot_wake_stop),
    ]

    observed = [state for _, state in _replay(target, fixture, steps)]

    assert observed == [
        "idle",
        "idle",
        "active turns=R:p1",
        "active turns=R:p1 subagents=C1",
        "active turns=R:p1",
        "active turns=R:p1 subagents=C1",
        "active turns=R:p1 subagents=C1(bg) records=task-C1",
        "active turns=R:p1 subagents=C1(bg) records=task-C1",
        "idle subagents=C1(bg) records=task-C1",
        "idle subagents=C1(ended) records=task-C1",
        "idle records=task-C1",
    ]


def test_cancelled_foreground_subagent_of_a_cancelled_turn_leaves_the_agent_idle(temp_host_dir: Path) -> None:
    fixture = _load_fixture("fg_subagent")
    target = _make_target(temp_host_dir)
    child_session_end = _payload_of(fixture, "C1 session_end shutdown")
    child_stop_cancelled = {
        **child_session_end,
        "hookEventName": "stop_cancelled",
        "hook_event_name": "StopCancelled",
        "reason": "user_interrupt",
    }
    steps = [
        _hook_step(_payload_of(fixture, "R session_start new")),
        *_turn_start_steps(fixture, "p4"),
        _hook_step(_payload_of(fixture, "R subagent_start C1")),
        *_turn_end_steps(fixture),
        _hook_step(child_stop_cancelled),
        _hook_step(child_session_end),
    ]

    observed = [state for _, state in _replay(target, fixture, steps)]

    assert observed == [
        "idle",
        "idle",
        "active turns=R:p4",
        "active turns=R:p4 subagents=C1",
        "active turns=R:p4 subagents=C1",
        "active subagents=C1",
        "idle",
        "idle",
    ]


def test_nested_subagent_ending_never_writes_a_turn_for_its_subagent_parent(temp_host_dir: Path) -> None:
    fixture = _load_fixture("bgsubagent")
    target = _make_target(temp_host_dir)
    child_id = _id_of(fixture, "C1")
    grandchild_id = f"grandchild-{uuid4().hex}"
    grandchild_start = {
        **_payload_of(fixture, "R subagent_start C1"),
        "sessionId": child_id,
        "subagentId": grandchild_id,
    }
    grandchild_end = {**_payload_of(fixture, "C1 session_end shutdown"), "sessionId": grandchild_id}
    steps = [
        _hook_step(_payload_of(fixture, "R session_start new")),
        *_turn_start_steps(fixture, "p1"),
        _hook_step(_payload_of(fixture, "R subagent_start C1")),
        _hook_step(grandchild_start),
        _hook_step(grandchild_end),
    ]

    observed = [state for _, state in _replay(target, fixture, steps)]

    assert observed == [
        "idle",
        "idle",
        "active turns=R:p1",
        "active turns=R:p1 subagents=C1",
        f"active turns=R:p1 subagents=C1,{grandchild_id}",
        "active turns=R:p1 subagents=C1",
    ]


def test_root_session_end_drops_its_running_subagents(temp_host_dir: Path) -> None:
    fixture = _load_fixture("bgsubagent")
    target = _make_target(temp_host_dir)
    steps = [
        *_with_a_sync_run_after_each_marker_change(_steps_through(fixture, "R run-marker -")),
        _hook_step(_payload_of(fixture, "R session_end shutdown")),
    ]

    observed = [state for _, state in _replay(target, fixture, steps)]

    assert observed[-2:] == ["idle subagents=C1(bg) records=task-C1", "idle"]


@pytest.mark.parametrize(
    "fixture_name, last_step, kind, native_type",
    [
        pytest.param("bgshell", "R stop end_turn p1", BackgroundTaskKind.SHELL, "shell", id="background_shell"),
        pytest.param(
            "bgsubagent", "R stop end_turn p1", BackgroundTaskKind.SUBAGENT, "subagent", id="background_subagent"
        ),
        pytest.param(
            "await_cancel",
            "R stop_cancelled p1",
            BackgroundTaskKind.SHELL,
            "bash",
            id="background_shell_of_a_cancelled_turn",
        ),
    ],
)
def test_a_recorded_grok_task_parses_the_way_mngr_reads_it(
    fixture_name: str, last_step: str, kind: BackgroundTaskKind, native_type: str, temp_host_dir: Path
) -> None:
    """The record written here and the reader in imbue.mngr are two halves of one format.

    grok_hook.py cannot import that reader: it runs from the agent's hook directory against the
    standard library alone. Nothing but this test holds the two sides together.
    """
    started_at = datetime.now(timezone.utc)
    fixture = _load_fixture(fixture_name)
    target = _make_target(temp_host_dir)

    _replay(target, fixture, _steps_through(fixture, last_step))

    record_dir = target.state_dir / BACKGROUND_TASK_DIR_NAME
    record_names = _visible_names(record_dir)
    assert len(record_names) == 1, record_names
    records = read_background_task_records_in(record_dir)
    assert [record.name for record in records] == record_names
    assert (records[0].kind, records[0].native_type, records[0].started_at) == (kind, native_type, None)
    assert records[0].last_seen_at is not None
    assert abs(records[0].last_seen_at - started_at) <= _CLOCK_SLACK
    line = (record_dir / record_names[0]).read_text()
    assert [token.partition(":")[0] for token in line.split()] == ["seen", "kind", "native_type"]


def _record_lines_after_a_stop_listing(temp_host_dir: Path, task_types: Sequence[str]) -> list[str]:
    """What follows `seen` in each record a root turn's Stop writes for tasks of ``task_types``, in order."""
    fixture = _load_fixture("bgshell")
    target = _make_target(temp_host_dir)
    stop = {
        **_payload_of(fixture, "R stop end_turn p1"),
        "backgroundTasks": [
            {"id": f"t{index:02d}", "type": task_type, "status": "running"}
            for index, task_type in enumerate(task_types)
        ],
    }
    _replay(target, fixture, _turn_start_steps(fixture, "p1"))

    _run_handler_process(target, [], json.dumps(stop), {})

    record_dir = target.state_dir / "background_tasks"
    assert _visible_names(record_dir) == [f"task-t{index:02d}" for index in range(len(task_types))]
    return [(record_dir / f"task-t{index:02d}").read_text().split(" ", 1)[1] for index in range(len(task_types))]


def test_grok_writes_a_task_type_exactly_as_its_native_type(temp_host_dir: Path) -> None:
    assert _record_lines_after_a_stop_listing(temp_host_dir, HOSTILE_NATIVE_TYPES) == [
        f"kind:OTHER native_type:{quote(native_type, safe='')}\n" for native_type in HOSTILE_NATIVE_TYPES
    ]


def test_grok_records_a_task_whose_type_is_not_valid_unicode(temp_host_dir: Path) -> None:
    assert _record_lines_after_a_stop_listing(temp_host_dir, ["half \ud83d pair"]) == [
        "kind:OTHER native_type:half%20%3F%20pair\n"
    ]


def test_grok_background_task_kinds_are_ones_mngr_publishes() -> None:
    spelled = set(grok_hook.BACKGROUND_TASK_KIND_BY_TASK_TYPE.values()) | {grok_hook.OTHER_BACKGROUND_TASK_KIND}

    assert spelled <= {kind.value for kind in BackgroundTaskKind}
    assert grok_hook.OTHER_BACKGROUND_TASK_KIND == BackgroundTaskKind.OTHER.value


def _terminal_file_step(fixture: _HookFixture, task_label: str, status: str) -> dict[str, Any]:
    """The task's terminal file as grok last wrote it in the capture, with `status` in its front matter."""
    task_id = _id_of(fixture, task_label)
    last_write = [step for step in fixture.steps if step["kind"] == "terminal_file" and step["taskId"] == task_id][-1]
    return {**last_write, "text": _TERMINAL_STATUS_PATTERN.sub(f"status: {status}", last_write["text"], count=1)}


def _without_terminal_files(steps: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return [dict(step) for step in steps if step["kind"] != "terminal_file"]


@pytest.mark.parametrize("status", ["succeeded", "failed", "aborted"])
def test_a_task_complete_drops_the_record_of_a_command_its_terminal_file_reports_ended_and_appends_an_activity_event(
    status: str, temp_host_dir: Path
) -> None:
    fixture = _load_fixture("await_cancel")
    target = _make_target(temp_host_dir)
    steps = [*_steps_through(fixture, "R stop_cancelled p1"), _terminal_file_step(fixture, "T1", status)]
    states_before = [state for _, state in _replay(target, fixture, steps)]
    activity_event_count_before = len(_activity_events(target))

    observed = _replay(target, fixture, [_hook_step(_payload_of(fixture, "R notification task_complete"))])

    assert (states_before[-2:], [state for _, state in observed]) == (
        ["idle records=task-T1", "idle records=task-T1"],
        ["idle"],
    )
    assert _hook_log_outcomes(target)[-1] == "background_tasks-ended=1"
    assert len(_activity_events(target)) == activity_event_count_before + 1


def _with_the_terminal_file_still_running(fixture: _HookFixture, steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [*steps, _terminal_file_step(fixture, "T1", "running")]


def _with_no_terminal_file(fixture: _HookFixture, steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return _without_terminal_files(steps)


def _with_a_terminal_file_without_front_matter(
    fixture: _HookFixture, steps: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    return [*steps, {**_terminal_file_step(fixture, "T1", "succeeded"), "text": "status: succeeded\n"}]


def _with_a_second_terminal_file_still_running(
    fixture: _HookFixture, steps: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    running = _terminal_file_step(fixture, "T1", "running")
    in_another_project = {**running, "path": running["path"].replace("/projects/", "/projects/other-", 1)}
    return [*steps, _terminal_file_step(fixture, "T1", "succeeded"), in_another_project]


@pytest.mark.parametrize(
    "add_terminal_files",
    [
        pytest.param(_with_the_terminal_file_still_running, id="still_running"),
        pytest.param(_with_no_terminal_file, id="no_terminal_file"),
        pytest.param(_with_a_terminal_file_without_front_matter, id="no_front_matter"),
        pytest.param(_with_a_second_terminal_file_still_running, id="a_second_terminal_file_still_running"),
    ],
)
def test_a_task_complete_keeps_the_record_of_a_command_no_terminal_file_reports_ended_and_appends_no_activity_event(
    add_terminal_files: Callable[[_HookFixture, list[dict[str, Any]]], list[dict[str, Any]]], temp_host_dir: Path
) -> None:
    fixture = _load_fixture("await_cancel")
    target = _make_target(temp_host_dir)
    _replay(target, fixture, add_terminal_files(fixture, _steps_through(fixture, "R stop_cancelled p1")))
    activity_event_count_before = len(_activity_events(target))

    observed = _replay(target, fixture, [_hook_step(_payload_of(fixture, "R notification task_complete"))])

    assert [state for _, state in observed] == ["idle records=task-T1"]
    assert _hook_log_outcomes(target)[-1] == "background_tasks-ended=0"
    assert len(_activity_events(target)) == activity_event_count_before


def test_a_background_command_a_subagent_s_call_starts_is_not_recorded(temp_host_dir: Path) -> None:
    fixture = _load_fixture("await_cancel")
    target = _make_target(temp_host_dir)
    child_id = f"child-{uuid4().hex}"
    steps = [
        *_turn_start_steps(fixture, "p1"),
        _hook_step(_as_subagent_payload(_payload_of(fixture, "R post_tool_use run_terminal_command"), child_id)),
    ]

    observed = [state for _, state in _replay(target, fixture, steps)]

    assert observed[-1] == "active turns=R:p1"


def test_repeated_subagent_start_and_stop_listing_keep_one_background_subagent(temp_host_dir: Path) -> None:
    fixture = _load_fixture("bgsubagent")
    target = _make_target(temp_host_dir)
    stop_listing_child = _payload_of(fixture, "R stop end_turn p1")
    steps = [
        *_turn_start_steps(fixture, "p1"),
        _hook_step(_payload_of(fixture, "R subagent_start C1")),
        _hook_step(_payload_of(fixture, "R subagent_start C1")),
        _hook_step(stop_listing_child),
        _hook_step({**stop_listing_child, "stopHookActive": True, "stop_hook_active": True}),
    ]

    observed = [state for _, state in _replay(target, fixture, steps)]

    assert observed[1:] == [
        "active turns=R:p1",
        "active turns=R:p1 subagents=C1",
        "active turns=R:p1 subagents=C1",
        "active turns=R:p1 subagents=C1(bg) records=task-C1",
        "active turns=R:p1 subagents=C1(bg) records=task-C1",
    ]
    assert _hook_log_outcomes(target)[1:] == [
        "subagent:start",
        "subagent:known",
        "stop subagents-pruned=0 subagents-marked-background=1 background_tasks=1 turn_end:COMPLETED",
        "stop subagents-pruned=0 subagents-marked-background=0 background_tasks=1 turn_end:COMPLETED",
    ]


def _steps_leaving_two_background_subagents_running(
    fixture: _HookFixture, second_child_id: str
) -> list[dict[str, Any]]:
    """The bgsubagent capture's root turn, with a second background subagent beside C1, up to that turn's end."""
    stop_listing_child = _payload_of(fixture, "R stop end_turn p1")
    stop_listing_both_children = {
        **stop_listing_child,
        "backgroundTasks": [
            *stop_listing_child["backgroundTasks"],
            {**stop_listing_child["backgroundTasks"][0], "id": second_child_id},
        ],
    }
    return [
        _hook_step(_payload_of(fixture, "R session_start new")),
        *_turn_start_steps(fixture, "p1"),
        _hook_step(_payload_of(fixture, "R subagent_start C1")),
        _hook_step({**_payload_of(fixture, "R subagent_start C1"), "subagentId": second_child_id}),
        _hook_step(stop_listing_both_children),
        *_turn_end_steps(fixture),
    ]


def test_background_subagents_ending_keep_their_records_until_their_parent_s_next_turn_ends(
    temp_host_dir: Path,
) -> None:
    fixture = _load_fixture("bgsubagent")
    target = _make_target(temp_host_dir)
    root_id = _id_of(fixture, "R")
    second_child_id = f"second-child-{uuid4().hex}"
    steps = [
        *_steps_leaving_two_background_subagents_running(fixture, second_child_id),
        _hook_step(_payload_of(fixture, "C1 session_end shutdown")),
        _run_marker_step(root_id, _id_of(fixture, "wake-C1")),
        _hook_step({**_payload_of(fixture, "C1 session_end shutdown"), "sessionId": second_child_id}),
        _hook_step(_payload_of(fixture, "R stop end_turn wake-C1")),
        *_turn_end_steps(fixture),
    ]

    observed = [state for _, state in _replay(target, fixture, steps)]

    both_ended_during_the_wake_turn = (
        f"active turns=R:wake-C1 subagents=C1(ended),{second_child_id}(ended) records=task-C1,task-{second_child_id}"
    )
    assert observed[-7:] == [
        f"idle subagents=C1(bg),{second_child_id}(bg) records=task-C1,task-{second_child_id}",
        f"idle subagents=C1(ended),{second_child_id}(bg) records=task-C1,task-{second_child_id}",
        f"idle subagents=C1(ended),{second_child_id}(bg) records=task-C1,task-{second_child_id}",
        both_ended_during_the_wake_turn,
        both_ended_during_the_wake_turn,
        both_ended_during_the_wake_turn,
        "idle",
    ]
    assert _hook_log_outcomes(target)[-4:] == [
        "subagent:awaits-parent-run",
        f"turn-started={_id_of(fixture, 'wake-C1')} active:on subagent:awaits-parent-run",
        "stop subagents-pruned=0 subagents-marked-background=0 background_tasks=0 turn_end:COMPLETED",
        f"turn-ended={_id_of(fixture, 'wake-C1')} ended-subagents-removed=2 active:off",
    ]


def _read_lifecycle_state(target: _HookTarget) -> AgentLifecycleState:
    """The state mngr reads from the agent's files while grok runs and no dialog holds it."""
    if (target.state_dir / "active").exists():
        return AgentLifecycleState.RUNNING
    is_task_recorded = len(read_background_task_records_in(target.state_dir / BACKGROUND_TASK_DIR_NAME)) > 0
    return AgentLifecycleState.RUNNING_BACKGROUND if is_task_recorded else AgentLifecycleState.WAITING


def _with_the_wake_marker_ahead_of_the_subagent_s_end(steps: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The bgsubagent capture's steps with the wake run's marker written before the subagent's SessionEnd hook."""
    reordered_steps = [dict(step) for step in steps]
    session_end_index = next(
        index
        for index, step in enumerate(reordered_steps)
        if step["kind"] == "hook"
        and (step["payload"]["hookEventName"], "subagentType" in step["payload"]) == ("session_end", True)
    )
    wake_marker_step = reordered_steps.pop(session_end_index + 1)
    assert wake_marker_step["kind"] == "run_marker" and wake_marker_step["promptId"] is not None
    reordered_steps.insert(session_end_index, wake_marker_step)
    return reordered_steps


@pytest.mark.parametrize(
    "is_wake_marker_written_first",
    [pytest.param(True, id="marker_first"), pytest.param(False, id="session_end_first")],
)
@pytest.mark.parametrize(
    "is_wake_marker_read_by_the_streamer",
    [pytest.param(True, id="streamer_reads_the_marker"), pytest.param(False, id="next_hook_reads_the_marker")],
)
def test_an_agent_reads_running_background_from_its_subagent_s_turn_to_the_wake_run_in_either_order_of_grok_s_hooks(
    is_wake_marker_written_first: bool, is_wake_marker_read_by_the_streamer: bool, temp_host_dir: Path
) -> None:
    fixture = _load_fixture("bgsubagent")
    target = _make_target(temp_host_dir)
    captured_steps = (
        _with_the_wake_marker_ahead_of_the_subagent_s_end(fixture.steps)
        if is_wake_marker_written_first
        else [dict(step) for step in fixture.steps]
    )
    spawning_turn_step_count = len(_steps_through(fixture, "R run-marker -"))
    steps = [
        *_with_a_sync_run_after_each_marker_change(captured_steps[:spawning_turn_step_count]),
        *(
            _with_a_sync_run_after_each_marker_change(captured_steps[spawning_turn_step_count:])
            if is_wake_marker_read_by_the_streamer
            else captured_steps[spawning_turn_step_count:]
        ),
    ]

    states: list[AgentLifecycleState] = []
    for step in steps:
        _run_step(target, step)
        state = _read_lifecycle_state(target)
        if not states or states[-1] != state:
            states.append(state)

    assert states == [
        AgentLifecycleState.WAITING,
        AgentLifecycleState.RUNNING,
        AgentLifecycleState.RUNNING_BACKGROUND,
        AgentLifecycleState.RUNNING,
        AgentLifecycleState.WAITING,
    ]
    assert _describe_marker_state(target, fixture) == "idle"


def _steps_through_a_background_subagent_s_own_end(fixture: _HookFixture) -> list[dict[str, Any]]:
    """The bgsubagent capture through the subagent's SessionEnd, the streamer's sync after each marker change."""
    return _with_a_sync_run_after_each_marker_change(_steps_through(fixture, "C1 session_end shutdown"))


def _wake_run_report_steps(fixture: _HookFixture, case: str) -> list[dict[str, Any]]:
    """The hooks and marker changes of a wake run that ends as ``case`` names, for the bgsubagent capture."""
    root_id = _id_of(fixture, "R")
    wake_stop = _payload_of(fixture, "R stop end_turn wake-C1")
    wake_marker_step = _run_marker_step(root_id, wake_stop["promptId"])
    wake_marker_steps = [wake_marker_step, _sync_run_step(root_id)]
    if case == "a_stop_of_a_run_mngr_never_recorded":
        return [_hook_step(wake_stop)]
    elif case == "a_stop_cancelled_of_a_run_mngr_never_recorded":
        return [_hook_step(_stop_cancelled_of(wake_stop))]
    elif case == "a_stop_failure_of_a_run_mngr_never_recorded":
        return [_hook_step(_stop_failure_of(wake_stop))]
    elif case == "a_stop_cancelled_of_a_recorded_run":
        return [*wake_marker_steps, _run_marker_step(root_id, None), _hook_step(_stop_cancelled_of(wake_stop))]
    elif case == "a_stop_failure_of_a_recorded_run":
        return [*wake_marker_steps, _run_marker_step(root_id, None), _hook_step(_stop_failure_of(wake_stop))]
    elif case == "a_stop_cancelled_that_records_the_run":
        return [wake_marker_step, _hook_step(_stop_cancelled_of(wake_stop)), *_turn_end_steps(fixture)]
    elif case == "a_stop_failure_that_records_the_run":
        return [wake_marker_step, _hook_step(_stop_failure_of(wake_stop)), *_turn_end_steps(fixture)]
    elif case == "a_recorded_run_cut_with_no_hook":
        return [*wake_marker_steps, *_turn_end_steps(fixture)]
    elif case == "the_parent_session_ending":
        return [_hook_step(_payload_of(fixture, "R session_end shutdown"))]
    elif case == "another_root_session_ending":
        other_root_id = f"other-root-{uuid4().hex}"
        return [_hook_step({**_payload_of(fixture, "R session_end shutdown"), "sessionId": other_root_id})]
    elif case == "a_root_session_starting":
        return [_hook_step(_payload_of(fixture, "R session_start new"))]
    else:
        raise AssertionError(f"unknown case {case!r}")


@pytest.mark.parametrize(
    ("case", "expected_activity_event_count"),
    [
        pytest.param("a_stop_of_a_run_mngr_never_recorded", 1, id="stop_of_an_unrecorded_run"),
        pytest.param("a_stop_cancelled_of_a_run_mngr_never_recorded", 1, id="stop_cancelled_of_an_unrecorded_run"),
        pytest.param("a_stop_failure_of_a_run_mngr_never_recorded", 1, id="stop_failure_of_an_unrecorded_run"),
        pytest.param("a_stop_cancelled_of_a_recorded_run", 2, id="stop_cancelled_of_a_recorded_run"),
        pytest.param("a_stop_failure_of_a_recorded_run", 2, id="stop_failure_of_a_recorded_run"),
        pytest.param("a_stop_cancelled_that_records_the_run", 2, id="stop_cancelled_that_records_the_run"),
        pytest.param("a_stop_failure_that_records_the_run", 2, id="stop_failure_that_records_the_run"),
        pytest.param("a_recorded_run_cut_with_no_hook", 2, id="recorded_run_cut_with_no_hook"),
        pytest.param("the_parent_session_ending", 0, id="parent_session_end"),
        pytest.param("another_root_session_ending", 0, id="another_root_session_end"),
        pytest.param("a_root_session_starting", 0, id="root_session_start"),
    ],
)
def test_an_ended_background_subagent_s_record_goes_with_each_report_that_ends_the_wait_for_its_parent_s_run(
    case: str, expected_activity_event_count: int, temp_host_dir: Path
) -> None:
    fixture = _load_fixture("bgsubagent")
    target = _make_target(temp_host_dir)
    steps_before = _steps_through_a_background_subagent_s_own_end(fixture)
    states_before = [state for _, state in _replay(target, fixture, steps_before)]
    activity_event_count_before = len(_activity_events(target))

    observed = [state for _, state in _replay(target, fixture, _wake_run_report_steps(fixture, case))]

    assert states_before[-1] == "idle subagents=C1(ended) records=task-C1"
    assert all("subagents=C1(ended) records=task-C1" in state for state in observed[:-1]), observed
    assert observed[-1] == "idle"
    assert _visible_names(target.state_dir / BACKGROUND_TASK_DIR_NAME) == []
    assert _visible_names(_plugin_dir(target) / "subagents") == []
    assert len(_activity_events(target)) == activity_event_count_before + expected_activity_event_count


def test_a_stop_that_still_lists_an_ended_subagent_leaves_its_record_to_go_when_the_turn_ends(
    temp_host_dir: Path,
) -> None:
    fixture = _load_fixture("bgsubagent")
    target = _make_target(temp_host_dir)
    root_id = _id_of(fixture, "R")
    wake_stop_listing_the_child = {
        **_payload_of(fixture, "R stop end_turn wake-C1"),
        "backgroundTasks": _payload_of(fixture, "R stop end_turn p1")["backgroundTasks"],
    }
    steps = [
        *_steps_through_a_background_subagent_s_own_end(fixture),
        _run_marker_step(root_id, wake_stop_listing_the_child["promptId"]),
        _hook_step(wake_stop_listing_the_child),
        *_turn_end_steps(fixture),
    ]

    observed = [state for _, state in _replay(target, fixture, steps)]

    assert observed[-4:] == [
        "idle subagents=C1(ended) records=task-C1",
        "active turns=R:wake-C1 subagents=C1(ended) records=task-C1",
        "active turns=R:wake-C1 subagents=C1(ended) records=task-C1",
        "idle",
    ]


def test_a_background_subagent_a_ctrl_c_stops_goes_with_its_own_stop_cancelled(temp_host_dir: Path) -> None:
    fixture = _load_fixture("bgsubagent_busy_root")
    target = _make_target(temp_host_dir)
    root_id = _id_of(fixture, "R")
    child_session_end = _payload_of(fixture, "C1 session_end shutdown")
    child_stop_cancelled = {
        **child_session_end,
        "hookEventName": "stop_cancelled",
        "hook_event_name": "StopCancelled",
        "promptId": _id_of(fixture, "C1.p1"),
        "reason": "unknown",
    }
    steps = [
        *_with_a_sync_run_after_each_marker_change(_steps_through(fixture, "R run-marker p2")),
        _run_marker_step(root_id, None),
        _hook_step(child_stop_cancelled),
        _hook_step(_stop_cancelled_of(_payload_of(fixture, "R stop end_turn p2"))),
        _hook_step(child_session_end),
    ]

    observed = [state for _, state in _replay(target, fixture, steps)]

    assert observed[-5:] == [
        "active turns=R:p2 subagents=C1(bg) records=task-C1",
        "active turns=R:p2 subagents=C1(bg) records=task-C1",
        "idle",
        "idle",
        "idle",
    ]
    assert _hook_log_outcomes(target)[-3:] == [
        f"turn-ended={_id_of(fixture, 'p2')} active:off subagent:end",
        "root-session turn_end:INTERRUPTED",
        "ignored:unknown-subagent",
    ]


@pytest.mark.parametrize(
    ("is_parent_report_first", "expected_states"),
    [
        pytest.param(True, ["idle subagents=C1(bg) records=task-C1", "idle"], id="parent_stop_cancelled_first"),
        pytest.param(False, ["idle subagents=C1(ended) records=task-C1", "idle"], id="subagent_session_end_first"),
    ],
)
def test_a_background_subagent_stopped_by_a_ctrl_c_in_its_spawning_turn_s_stop_hook_leaves_the_agent_idle(
    is_parent_report_first: bool, expected_states: Sequence[str], temp_host_dir: Path
) -> None:
    fixture = _load_fixture("bgsubagent")
    target = _make_target(temp_host_dir)
    parent_stop_cancelled = _hook_step(_stop_cancelled_of(_payload_of(fixture, "R stop end_turn p1")))
    child_session_end = _hook_step(_payload_of(fixture, "C1 session_end shutdown"))
    cancel_steps = [parent_stop_cancelled, child_session_end]
    steps = [
        *_with_a_sync_run_after_each_marker_change(_steps_through(fixture, "R stop end_turn p1")),
        _run_marker_step(_id_of(fixture, "R"), None),
        *(cancel_steps if is_parent_report_first else reversed(cancel_steps)),
    ]
    activity_event_count_before = len(_activity_events(target))

    observed = [state for _, state in _replay(target, fixture, steps)]

    assert observed[-2:] == list(expected_states)
    assert _turn_end_word(target) == "INTERRUPTED/user_interrupt"
    # The turn's start, its end, and the record's removal, which flips nothing.
    assert len(_activity_events(target)) == activity_event_count_before + 3


def _hookless_run_steps(fixture: _HookFixture, prompt_id: str) -> list[dict[str, Any]]:
    """A run of the root session that grok reports with no hook, such as a `/compact`, seen by the streamer."""
    root_id = _id_of(fixture, "R")
    return [_run_marker_step(root_id, prompt_id), _sync_run_step(root_id), *_turn_end_steps(fixture)]


@pytest.mark.parametrize("is_parent_run_failed", [pytest.param(False, id="hookless"), pytest.param(True, id="failed")])
def test_a_background_subagent_that_ends_after_a_parent_run_with_no_completed_stop_goes_at_once(
    is_parent_run_failed: bool, temp_host_dir: Path
) -> None:
    fixture = _load_fixture("bgsubagent")
    target = _make_target(temp_host_dir)
    later_prompt_id = f"later-run-{uuid4().hex}"
    later_run_failure = _stop_failure_of({**_payload_of(fixture, "R stop end_turn p1"), "promptId": later_prompt_id})
    steps = [
        *_with_a_sync_run_after_each_marker_change(_steps_through(fixture, "R run-marker -")),
        *_hookless_run_steps(fixture, later_prompt_id),
        *([_hook_step(later_run_failure)] if is_parent_run_failed else []),
        _hook_step(_payload_of(fixture, "C1 session_end shutdown")),
    ]

    observed = [state for _, state in _replay(target, fixture, steps)]

    assert observed[-2:] == ["idle subagents=C1(bg) records=task-C1", "idle"]
    assert _turn_end_word(target) == ("FAILED/unknown" if is_parent_run_failed else "-")
    assert _hook_log_outcomes(target)[-1] == "subagent:end"


def test_a_background_subagent_whose_record_a_session_start_dropped_goes_at_its_end(temp_host_dir: Path) -> None:
    fixture = _load_fixture("bgsubagent")
    target = _make_target(temp_host_dir)
    steps = [
        *_with_a_sync_run_after_each_marker_change(_steps_through(fixture, "R run-marker -")),
        _hook_step(_payload_of(fixture, "R session_start new")),
        _hook_step(_payload_of(fixture, "C1 session_end shutdown")),
    ]

    observed = [state for _, state in _replay(target, fixture, steps)]

    assert observed[-3:] == ["idle subagents=C1(bg) records=task-C1", "idle subagents=C1(bg)", "idle"]


def test_a_subagent_start_for_an_ended_subagent_records_it_running_again(temp_host_dir: Path) -> None:
    fixture = _load_fixture("bgsubagent")
    target = _make_target(temp_host_dir)
    root_id = _id_of(fixture, "R")
    steps = [
        *_steps_through_a_background_subagent_s_own_end(fixture),
        _run_marker_step(root_id, _id_of(fixture, "wake-C1")),
        _hook_step(_payload_of(fixture, "R subagent_start C1")),
    ]

    observed = [state for _, state in _replay(target, fixture, steps)]

    assert observed[-3:] == [
        "idle subagents=C1(ended) records=task-C1",
        "idle subagents=C1(ended) records=task-C1",
        "active turns=R:wake-C1 subagents=C1",
    ]
    assert _hook_log_outcomes(target)[-1].split(" ")[-1] == "subagent:start"


def test_stop_snapshot_leaves_the_subagents_of_other_sessions_alone(temp_host_dir: Path) -> None:
    fixture = _load_fixture("bgsubagent")
    target = _make_target(temp_host_dir)
    other_root_id = f"other-root-{uuid4().hex}"
    other_root_child_start = {
        **_payload_of(fixture, "R subagent_start C1"),
        "sessionId": other_root_id,
        "session_id": other_root_id,
    }
    steps = [
        *_turn_start_steps(fixture, "p1"),
        _hook_step(other_root_child_start),
        _hook_step({**_payload_of(fixture, "R stop end_turn p1"), "backgroundTasks": []}),
    ]

    observed = [state for _, state in _replay(target, fixture, steps)]

    assert observed[-1] == "active turns=R:p1 subagents=C1"
    assert _file_lines(_plugin_dir(target) / "subagents" / _id_of(fixture, "C1")) == [other_root_id]


# Hook-only rules and invocation modes.


def _notification_of_type(fixture: _HookFixture, notification_type: str) -> dict[str, Any]:
    """grok's notification of that type for the fixture's root session, built from a captured `idle_prompt`."""
    root_id = _id_of(fixture, "R")
    return {
        **_payload_of(_load_fixture("plain"), "R notification idle_prompt"),
        **dict.fromkeys(_SESSION_ID_KEYS, root_id),
        "notificationType": notification_type,
        "notification_type": notification_type,
    }


def test_permission_dialogs_set_permissions_waiting_until_the_tool_resolves(temp_host_dir: Path) -> None:
    fixture = _load_fixture("bgsubagent")
    target = _make_target(temp_host_dir)
    post_tool_use = _payload_of(fixture, "R post_tool_use spawn_subagent")
    permission_denied = {**post_tool_use, "hookEventName": "permission_denied", "hook_event_name": "PermissionDenied"}
    steps = [
        *_turn_start_steps(fixture, "p1"),
        _hook_step(_notification_of_type(fixture, "permission_prompt")),
        _hook_step(post_tool_use),
        _hook_step(_notification_of_type(fixture, "elicitation_dialog")),
        _hook_step(permission_denied),
        _hook_step(_notification_of_type(fixture, "permission_prompt")),
        _hook_step(_payload_of(fixture, "R subagent_start C1")),
        *_turn_end_steps(fixture),
        _hook_step(_payload_of(fixture, "R session_end shutdown")),
    ]

    observed = [state for _, state in _replay(target, fixture, steps)]

    assert observed[1:] == [
        "active turns=R:p1",
        "active turns=R:p1 permissions-waiting",
        "active turns=R:p1",
        "active turns=R:p1 permissions-waiting",
        "active turns=R:p1",
        "active turns=R:p1 permissions-waiting",
        "active turns=R:p1 subagents=C1 permissions-waiting",
        "active turns=R:p1 subagents=C1 permissions-waiting",
        "active subagents=C1",
        "idle",
    ]


def test_a_permission_dialog_is_cleared_only_by_its_own_session(temp_host_dir: Path) -> None:
    fixture = _load_fixture("bgsubagent")
    target = _make_target(temp_host_dir)
    root_post_tool_use = _payload_of(fixture, "R post_tool_use spawn_subagent")
    child_id = _id_of(fixture, "C1")
    child_post_tool_use = _as_subagent_payload(root_post_tool_use, child_id)
    for step in (
        *_turn_start_steps(fixture, "p1"),
        _hook_step(_payload_of(fixture, "R subagent_start C1")),
        _hook_step(_notification_of_type(fixture, "permission_prompt")),
    ):
        _run_step(target, step)
    waiting_path = target.state_dir / "permissions_waiting"

    _run_step(target, _hook_step(child_post_tool_use))
    lines_after_child_activity = waiting_path.read_text().splitlines()
    _run_step(target, _hook_step(root_post_tool_use))

    assert lines_after_child_activity == [_id_of(fixture, "R")]
    assert not waiting_path.exists()
    assert _hook_log_outcomes(target)[-2:] == ["permissions:kept-other-session", "permissions:cleared"]


def test_a_permission_dialog_of_each_session_is_cleared_by_that_session(temp_host_dir: Path) -> None:
    fixture = _load_fixture("bgsubagent")
    target = _make_target(temp_host_dir)
    child_id = _id_of(fixture, "C1")
    root_notification = _notification_of_type(fixture, "permission_prompt")
    child_notification = _as_subagent_payload(root_notification, child_id)
    child_post_tool_use = _as_subagent_payload(_payload_of(fixture, "R post_tool_use spawn_subagent"), child_id)
    for step in (
        *_turn_start_steps(fixture, "p1"),
        _hook_step(root_notification),
        _hook_step(child_notification),
        _hook_step(child_notification),
    ):
        _run_step(target, step)
    waiting_path = target.state_dir / "permissions_waiting"
    lines_with_both_open = waiting_path.read_text().splitlines()

    _run_step(target, _hook_step(child_post_tool_use))

    assert lines_with_both_open == [_id_of(fixture, "R"), child_id]
    assert waiting_path.read_text().splitlines() == [_id_of(fixture, "R")]


@pytest.mark.parametrize(
    ("ending_event_name", "ending_event_pascal_case_name", "expected_ended_subagent_words"),
    [
        pytest.param("session_end", "SessionEnd", ("C1(ended),", "task-C1,"), id="session_end"),
        pytest.param("stop_cancelled", "StopCancelled", ("", ""), id="stop_cancelled"),
        pytest.param("stop_failure", "StopFailure", ("", ""), id="stop_failure"),
    ],
)
def test_a_subagent_ending_clears_its_own_permission_dialog_while_other_work_runs(
    ending_event_name: str,
    ending_event_pascal_case_name: str,
    expected_ended_subagent_words: tuple[str, str],
    temp_host_dir: Path,
) -> None:
    fixture = _load_fixture("bgsubagent")
    target = _make_target(temp_host_dir)
    child_id = _id_of(fixture, "C1")
    second_child_id = f"second-child-{uuid4().hex}"
    child_notification = _as_subagent_payload(_notification_of_type(fixture, "permission_prompt"), child_id)
    child_ending = {
        **_payload_of(fixture, "C1 session_end shutdown"),
        "hookEventName": ending_event_name,
        "hook_event_name": ending_event_pascal_case_name,
    }
    steps = [
        *_steps_leaving_two_background_subagents_running(fixture, second_child_id),
        _hook_step(child_notification),
        _hook_step(child_ending),
    ]

    observed = [state for _, state in _replay(target, fixture, steps)]

    ended_subagent_word, ended_record_word = expected_ended_subagent_words
    assert observed[-2:] == [
        f"idle subagents=C1(bg),{second_child_id}(bg) records=task-C1,task-{second_child_id} permissions-waiting",
        f"idle subagents={ended_subagent_word}{second_child_id}(bg) records={ended_record_word}task-{second_child_id}",
    ]


@pytest.mark.parametrize(
    ("is_cleared_by_the_turn_end", "expected_state"),
    [
        pytest.param(
            False, "active turns=R:p2 subagents=C1(bg) records=task-C1 permissions-waiting", id="next_root_turn"
        ),
        pytest.param(True, "idle subagents=C1(bg) records=task-C1 permissions-waiting", id="root_turn_end"),
    ],
)
def test_a_root_turn_starting_or_ending_clears_only_the_root_permission_dialog(
    is_cleared_by_the_turn_end: bool, expected_state: str, temp_host_dir: Path
) -> None:
    fixture = _load_fixture("bgsubagent_busy_root")
    target = _make_target(temp_host_dir)
    root_id = _id_of(fixture, "R")
    child_id = _id_of(fixture, "C1")
    root_notification = {
        "hookEventName": "notification",
        "sessionId": root_id,
        "notificationType": "permission_prompt",
    }
    child_notification = _as_subagent_payload(root_notification, child_id)
    clearing_steps = _turn_end_steps(fixture) if is_cleared_by_the_turn_end else _turn_start_steps(fixture, "p2")
    for step in (
        *_turn_start_steps(fixture, "p1"),
        _hook_step(_payload_of(fixture, "R subagent_start C1")),
        _hook_step(root_notification),
        _hook_step(child_notification),
        _hook_step(_payload_of(fixture, "R stop end_turn p1")),
        *clearing_steps,
    ):
        _run_step(target, step)

    assert (target.state_dir / "permissions_waiting").read_text().splitlines() == [child_id]
    assert _describe_marker_state(target, fixture) == expected_state


def test_stray_permissions_waiting_without_work_is_cleared_by_the_next_recompute(temp_host_dir: Path) -> None:
    fixture = _load_fixture("plain")
    target = _make_target(temp_host_dir)
    steps = [
        _hook_step(_notification_of_type(fixture, "permission_prompt")),
        _hook_step(_payload_of(fixture, "R stop end_turn p1")),
    ]

    observed = [state for _, state in _replay(target, fixture, steps)]

    assert observed == ["idle permissions-waiting", "idle"]


def test_a_permission_dialog_without_a_session_id_is_cleared_by_any_session(temp_host_dir: Path) -> None:
    fixture = _load_fixture("bgsubagent")
    target = _make_target(temp_host_dir)
    waiting_path = target.state_dir / "permissions_waiting"
    for step in _turn_start_steps(fixture, "p1"):
        _run_step(target, step)
    _run_step(target, _hook_step(_without_keys(_notification_of_type(fixture, "permission_prompt"), _SESSION_ID_KEYS)))
    marker_text_with_the_dialog_open = waiting_path.read_text()

    _run_step(target, _hook_step(_payload_of(fixture, "R post_tool_use spawn_subagent")))

    assert marker_text_with_the_dialog_open == ""
    assert not waiting_path.exists()
    assert _hook_log_outcomes(target)[-1] == "permissions:cleared"


@pytest.mark.parametrize(
    ("resolving_event_name", "resolving_event_pascal_case_name"),
    [
        pytest.param("post_tool_use", "PostToolUse", id="post_tool_use"),
        pytest.param("permission_denied", "PermissionDenied", id="permission_denied"),
    ],
)
def test_a_resolved_tool_without_a_session_id_clears_every_session_s_permission_dialog(
    resolving_event_name: str, resolving_event_pascal_case_name: str, temp_host_dir: Path
) -> None:
    fixture = _load_fixture("bgsubagent")
    target = _make_target(temp_host_dir)
    root_notification = _notification_of_type(fixture, "permission_prompt")
    child_id = _id_of(fixture, "C1")
    resolving_event = {
        **_without_keys(_payload_of(fixture, "R post_tool_use spawn_subagent"), _SESSION_ID_KEYS),
        "hookEventName": resolving_event_name,
        "hook_event_name": resolving_event_pascal_case_name,
    }
    waiting_path = target.state_dir / "permissions_waiting"
    for step in (
        *_turn_start_steps(fixture, "p1"),
        _hook_step(_payload_of(fixture, "R subagent_start C1")),
        _hook_step(root_notification),
        _hook_step(_as_subagent_payload(root_notification, child_id)),
    ):
        _run_step(target, step)
    lines_with_both_open = waiting_path.read_text().splitlines()

    _run_step(target, _hook_step(resolving_event))

    assert lines_with_both_open == [_id_of(fixture, "R"), child_id]
    assert not waiting_path.exists()
    assert _hook_log_outcomes(target)[-1] == "permissions:cleared"


def test_a_timer_running_before_the_handler_is_still_running_after_it(temp_host_dir: Path) -> None:
    fixture = _load_fixture("plain")
    target = _make_target(temp_host_dir)
    marker_step, user_prompt_step = _turn_start_steps(fixture, "p1")
    _run_step(target, marker_step)
    alarm_handler_before = signal.getsignal(signal.SIGALRM)
    previous_delay, previous_interval = signal.setitimer(signal.ITIMER_REAL, 30.0)
    started_at = time.monotonic()
    try:
        _run_step(target, user_prompt_step)

        remaining_delay, _ = signal.getitimer(signal.ITIMER_REAL)
        alarm_handler_after = signal.getsignal(signal.SIGALRM)
    finally:
        elapsed_seconds = time.monotonic() - started_at
        restored_delay = max(previous_delay - elapsed_seconds, 0.001) if previous_delay > 0 else 0.0
        signal.setitimer(signal.ITIMER_REAL, restored_delay, previous_interval)
    assert 25.0 < remaining_delay <= 30.0
    assert alarm_handler_after is alarm_handler_before
    assert _describe_marker_state(target, fixture) == "active turns=R:p1"


def test_submissions_log_and_turn_file_carry_the_prompt_s_tail(temp_host_dir: Path) -> None:
    fixture = _load_fixture("bgshell")
    target = _make_target(temp_host_dir)
    user_prompt = _payload_of(fixture, "R user_prompt_submit p1")

    _replay(target, fixture, _turn_start_steps(fixture, "p1"))

    user_tail = build_normalized_message_probe(user_prompt["prompt"])
    assert user_tail == "bgtestrunsomethinginthebackground"
    assert _file_lines(_plugin_dir(target) / "turns" / user_prompt["sessionId"]) == [
        user_prompt["promptId"],
        user_tail,
    ]
    assert _file_lines(_plugin_dir(target) / "submissions.log") == [f"{user_prompt['promptId']} {user_tail}"]


def test_no_prompt_tail_equals_the_auto_wake_marker() -> None:
    assert re.fullmatch(r"[a-z0-9]*", grok_hook.AUTO_WAKE_TAIL_MARKER) is None


@pytest.mark.parametrize(
    "prompt",
    [
        "",
        "!!!",
        "Hello, World!",
        "  multi\nline\ttext with   spaces  ",
        "ÉCOLE café naïve",
        "temperature 300 K and İstanbul",
        "[Pasted: 4 lines]",
        "emoji \U0001f680 rocket",
        "0123456789" * 10,
        "x" * 100 + " The Tail End",
    ],
)
def test_prompt_tail_normalization_matches_mngr_message_probe(prompt: str) -> None:
    assert grok_hook.normalized_prompt_tail(prompt) == build_normalized_message_probe(prompt)


def test_prompt_tail_length_matches_mngr_probe_length() -> None:
    assert grok_hook.NORMALIZED_PROBE_MAX_LENGTH == NORMALIZED_PROBE_MAX_LENGTH


def test_active_flips_emit_activity_events_and_idle_since(temp_host_dir: Path) -> None:
    fixture = _load_fixture("plain")
    target = _make_target(temp_host_dir)

    _replay(target, fixture, _turn_start_steps(fixture, "p1"))
    is_idle_since_present_while_active = (target.state_dir / "idle_since").exists()
    _replay(target, fixture, [*_turn_end_steps(fixture), _sync_run_step(_id_of(fixture, "R"))])

    events = _activity_events(target)
    assert is_idle_since_present_while_active is False
    assert [list(event) for event in events] == [["source", "type", "event_id", "timestamp"]] * 2
    assert {(event["source"], event["type"]) for event in events} == {("mngr/activity", "activity")}
    assert all(re.fullmatch(r"evt-[0-9a-f]{32}", event["event_id"]) for event in events)
    assert events[0]["event_id"] != events[1]["event_id"]
    assert all(_TIMESTAMP_PATTERN.match(event["timestamp"]) for event in events)
    assert _TIMESTAMP_PATTERN.match((target.state_dir / "idle_since").read_text().strip())

    _replay(target, fixture, _turn_start_steps(fixture, "p1"))

    assert not (target.state_dir / "idle_since").exists()
    assert len(_activity_events(target)) == 3


def test_session_start_records_the_resume_target_and_each_root_once(temp_host_dir: Path) -> None:
    fixture = _load_fixture("new_session")
    target = _make_target(temp_host_dir)

    session_id_labels = []
    for step in fixture.steps:
        _run_step(target, step)
        if step["kind"] == "hook" and step["payload"]["hookEventName"] == "session_start":
            session_id_labels.append(_label(_file_lines(_plugin_dir(target) / "session_id")[0], fixture))

    assert session_id_labels == ["R", "R2", "R"]
    assert [_label(line, fixture) for line in _file_lines(_plugin_dir(target) / "roots")] == ["R", "R2"]
    assert (target.state_dir / "grok_session_started").exists()


_NESTED_GROK_ENVIRONMENT: Final = {
    "CURSOR_AGENT": "1",
    "CURSOR_CONVERSATION_ID": "0199aaaa-0000-7000-8000-00000000000a",
    "CURSOR_REQUEST_ID": "0199aaaa-0000-7000-8000-00000000000b",
    "GROK_AGENT": "1",
}


def test_nested_grok_hooks_are_ignored_but_streamer_calls_are_not(temp_host_dir: Path) -> None:
    fixture = _load_fixture("plain")
    target = _make_target(temp_host_dir)
    user_prompt = _payload_of(fixture, "R user_prompt_submit p1")
    root_id = user_prompt["sessionId"]

    _run_handler_process(target, [], json.dumps(user_prompt), _NESTED_GROK_ENVIRONMENT)

    assert sorted(path.name for path in target.state_dir.iterdir()) == []
    _run_step(target, _run_marker_step(root_id, user_prompt["promptId"]))
    _run_handler_process(target, [grok_hook.SYNC_RUN_FLAG, root_id], "", _NESTED_GROK_ENVIRONMENT)
    assert _describe_marker_state(target, fixture) == "active turns=R:p1"


@pytest.mark.parametrize(
    "own_hook_environment",
    [
        pytest.param({"GROK_AGENT": "1"}, id="cursor_agent_unset"),
        pytest.param({"GROK_AGENT": "1", "CURSOR_AGENT": ""}, id="cursor_agent_empty"),
    ],
)
def test_a_hook_run_with_grok_agent_set_and_no_cursor_agent_is_the_agent_s_own(
    own_hook_environment: Mapping[str, str], temp_host_dir: Path
) -> None:
    fixture = _load_fixture("plain")
    target = _make_target(temp_host_dir)
    marker_step, user_prompt_step = _turn_start_steps(fixture, "p1")
    _run_step(target, marker_step)

    _run_handler_process(target, [], json.dumps(user_prompt_step["payload"]), own_hook_environment)

    assert _describe_marker_state(target, fixture) == "active turns=R:p1"
    assert len(_hook_log_lines(target)) == 1


def _run_handler_with_unreadable_stdin(target: _HookTarget, extra_env: Mapping[str, str]) -> None:
    closed_stdin = io.BytesIO(b"")
    closed_stdin.close()
    assert grok_hook.main(["grok_hook.py"], closed_stdin, _handler_environ(target, extra_env), ()) == 0


def test_a_nested_grok_hook_that_fails_leaves_no_log_line(temp_host_dir: Path) -> None:
    own_target = _make_target(temp_host_dir)
    nested_target = _make_target(temp_host_dir)

    _run_handler_with_unreadable_stdin(own_target, {})
    _run_handler_with_unreadable_stdin(nested_target, _NESTED_GROK_ENVIRONMENT)

    own_log_lines = _hook_log_lines(own_target)
    assert len(own_log_lines) == 1
    assert " error:ValueError: " in own_log_lines[0]
    assert sorted(path.name for path in nested_target.state_dir.iterdir()) == []


def test_event_name_falls_back_to_the_pascal_case_alias_and_the_environment(temp_host_dir: Path) -> None:
    fixture = _load_fixture("plain")
    pascal_case_target = _make_target(temp_host_dir)
    environment_target = _make_target(temp_host_dir)
    marker_step, user_prompt_step = _turn_start_steps(fixture, "p1")
    user_prompt = user_prompt_step["payload"]
    pascal_case_only = {name: value for name, value in user_prompt.items() if name != "hookEventName"}
    nameless = {name: value for name, value in pascal_case_only.items() if name != "hook_event_name"}
    _run_step(pascal_case_target, marker_step)
    _run_step(environment_target, marker_step)

    _run_handler(pascal_case_target, [], json.dumps(pascal_case_only), {})
    _run_handler(environment_target, [], json.dumps(nameless), {"GROK_HOOK_EVENT": "user_prompt_submit"})

    assert _hook_log_outcomes(pascal_case_target)[-1].endswith(" prompt:submitted")
    assert _hook_log_outcomes(environment_target)[-1].endswith(" prompt:submitted")


@pytest.mark.parametrize("event_name", ["subagent_stop", "a_future_event"])
def test_events_the_handler_has_no_rule_for_are_logged_no_ops(event_name: str, temp_host_dir: Path) -> None:
    fixture = _load_fixture("plain")
    target = _make_target(temp_host_dir)
    payload = {**_payload_of(fixture, "R user_prompt_submit p1"), "hookEventName": event_name}

    _run_handler(target, [], json.dumps(payload), {})

    assert _describe_marker_state(target, fixture) == "idle"
    assert not _plugin_dir(target).exists()
    assert len(_hook_log_lines(target)) == 1
    assert f"event={event_name} " in _hook_log_lines(target)[0]


def test_unknown_reasons_notification_types_and_session_ids_are_no_ops(temp_host_dir: Path) -> None:
    fixture = _load_fixture("bgsubagent")
    target = _make_target(temp_host_dir)
    unknown_session_id = f"unknown-{uuid4().hex}"
    seed_steps = [
        *_turn_start_steps(fixture, "p1"),
        _hook_step(_payload_of(fixture, "R subagent_start C1")),
    ]
    steps = [
        _hook_step({**_payload_of(fixture, "R stop shutdown"), "reason": "channel_closed"}),
        _hook_step(_notification_of_type(fixture, "agent_error")),
        _hook_step(_notification_of_type(fixture, "idle_prompt")),
        _hook_step({**_payload_of(fixture, "C1 session_end shutdown"), "sessionId": unknown_session_id}),
        _hook_step({**_payload_of(fixture, "R session_end shutdown"), "sessionId": unknown_session_id}),
        _hook_step({**_payload_of(fixture, "C1 subagent_stop C1.p1"), "sessionId": unknown_session_id}),
        _sync_run_step(unknown_session_id),
        _hook_step({**_payload_of(fixture, "R user_prompt_submit p1"), "sessionId": "../escaped"}),
        _hook_step({**_payload_of(fixture, "R subagent_start C1"), "subagentId": "nested/child"}),
    ]
    for step in seed_steps:
        _run_step(target, step)
    plugin_files_before = read_files_under(_plugin_dir(target))

    observed = [state for _, state in _replay(target, fixture, steps)]

    assert observed == ["active turns=R:p1 subagents=C1"] * len(steps)
    assert read_files_under(_plugin_dir(target)) == plugin_files_before
    assert len(_hook_log_lines(target)) == len(seed_steps) - 1 + len(steps)


@pytest.mark.parametrize("reason", ["shutdown", "channel_closed"])
def test_a_stop_that_is_not_end_turn_leaves_the_running_subagents_alone(reason: str, temp_host_dir: Path) -> None:
    fixture = _load_fixture("bgsubagent")
    target = _make_target(temp_host_dir)
    for step in (*_turn_start_steps(fixture, "p1"), _hook_step(_payload_of(fixture, "R subagent_start C1"))):
        _run_step(target, step)
    plugin_files_before = read_files_under(_plugin_dir(target))
    stop_payload = {**_without_keys(_payload_of(fixture, "R stop shutdown"), ("backgroundTasks",)), "reason": reason}

    _run_step(target, _hook_step(stop_payload))

    assert read_files_under(_plugin_dir(target)) == plugin_files_before
    assert _describe_marker_state(target, fixture) == "active turns=R:p1 subagents=C1"
    assert _hook_log_outcomes(target)[-1] == f"ignored:reason={reason}"


@pytest.mark.parametrize(
    ("description", "removed_keys", "added_fields", "expected_outcome"),
    [
        pytest.param("R session_start new", _SESSION_ID_KEYS, {}, "ignored:no-session-id", id="session_start_no_id"),
        pytest.param(
            "R session_start new", (), _FROM_A_SUBAGENT, "ignored:subagent-session", id="session_start_of_subagent"
        ),
        pytest.param(
            "R user_prompt_submit p1",
            _PROMPT_ID_KEYS,
            {},
            "ignored:no-session-or-prompt-id",
            id="prompt_submit_no_prompt_id",
        ),
        pytest.param("R stop end_turn p1", (), _FROM_A_SUBAGENT, "ignored:not-a-root-session", id="stop_of_subagent"),
        pytest.param(
            "R stop end_turn p1",
            _SESSION_ID_KEYS,
            {"hookEventName": "stop_failure"},
            "ignored:no-session-id",
            id="stop_failure_no_id",
        ),
        pytest.param(
            "R stop end_turn p1",
            _PROMPT_ID_KEYS,
            {"hookEventName": "stop_failure"},
            "ignored:no-prompt-id",
            id="stop_failure_no_prompt_id",
        ),
        pytest.param(
            "R stop end_turn p1",
            _PROMPT_ID_KEYS,
            {"hookEventName": "stop_cancelled"},
            "ignored:no-prompt-id",
            id="stop_cancelled_no_prompt_id",
        ),
        pytest.param("R session_end shutdown", _SESSION_ID_KEYS, {}, "ignored:no-session-id", id="session_end_no_id"),
    ],
)
def test_payloads_without_a_usable_root_session_or_prompt_leave_the_markers_unchanged(
    description: str,
    removed_keys: Sequence[str],
    added_fields: Mapping[str, str],
    expected_outcome: str,
    temp_host_dir: Path,
) -> None:
    fixture = _load_fixture("plain")
    target = _make_target(temp_host_dir)
    _replay(target, fixture, _turn_start_steps(fixture, "p1"))
    plugin_files_before = read_files_under(_plugin_dir(target))

    _run_step(target, _hook_step({**_without_keys(_payload_of(fixture, description), removed_keys), **added_fields}))

    assert read_files_under(_plugin_dir(target)) == plugin_files_before
    assert _describe_marker_state(target, fixture) == "active turns=R:p1"
    assert read_turn_end_in(target.state_dir) is None
    assert _hook_log_outcomes(target)[-1] == expected_outcome


@pytest.mark.parametrize("stdin_bytes", [b"", b"not json", b"[1, 2]", b"\xff\xfe"])
def test_malformed_payloads_are_logged_and_change_nothing(stdin_bytes: bytes, temp_host_dir: Path) -> None:
    target = _make_target(temp_host_dir)

    exit_code = grok_hook.main(["grok_hook.py"], io.BytesIO(stdin_bytes), _handler_environ(target, {}), ())

    assert exit_code == 0
    log_lines = _hook_log_lines(target)
    assert len(log_lines) == 1
    assert "event=hook session=- prompt=- error:MalformedHookPayloadError: hook payload is" in log_lines[0]
    assert not _plugin_dir(target).exists()


def test_internal_failure_is_logged_and_still_exits_zero_silently(temp_host_dir: Path) -> None:
    fixture = _load_fixture("plain")
    target = _make_target(temp_host_dir)
    (target.state_dir / "plugin").mkdir()
    (target.state_dir / "plugin" / "grok").write_text("a file where the plugin directory belongs\n")

    _run_handler_process(target, [], json.dumps(_payload_of(fixture, "R user_prompt_submit p1")), {})

    log_lines = _hook_log_lines(target)
    assert len(log_lines) == 1
    assert "error:FileExistsError" in log_lines[0]


def test_missing_state_dir_exits_zero_without_touching_anything(tmp_path: Path) -> None:
    fixture = _load_fixture("plain")
    env = {name: value for name, value in os.environ.items() if name != "MNGR_AGENT_STATE_DIR"}
    work_dir = tmp_path / f"work-{uuid4().hex}"
    work_dir.mkdir()

    result = subprocess.run(
        [str(_SCRIPT_PATH)],
        input=json.dumps(_payload_of(fixture, "R user_prompt_submit p1")),
        env=env,
        cwd=work_dir,
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    assert list(work_dir.iterdir()) == []


@pytest.mark.parametrize(
    ("arguments", "expected_outcome"),
    [
        pytest.param([grok_hook.SYNC_RUN_FLAG], "ignored:unknown-arguments", id="missing_session_id"),
        pytest.param(["--unknown-flag", "x"], "ignored:unknown-arguments", id="unknown_flag"),
        pytest.param([grok_hook.SYNC_RUN_FLAG, "s1", "p1"], "ignored:unknown-arguments", id="extra_argument"),
        pytest.param([grok_hook.SYNC_RUN_FLAG, "../escape"], "ignored:invalid-arguments", id="unsafe_session_id"),
    ],
)
def test_unknown_or_invalid_arguments_are_logged_no_ops(
    arguments: list[str], expected_outcome: str, temp_host_dir: Path
) -> None:
    target = _make_target(temp_host_dir)
    waiting_path = target.state_dir / "permissions_waiting"
    waiting_path.write_text("other-session\n")

    _run_handler(target, arguments, "", {})

    assert len(_hook_log_lines(target)) == 1
    assert expected_outcome in _hook_log_lines(target)[0]
    assert not _plugin_dir(target).joinpath("turns").exists()
    assert waiting_path.read_text() == "other-session\n"


@pytest.mark.parametrize(
    "arguments",
    [pytest.param([], id="hook"), pytest.param([grok_hook.SYNC_RUN_FLAG, "s1"], id="sync_run")],
)
def test_invocation_without_a_state_dir_writes_nothing(
    arguments: list[str], temp_host_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = _load_fixture("plain")
    work_dir = tmp_path / f"work-{uuid4().hex}"
    work_dir.mkdir()
    monkeypatch.chdir(work_dir)
    host_files_before = read_files_under(temp_host_dir)
    stdin = io.BytesIO(json.dumps(_payload_of(fixture, "R user_prompt_submit p1")).encode())

    exit_code = grok_hook.main(["grok_hook.py", *arguments], stdin, {"MNGR_HOST_DIR": str(temp_host_dir)}, ())

    assert exit_code == 0
    assert list(work_dir.iterdir()) == []
    assert read_files_under(temp_host_dir) == host_files_before


def test_turn_without_a_host_dir_still_flips_active_and_logs_the_missing_event(temp_host_dir: Path) -> None:
    fixture = _load_fixture("plain")
    target = _make_target(temp_host_dir)
    marker_step, user_prompt_step = _turn_start_steps(fixture, "p1")
    _run_step(target, marker_step)
    stdin = io.BytesIO(json.dumps(user_prompt_step["payload"]).encode())

    grok_hook.main(["grok_hook.py"], stdin, {"MNGR_AGENT_STATE_DIR": str(target.state_dir)}, ())

    assert _describe_marker_state(target, fixture) == "active turns=R:p1"
    assert _hook_log_outcomes(target) == [
        f"turn-started={_id_of(fixture, 'p1')} active:on activity-event:no-host-dir prompt:submitted"
    ]
    assert _activity_events(target) == []


def test_silenced_descriptors_are_pointed_at_dev_null(temp_host_dir: Path) -> None:
    target = _make_target(temp_host_dir)
    read_end, write_end = os.pipe()

    grok_hook.main(
        ["grok_hook.py", grok_hook.SYNC_RUN_FLAG, "s1"],
        io.BytesIO(b""),
        _handler_environ(target, {}),
        [write_end],
    )
    os.write(write_end, b"written after silencing")
    os.close(write_end)

    with os.fdopen(read_end, "rb") as pipe_reader:
        assert pipe_reader.read() == b""
    assert len(_hook_log_lines(target)) == 1


def test_an_unwritable_hook_log_does_not_stop_the_marker_update(temp_host_dir: Path) -> None:
    fixture = _load_fixture("plain")
    target = _make_target(temp_host_dir)
    (target.state_dir / "logs").write_text("a file where the log directory belongs\n")

    for step in _turn_start_steps(fixture, "p1"):
        _run_step(target, step)

    assert _describe_marker_state(target, fixture) == "active turns=R:p1"
    assert (target.state_dir / "logs").read_text() == "a file where the log directory belongs\n"


# Lock holders and leftovers from a killed grok.


def test_lock_holder_blocks_with_a_bounded_wait_and_its_death_frees_the_lock(
    temp_host_dir: Path, temp_mngr_ctx: MngrContext
) -> None:
    fixture = _load_fixture("plain")
    target = _make_target(temp_host_dir)
    marker_step, user_prompt_step = _turn_start_steps(fixture, "p1")
    _run_step(target, marker_step)

    with file_lock_held_by_another_process(_plugin_dir(target) / "state.lock", temp_mngr_ctx.concurrency_group):
        started_at = time.monotonic()
        _run_step(target, user_prompt_step)
        blocked_seconds = time.monotonic() - started_at
        state_while_held = _describe_marker_state(target, fixture)

    _run_step(target, user_prompt_step)

    assert grok_hook.STATE_LOCK_TIMEOUT_SECONDS <= blocked_seconds < 5
    assert state_while_held == "idle"
    assert "skipped:state-lock-timeout" in _hook_log_lines(target)[0]
    assert _describe_marker_state(target, fixture) == "active turns=R:p1"


def test_a_streamer_call_waits_past_the_hook_lock_timeout_for_the_state_lock(temp_host_dir: Path) -> None:
    fixture = _load_fixture("plain")
    target = _make_target(temp_host_dir)
    root_id = _id_of(fixture, "R")
    _replay(target, fixture, [*_turn_start_steps(fixture, "p1"), _run_marker_step(root_id, None)])
    lock_path = _plugin_dir(target) / "state.lock"
    hold_seconds = 2 * grok_hook.STATE_LOCK_TIMEOUT_SECONDS

    with subprocess.Popen(
        [sys.executable, "-c", _HOLD_LOCK_SCRIPT, str(lock_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as holder:
        assert holder.stdin is not None and holder.stdout is not None
        assert holder.stdout.readline() == "locked\n"
        release_timer = threading.Timer(hold_seconds, holder.stdin.close)
        release_timer.start()
        started_at = time.monotonic()
        try:
            _run_step(target, _sync_run_step(root_id))
            waited_seconds = time.monotonic() - started_at
        finally:
            release_timer.join()
        holder.wait(timeout=10)

    assert waited_seconds >= grok_hook.STATE_LOCK_TIMEOUT_SECONDS
    assert _describe_marker_state(target, fixture) == "idle"
    assert _hook_log_outcomes(target)[-1] == f"turn-ended={_id_of(fixture, 'p1')} active:off"


def _write_leftovers_of_a_killed_turn(target: _HookTarget, fixture: _HookFixture) -> None:
    plugin_dir = _plugin_dir(target)
    root_id = _id_of(fixture, "R")
    for relative_path, content in (
        (f"turns/{root_id}", "stale-prompt-id\nstaletail\n"),
        (f"turns/.{root_id}.4242.tmp", "half-written\n"),
        ("subagents/stale-subagent-id", f"{root_id}\nbackground\n"),
        ("state.lock", ""),
        ("roots", f"{root_id}\n"),
    ):
        (plugin_dir / relative_path).parent.mkdir(parents=True, exist_ok=True)
        (plugin_dir / relative_path).write_text(content)
    (target.state_dir / "active").touch()
    (target.state_dir / "permissions_waiting").touch()


def test_a_temp_file_left_in_turns_by_a_killed_handler_is_not_a_turn(temp_host_dir: Path) -> None:
    fixture = _load_fixture("plain")
    target = _make_target(temp_host_dir)
    stray_temp_path = _plugin_dir(target) / "turns" / f".{_id_of(fixture, 'R')}.4242.tmp"
    stray_temp_path.parent.mkdir(parents=True)
    stray_temp_path.write_text("half-written\n")

    observed = _replay(target, fixture, _with_a_sync_run_after_each_marker_change(fixture.steps))

    assert observed == list(_PLAIN_EXPECTED)
    assert stray_temp_path.read_text() == "half-written\n"


def test_leftovers_without_the_launch_reset_heal_through_the_first_hook_and_stop(temp_host_dir: Path) -> None:
    fixture = _load_fixture("plain")
    target = _make_target(temp_host_dir)
    _write_leftovers_of_a_killed_turn(target, fixture)

    observed = _replay(target, fixture, _steps_through(fixture, "R stop end_turn p1"))

    assert observed == [
        ("R session_start new", "idle subagents=stale-subagent-id(bg)"),
        ("R run-marker p1", "idle subagents=stale-subagent-id(bg)"),
        ("R user_prompt_submit p1", "active turns=R:p1 subagents=stale-subagent-id(bg)"),
        ("R stop end_turn p1", "active turns=R:p1"),
    ]


# The script itself.


def test_handler_is_an_executable_python3_script() -> None:
    source = _SCRIPT_PATH.read_text()

    assert source.startswith("#!/usr/bin/env python3\n")
    assert os.access(_SCRIPT_PATH, os.X_OK)


def test_one_invocation_runs_well_under_200_ms(temp_host_dir: Path) -> None:
    fixture = _load_fixture("plain")
    user_prompt = json.dumps(_payload_of(fixture, "R user_prompt_submit p1"))

    fastest_seconds = min(_run_handler_process(_make_target(temp_host_dir), [], user_prompt, {}) for _ in range(3))

    assert fastest_seconds < 0.2


# The turn_end file, which the handler writes in the format mngr reads.


def test_the_handler_writes_the_turn_end_file_mngr_reads() -> None:
    assert grok_hook.TURN_END_FILENAME == TURN_END_FILE_NAME


def _turn_end_word(target: _HookTarget) -> str:
    turn_end = read_turn_end_in(target.state_dir)
    return "-" if turn_end is None else f"{turn_end.kind.value}/{turn_end.native_type}"


def _replay_turn_ends(
    target: _HookTarget, fixture: _HookFixture, steps: Sequence[Mapping[str, Any]]
) -> list[tuple[str, str]]:
    observed: list[tuple[str, str]] = []
    for step in steps:
        _run_step(target, step)
        observed.append((_describe_step(step, fixture), _turn_end_word(target)))
    return observed


_PLAIN_TURN_ENDS: Final = (
    ("R session_start new", "-"),
    ("R run-marker p1", "-"),
    ("R --sync-run", "-"),
    ("R user_prompt_submit p1", "-"),
    ("R stop end_turn p1", "COMPLETED/end_turn"),
    ("R run-marker -", "COMPLETED/end_turn"),
    ("R --sync-run", "COMPLETED/end_turn"),
    ("R notification idle_prompt", "COMPLETED/end_turn"),
    ("R session_end shutdown", "COMPLETED/end_turn"),
    ("R stop shutdown", "COMPLETED/end_turn"),
)

_INTERRUPT_TURN_ENDS: Final = (
    ("R session_start new", "-"),
    ("R run-marker p1", "-"),
    ("R --sync-run", "-"),
    ("R user_prompt_submit p1", "-"),
    ("R run-marker -", "-"),
    ("R --sync-run", "-"),
    ("R stop_cancelled p1", "INTERRUPTED/user_interrupt"),
    ("R run-marker p2", "INTERRUPTED/user_interrupt"),
    ("R --sync-run", "-"),
    ("R user_prompt_submit p2", "-"),
    ("R pre_tool_use run_terminal_command", "-"),
    ("R run-marker -", "-"),
    ("R --sync-run", "-"),
    ("R stop_cancelled p2", "INTERRUPTED/user_interrupt"),
    ("R run-marker p3", "INTERRUPTED/user_interrupt"),
    ("R --sync-run", "-"),
    ("R user_prompt_submit p3", "-"),
    ("R stop end_turn p3", "COMPLETED/end_turn"),
    ("R run-marker -", "COMPLETED/end_turn"),
    ("R --sync-run", "COMPLETED/end_turn"),
    ("R stop shutdown", "COMPLETED/end_turn"),
    ("R session_end shutdown", "COMPLETED/end_turn"),
)

_STOP_GATE_CANCEL_TURN_ENDS: Final = (
    ("R session_start new", "-"),
    ("R run-marker p1", "-"),
    ("R --sync-run", "-"),
    ("R user_prompt_submit p1", "-"),
    ("R stop end_turn p1", "COMPLETED/end_turn"),
    ("R run-marker -", "COMPLETED/end_turn"),
    ("R --sync-run", "COMPLETED/end_turn"),
    ("R stop_cancelled p1", "INTERRUPTED/user_interrupt"),
    ("R run-marker p2", "INTERRUPTED/user_interrupt"),
    ("R --sync-run", "-"),
    ("R user_prompt_submit p2", "-"),
    ("R stop end_turn p2", "COMPLETED/end_turn"),
    ("R run-marker -", "COMPLETED/end_turn"),
    ("R --sync-run", "COMPLETED/end_turn"),
    ("R session_end shutdown", "COMPLETED/end_turn"),
    ("R stop shutdown", "COMPLETED/end_turn"),
)

_FAILED_TURN_TURN_ENDS: Final = (
    ("R session_start new", "-"),
    ("R run-marker p1", "-"),
    ("R --sync-run", "-"),
    ("R user_prompt_submit p1", "-"),
    ("R run-marker -", "-"),
    ("R --sync-run", "-"),
    ("R notification agent_error p1", "-"),
    ("R stop_failure p1", "FAILED/invalid_request"),
    ("R run-marker p2", "FAILED/invalid_request"),
    ("R --sync-run", "-"),
    ("R user_prompt_submit p2", "-"),
    ("R stop end_turn p2", "COMPLETED/end_turn"),
    ("R run-marker -", "COMPLETED/end_turn"),
    ("R --sync-run", "COMPLETED/end_turn"),
    ("R stop shutdown", "COMPLETED/end_turn"),
    ("R session_end shutdown", "COMPLETED/end_turn"),
)

_FAILED_WAKE_TURN_ENDS: Final = (
    ("R session_start new", "-"),
    ("R run-marker p1", "-"),
    ("R --sync-run", "-"),
    ("R user_prompt_submit p1", "-"),
    ("R pre_tool_use run_terminal_command", "-"),
    ("R post_tool_use run_terminal_command", "-"),
    ("R stop end_turn p1", "COMPLETED/end_turn"),
    ("R run-marker -", "COMPLETED/end_turn"),
    ("R --sync-run", "COMPLETED/end_turn"),
    ("R run-marker wake-T1", "COMPLETED/end_turn"),
    ("R --sync-run", "-"),
    ("R notification task_complete", "-"),
    ("R run-marker -", "-"),
    ("R --sync-run", "-"),
    ("R notification agent_error wake-T1", "-"),
    ("R stop_failure wake-T1", "FAILED/invalid_request"),
    ("R stop shutdown", "FAILED/invalid_request"),
    ("R session_end shutdown", "FAILED/invalid_request"),
)

_BGSHELL_TURN_ENDS: Final = (
    ("R session_start new", "-"),
    ("R run-marker p1", "-"),
    ("R --sync-run", "-"),
    ("R user_prompt_submit p1", "-"),
    ("R pre_tool_use run_terminal_command", "-"),
    ("R post_tool_use run_terminal_command", "-"),
    ("R stop end_turn p1", "COMPLETED/end_turn"),
    ("R run-marker -", "COMPLETED/end_turn"),
    ("R --sync-run", "COMPLETED/end_turn"),
    ("R run-marker wake-T1", "COMPLETED/end_turn"),
    ("R --sync-run", "-"),
    ("R notification task_complete", "-"),
    ("R stop end_turn wake-T1", "COMPLETED/end_turn"),
    ("R run-marker -", "COMPLETED/end_turn"),
    ("R --sync-run", "COMPLETED/end_turn"),
    ("R stop shutdown", "COMPLETED/end_turn"),
    ("R session_end shutdown", "COMPLETED/end_turn"),
)

_COMPACT_TURN_ENDS: Final = (
    ("R session_start new", "-"),
    ("R run-marker p1", "-"),
    ("R --sync-run", "-"),
    ("R user_prompt_submit p1", "-"),
    ("R stop end_turn p1", "COMPLETED/end_turn"),
    ("R run-marker -", "COMPLETED/end_turn"),
    ("R --sync-run", "COMPLETED/end_turn"),
    ("R run-marker compact1", "COMPLETED/end_turn"),
    ("R --sync-run", "-"),
    ("R pre_compact compact1", "-"),
    ("R post_compact compact1", "-"),
    ("R run-marker -", "-"),
    ("R --sync-run", "-"),
    ("R run-marker p2", "-"),
    ("R --sync-run", "-"),
    ("R user_prompt_submit p2", "-"),
    ("R stop end_turn p2", "COMPLETED/end_turn"),
    ("R run-marker -", "COMPLETED/end_turn"),
    ("R --sync-run", "COMPLETED/end_turn"),
    ("R session_end shutdown", "COMPLETED/end_turn"),
    ("R stop shutdown", "COMPLETED/end_turn"),
)


@pytest.mark.parametrize(
    ("fixture_name", "expected"),
    [
        pytest.param("plain", _PLAIN_TURN_ENDS, id="completed"),
        pytest.param("interrupt", _INTERRUPT_TURN_ENDS, id="interrupted"),
        pytest.param("stop_gate_cancel", _STOP_GATE_CANCEL_TURN_ENDS, id="interrupted_during_its_stop_hook"),
        pytest.param("failed_turn", _FAILED_TURN_TURN_ENDS, id="failed"),
        pytest.param("failed_wake", _FAILED_WAKE_TURN_ENDS, id="failed_wake_turn"),
        pytest.param("bgshell", _BGSHELL_TURN_ENDS, id="completed_wake_turn"),
        pytest.param("compact", _COMPACT_TURN_ENDS, id="compaction"),
    ],
)
def test_each_root_turn_end_records_how_it_ended_until_the_next_turn_starts(
    fixture_name: str, expected: Sequence[tuple[str, str]], temp_host_dir: Path
) -> None:
    fixture = _load_fixture(fixture_name)
    target = _make_target(temp_host_dir)

    observed = _replay_turn_ends(target, fixture, _with_a_sync_run_after_each_marker_change(fixture.steps))

    assert observed == list(expected)


@pytest.mark.parametrize("is_streamer_keeping_up", [True, False])
def test_a_turn_cancelled_during_its_stop_hook_reads_interrupted_with_or_without_the_streamer(
    is_streamer_keeping_up: bool, temp_host_dir: Path
) -> None:
    fixture = _load_fixture("stop_gate_cancel")
    target = _make_target(temp_host_dir)
    captured_steps = _steps_through(fixture, "R stop_cancelled p1")
    steps = _with_a_sync_run_after_each_marker_change(captured_steps) if is_streamer_keeping_up else captured_steps

    observed = _replay_turn_ends(target, fixture, steps)

    assert observed[-1][1] == "INTERRUPTED/user_interrupt"
    assert _describe_marker_state(target, fixture) == "idle"


def test_a_recorded_turn_end_is_read_as_ended_when_the_hook_ran(temp_host_dir: Path) -> None:
    fixture = _load_fixture("failed_turn")
    target = _make_target(temp_host_dir)
    started_at = datetime.now(timezone.utc)

    _replay(target, fixture, _steps_through(fixture, "R stop_failure p1"))

    turn_end = read_turn_end_in(target.state_dir)
    assert turn_end is not None
    assert abs(turn_end.ended_at - started_at) <= _CLOCK_SLACK


_STOP_REPORT_KEYS: Final = (
    "reason",
    "cancelledBy",
    "cancelTrigger",
    "stopHookActive",
    "stop_hook_active",
    "backgroundTasks",
    "sessionCrons",
)


def _stop_failure_of(payload: Mapping[str, Any]) -> dict[str, Any]:
    """grok's ``StopFailure{unknown}`` for the turn of the root or subagent session that sent ``payload``."""
    return {
        **_without_keys(payload, _STOP_REPORT_KEYS),
        "hookEventName": "stop_failure",
        "hook_event_name": "StopFailure",
        "error": "unknown",
    }


def _stop_cancelled_of(payload: Mapping[str, Any]) -> dict[str, Any]:
    """grok's ``StopCancelled`` for a Ctrl+C of the turn of the session that sent ``payload``."""
    return {
        **_without_keys(payload, _STOP_REPORT_KEYS),
        "hookEventName": "stop_cancelled",
        "hook_event_name": "StopCancelled",
        "reason": "user_interrupt",
        "cancelledBy": "user",
        "cancelTrigger": "ctrl_c",
    }


def _completed_turn_steps(fixture: _HookFixture, session_label: str, prompt_label: str) -> list[dict[str, Any]]:
    """One captured turn of a root session, from its run marker through its `Stop` to the streamer's sync of its end."""
    user_prompt = _payload_of(fixture, f"{session_label} user_prompt_submit {prompt_label}")
    session_id = user_prompt["sessionId"]
    return [
        _run_marker_step(session_id, user_prompt["promptId"]),
        _hook_step(user_prompt),
        _hook_step(_payload_of(fixture, f"{session_label} stop end_turn {prompt_label}")),
        _run_marker_step(session_id, None),
        _sync_run_step(session_id),
    ]


def test_a_subagent_turn_end_leaves_the_root_turn_end_alone(temp_host_dir: Path) -> None:
    fixture = _load_fixture("plain")
    target = _make_target(temp_host_dir)
    stop = _payload_of(fixture, "R stop end_turn p1")
    subagent_steps = [
        _hook_step(_as_subagent_payload(report, f"child-{uuid4().hex}"))
        for report in (_stop_failure_of(stop), _stop_cancelled_of(stop), stop)
    ]

    observed = _replay_turn_ends(target, fixture, [*_completed_turn_steps(fixture, "R", "p1"), *subagent_steps])

    assert [turn_end for _, turn_end in observed[-4:]] == ["COMPLETED/end_turn"] * 4


def test_a_stop_cancelled_for_a_turn_whose_successor_is_in_flight_records_nothing(temp_host_dir: Path) -> None:
    fixture = _load_fixture("interrupt")
    target = _make_target(temp_host_dir)
    steps = [
        _hook_step(_payload_of(fixture, "R session_start new")),
        *_turn_start_steps(fixture, "p1"),
        *_turn_start_steps(fixture, "p2"),
        _hook_step(_payload_of(fixture, "R stop_cancelled p1")),
    ]

    observed = _replay_turn_ends(target, fixture, steps)

    assert [turn_end for _, turn_end in observed] == ["-"] * len(steps)
    assert _hook_log_outcomes(target)[-1] == "root-session turn_end:skipped-not-latest-prompt"
    assert _describe_marker_state(target, fixture) == "active turns=R:p2"


def _late_report_steps(case: str) -> tuple[_HookFixture, list[dict[str, Any]]]:
    """A fixture and steps ending in a report for a turn that a later turn of the same session followed."""
    if case == "stop_cancelled_after_a_completed_turn":
        fixture = _load_fixture("interrupt")
        return fixture, [
            *_turn_start_steps(fixture, "p1"),
            *_turn_end_steps(fixture),
            *_completed_turn_steps(fixture, "R", "p3"),
            _hook_step(_payload_of(fixture, "R stop_cancelled p1")),
        ]
    fixture = _load_fixture("idle_prompt")
    return fixture, [
        *_turn_start_steps(fixture, "p3"),
        *_turn_end_steps(fixture),
        *_turn_start_steps(fixture, "p4"),
        *_turn_end_steps(fixture),
        _hook_step(_payload_of(fixture, "R stop_cancelled p4")),
        _hook_step(_payload_of(fixture, "R stop end_turn p3")),
    ]


@pytest.mark.parametrize(
    ("case", "expected_turn_end"),
    [
        pytest.param("stop_cancelled_after_a_completed_turn", "COMPLETED/end_turn"),
        pytest.param("stop_after_an_interrupted_turn", "INTERRUPTED/user_interrupt"),
    ],
)
def test_a_late_report_for_an_older_prompt_leaves_the_newest_turn_s_end_alone(
    case: str, expected_turn_end: str, temp_host_dir: Path
) -> None:
    fixture, steps = _late_report_steps(case)
    target = _make_target(temp_host_dir)

    observed = _replay_turn_ends(target, fixture, steps)

    assert [turn_end for _, turn_end in observed[-2:]] == [expected_turn_end] * 2
    assert _hook_log_outcomes(target)[-1].endswith(" turn_end:skipped-not-latest-prompt")


@pytest.mark.parametrize(
    ("is_after_a_completed_turn", "expected_turn_end"),
    [
        pytest.param(True, "COMPLETED/end_turn", id="after_a_completed_turn"),
        pytest.param(False, "-", id="before_any_prompt"),
    ],
)
def test_a_report_for_a_prompt_mngr_never_recorded_leaves_the_turn_end_and_the_markers_alone(
    is_after_a_completed_turn: bool, expected_turn_end: str, temp_host_dir: Path
) -> None:
    fixture = _load_fixture("plain")
    target = _make_target(temp_host_dir)
    steps_before = [
        _hook_step(_payload_of(fixture, "R session_start new")),
        *(_completed_turn_steps(fixture, "R", "p1") if is_after_a_completed_turn else []),
    ]
    _replay_turn_ends(target, fixture, steps_before)
    stop = {**_payload_of(fixture, "R stop end_turn p1"), **dict.fromkeys(_PROMPT_ID_KEYS, "never-recorded")}
    reports = [_hook_step(_stop_cancelled_of(stop)), _hook_step(_stop_failure_of(stop)), _hook_step(stop)]
    plugin_files_before = _read_plugin_files_but_the_transcript_events(target)
    transcript_event_count_before = len(_transcript_events(target))

    observed = _replay_turn_ends(target, fixture, reports)

    assert [turn_end for _, turn_end in observed] == [expected_turn_end] * 3
    assert _describe_marker_state(target, fixture) == "idle"
    assert _read_plugin_files_but_the_transcript_events(target) == plugin_files_before
    assert all(outcome.endswith(" turn_end:skipped-not-latest-prompt") for outcome in _hook_log_outcomes(target)[-3:])
    assert [
        (event["type"], event["prompt_id"], event["kind"])
        for event in _transcript_events(target)[transcript_event_count_before:]
    ] == [
        ("turn_end", "never-recorded", "INTERRUPTED"),
        ("turn_end", "never-recorded", "FAILED"),
        ("turn_end", "never-recorded", "COMPLETED"),
    ]


def _late_report_steps_across_root_sessions(fixture: _HookFixture, case: str) -> list[dict[str, Any]]:
    """``new_session``'s first two turns, then a report from the first root for its turn."""
    first_root_id = _id_of(fixture, "R")
    second_root_start = _hook_step(_payload_of(fixture, "R2 session_start new"))
    if case == "late_stop":
        second_user_prompt = _payload_of(fixture, "R2 user_prompt_submit p2")
        second_root_id = second_user_prompt["sessionId"]
        return [
            *_completed_turn_steps(fixture, "R", "p1"),
            second_root_start,
            _run_marker_step(second_root_id, second_user_prompt["promptId"]),
            _hook_step(second_user_prompt),
            _run_marker_step(second_root_id, None),
            _hook_step(_stop_cancelled_of(_payload_of(fixture, "R2 stop end_turn p2"))),
            _hook_step(_payload_of(fixture, "R stop end_turn p1")),
        ]
    return [
        *_turn_start_steps(fixture, "p1"),
        _run_marker_step(first_root_id, None),
        _sync_run_step(first_root_id),
        second_root_start,
        *_completed_turn_steps(fixture, "R2", "p2"),
        _hook_step(_stop_cancelled_of(_payload_of(fixture, "R stop end_turn p1"))),
    ]


@pytest.mark.parametrize(
    ("case", "expected_turn_end"),
    [
        pytest.param("late_stop", "INTERRUPTED/user_interrupt", id="stop_after_an_interrupted_turn"),
        pytest.param("late_stop_cancelled", "COMPLETED/end_turn", id="stop_cancelled_after_a_completed_turn"),
    ],
)
def test_a_late_report_from_an_earlier_root_session_leaves_the_later_session_s_turn_end_alone(
    case: str, expected_turn_end: str, temp_host_dir: Path
) -> None:
    fixture = _load_fixture("new_session")
    target = _make_target(temp_host_dir)

    observed = _replay_turn_ends(target, fixture, _late_report_steps_across_root_sessions(fixture, case))

    assert [turn_end for _, turn_end in observed[-2:]] == [expected_turn_end] * 2
    assert _hook_log_outcomes(target)[-1].endswith(" turn_end:skipped-not-latest-prompt")
    assert _describe_marker_state(target, fixture) == "idle"


@pytest.mark.parametrize(
    ("fixture_name", "root_turn_count"),
    [
        pytest.param("fg_subagent", 5, id="foreground_subagent"),
        pytest.param("bgsubagent", 2, id="background_subagent"),
        pytest.param("bgsubagent_busy_root", 3, id="background_subagent_of_a_busy_root"),
    ],
)
def test_a_subagent_s_prompt_leaves_each_root_turn_to_record_how_it_ended(
    fixture_name: str, root_turn_count: int, temp_host_dir: Path
) -> None:
    fixture = _load_fixture(fixture_name)
    target = _make_target(temp_host_dir)

    _replay(target, fixture, fixture.steps)

    root_stop_log_entry = f" event=stop session={_id_of(fixture, 'R')} prompt="
    root_stop_outcomes = [
        line.rsplit(" ", 1)[1] for line in _hook_log_lines(target) if root_stop_log_entry in line and " stop " in line
    ]
    assert root_stop_outcomes == ["turn_end:COMPLETED"] * root_turn_count


@pytest.mark.parametrize(
    ("last_line_case", "expected_turn_end"),
    [
        pytest.param("cut_after_its_prompt_id", "INTERRUPTED/user_interrupt"),
        pytest.param("cut_inside_its_prompt_id", "-"),
        pytest.param("of_a_longer_prompt_id", "-"),
        pytest.param("longer_than_one_read", "INTERRUPTED/user_interrupt"),
    ],
)
def test_with_no_turn_in_flight_the_newest_turn_is_the_prompt_id_on_the_submissions_log_s_last_line(
    last_line_case: str, expected_turn_end: str, temp_host_dir: Path
) -> None:
    fixture = _load_fixture("interrupt")
    target = _make_target(temp_host_dir)
    cancelled_turn_steps = [*_turn_start_steps(fixture, "p2"), *_turn_end_steps(fixture)]
    _replay_turn_ends(target, fixture, [*_completed_turn_steps(fixture, "R", "p3"), *cancelled_turn_steps])
    prompt_id = _id_of(fixture, "p2")
    last_line_by_case = {
        "cut_after_its_prompt_id": prompt_id,
        "cut_inside_its_prompt_id": prompt_id[:-1],
        "of_a_longer_prompt_id": f"{prompt_id}x tail\n",
        "longer_than_one_read": f"{prompt_id} {'x' * 10_000}\n",
    }
    submissions_log_path = _plugin_dir(target) / grok_hook.SUBMISSIONS_LOG_FILENAME
    earlier_lines = _file_lines(submissions_log_path)[:-1]
    submissions_log_path.write_text("".join(f"{line}\n" for line in earlier_lines) + last_line_by_case[last_line_case])

    observed = _replay_turn_ends(target, fixture, [_hook_step(_payload_of(fixture, "R stop_cancelled p2"))])

    assert observed == [("R stop_cancelled p2", expected_turn_end)]


def test_a_prompt_submitted_after_a_cut_last_line_is_logged_on_a_line_of_its_own(temp_host_dir: Path) -> None:
    fixture = _load_fixture("interrupt")
    target = _make_target(temp_host_dir)
    _replay_turn_ends(target, fixture, [*_turn_start_steps(fixture, "p1"), *_turn_end_steps(fixture)])
    submissions_log_path = _plugin_dir(target) / grok_hook.SUBMISSIONS_LOG_FILENAME
    submissions_log_path.write_text(f"{_id_of(fixture, 'p1')} slowtest")

    observed = _replay_turn_ends(target, fixture, _completed_turn_steps(fixture, "R", "p3"))

    assert observed[-1] == ("R --sync-run", "COMPLETED/end_turn")
    assert [line.partition(" ")[0] for line in _file_lines(submissions_log_path)] == [
        _id_of(fixture, "p1"),
        _id_of(fixture, "p3"),
    ]


def _describe_transcript_event(event: Mapping[str, Any], label_by_id: Mapping[str, str]) -> str:
    """One recorded hook in a line: its session, type and fields, then the transcript size it saw."""
    detail_names = ("phase", "source", "prompt_id", "subagent_id", "subagent_type", "tool_name", "kind", "native_type")
    words = [label_by_id.get(event["session_id"], event["session_id"]), event["type"]]
    words.extend(label_by_id.get(event[name], event[name]) for name in detail_names if event.get(name))
    return " ".join([*words, f"@{event['transcript_size']}"])


def test_the_hooks_that_bound_a_root_session_s_turns_are_recorded_with_the_size_of_its_transcript(
    temp_host_dir: Path,
) -> None:
    target = _make_target(temp_host_dir)
    label_by_id, steps = read_session_fixture("slow_tool")

    for step in steps:
        apply_session_fixture_step(target.state_dir, "slow_tool", step)

    events = _transcript_events(target)
    assert [_describe_transcript_event(event, label_by_id) for event in events] == [
        "R session_start new @0",
        "R user_prompt p1 @0",
        "R turn_end p1 COMPLETED end_turn @217",
        "R user_prompt p2 @217",
        "R tool_result run_terminal_command @551",
        "R turn_end p2 COMPLETED end_turn @659",
        "R session_end @659",
    ]
    assert all(_TIMESTAMP_PATTERN.match(event["timestamp"]) for event in events)
    assert set(events[2]) == {"type", "session_id", "timestamp", "transcript_size", "prompt_id", "kind", "native_type"}


def test_a_prompt_s_submission_is_recorded_with_its_id_and_text(temp_host_dir: Path) -> None:
    fixture = _load_fixture("plain")
    target = _make_target(temp_host_dir)
    user_prompt_submit = _payload_of(fixture, "R user_prompt_submit p1")

    _replay(target, fixture, _steps_through(fixture, "R user_prompt_submit p1"))

    (user_prompt,) = [event for event in _transcript_events(target) if event["type"] == "user_prompt"]
    assert {name: value for name, value in user_prompt.items() if name not in ("timestamp", "transcript_size")} == {
        "type": "user_prompt",
        "session_id": _id_of(fixture, "R"),
        "prompt_id": _id_of(fixture, "p1"),
        "prompt": user_prompt_submit["prompt"],
    }
    assert user_prompt["prompt"] != ""


def test_a_failed_turn_is_recorded_with_grok_s_error_and_its_details(temp_host_dir: Path) -> None:
    fixture = _load_fixture("failed_turn")
    target = _make_target(temp_host_dir)

    _replay(target, fixture, fixture.steps)

    (failed_turn_end,) = [event for event in _transcript_events(target) if event.get("kind") == "FAILED"]
    assert (
        _describe_transcript_event(failed_turn_end, fixture.label_by_id) == "R turn_end p1 FAILED invalid_request @0"
    )
    assert failed_turn_end["error_details"] == (
        "API error (status 400 Bad Request): invalid_request_error: STUB_ERROR_400 scripted failure"
    )


def test_a_subagent_s_start_is_recorded_for_its_parent_and_the_subagent_s_own_hooks_are_not(
    temp_host_dir: Path,
) -> None:
    fixture = _load_fixture("bgsubagent")
    target = _make_target(temp_host_dir)

    _replay(target, fixture, fixture.steps)

    events = _transcript_events(target)
    assert [_describe_transcript_event(event, fixture.label_by_id) for event in events] == [
        "R session_start new @0",
        "R user_prompt p1 @0",
        "R tool_start spawn_subagent @0",
        "R tool_result spawn_subagent @0",
        "R subagent_start C1 general-purpose @0",
        "R turn_end p1 COMPLETED end_turn @0",
        "R turn_end wake-C1 COMPLETED end_turn @0",
        "R session_end @0",
    ]


def test_a_tool_s_result_is_recorded_with_its_call_id_and_how_long_it_took(temp_host_dir: Path) -> None:
    fixture = _load_fixture("tool")
    target = _make_target(temp_host_dir)
    post_tool_use = _payload_of(fixture, "R post_tool_use run_terminal_command")

    _replay(target, fixture, fixture.steps)

    (tool_result,) = [event for event in _transcript_events(target) if event["type"] == "tool_result"]
    assert {name: value for name, value in tool_result.items() if name not in ("timestamp", "transcript_size")} == {
        "type": "tool_result",
        "session_id": _id_of(fixture, "R"),
        "tool_use_id": "call_stub_2",
        "tool_name": "run_terminal_command",
        "result": post_tool_use["toolResult"],
        "is_truncated": False,
        "duration_ms": post_tool_use["durationMs"],
    }
    assert _TIMESTAMP_PATTERN.match(tool_result["timestamp"])


def test_a_subagent_spawn_s_start_is_recorded_with_its_call_id_and_input(temp_host_dir: Path) -> None:
    fixture = _load_fixture("fg_subagent")
    target = _make_target(temp_host_dir)
    pre_tool_use = _payload_of(fixture, "R pre_tool_use spawn_subagent")

    _replay(target, fixture, _steps_through(fixture, "R pre_tool_use spawn_subagent"))

    (tool_start,) = [event for event in _transcript_events(target) if event["type"] == "tool_start"]
    assert {name: value for name, value in tool_start.items() if name not in ("timestamp", "transcript_size")} == {
        "type": "tool_start",
        "session_id": _id_of(fixture, "R"),
        "tool_use_id": pre_tool_use["toolUseId"],
        "tool_name": "spawn_subagent",
        "tool_input": pre_tool_use["toolInput"],
    }
    assert _hook_log_outcomes(target)[-1] == "tool:spawn-starting"


def test_a_tool_s_start_changes_no_state_and_records_nothing_for_the_transcript(temp_host_dir: Path) -> None:
    fixture = _load_fixture("tool")
    target = _make_target(temp_host_dir)
    _replay(target, fixture, _steps_through(fixture, "R user_prompt_submit p1"))
    plugin_files = read_files_under(_plugin_dir(target))

    _replay(target, fixture, [_hook_step(_payload_of(fixture, "R pre_tool_use run_terminal_command"))])

    assert read_files_under(_plugin_dir(target)) == plugin_files
    assert _hook_log_outcomes(target)[-1] == "tool:starting"


def test_a_failed_tool_is_recorded_with_grok_s_error(temp_host_dir: Path) -> None:
    fixture = _load_fixture("tool")
    target = _make_target(temp_host_dir)
    post_tool_use = _payload_of(fixture, "R post_tool_use run_terminal_command")
    error = "Invalid arguments:\ncommand: Invalid input: expected string, received undefined"
    post_tool_use_failure = {
        **_without_keys(post_tool_use, ("toolResult", "tool_response", "toolResultTruncated", "isBackgrounded")),
        "hookEventName": "post_tool_use_failure",
        "hook_event_name": "PostToolUseFailure",
        "error": error,
        "isInterrupt": False,
        "is_interrupt": False,
        "durationMs": 1,
        "duration_ms": 1,
    }

    _replay(target, fixture, [*_steps_through(fixture, "R user_prompt_submit p1"), _hook_step(post_tool_use_failure)])

    (tool_result,) = [event for event in _transcript_events(target) if event["type"] == "tool_result"]
    assert (tool_result["result"], tool_result["is_error"], tool_result["duration_ms"]) == (error, True, 1)
    assert "is_truncated" not in tool_result


def test_a_call_grok_s_permission_rules_denied_is_recorded_as_a_result_and_one_a_hook_refused_is_not(
    temp_host_dir: Path,
) -> None:
    target = _make_target(temp_host_dir)
    _, steps = read_session_fixture("refused_tools")

    for step in steps:
        apply_session_fixture_step(target.state_dir, "refused_tools", step)

    refused_call, denied_call, allowed_call = [
        step["payload"]
        for step in steps
        if step["kind"] == "hook" and step["payload"]["hookEventName"] == "pre_tool_use"
    ]
    denied_result, allowed_result = [event for event in _transcript_events(target) if event["type"] == "tool_result"]
    assert refused_call["toolUseId"] not in (denied_result["tool_use_id"], allowed_result["tool_use_id"])
    assert {name: value for name, value in denied_result.items() if name not in ("timestamp", "transcript_size")} == {
        "type": "tool_result",
        "session_id": denied_call["sessionId"],
        "tool_use_id": denied_call["toolUseId"],
        "tool_name": "read_file",
        "result": None,
        "is_error": True,
        "is_permission_denied": True,
    }
    assert (allowed_result["tool_use_id"], "is_error" in allowed_result) == (allowed_call["toolUseId"], False)


def test_a_subagent_s_tool_result_is_recorded_for_its_parent_and_names_the_subagent(temp_host_dir: Path) -> None:
    fixture = _load_fixture("bgsubagent")
    target = _make_target(temp_host_dir)
    child_id = _id_of(fixture, "C1")
    child_tool_result = {
        **_as_subagent_payload(_payload_of(fixture, "R post_tool_use spawn_subagent"), child_id),
        "toolName": "run_terminal_command",
        "toolUseId": "call_stub_9",
        "toolResult": "exit: 0\nhi\n",
    }

    _replay(target, fixture, [*_steps_through(fixture, "R subagent_start C1"), _hook_step(child_tool_result)])

    (tool_result,) = [event for event in _transcript_events(target) if "subagent_session_id" in event]
    assert (tool_result["session_id"], tool_result["subagent_session_id"], tool_result["tool_use_id"]) == (
        _id_of(fixture, "R"),
        child_id,
        "call_stub_9",
    )


def test_a_tool_result_that_names_no_call_is_not_recorded(temp_host_dir: Path) -> None:
    fixture = _load_fixture("tool")
    target = _make_target(temp_host_dir)
    post_tool_use = _without_keys(
        _payload_of(fixture, "R post_tool_use run_terminal_command"), ("toolUseId", "tool_use_id")
    )

    _replay(target, fixture, [*_steps_through(fixture, "R user_prompt_submit p1"), _hook_step(post_tool_use)])

    assert [event["type"] for event in _transcript_events(target)] == ["session_start", "user_prompt"]


def test_compaction_hooks_are_recorded_with_their_phase_and_what_started_the_compaction(
    temp_host_dir: Path,
) -> None:
    fixture = _load_fixture("compact")
    target = _make_target(temp_host_dir)

    _replay(target, fixture, fixture.steps)

    descriptions = [_describe_transcript_event(event, fixture.label_by_id) for event in _transcript_events(target)]
    assert [description for description in descriptions if " compaction " in description] == [
        "R compaction pre manual compact1 @0",
        "R compaction post manual compact1 @0",
    ]


def test_a_hook_of_a_session_whose_start_mngr_never_saw_is_not_recorded(temp_host_dir: Path) -> None:
    fixture = _load_fixture("plain")
    target = _make_target(temp_host_dir)
    unseen_session_id = f"unseen-{uuid4().hex}"
    hook_steps = [step for step in fixture.steps if step["kind"] == "hook"]
    unseen_session_steps = [
        _hook_step({**step["payload"], **dict.fromkeys(_SESSION_ID_KEYS, unseen_session_id)})
        for step in hook_steps
        if step["payload"]["hookEventName"] != "session_start"
    ]

    _replay(target, fixture, [hook_steps[0], *unseen_session_steps])

    assert [event["type"] for event in _transcript_events(target)] == ["session_start"]
