#!/usr/bin/env python3
"""mngr's lifecycle hook handler for grok, run from ``$MNGR_AGENT_STATE_DIR/plugin/grok/home/hooks/``.

Invocations (each exits 0 with nothing on stdout or stderr, and logs one line to ``logs/grok_hooks.log``):

- ``grok_hook.py``: hook mode, the payload JSON on stdin; does nothing when ``CURSOR_AGENT`` is non-empty, as it is
  for every command a grok tool runs (a nested grok).
- ``grok_hook.py --sync-run <sessionId>``: the transcript streamer saw that session's run marker and recorded turn
  name different runs.

Grok keeps the promptId of a root session's run in progress in that session's run marker,
``plugin/grok/home/agent-host/sessions/<sessionId>/grok-started-run``: a user prompt's from about the start of its
``UserPromptSubmit`` hooks until after its last ``Stop`` hook, and that of a run with no ``UserPromptSubmit`` (the
wake turn after a background task ends, ``/compact``, a ``!`` shell command). A ``UserPromptSubmit`` hook can run
before grok writes its prompt's marker or removes the previous run's. Every invocation first brings
``turns/<sessionId>`` in line with the marker of its session, or of its subagent session's parent: a recorded turn
the marker does not name ends, and the run it names starts. A marker listed in ``stale_runs`` names no run.

``active`` exists iff ``plugin/grok/turns/`` holds a file or ``plugin/grok/subagents/`` holds one not marked
``background``; a task a ``Stop`` lists in flight is recorded at ``background_tasks/task-<id>`` instead, as is a task
a root session's call starts in the background, and a ``task_complete`` notification drops the record of a task whose
terminal file, ``terminals/<id>.txt``, no longer reads ``running``.

Grok follows a background subagent that ends by itself with a run in its parent, and writes that run's marker
shortly before or after it starts the subagent's ``SessionEnd`` hook. That hook marks a recorded background subagent
``ended`` and keeps its record when its parent has a turn in flight or ``turn_end`` reads ``COMPLETED``. Each
``ended`` subagent whose parent has no turn in flight goes, with its record, when a turn ends and at a root
``Stop{end_turn}``, ``StopFailure`` or ``StopCancelled``; every one goes at a root ``SessionStart`` or ``SessionEnd``.
The record so outlasts the invocation that turns ``active`` on for the parent's run, and no reader of ``active`` and
then the records finds neither. Any other ``SessionEnd`` of a subagent, and its ``StopCancelled`` or ``StopFailure``,
removes it and its record at once.

Every state change runs under ``fcntl.flock`` on ``plugin/grok/state.lock``. A ``mngr/activity`` event is appended to
``$MNGR_HOST_DIR/events/mngr/activity/events.jsonl`` by a recompute that flips ``active``, by a ``task_complete`` that
drops a record, by a root ``Stop{end_turn}``, ``StopFailure`` or ``StopCancelled`` that removes an ``ended`` subagent,
and by a subagent's end that drops its record with no flip of ``active``; a recompute that removes ``active`` writes
``idle_since``. A root ``Stop{end_turn}``, ``StopFailure`` or ``StopCancelled`` writes how its turn ended to
``turn_end`` only when its promptId is the session's turn in flight or, with none in flight, the one on
``submissions.log``'s last line; a turn starting removes it.

``permissions_waiting`` holds the session ids grok asked the user about, one per line (empty when a notification named
none); a tool of one of those sessions resolving, its top-level turn starting or ending, or the session ending removes
only that session's line, so a line outlives an approved permission card until its tool resolves. A top-level turn
ending while no subagent runs, or no turn or subagent remaining, removes the whole marker.

Files under ``$MNGR_AGENT_STATE_DIR/plugin/grok``:

- ``turns/<sessionId>``: ``<promptId>\\n<tail>\\n``, a top-level turn in flight.
- ``submissions.log``: ``<promptId> <tail>\\n`` per top-level ``UserPromptSubmit``, and per run without one once it
  has ended.
- ``subagents/<subagentId>``: ``<parent sessionId>\\n``, then ``background\\n`` once a parent ``Stop`` lists it,
  then ``ended\\n`` once its session ended with its record kept.
- ``stale_runs``: ``<sessionId> <promptId>\\n`` per run marker that outlived its run: the ones ``grok_launch.sh``
  found before it started grok, and the one a root session left at its ``SessionEnd``.
- ``session_id``, ``roots``: the latest root session, and every root session (one per line).
- ``transcript_events.jsonl``: one JSON line per hook of a session in ``roots`` that the transcript streamer places,
  e.g. ``{"type":"turn_end","session_id":"<id>","timestamp":"<UTC>","transcript_size":422,"prompt_id":"<id>",
  "kind":"COMPLETED","native_type":"end_turn"}``. ``type`` is ``session_start``, ``user_prompt``, ``turn_end``,
  ``compaction``, ``subagent_start``, ``tool_start``, ``tool_result`` or ``session_end``, and ``transcript_size`` is
  the size in bytes of the session's transcript file when the hook ran. A ``user_prompt`` carries the payload's
  ``promptId`` and ``prompt``. A ``tool_start`` is the session's ``PreToolUse`` of a ``SPAWN_SUBAGENT_TOOL_NAME``
  call: ``tool_use_id``, ``tool_name`` and ``tool_input`` (grok's ``toolInput``). A ``tool_result`` is a
  ``PostToolUse``, ``PostToolUseFailure`` or ``PermissionDenied`` of the session or of one of its subagents
  (``subagent_session_id``): ``tool_use_id``, ``tool_name``, ``result`` (grok's ``toolResult``, the failure's
  ``error``, or null for a denied call), ``is_truncated``, or ``is_error`` with ``is_permission_denied`` for a denied
  call, and ``duration_ms``.

``<tail>`` is the normalized tail of a user prompt (its lowercased ASCII letters and digits, the last
``NORMALIZED_PROBE_MAX_LENGTH`` of them, possibly none), and ``AUTO_WAKE_TAIL_MARKER`` for a run with no
``UserPromptSubmit``. No normalized tail equals the marker.

Standard library only, compatible with Python 3.9.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import signal
import sys
import time
from collections.abc import Callable
from collections.abc import Generator
from collections.abc import Mapping
from collections.abc import Sequence
from contextlib import contextmanager
from datetime import datetime
from datetime import timezone
from pathlib import Path
from types import FrameType
from typing import Any
from typing import BinaryIO
from typing import Final
from typing import Optional
from urllib.parse import quote

NORMALIZED_PROBE_MAX_LENGTH: Final[int] = 60
AUTO_WAKE_TAIL_MARKER: Final[str] = "<auto-wake>"
_BACKGROUND_SUBAGENT_MARK: Final[str] = "background"
_ENDED_SUBAGENT_MARK: Final[str] = "ended"
SYNC_RUN_FLAG: Final[str] = "--sync-run"
STATE_LOCK_TIMEOUT_SECONDS: Final[float] = 0.5
# The --sync-run call does not hold grok up, so it waits longer.
_COMMAND_STATE_LOCK_TIMEOUT_SECONDS: Final[float] = 10.0
# The shortest delay that re-arms a timer; setitimer treats 0 as cancel.
_MINIMUM_TIMER_DELAY_SECONDS: Final = 0.001

_PLUGIN_DIR_PARTS: Final[tuple[str, ...]] = ("plugin", "grok")
_TURNS_DIRNAME: Final[str] = "turns"
_SUBAGENTS_DIRNAME: Final[str] = "subagents"
STALE_RUNS_FILENAME: Final[str] = "stale_runs"
# A session's run marker, under the plugin directory.
RUN_MARKER_PATH_FORMAT: Final[str] = "home/agent-host/sessions/{session_id}/grok-started-run"
TRANSCRIPT_EVENTS_FILENAME: Final[str] = "transcript_events.jsonl"
# A root session's transcript file, under the plugin directory; grok names the `*` directory after the work dir.
TRANSCRIPT_GLOB_FORMAT: Final[str] = "home/agent-host/projects/*/agent-transcripts/{session_id}/{session_id}.jsonl"
_SESSION_ID_FILENAME: Final[str] = "session_id"
_ROOTS_FILENAME: Final[str] = "roots"
SUBMISSIONS_LOG_FILENAME: Final[str] = "submissions.log"
_STATE_LOCK_FILENAME: Final[str] = "state.lock"
ACTIVE_MARKER_FILENAME: Final[str] = "active"
PERMISSIONS_WAITING_FILENAME: Final[str] = "permissions_waiting"
_IDLE_SINCE_FILENAME: Final[str] = "idle_since"
TURN_END_FILENAME: Final[str] = "turn_end"
SESSION_STARTED_FILENAME: Final[str] = "grok_session_started"
# Set by grok for every command one of its tools runs.
_TOOL_COMMAND_ENVIRONMENT_VARIABLE_NAME: Final[str] = "CURSOR_AGENT"
_HOOK_LOG_PATH_PARTS: Final[tuple[str, ...]] = ("logs", "grok_hooks.log")
_ACTIVITY_EVENTS_PATH_PARTS: Final[tuple[str, ...]] = ("events", "mngr", "activity", "events.jsonl")
_STANDARD_STREAM_DESCRIPTORS: Final[tuple[int, ...]] = (1, 2)

_PERMISSION_NOTIFICATION_TYPES: Final[frozenset[str]] = frozenset({"permission_prompt", "elicitation_dialog"})
_TASK_COMPLETE_NOTIFICATION_TYPE: Final[str] = "task_complete"
_END_TURN_REASON: Final[str] = "end_turn"
_COMPLETED_TURN_END_KIND: Final[str] = "COMPLETED"
_TURN_END_KIND_TOKEN_PREFIX: Final[str] = "kind:"
# The hook's name for the tool that starts a subagent.
SPAWN_SUBAGENT_TOOL_NAME: Final[str] = "spawn_subagent"
_SUBAGENT_TASK_TYPE: Final[str] = "subagent"
# The `type` of grok's result for a call that started a background task, e.g. a `Shell` call with `block_until_ms: 0`.
BACKGROUND_TASK_STARTED_RESULT_TYPE: Final[str] = "BackgroundTaskStarted"
# A background shell's terminal file, under the plugin directory; grok names the `*` directory after the work dir.
TERMINAL_FILE_GLOB_FORMAT: Final[str] = "home/agent-host/projects/*/terminals/{task_id}.txt"
# The line on each side of a terminal file's opening front matter, and its `status` until the command ends.
_TERMINAL_FRONT_MATTER_DELIMITER: Final[str] = "---"
_TERMINAL_RUNNING_STATUS: Final[str] = "running"

# One record file per in-flight background task, under the agent's own state dir, in the format mngr reads.
BACKGROUND_TASK_DIRNAME: Final[str] = "background_tasks"
BACKGROUND_TASK_NAME_PREFIX: Final[str] = "task-"
_RECORD_NAME_DISALLOWED_PATTERN: Final[re.Pattern[str]] = re.compile(r"[^A-Za-z0-9_.-]")
# grok's task types as the BackgroundTaskKind names they stand for.
BACKGROUND_TASK_KIND_BY_TASK_TYPE: Final[Mapping[str, str]] = {
    "shell": "SHELL",
    # A background shell's type in the result of the call that started it.
    "bash": "SHELL",
    _SUBAGENT_TASK_TYPE: "SUBAGENT",
    "monitor": "MONITOR",
}
OTHER_BACKGROUND_TASK_KIND: Final[str] = "OTHER"
# grok's task statuses that end a task; one with any other status is recorded.
_TERMINAL_TASK_STATUSES: Final[frozenset[str]] = frozenset({"completed", "failed", "killed", "cancelled"})

# Session and subagent ids name files, so they must be plain file names.
SAFE_ID_PATTERN: Final[re.Pattern[str]] = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_PROMPT_ID_PATTERN: Final[re.Pattern[str]] = re.compile(r"\A\S{1,256}\Z")
_NON_ALPHANUMERIC_PATTERN: Final[re.Pattern[str]] = re.compile(r"[^a-z0-9]")
_CAMEL_CASE_BOUNDARY_PATTERN: Final[re.Pattern[str]] = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_WHITESPACE_PATTERN: Final[re.Pattern[str]] = re.compile(r"\s+")
_LOG_FIELD_MAX_LENGTH: Final[int] = 160
_LAST_LINE_READ_BYTES: Final[int] = 4096


class GrokHookError(Exception):
    """Base class for the hook handler's errors."""


class StateLockTimeoutError(GrokHookError, TimeoutError):
    """Raised when the state lock is not acquired within the invocation's lock timeout."""


class MalformedHookPayloadError(GrokHookError, ValueError):
    """Raised when the hook payload on stdin is not a JSON object."""


def normalized_prompt_tail(prompt: str) -> str:
    return _NON_ALPHANUMERIC_PATTERN.sub("", prompt.lower())[-NORMALIZED_PROBE_MAX_LENGTH:]


def _utc_timestamp(now: datetime) -> str:
    return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond:06d}000Z"


def _plugin_dir(state_dir: Path) -> Path:
    return state_dir.joinpath(*_PLUGIN_DIR_PARTS)


def _turn_path(state_dir: Path, session_id: str) -> Path:
    return _plugin_dir(state_dir) / _TURNS_DIRNAME / session_id


def _subagent_path(state_dir: Path, subagent_id: str) -> Path:
    return _plugin_dir(state_dir) / _SUBAGENTS_DIRNAME / subagent_id


def _session_ids_with_a_turn(state_dir: Path) -> list[str]:
    return _visible_entry_names(_plugin_dir(state_dir) / _TURNS_DIRNAME)


def _run_marker_path(state_dir: Path, session_id: str) -> Path:
    return _plugin_dir(state_dir) / RUN_MARKER_PATH_FORMAT.format(session_id=session_id)


def _read_lines(path: Path) -> list[str]:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return []
    return [line.strip() for line in text.splitlines() if line.strip() != ""]


def _read_first_line(path: Path) -> Optional[str]:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return None
    return text.split("\n", 1)[0].strip()


def _find_last_line(path: Path, is_wanted: Callable[[str], bool]) -> str:
    """The last non-blank line of ``path`` that ``is_wanted`` accepts, stripped; empty when none does."""
    try:
        with open(path, "rb") as handle:
            position = handle.seek(0, os.SEEK_END)
            # The first line of what is read so far, which an earlier read may continue.
            line_start = b""
            while position > 0:
                read_size = min(_LAST_LINE_READ_BYTES, position)
                position -= read_size
                handle.seek(position)
                lines = (handle.read(read_size) + line_start).split(b"\n")
                line_start = lines[0]
                for line in reversed(lines[1:]):
                    text = line.decode("utf-8", errors="replace").strip()
                    if text != "" and is_wanted(text):
                        return text
    except FileNotFoundError:
        return ""
    text = line_start.decode("utf-8", errors="replace").strip()
    return text if text != "" and is_wanted(text) else ""


def _read_last_line(path: Path) -> str:
    """The last non-blank line of ``path``, stripped; empty when there is none."""
    return _find_last_line(path, lambda line: True)


def _write_text_atomically(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary_path.write_text(text, encoding="utf-8")
    os.replace(temporary_path, path)


def _append_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "ab", buffering=0) as handle:
        handle.write(text.encode("utf-8"))


def _append_line(path: Path, line: str) -> None:
    """Append ``line`` and a newline, first ending a last line that an interrupted write left without one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+b", buffering=0) as handle:
        size = handle.seek(0, os.SEEK_END)
        handle.seek(max(size - 1, 0))
        line_start = b"\n" if size > 0 and handle.read(1) != b"\n" else b""
        handle.write(line_start + line.encode("utf-8") + b"\n")


def _touch(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()


def _remove_file(path: Path) -> bool:
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    return True


def _visible_entry_names(directory: Path) -> list[str]:
    try:
        names = os.listdir(directory)
    except FileNotFoundError:
        return []
    return sorted(name for name in names if not name.startswith("."))


def _payload_field_text(payload: Mapping[str, Any], key: str) -> str:
    value = payload.get(key)
    return value if isinstance(value, str) else ""


def _payload_text(payload: Mapping[str, Any], camel_key: str, snake_key: str) -> str:
    return _payload_field_text(payload, camel_key) or _payload_field_text(payload, snake_key)


def _payload_id(payload: Mapping[str, Any], camel_key: str, snake_key: str) -> Optional[str]:
    value = _payload_text(payload, camel_key, snake_key)
    return value if SAFE_ID_PATTERN.match(value) else None


def _payload_session_id(payload: Mapping[str, Any]) -> Optional[str]:
    return _payload_id(payload, "sessionId", "session_id")


def _payload_prompt_id(payload: Mapping[str, Any]) -> Optional[str]:
    value = _payload_text(payload, "promptId", "prompt_id")
    return value if _PROMPT_ID_PATTERN.match(value) else None


def _is_subagent_payload(payload: Mapping[str, Any]) -> bool:
    return _payload_text(payload, "subagentType", "subagent_type") != ""


def snake_case_event_name(event_name: str) -> str:
    """The name HOOK_EVENT_HANDLERS keys an event by: ``PostToolUseFailure`` -> ``post_tool_use_failure``."""
    return _CAMEL_CASE_BOUNDARY_PATTERN.sub("_", event_name).lower()


def _hook_event_name(payload: Mapping[str, Any], environ: Mapping[str, str]) -> str:
    raw_name = _payload_text(payload, "hookEventName", "hook_event_name") or environ.get("GROK_HOOK_EVENT", "")
    return snake_case_event_name(raw_name)


def _parse_payload(raw_payload: bytes) -> Mapping[str, Any]:
    try:
        payload = json.loads(raw_payload)
    except ValueError as error:
        raise MalformedHookPayloadError(f"hook payload is not JSON ({len(raw_payload)} bytes)") from error
    if not isinstance(payload, dict):
        raise MalformedHookPayloadError(f"hook payload is a JSON {type(payload).__name__}, not an object")
    return payload


def _raise_state_lock_timeout(signal_number: int, frame: Optional[FrameType]) -> None:
    raise StateLockTimeoutError("state lock not acquired within the lock timeout")


@contextmanager
def _state_lock_timeout_alarm(timeout_seconds: float) -> Generator[None, None, None]:
    previous_handler = signal.signal(signal.SIGALRM, _raise_state_lock_timeout)
    previous_delay, previous_interval = signal.setitimer(signal.ITIMER_REAL, timeout_seconds)
    started_at = time.monotonic()
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_handler)
        if previous_delay > 0:
            remaining_delay = max(previous_delay - (time.monotonic() - started_at), _MINIMUM_TIMER_DELAY_SECONDS)
            signal.setitimer(signal.ITIMER_REAL, remaining_delay, previous_interval)


@contextmanager
def _held_state_lock(state_dir: Path, timeout_seconds: float) -> Generator[None, None, None]:
    """Hold the exclusive state lock; the kernel releases it when the file closes or the process dies."""
    lock_path = _plugin_dir(state_dir) / _STATE_LOCK_FILENAME
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a") as lock_file:
        with _state_lock_timeout_alarm(timeout_seconds):
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        yield


def _append_activity_event(host_dir: str, now: datetime) -> str:
    if host_dir == "":
        return " activity-event:no-host-dir"
    event = {
        "source": "mngr/activity",
        "type": "activity",
        "event_id": "evt-" + os.urandom(16).hex(),
        "timestamp": _utc_timestamp(now),
    }
    _append_text(Path(host_dir).joinpath(*_ACTIVITY_EVENTS_PATH_PARTS), json.dumps(event) + "\n")
    return ""


def _with_native_type(line: str, native_type: str) -> str:
    """``line`` with ``native_type`` appended as a ``native_type:<percent-encoded>`` token, unless it is empty."""
    encoded_native_type = quote(native_type, safe="", errors="replace")
    return f"{line} native_type:{encoded_native_type}" if encoded_native_type else line


def _write_turn_end(
    state_dir: Path, session_id: str, prompt_id: str, kind: str, native_type: str, now: datetime
) -> str:
    """Record how ``prompt_id``'s turn ended, e.g. ``ended:1792575895 kind:FAILED``, if it is the newest root turn."""
    newest_prompt_id = (
        _read_first_line(_turn_path(state_dir, session_id))
        or _read_last_line(_plugin_dir(state_dir) / SUBMISSIONS_LOG_FILENAME).partition(" ")[0]
    )
    if newest_prompt_id != prompt_id:
        return " turn_end:skipped-not-latest-prompt"
    line = _with_native_type(f"ended:{int(now.timestamp())} kind:{kind}", native_type)
    _write_text_atomically(state_dir / TURN_END_FILENAME, line + "\n")
    return f" turn_end:{kind}"


def _read_turn_end_kind(state_dir: Path) -> Optional[str]:
    """The kind on the ``turn_end`` line, e.g. ``COMPLETED``; None when no turn end is recorded."""
    for token in (_read_first_line(state_dir / TURN_END_FILENAME) or "").split(" "):
        if token.startswith(_TURN_END_KIND_TOKEN_PREFIX):
            return token[len(_TURN_END_KIND_TOKEN_PREFIX) :]
    return None


def _read_transcript_size(state_dir: Path, session_id: str) -> int:
    """The size in bytes of a root session's transcript file; 0 when grok has not written one."""
    transcript_paths = sorted(_plugin_dir(state_dir).glob(TRANSCRIPT_GLOB_FORMAT.format(session_id=session_id)))
    try:
        return transcript_paths[0].stat().st_size if transcript_paths else 0
    except FileNotFoundError:
        return 0


def _append_transcript_event(
    state_dir: Path, session_id: str, event_type: str, fields: Mapping[str, Any], now: datetime
) -> None:
    """Append one record of a known root session's hook to the file the transcript streamer reads."""
    if not _is_known_root(state_dir, session_id):
        return
    event = {
        "type": event_type,
        "session_id": session_id,
        "timestamp": _utc_timestamp(now),
        "transcript_size": _read_transcript_size(state_dir, session_id),
        **fields,
    }
    _append_line(_plugin_dir(state_dir) / TRANSCRIPT_EVENTS_FILENAME, json.dumps(event, separators=(",", ":")))


def _record_turn_end(
    state_dir: Path, session_id: str, prompt_id: str, kind: str, native_type: str, error_details: str, now: datetime
) -> str:
    """Record how grok reported ``prompt_id``'s root turn ended, for `mngr list` and for the transcript."""
    fields = {"prompt_id": prompt_id, "kind": kind, "native_type": native_type}
    if error_details:
        fields["error_details"] = error_details
    _append_transcript_event(state_dir, session_id, "turn_end", fields, now)
    return _write_turn_end(state_dir, session_id, prompt_id, kind, native_type, now)


def _recompute_active_marker(state_dir: Path, host_dir: str, now: datetime) -> str:
    plugin_dir = _plugin_dir(state_dir)
    turn_ids = _session_ids_with_a_turn(state_dir)
    # A background subagent is a recorded task outside any turn, and can hold a dialog after the marker is off.
    has_work = bool(turn_ids or _foreground_subagent_ids(state_dir))
    can_hold_a_dialog = bool(turn_ids or _visible_entry_names(plugin_dir / _SUBAGENTS_DIRNAME))
    active_path = state_dir / ACTIVE_MARKER_FILENAME
    was_active = active_path.exists()
    if has_work and not was_active:
        _touch(active_path)
        _remove_file(state_dir / _IDLE_SINCE_FILENAME)
        return " active:on" + _append_activity_event(host_dir, now)
    elif not has_work and was_active:
        _remove_file(active_path)
        if not can_hold_a_dialog:
            _remove_file(state_dir / PERMISSIONS_WAITING_FILENAME)
        _write_text_atomically(state_dir / _IDLE_SINCE_FILENAME, _utc_timestamp(now) + "\n")
        return " active:off" + _append_activity_event(host_dir, now)
    elif not has_work:
        if not can_hold_a_dialog:
            _remove_file(state_dir / PERMISSIONS_WAITING_FILENAME)
        return ""
    else:
        return ""


def _foreground_subagent_ids(state_dir: Path) -> list[str]:
    """The subagents running inside a turn, which hold the turn marker open; one a parent's Stop listed does not."""
    plugin_dir = _plugin_dir(state_dir)
    foreground = []
    for subagent_id in _visible_entry_names(plugin_dir / _SUBAGENTS_DIRNAME):
        lines = _read_lines(_subagent_path(state_dir, subagent_id))
        if _BACKGROUND_SUBAGENT_MARK not in lines[1:]:
            foreground.append(subagent_id)
    return foreground


def _read_run_marker(state_dir: Path, session_id: str) -> Optional[str]:
    """The promptId of the run grok has in progress in a session, or None when it has none."""
    prompt_id = _read_first_line(_run_marker_path(state_dir, session_id)) or ""
    if not _PROMPT_ID_PATTERN.match(prompt_id):
        return None
    if f"{session_id} {prompt_id}" in _read_lines(_plugin_dir(state_dir) / STALE_RUNS_FILENAME):
        return None
    return prompt_id


def _start_turn(state_dir: Path, session_id: str, prompt_id: str, tail: str) -> None:
    _write_text_atomically(_turn_path(state_dir, session_id), f"{prompt_id}\n{tail}\n")
    _remove_file(state_dir / TURN_END_FILENAME)
    _clear_session_permission_waiting(state_dir, session_id)


def _end_turn(state_dir: Path, session_id: str) -> None:
    turn_path = _turn_path(state_dir, session_id)
    turn_lines = _read_lines(turn_path)
    if turn_lines[1:] == [AUTO_WAKE_TAIL_MARKER]:
        _append_line(_plugin_dir(state_dir) / SUBMISSIONS_LOG_FILENAME, f"{turn_lines[0]} {AUTO_WAKE_TAIL_MARKER}")
    _remove_file(turn_path)
    if _visible_entry_names(_plugin_dir(state_dir) / _SUBAGENTS_DIRNAME):
        _clear_session_permission_waiting(state_dir, session_id)
    else:
        _remove_file(state_dir / PERMISSIONS_WAITING_FILENAME)


def _is_prompt_submission_line(line: str) -> bool:
    return line.partition(" ")[2] != AUTO_WAKE_TAIL_MARKER


def _read_submitted_tail(state_dir: Path, prompt_id: str) -> str:
    """``prompt_id``'s tail on ``submissions.log`` when it is the latest prompt submitted, else AUTO_WAKE_TAIL_MARKER.

    A prompt whose ``UserPromptSubmit`` ran before its run started is the log's last line but for the lines of runs
    without one that ended since.
    """
    submitted_prompt_id, _, submitted_tail = _find_last_line(
        _plugin_dir(state_dir) / SUBMISSIONS_LOG_FILENAME, _is_prompt_submission_line
    ).partition(" ")
    return submitted_tail if submitted_prompt_id == prompt_id else AUTO_WAKE_TAIL_MARKER


def _sync_run_marker(state_dir: Path, host_dir: str, session_id: str, now: datetime) -> str:
    """Bring ``turns/<session_id>`` in line with the session's run marker; empty when it already is."""
    marker_prompt_id = _read_run_marker(state_dir, session_id)
    recorded_prompt_id = _read_first_line(_turn_path(state_dir, session_id)) or None
    if marker_prompt_id == recorded_prompt_id:
        return ""
    changes = []
    if recorded_prompt_id is not None:
        _end_turn(state_dir, session_id)
        # Ahead of the recompute, so no probe sees the marker off before the records go.
        ended_outcome = _remove_ended_subagents(state_dir, _session_ids_with_a_turn(state_dir))
        changes.append(f"turn-ended={recorded_prompt_id}" + ended_outcome)
    if marker_prompt_id is not None:
        _start_turn(state_dir, session_id, marker_prompt_id, _read_submitted_tail(state_dir, marker_prompt_id))
        changes.append(f"turn-started={marker_prompt_id}")
    return " ".join(changes) + _recompute_active_marker(state_dir, host_dir, now)


def _is_known_root(state_dir: Path, session_id: str) -> bool:
    return session_id in _read_lines(_plugin_dir(state_dir) / _ROOTS_FILENAME)


def _remove_subagents_of_parent(state_dir: Path, parent_id: str) -> int:
    removed_count = 0
    for subagent_id in _visible_entry_names(_plugin_dir(state_dir) / _SUBAGENTS_DIRNAME):
        subagent_path = _subagent_path(state_dir, subagent_id)
        if _read_first_line(subagent_path) == parent_id and _remove_file(subagent_path):
            removed_count += 1
    return removed_count


def _end_root_session(state_dir: Path, host_dir: str, session_id: str, now: datetime) -> str:
    is_turn_removed = _remove_file(_turn_path(state_dir, session_id))
    left_prompt_id = _read_run_marker(state_dir, session_id)
    if left_prompt_id is not None:
        _append_line(_plugin_dir(state_dir) / STALE_RUNS_FILENAME, f"{session_id} {left_prompt_id}")
    removed_subagent_count = _remove_subagents_of_parent(state_dir, session_id)
    _remove_ended_subagents(state_dir, ())
    # The records this session wrote name tasks inside it.
    _clear_background_task_records(state_dir, ())
    _clear_session_permission_waiting(state_dir, session_id)
    outcome = f"root:end turn-removed={str(is_turn_removed).lower()} subagents-removed={removed_subagent_count}"
    return outcome + _recompute_active_marker(state_dir, host_dir, now)


def _running_subagent_ids(background_tasks: Sequence[Any]) -> frozenset[str]:
    return frozenset(
        task["id"]
        for task in background_tasks
        if isinstance(task, dict) and task.get("type") == _SUBAGENT_TASK_TYPE and isinstance(task.get("id"), str)
    )


def _record_dir(state_dir: Path) -> Path:
    return state_dir / BACKGROUND_TASK_DIRNAME


def _record_name_of(task_id: str) -> str:
    return BACKGROUND_TASK_NAME_PREFIX + _RECORD_NAME_DISALLOWED_PATTERN.sub("_", task_id)


def _drop_background_task_record(state_dir: Path, task_id: str) -> bool:
    """Remove the record of a task that has ended; whether there was one."""
    return _remove_file(_record_dir(state_dir) / _record_name_of(task_id))


def _in_flight_tasks(background_tasks: Sequence[Any]) -> list[dict[str, Any]]:
    """Every background task still in flight, whatever its kind."""
    tasks = []
    for task in background_tasks:
        if not isinstance(task, dict) or not isinstance(task.get("id"), str) or task["id"] == "":
            continue
        if str(task.get("status") or "") in _TERMINAL_TASK_STATUSES:
            continue
        tasks.append(task)
    return tasks


def _record_line_of(task: Mapping[str, Any], seen_at: int) -> str:
    """A record's first line, e.g. ``seen:1792575895 kind:SHELL native_type:shell``."""
    task_type = str(task.get("type") or "")
    line = f"seen:{seen_at} kind:{BACKGROUND_TASK_KIND_BY_TASK_TYPE.get(task_type, OTHER_BACKGROUND_TASK_KIND)}"
    return _with_native_type(line, task_type)


def _clear_background_task_records(state_dir: Path, kept_record_names: Sequence[str]) -> str:
    """Drop every record under this writer's own prefix but ``kept_record_names``."""
    record_dir = _record_dir(state_dir)
    for record_name in _visible_entry_names(record_dir):
        if record_name.startswith(BACKGROUND_TASK_NAME_PREFIX) and record_name not in kept_record_names:
            _remove_file(record_dir / record_name)
    return " background_tasks=0"


def _write_background_task_records(state_dir: Path, background_tasks: Sequence[Any], now: datetime) -> str:
    """Rewrite this writer's record set but the ended subagents' records, one per in-flight task, each seen now."""
    ended_record_names = [_record_name_of(subagent_id) for subagent_id in _ended_subagent_ids(state_dir)]
    cleared_outcome = _clear_background_task_records(state_dir, ended_record_names)
    tasks = _in_flight_tasks(background_tasks)
    if not tasks:
        return cleared_outcome
    seen_at = int(now.timestamp())
    record_dir = _record_dir(state_dir)
    for task in tasks:
        _write_text_atomically(record_dir / _record_name_of(task["id"]), _record_line_of(task, seen_at) + "\n")
    return f" background_tasks={len(tasks)}"


def _record_started_background_task(state_dir: Path, payload: Mapping[str, Any], now: datetime) -> str:
    """Record the task a root session's call started in the background, from grok's result for the call."""
    result = payload.get("toolResult")
    if _is_subagent_payload(payload) or not isinstance(result, dict):
        return ""
    if result.get("type") != BACKGROUND_TASK_STARTED_RESULT_TYPE:
        return ""
    task = {"id": result.get("task_id"), "type": result.get("task_type"), "status": result.get("status")}
    if not _in_flight_tasks([task]):
        return ""
    record_name = _record_name_of(task["id"])
    _write_text_atomically(_record_dir(state_dir) / record_name, _record_line_of(task, int(now.timestamp())) + "\n")
    return f" background_task:{record_name}"


def _read_terminal_status(path: Path) -> Optional[str]:
    """The ``status`` in the front matter of grok's terminal file, e.g. ``running``; None when it has none."""
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            if handle.readline().strip() != _TERMINAL_FRONT_MATTER_DELIMITER:
                return None
            for line in handle:
                if line.strip() == _TERMINAL_FRONT_MATTER_DELIMITER:
                    return None
                key, separator, value = line.partition(":")
                if separator and key == "status":
                    return value.strip()
    except FileNotFoundError:
        return None
    return None


def _is_ended_in_terminal_file(state_dir: Path, task_id: str) -> bool:
    """Whether grok keeps a terminal file for the task and each one reports a status other than running."""
    terminal_paths = _plugin_dir(state_dir).glob(TERMINAL_FILE_GLOB_FORMAT.format(task_id=task_id))
    statuses = [_read_terminal_status(path) for path in terminal_paths]
    return bool(statuses) and all(status not in (None, _TERMINAL_RUNNING_STATUS) for status in statuses)


def _drop_ended_background_task_records(state_dir: Path, host_dir: str, now: datetime) -> str:
    """Drop each record of this writer whose task grok's terminal file reports ended, with an activity event if any."""
    record_dir = _record_dir(state_dir)
    dropped_count = 0
    for record_name in _visible_entry_names(record_dir):
        if not record_name.startswith(BACKGROUND_TASK_NAME_PREFIX):
            continue
        task_id = record_name[len(BACKGROUND_TASK_NAME_PREFIX) :]
        if _is_ended_in_terminal_file(state_dir, task_id) and _remove_file(record_dir / record_name):
            dropped_count += 1
    outcome = f"background_tasks-ended={dropped_count}"
    if dropped_count == 0:
        return outcome
    return outcome + _append_activity_event(host_dir, now)


def _reconcile_subagents_with_snapshot(state_dir: Path, parent_id: str, running_subagent_ids: frozenset[str]) -> str:
    """Drop the parent's running subagents absent from its Stop snapshot and mark the listed ones as background work."""
    pruned_count = 0
    marked_count = 0
    for subagent_id in _visible_entry_names(_plugin_dir(state_dir) / _SUBAGENTS_DIRNAME):
        subagent_path = _subagent_path(state_dir, subagent_id)
        lines = _read_lines(subagent_path)
        if not lines or lines[0] != parent_id or _ENDED_SUBAGENT_MARK in lines[1:]:
            continue
        if subagent_id not in running_subagent_ids:
            _remove_file(subagent_path)
            pruned_count += 1
        elif _BACKGROUND_SUBAGENT_MARK not in lines[1:]:
            _write_text_atomically(subagent_path, f"{parent_id}\n{_BACKGROUND_SUBAGENT_MARK}\n")
            marked_count += 1
        else:
            pass
    return f"subagents-pruned={pruned_count} subagents-marked-background={marked_count}"


def _handle_session_start(state_dir: Path, host_dir: str, payload: Mapping[str, Any], now: datetime) -> str:
    session_id = _payload_session_id(payload)
    if session_id is None:
        return "ignored:no-session-id"
    if _is_subagent_payload(payload):
        return "ignored:subagent-session"
    plugin_dir = _plugin_dir(state_dir)
    _write_text_atomically(plugin_dir / _SESSION_ID_FILENAME, session_id + "\n")
    is_new_root = not _is_known_root(state_dir, session_id)
    if is_new_root:
        _append_text(plugin_dir / _ROOTS_FILENAME, session_id + "\n")
    _touch(state_dir / SESSION_STARTED_FILENAME)
    _append_transcript_event(
        state_dir, session_id, "session_start", {"source": _payload_field_text(payload, "source")}, now
    )
    # The tasks these stood for were processes the restart killed.
    _remove_ended_subagents(state_dir, ())
    record_outcome = _clear_background_task_records(state_dir, ())
    return ("root:new" if is_new_root else "root:known") + record_outcome


def _handle_user_prompt_submit(state_dir: Path, host_dir: str, payload: Mapping[str, Any], now: datetime) -> str:
    session_id = _payload_session_id(payload)
    prompt_id = _payload_prompt_id(payload)
    if session_id is None or prompt_id is None:
        return "ignored:no-session-or-prompt-id"
    if _is_subagent_payload(payload):
        return "ignored:subagent-prompt"
    prompt = _payload_field_text(payload, "prompt")
    tail = normalized_prompt_tail(prompt)
    turn_path = _turn_path(state_dir, session_id)
    is_turn_in_flight = _read_first_line(turn_path) == prompt_id
    if is_turn_in_flight:
        _write_text_atomically(turn_path, f"{prompt_id}\n{tail}\n")
    _append_transcript_event(state_dir, session_id, "user_prompt", {"prompt_id": prompt_id, "prompt": prompt}, now)
    # Appended last, so a probe that sees this line also sees the turn's marker whenever the run marker named it.
    _append_line(_plugin_dir(state_dir) / SUBMISSIONS_LOG_FILENAME, f"{prompt_id} {tail}")
    return "prompt:submitted" if is_turn_in_flight else "prompt:submitted-without-a-run"


def _handle_stop(state_dir: Path, host_dir: str, payload: Mapping[str, Any], now: datetime) -> str:
    session_id = _payload_session_id(payload)
    reason = _payload_field_text(payload, "reason")
    if session_id is None or _is_subagent_payload(payload):
        return "ignored:not-a-root-session"
    if reason != _END_TURN_REASON:
        return f"ignored:reason={reason or '-'}"
    raw_background_tasks = payload.get("backgroundTasks")
    background_tasks = raw_background_tasks if isinstance(raw_background_tasks, list) else []
    reconcile_outcome = _reconcile_subagents_with_snapshot(
        state_dir, session_id, _running_subagent_ids(background_tasks)
    )
    ended_outcome = _remove_ended_subagents(state_dir, _session_ids_with_a_turn(state_dir))
    # Ahead of the recompute, so no probe sees the marker off before the records land.
    record_outcome = _write_background_task_records(state_dir, background_tasks, now)
    prompt_id = _payload_prompt_id(payload)
    turn_end_outcome = (
        ""
        if prompt_id is None
        else _record_turn_end(state_dir, session_id, prompt_id, _COMPLETED_TURN_END_KIND, reason, "", now)
    )
    recompute_outcome = _recompute_active_marker(state_dir, host_dir, now)
    event_outcome = _append_activity_event(host_dir, now) if ended_outcome else ""
    outcome = f"stop {reconcile_outcome}" + ended_outcome + record_outcome + recompute_outcome + turn_end_outcome
    return outcome + event_outcome


def _end_subagent(state_dir: Path, host_dir: str, subagent_id: str, now: datetime) -> str:
    is_removed = _remove_file(_subagent_path(state_dir, subagent_id))
    is_record_dropped = _drop_background_task_record(state_dir, subagent_id)
    _clear_session_permission_waiting(state_dir, subagent_id)
    outcome = "subagent:end" if is_removed else "ignored:unknown-subagent"
    flip_outcome = _recompute_active_marker(state_dir, host_dir, now)
    event_outcome = _append_activity_event(host_dir, now) if is_record_dropped and not flip_outcome else ""
    return outcome + flip_outcome + event_outcome


def _ended_subagent_ids(state_dir: Path) -> list[str]:
    """The subagents whose session ended with their record kept."""
    return [
        subagent_id
        for subagent_id in _visible_entry_names(_plugin_dir(state_dir) / _SUBAGENTS_DIRNAME)
        if _ENDED_SUBAGENT_MARK in _read_lines(_subagent_path(state_dir, subagent_id))[1:]
    ]


def _remove_ended_subagents(state_dir: Path, kept_parent_ids: Sequence[str]) -> str:
    """Remove each ended subagent and its record but those of ``kept_parent_ids``; empty when none goes."""
    removed_count = 0
    for subagent_id in _ended_subagent_ids(state_dir):
        subagent_path = _subagent_path(state_dir, subagent_id)
        if _read_first_line(subagent_path) not in kept_parent_ids:
            _drop_background_task_record(state_dir, subagent_id)
            _remove_file(subagent_path)
            removed_count += 1
    return f" ended-subagents-removed={removed_count}" if removed_count else ""


def _is_followed_by_a_run_in_its_parent(state_dir: Path, subagent_id: str, lines: Sequence[str]) -> bool:
    """Whether a subagent whose session ended is a recorded background one that no Ctrl+C or failed turn stopped."""
    if _BACKGROUND_SUBAGENT_MARK not in lines[1:]:
        return False
    if not (_record_dir(state_dir) / _record_name_of(subagent_id)).exists():
        return False
    return _turn_path(state_dir, lines[0]).exists() or _read_turn_end_kind(state_dir) == _COMPLETED_TURN_END_KIND


def _end_subagent_session(state_dir: Path, host_dir: str, subagent_id: str, now: datetime) -> str:
    """End a subagent at its ``SessionEnd``, keeping its record when grok follows it with a run in its parent."""
    subagent_path = _subagent_path(state_dir, subagent_id)
    lines = _read_lines(subagent_path)
    if not _is_followed_by_a_run_in_its_parent(state_dir, subagent_id, lines):
        return _end_subagent(state_dir, host_dir, subagent_id, now)
    _write_text_atomically(subagent_path, f"{lines[0]}\n{_BACKGROUND_SUBAGENT_MARK}\n{_ENDED_SUBAGENT_MARK}\n")
    _clear_session_permission_waiting(state_dir, subagent_id)
    return "subagent:awaits-parent-run" + _recompute_active_marker(state_dir, host_dir, now)


def _record_root_turn_report(
    state_dir: Path,
    host_dir: str,
    payload: Mapping[str, Any],
    kind: str,
    native_type: str,
    error_details: str,
    now: datetime,
) -> str:
    """Record a root session's ``StopFailure`` or ``StopCancelled``: the ended subagents it removes and its turn end."""
    session_id = _payload_session_id(payload)
    prompt_id = _payload_prompt_id(payload)
    if session_id is None:
        return "ignored:no-session-id"
    ended_outcome = _remove_ended_subagents(state_dir, _session_ids_with_a_turn(state_dir))
    turn_end_outcome = (
        ""
        if prompt_id is None
        else _record_turn_end(state_dir, session_id, prompt_id, kind, native_type, error_details, now)
    )
    event_outcome = _append_activity_event(host_dir, now) if ended_outcome else ""
    report_outcome = "ignored:no-prompt-id" if prompt_id is None else "root-session"
    return report_outcome + ended_outcome + turn_end_outcome + event_outcome


def _handle_stop_failure(state_dir: Path, host_dir: str, payload: Mapping[str, Any], now: datetime) -> str:
    """End a failed subagent, or record a failed root turn, which ends with its run marker."""
    session_id = _payload_session_id(payload)
    if session_id is not None and _is_subagent_payload(payload):
        return _end_subagent(state_dir, host_dir, session_id, now)
    error = _payload_field_text(payload, "error")
    error_details = _payload_field_text(payload, "errorDetails")
    return _record_root_turn_report(state_dir, host_dir, payload, "FAILED", error, error_details, now)


def _handle_stop_cancelled(state_dir: Path, host_dir: str, payload: Mapping[str, Any], now: datetime) -> str:
    session_id = _payload_session_id(payload)
    if session_id is not None and _is_subagent_payload(payload):
        return _end_subagent(state_dir, host_dir, session_id, now)
    reason = _payload_field_text(payload, "reason")
    return _record_root_turn_report(state_dir, host_dir, payload, "INTERRUPTED", reason, "", now)


def _handle_subagent_start(state_dir: Path, host_dir: str, payload: Mapping[str, Any], now: datetime) -> str:
    parent_id = _payload_session_id(payload)
    subagent_id = _payload_id(payload, "subagentId", "subagent_id")
    if parent_id is None or subagent_id is None:
        return "ignored:no-session-or-subagent-id"
    subagent_path = _subagent_path(state_dir, subagent_id)
    is_ended = subagent_id in _ended_subagent_ids(state_dir)
    if subagent_path.exists() and not is_ended:
        return "subagent:known" + _recompute_active_marker(state_dir, host_dir, now)
    if is_ended:
        _drop_background_task_record(state_dir, subagent_id)
    subagent_fields = {
        "subagent_id": subagent_id,
        "subagent_type": _payload_text(payload, "subagentType", "subagent_type"),
    }
    _append_transcript_event(state_dir, parent_id, "subagent_start", subagent_fields, now)
    _write_text_atomically(subagent_path, parent_id + "\n")
    return "subagent:start" + _recompute_active_marker(state_dir, host_dir, now)


def _handle_session_end(state_dir: Path, host_dir: str, payload: Mapping[str, Any], now: datetime) -> str:
    session_id = _payload_session_id(payload)
    if session_id is None:
        return "ignored:no-session-id"
    if _is_subagent_payload(payload):
        return _end_subagent_session(state_dir, host_dir, session_id, now)
    _append_transcript_event(state_dir, session_id, "session_end", {}, now)
    return _end_root_session(state_dir, host_dir, session_id, now)


def _record_permission_waiting(state_dir: Path, session_id: Optional[str]) -> None:
    waiting_path = state_dir / PERMISSIONS_WAITING_FILENAME
    waiting_session_ids = _read_lines(waiting_path)
    if session_id is None or session_id in waiting_session_ids:
        _touch(waiting_path)
    else:
        _write_text_atomically(waiting_path, "".join(f"{waiting}\n" for waiting in [*waiting_session_ids, session_id]))


def _handle_notification(state_dir: Path, host_dir: str, payload: Mapping[str, Any], now: datetime) -> str:
    notification_type = _payload_text(payload, "notificationType", "notification_type")
    if notification_type in _PERMISSION_NOTIFICATION_TYPES:
        _record_permission_waiting(state_dir, _payload_session_id(payload))
        return "permissions:waiting"
    elif notification_type == _TASK_COMPLETE_NOTIFICATION_TYPE:
        return _drop_ended_background_task_records(state_dir, host_dir, now)
    else:
        return f"ignored:notification={notification_type or '-'}"


def _handle_permission_resolved(state_dir: Path, host_dir: str, payload: Mapping[str, Any], now: datetime) -> str:
    return _clear_session_permission_waiting(state_dir, _payload_session_id(payload))


def _record_tool_result(
    state_dir: Path, payload: Mapping[str, Any], result_fields: Mapping[str, Any], now: datetime
) -> None:
    """Record a tool call's result for the transcript, under the root session it or its subagent session ran in."""
    session_id = _payload_session_id(payload)
    tool_use_id = _payload_text(payload, "toolUseId", "tool_use_id")
    if session_id is None or tool_use_id == "":
        return
    fields: dict[str, Any] = {
        "tool_use_id": tool_use_id,
        "tool_name": _payload_text(payload, "toolName", "tool_name"),
        **result_fields,
    }
    duration_ms = payload.get("durationMs")
    if isinstance(duration_ms, int) and not isinstance(duration_ms, bool):
        fields["duration_ms"] = duration_ms
    root_session_id = session_id
    if _is_subagent_payload(payload):
        root_session_id = _read_first_line(_subagent_path(state_dir, session_id)) or ""
        fields["subagent_session_id"] = session_id
    _append_transcript_event(state_dir, root_session_id, "tool_result", fields, now)


def _handle_pre_tool_use(state_dir: Path, host_dir: str, payload: Mapping[str, Any], now: datetime) -> str:
    """Record a subagent spawn's start for the transcript: grok's transcript does not always hold the spawn's line
    while the subagent runs, and in some runs gets it only as a foreground subagent ends."""
    session_id = _payload_session_id(payload)
    tool_use_id = _payload_text(payload, "toolUseId", "tool_use_id")
    tool_name = _payload_text(payload, "toolName", "tool_name")
    is_root_spawn = tool_name == SPAWN_SUBAGENT_TOOL_NAME and not _is_subagent_payload(payload)
    if session_id is None or tool_use_id == "" or not is_root_spawn:
        return "tool:starting"
    fields = {"tool_use_id": tool_use_id, "tool_name": tool_name, "tool_input": payload.get("toolInput")}
    _append_transcript_event(state_dir, session_id, "tool_start", fields, now)
    return "tool:spawn-starting"


def _handle_post_tool_use(state_dir: Path, host_dir: str, payload: Mapping[str, Any], now: datetime) -> str:
    result_fields = {"result": payload.get("toolResult"), "is_truncated": payload.get("toolResultTruncated") is True}
    _record_tool_result(state_dir, payload, result_fields, now)
    record_outcome = _record_started_background_task(state_dir, payload, now)
    return _handle_permission_resolved(state_dir, host_dir, payload, now) + record_outcome


def _handle_post_tool_use_failure(state_dir: Path, host_dir: str, payload: Mapping[str, Any], now: datetime) -> str:
    _record_tool_result(state_dir, payload, {"result": payload.get("error"), "is_error": True}, now)
    return _handle_permission_resolved(state_dir, host_dir, payload, now)


def _handle_permission_denied(state_dir: Path, host_dir: str, payload: Mapping[str, Any], now: datetime) -> str:
    _record_tool_result(state_dir, payload, {"result": None, "is_error": True, "is_permission_denied": True}, now)
    return _handle_permission_resolved(state_dir, host_dir, payload, now)


def _clear_session_permission_waiting(state_dir: Path, session_id: Optional[str]) -> str:
    """Remove the session's line from permissions_waiting; an id-less marker or event removes the whole marker."""
    waiting_path = state_dir / PERMISSIONS_WAITING_FILENAME
    waiting_session_ids = _read_lines(waiting_path)
    remaining_session_ids = [waiting for waiting in waiting_session_ids if waiting != session_id]
    if session_id is None or not waiting_session_ids or not remaining_session_ids:
        is_removed = _remove_file(waiting_path)
        return "permissions:cleared" if is_removed else "permissions:none"
    elif session_id not in waiting_session_ids:
        return "permissions:kept-other-session"
    else:
        _write_text_atomically(waiting_path, "".join(f"{waiting}\n" for waiting in remaining_session_ids))
        return "permissions:cleared-session"


def _record_compaction(state_dir: Path, payload: Mapping[str, Any], phase: str, now: datetime) -> str:
    source = _payload_field_text(payload, "source")
    session_id = _payload_session_id(payload)
    if session_id is not None and not _is_subagent_payload(payload):
        fields = {"phase": phase, "source": source, "prompt_id": _payload_prompt_id(payload) or ""}
        _append_transcript_event(state_dir, session_id, "compaction", fields, now)
    return f"compaction:{source or '-'}"


def _handle_pre_compact(state_dir: Path, host_dir: str, payload: Mapping[str, Any], now: datetime) -> str:
    return _record_compaction(state_dir, payload, "pre", now)


def _handle_post_compact(state_dir: Path, host_dir: str, payload: Mapping[str, Any], now: datetime) -> str:
    return _record_compaction(state_dir, payload, "post", now)


def _handle_sync_run_command(state_dir: Path, host_dir: str, payload: Mapping[str, Any], now: datetime) -> str:
    return "ignored:invalid-arguments" if _payload_session_id(payload) is None else ""


_EventHandler = Callable[[Path, str, Mapping[str, Any], datetime], str]

HOOK_EVENT_HANDLERS: Final[Mapping[str, _EventHandler]] = {
    "session_start": _handle_session_start,
    "user_prompt_submit": _handle_user_prompt_submit,
    "stop": _handle_stop,
    "stop_failure": _handle_stop_failure,
    "stop_cancelled": _handle_stop_cancelled,
    "subagent_start": _handle_subagent_start,
    "session_end": _handle_session_end,
    "notification": _handle_notification,
    "pre_compact": _handle_pre_compact,
    "post_compact": _handle_post_compact,
    "pre_tool_use": _handle_pre_tool_use,
    "post_tool_use": _handle_post_tool_use,
    "post_tool_use_failure": _handle_post_tool_use_failure,
    "permission_denied": _handle_permission_denied,
}


def _log_token(value: str) -> str:
    return _WHITESPACE_PATTERN.sub("_", value)[:_LOG_FIELD_MAX_LENGTH] or "-"


def _format_log_fields(event: str, payload: Mapping[str, Any], outcome: str) -> str:
    session = _log_token(_payload_text(payload, "sessionId", "session_id"))
    prompt = _log_token(_payload_text(payload, "promptId", "prompt_id"))
    return f"event={_log_token(event)} session={session} prompt={prompt} {_WHITESPACE_PATTERN.sub(' ', outcome)}"


def _run_marker_session_id(state_dir: Path, payload: Mapping[str, Any]) -> Optional[str]:
    """The session whose run marker a hook's payload concerns: its own, or its subagent session's parent."""
    session_id = _payload_session_id(payload)
    if session_id is None:
        return None
    return _read_first_line(_subagent_path(state_dir, session_id)) or session_id


def _run_under_state_lock(
    state_dir: Path,
    host_dir: str,
    handler: _EventHandler,
    payload: Mapping[str, Any],
    now: datetime,
    lock_timeout_seconds: float,
) -> str:
    """Under the state lock, sync the payload's session with its run marker, then run ``handler``."""
    with _held_state_lock(state_dir, lock_timeout_seconds):
        session_id = _run_marker_session_id(state_dir, payload)
        sync_outcome = "" if session_id is None else _sync_run_marker(state_dir, host_dir, session_id, now)
        handler_outcome = handler(state_dir, host_dir, payload, now)
    return " ".join(outcome for outcome in (sync_outcome, handler_outcome) if outcome) or "in-line"


def _dispatch(
    state_dir: Path,
    host_dir: str,
    event: str,
    handler: Optional[_EventHandler],
    payload: Mapping[str, Any],
    now: datetime,
    lock_timeout_seconds: float,
) -> str:
    if handler is None:
        return _format_log_fields(event, payload, "ignored:unknown-event")
    try:
        outcome = _run_under_state_lock(state_dir, host_dir, handler, payload, now, lock_timeout_seconds)
    except StateLockTimeoutError:
        outcome = "skipped:state-lock-timeout"
    return _format_log_fields(event, payload, outcome)


def _is_hook_of_nested_grok(arguments: Sequence[str], environ: Mapping[str, str]) -> bool:
    """Whether this is a hook-mode run by a grok that one of the agent's tools started."""
    return len(arguments) == 0 and environ.get(_TOOL_COMMAND_ENVIRONMENT_VARIABLE_NAME, "") != ""


def _run_invocation(
    state_dir_value: str, arguments: Sequence[str], stdin: BinaryIO, environ: Mapping[str, str], now: datetime
) -> Optional[str]:
    """Run one invocation and return its log line, or None when it must leave no trace."""
    host_dir = environ.get("MNGR_HOST_DIR", "")
    if len(arguments) == 0:
        raw_payload = stdin.read()
        if state_dir_value == "" or _is_hook_of_nested_grok(arguments, environ):
            return None
        payload = _parse_payload(raw_payload)
        event = _hook_event_name(payload, environ)
        return _dispatch(
            Path(state_dir_value),
            host_dir,
            event,
            HOOK_EVENT_HANDLERS.get(event),
            payload,
            now,
            STATE_LOCK_TIMEOUT_SECONDS,
        )
    elif state_dir_value == "":
        return None
    elif (arguments[0], len(arguments)) == (SYNC_RUN_FLAG, 2):
        return _dispatch(
            Path(state_dir_value),
            host_dir,
            arguments[0],
            _handle_sync_run_command,
            {"sessionId": arguments[1]},
            now,
            _COMMAND_STATE_LOCK_TIMEOUT_SECONDS,
        )
    else:
        return _format_log_fields("invocation", {}, "ignored:unknown-arguments " + " ".join(arguments))


def _describe_error(error: Exception) -> str:
    innermost_frame = error.__traceback__
    while innermost_frame is not None and innermost_frame.tb_next is not None:
        innermost_frame = innermost_frame.tb_next
    line = f" (line {innermost_frame.tb_lineno})" if innermost_frame is not None else ""
    return f"error:{type(error).__name__}: {error}{line}"


def _silence_descriptors(descriptors: Sequence[int]) -> None:
    devnull_descriptor = os.open(os.devnull, os.O_WRONLY)
    for descriptor in descriptors:
        os.dup2(devnull_descriptor, descriptor)
    os.close(devnull_descriptor)


def _append_hook_log_line(state_dir_value: str, now: datetime, log_fields: str) -> None:
    log_path = Path(state_dir_value).joinpath(*_HOOK_LOG_PATH_PARTS)
    try:
        _append_text(log_path, f"{_utc_timestamp(now)} {log_fields}\n")
    except OSError:
        # The log is the only diagnostic channel, so a failure to write it has nowhere to go.
        return


def main(argv: Sequence[str], stdin: BinaryIO, environ: Mapping[str, str], silenced_descriptors: Sequence[int]) -> int:
    """Run one invocation after pointing ``silenced_descriptors`` at ``/dev/null``; always returns 0."""
    now = datetime.now(timezone.utc)
    state_dir_value = environ.get("MNGR_AGENT_STATE_DIR", "")
    arguments = list(argv[1:])
    is_nested_hook = _is_hook_of_nested_grok(arguments, environ)
    # The process boundary: grok shows any non-zero exit or stderr text in the user's TUI.
    try:
        _silence_descriptors(silenced_descriptors)
        log_fields = _run_invocation(state_dir_value, arguments, stdin, environ, now)
    except Exception as error:
        log_fields = _format_log_fields(arguments[0] if arguments else "hook", {}, _describe_error(error))
    if log_fields is not None and state_dir_value != "" and not is_nested_hook:
        _append_hook_log_line(state_dir_value, now, log_fields)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv, sys.stdin.buffer, os.environ, _STANDARD_STREAM_DESCRIPTORS))
