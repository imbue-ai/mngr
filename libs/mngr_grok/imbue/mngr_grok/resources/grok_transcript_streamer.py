#!/usr/bin/env python3
"""Raw-transcript streamer for grok agents, run by ``stream_transcript.sh``.

Grok keeps one transcript file per session under ``plugin/grok/home/agent-host/projects/<work dir name>/``:
``agent-transcripts/<session id>/<session id>.jsonl`` for a top-level session and
``agent-transcripts/<session id>/subagents/<child id>.jsonl`` for each of its subagents. Each line is one finished
message; a line carries no time and no id. Grok rewrites the whole file on every change, and a version can be shorter
than the one before it: the last lines of a running turn come and go, and a prompt cancelled before its first reply
is taken out again.

The hook handler records the hooks that bound a top-level session's turns in ``plugin/grok/transcript_events.jsonl``,
each with the size of the session's transcript file when the hook ran (see ``grok_hook.py``).

Every pass appends to ``logs/grok_transcript/events.jsonl``, under the per-agent convert lock that
``mngr_common_transcript_lib.sh`` implements:

- each new complete transcript line, as written, tagged with its session and how many of that session's lines were
  streamed before it, and stamped with the time it was read::

    {"session_id": "<sid>", "parent_session_id": "<parent sid>" | null, "line_index": <n>,
     "read_at": "<UTC time>", "record": <the native line>}

  A line that is not valid JSON is carried as ``"unparsed": "<text>"`` instead. A subagent's ``turn_ended`` line also
  carries ``"usage"``.
- each recorded hook, placed where the session's transcript stood when it ran::

    {"session_id": "<sid>", "parent_session_id": null, "event": <the recorded hook>}

  A ``turn_end`` also carries ``"usage"``.

``usage`` is the list of the entries of ``plugin/grok/home/agent-host/sessions/<top-level session id>/usage.json``
whose ``turnId`` names the turn's prompt or the subagent's session: ``<id>``, ``failed:<id>``, ``usage:<id>`` or
``usage:<id>:…``.

A top-level session is streamed from the size its transcript had at the first of its hooks the streamer saw, which
leaves out the history grok writes into the transcript of a session it resumes from a copy or an import. Lines
streamed from a running turn that a later version leaves out are not streamed again when they return, and the lines
that replace them are streamed as new ones. Progress persists in
``plugin/grok/streamer_state.json``.

Every pass also reads each root session's run marker,
``plugin/grok/home/agent-host/sessions/<session id>/grok-started-run``, and the turn the hook handler records for it
in ``plugin/grok/turns/<session id>``. After streaming, it calls ``grok_hook.py --sync-run <session id>`` for each
session whose marker and recorded turn name different runs, once per such pair. Before those calls, when a recorded
turn is about to end or the pass streamed a ``turn_end``, it runs
``commands/common_transcript.sh --single-pass --hold-open-steps``.

Usage: grok_transcript_streamer.py [--single-pass]
Standard library only, compatible with Python 3.9.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import signal
import subprocess
import sys
import time
import uuid
from collections.abc import Generator
from collections.abc import Mapping
from collections.abc import Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from typing import Final
from typing import Optional

POLL_INTERVAL_SECONDS: Final = 1.0
DEFAULT_LOCK_TIMEOUT_SECONDS: Final = 30.0
_LOCK_RETRY_INTERVAL_SECONDS: Final = 0.1
# Matches the `find -mmin +1` stale break in mngr_common_transcript_lib.sh.
_STALE_LOCK_AGE_SECONDS: Final = 60.0
_FOLLOW_UP_TIMEOUT_SECONDS: Final = 120.0
SYNC_RUN_FLAG: Final = "--sync-run"
# A session's run marker, under the plugin directory.
RUN_MARKER_PATH_FORMAT: Final = "home/agent-host/sessions/{session_id}/grok-started-run"
TRANSCRIPT_EVENTS_FILENAME: Final = "transcript_events.jsonl"
# A root session's transcript file, under the plugin directory; grok names the `*` directory after the work dir.
TRANSCRIPT_GLOB_FORMAT: Final = "home/agent-host/projects/*/agent-transcripts/{session_id}/{session_id}.jsonl"
# A root session's usage file, under the plugin directory.
_USAGE_PATH_FORMAT: Final = "home/agent-host/sessions/{session_id}/usage.json"
_SUBAGENT_TRANSCRIPTS_DIRNAME: Final = "subagents"
_TRANSCRIPT_SUFFIX: Final = ".jsonl"
# The recorded hooks whose transcript size is where one turn's lines end and the next one's start.
_BOUNDARY_EVENT_TYPES: Final = frozenset({"session_start", "user_prompt", "turn_end", "session_end"})
_TURN_END_EVENT_TYPE: Final = "turn_end"
# The line grok ends a subagent's transcript with.
_TURN_ENDED_RECORD_TYPE: Final = "turn_ended"
_LINE_DIGEST_LENGTH: Final = 16
_SESSION_ID_PATTERN: Final = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]*\Z")
_TERMINATION_SIGNALS: Final = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
_LOG_SOURCE: Final = "logs/stream_transcript"
_LOG_TYPE: Final = "stream_transcript"
_LOGGER: Final = logging.getLogger("grok_transcript_streamer")


def _grok_plugin_dir(state_dir: Path) -> Path:
    return state_dir / "plugin" / "grok"


def _hook_handler_path(state_dir: Path) -> Path:
    return _grok_plugin_dir(state_dir) / "home" / "hooks" / "grok_hook.py"


def streamer_state_path(state_dir: Path) -> Path:
    return _grok_plugin_dir(state_dir) / "streamer_state.json"


def transcript_events_path(state_dir: Path) -> Path:
    return _grok_plugin_dir(state_dir) / TRANSCRIPT_EVENTS_FILENAME


def _raw_transcript_path(state_dir: Path) -> Path:
    return state_dir / "logs" / "grok_transcript" / "events.jsonl"


def convert_lock_path(state_dir: Path) -> Path:
    return state_dir / ".common_transcript_convert.lock"


def _is_valid_session_id(session_id: object) -> bool:
    return isinstance(session_id, str) and _SESSION_ID_PATTERN.match(session_id) is not None


def _is_count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def format_event_timestamp(epoch_seconds: float) -> str:
    """Format a UTC time with nanosecond-width precision, e.g. ``2026-10-20T01:14:10.029000000Z``."""
    whole_seconds = int(epoch_seconds)
    microseconds = min(999_999, int(round((epoch_seconds - whole_seconds) * 1_000_000)))
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(whole_seconds)) + ".{:06d}000Z".format(microseconds)


class _JsonlLogFormatter(logging.Formatter):
    """Formats log records as the JSONL lines ``mngr_log.sh`` writes."""

    def format(self, record: logging.LogRecord) -> str:
        return json.dumps(
            {
                "timestamp": format_event_timestamp(record.created),
                "type": _LOG_TYPE,
                "event_id": "evt-" + uuid.uuid4().hex,
                "source": _LOG_SOURCE,
                "level": record.levelname,
                "message": record.getMessage(),
                "pid": os.getpid(),
            }
        )


def configure_logging(state_dir: Path) -> None:
    log_path = state_dir / "events" / "logs" / "stream_transcript" / "events.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    handler = logging.FileHandler(str(log_path), encoding="utf-8")
    handler.setFormatter(_JsonlLogFormatter())
    _LOGGER.addHandler(handler)
    _LOGGER.setLevel(logging.INFO)
    _LOGGER.propagate = False


def read_lock_timeout_seconds(environ: Mapping[str, str]) -> float:
    raw_value = environ.get("MNGR_CONVERT_LOCK_TIMEOUT", "")
    if not raw_value:
        return DEFAULT_LOCK_TIMEOUT_SECONDS
    try:
        return max(0.0, float(raw_value))
    except ValueError:
        _LOGGER.warning("Ignored non-numeric MNGR_CONVERT_LOCK_TIMEOUT=%r", raw_value)
        return DEFAULT_LOCK_TIMEOUT_SECONDS


def is_termination_pending() -> bool:
    pending = signal.sigpending()
    return any(termination_signal in pending for termination_signal in _TERMINATION_SIGNALS)


@contextmanager
def termination_signals_deferred() -> Generator[None, None, None]:
    """Hold SIGTERM, SIGINT and SIGHUP until the block exits, so a stop never lands mid-append."""
    previous_mask = signal.pthread_sigmask(signal.SIG_BLOCK, _TERMINATION_SIGNALS)
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)


def _try_make_lock_dir(lock_path: Path) -> bool:
    try:
        lock_path.mkdir()
    except FileExistsError:
        return False
    return True


def _is_lock_stale(lock_path: Path) -> bool:
    try:
        modified_at = lock_path.stat().st_mtime
    except FileNotFoundError:
        return False
    return time.time() - modified_at > _STALE_LOCK_AGE_SECONDS


def release_convert_lock(lock_path: Path) -> None:
    try:
        lock_path.rmdir()
    except FileNotFoundError:
        pass


def acquire_convert_lock(lock_path: Path, timeout_seconds: float) -> bool:
    """Take the convert lock within ``timeout_seconds``; gives up early when a stop signal is pending."""
    deadline = time.monotonic() + timeout_seconds
    while not _try_make_lock_dir(lock_path):
        if _is_lock_stale(lock_path):
            _LOGGER.warning("Broke a stale convert lock at %s", lock_path)
            release_convert_lock(lock_path)
            continue
        if time.monotonic() >= deadline or is_termination_pending():
            return False
        time.sleep(_LOCK_RETRY_INTERVAL_SECONDS)
    return True


def read_root_session_ids(roots_path: Path) -> list[str]:
    if not roots_path.is_file():
        return []
    session_ids: list[str] = []
    for line in roots_path.read_text(encoding="utf-8", errors="replace").splitlines():
        session_id = line.strip()
        if _is_valid_session_id(session_id) and session_id not in session_ids:
            session_ids.append(session_id)
    return session_ids


def new_streamer_state() -> dict[str, Any]:
    return {"events_offset": 0, "sessions": {}}


def _new_session_entry(parent_session_id: Optional[str], stable_offset: int) -> dict[str, Any]:
    return {
        "parent_session_id": parent_session_id,
        # Every line before this byte of the transcript file is streamed and final.
        "stable_offset": stable_offset,
        # `[end offset, digest]` of each line streamed after `stable_offset`, in file order.
        "tail": [],
        "line_count": 0,
        # `[size, mtime_ns, inode]` of the file when it was last read.
        "signature": None,
    }


def _is_valid_tail(tail: Any) -> bool:
    return isinstance(tail, list) and all(
        isinstance(line, list) and len(line) == 2 and _is_count(line[0]) and isinstance(line[1], str) for line in tail
    )


def _is_valid_session_entry(session_id: Any, entry: Any) -> bool:
    if not _is_valid_session_id(session_id) or not isinstance(entry, dict):
        return False
    parent_session_id = entry.get("parent_session_id")
    return (
        (parent_session_id is None or _is_valid_session_id(parent_session_id))
        and _is_count(entry.get("stable_offset"))
        and _is_count(entry.get("line_count"))
        and _is_valid_tail(entry.get("tail"))
    )


def load_streamer_state(state_path: Path) -> dict[str, Any]:
    """The saved streamer state; an unreadable or wrongly shaped state starts over, and a malformed entry is dropped."""
    if not state_path.is_file():
        return new_streamer_state()
    try:
        loaded = json.loads(state_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        _LOGGER.warning("Reset unreadable streamer state %s: %s", state_path, error)
        return new_streamer_state()
    is_shaped = (
        isinstance(loaded, dict)
        and isinstance(loaded.get("sessions"), dict)
        and _is_count(loaded.get("events_offset"))
    )
    if not is_shaped:
        _LOGGER.warning("Reset streamer state %s with an unexpected shape", state_path)
        return new_streamer_state()
    sessions = loaded["sessions"]
    malformed_session_ids = sorted(
        str(session_id) for session_id, entry in sessions.items() if not _is_valid_session_entry(session_id, entry)
    )
    if malformed_session_ids:
        _LOGGER.warning("Dropped malformed streamer state entries %s from %s", malformed_session_ids, state_path)
    return {
        "events_offset": loaded["events_offset"],
        "sessions": {
            session_id: {**entry, "signature": entry.get("signature")}
            for session_id, entry in sessions.items()
            if session_id not in malformed_session_ids
        },
    }


def _save_streamer_state(state_path: Path, state: Mapping[str, Any]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = state_path.with_name(state_path.name + ".tmp")
    temporary_path.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
    os.replace(str(temporary_path), str(state_path))


def find_root_transcript_path(state_dir: Path, session_id: str) -> Optional[Path]:
    """The transcript file grok keeps for a root session, or None when there is none."""
    transcript_paths = sorted(_grok_plugin_dir(state_dir).glob(TRANSCRIPT_GLOB_FORMAT.format(session_id=session_id)))
    return transcript_paths[0] if transcript_paths else None


def _find_cached_root_transcript_path(
    state_dir: Path, root_path_by_session_id: dict[str, Optional[Path]], session_id: str
) -> Optional[Path]:
    if session_id not in root_path_by_session_id:
        root_path_by_session_id[session_id] = find_root_transcript_path(state_dir, session_id)
    return root_path_by_session_id[session_id]


def _find_transcript_path(
    state_dir: Path,
    # The root sessions' transcript files already looked up, which this adds to.
    root_path_by_session_id: dict[str, Optional[Path]],
    session_id: str,
    entry: Mapping[str, Any],
) -> Optional[Path]:
    """The transcript file of a tracked session: a root session's own, or a subagent's beside its root's."""
    parent_session_id = entry["parent_session_id"]
    if parent_session_id is None:
        return _find_cached_root_transcript_path(state_dir, root_path_by_session_id, session_id)
    parent_transcript_path = _find_cached_root_transcript_path(state_dir, root_path_by_session_id, parent_session_id)
    if parent_transcript_path is None:
        return None
    return parent_transcript_path.parent / _SUBAGENT_TRANSCRIPTS_DIRNAME / (session_id + _TRANSCRIPT_SUFFIX)


def _list_unknown_subagent_ids(
    state_dir: Path, root_path_by_session_id: dict[str, Optional[Path]], sessions: Mapping[str, Mapping[str, Any]]
) -> list[tuple[str, str]]:
    """`(subagent session id, root session id)` of each subagent transcript file `sessions` does not track."""
    unknown_ids: list[tuple[str, str]] = []
    for session_id, entry in sessions.items():
        if entry["parent_session_id"] is not None:
            continue
        root_transcript_path = _find_cached_root_transcript_path(state_dir, root_path_by_session_id, session_id)
        if root_transcript_path is None:
            continue
        subagents_dir = root_transcript_path.parent / _SUBAGENT_TRANSCRIPTS_DIRNAME
        try:
            names = sorted(os.listdir(str(subagents_dir)))
        except (FileNotFoundError, NotADirectoryError):
            continue
        for name in names:
            subagent_id = name[: -len(_TRANSCRIPT_SUFFIX)]
            is_unknown_id = _is_valid_session_id(subagent_id) and subagent_id not in sessions
            if name.endswith(_TRANSCRIPT_SUFFIX) and is_unknown_id and (subagents_dir / name).is_file():
                unknown_ids.append((subagent_id, session_id))
    return unknown_ids


def _read_signature(path: Optional[Path]) -> Optional[list[int]]:
    if path is None:
        return None
    try:
        status = path.stat()
    except FileNotFoundError:
        return None
    return [status.st_size, status.st_mtime_ns, status.st_ino]


def _read_bytes(path: Optional[Path]) -> bytes:
    if path is None:
        return b""
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return b""


def _read_events_size(state_dir: Path) -> int:
    try:
        return transcript_events_path(state_dir).stat().st_size
    except FileNotFoundError:
        return 0


def has_unread_records(state_dir: Path, state: Mapping[str, Any]) -> bool:
    """Whether a recorded hook, a changed transcript file or a new subagent transcript awaits a pass."""
    if _read_events_size(state_dir) != state["events_offset"]:
        return True
    root_path_by_session_id: dict[str, Optional[Path]] = {}
    if _list_unknown_subagent_ids(state_dir, root_path_by_session_id, state["sessions"]):
        return True
    return any(
        _read_signature(_find_transcript_path(state_dir, root_path_by_session_id, session_id, entry))
        != entry["signature"]
        for session_id, entry in state["sessions"].items()
    )


def _read_new_events(state_dir: Path, state: dict[str, Any]) -> list[dict[str, Any]]:
    """The recorded hooks on the complete lines after the state's offset, which this moves past them."""
    events_path = transcript_events_path(state_dir)
    offset = state["events_offset"]
    try:
        with events_path.open("rb") as events_file:
            if events_file.seek(0, os.SEEK_END) < offset:
                _LOGGER.warning("Skipped to the end of %s: it shrank below offset %d", events_path, offset)
                state["events_offset"] = events_file.tell()
                return []
            events_file.seek(offset)
            chunk = events_file.read()
    except FileNotFoundError:
        return []
    complete = chunk[: chunk.rfind(b"\n") + 1]
    state["events_offset"] = offset + len(complete)
    events: list[dict[str, Any]] = []
    for line in complete.splitlines():
        try:
            event = json.loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError) as error:
            _LOGGER.warning("Skipped an unparseable line of %s: %s", events_path, error)
            continue
        if isinstance(event, dict) and _is_valid_session_id(event.get("session_id")):
            events.append(event)
    return events


def _line_digest(line: bytes) -> str:
    return hashlib.sha256(line).hexdigest()[:_LINE_DIGEST_LENGTH]


def _streamed_offset(entry: Mapping[str, Any]) -> int:
    return entry["tail"][-1][0] if entry["tail"] else entry["stable_offset"]


def _drop_replaced_tail_lines(entry: dict[str, Any], content: bytes) -> None:
    """Forget the tail lines from the first one `content` holds other bytes for; one past its end is kept."""
    line_start = entry["stable_offset"]
    for tail_index, (line_end, digest) in enumerate(entry["tail"]):
        if line_end > len(content):
            return
        if _line_digest(content[line_start:line_end]) != digest:
            entry["tail"] = entry["tail"][:tail_index]
            return
        line_start = line_end


def _read_usage_entries(state_dir: Path, root_session_id: str, owner_id: str) -> list[dict[str, Any]]:
    """The entries of a root session's usage.json whose `turnId` names a prompt or subagent `owner_id`."""
    usage_path = _grok_plugin_dir(state_dir) / _USAGE_PATH_FORMAT.format(session_id=root_session_id)
    try:
        usage = json.loads(usage_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        _LOGGER.warning("Left out the usage of %s: %s is unreadable: %s", owner_id, usage_path, error)
        return []
    turns = usage.get("turns") if isinstance(usage, dict) else None
    entries: list[dict[str, Any]] = []
    for turn in turns if isinstance(turns, list) else []:
        turn_id = turn.get("turnId") if isinstance(turn, dict) else None
        if isinstance(turn_id, str) and (
            turn_id in (owner_id, "failed:" + owner_id, "usage:" + owner_id)
            or turn_id.startswith("usage:" + owner_id + ":")
        ):
            entries.append(turn)
    return entries


def _new_stream_pass(state_dir: Path, state: dict[str, Any]) -> dict[str, Any]:
    """What one pass over an agent's transcript files and recorded hooks reads and collects."""
    return {
        "state_dir": state_dir,
        "sessions": state["sessions"],
        "read_at": format_event_timestamp(time.time()),
        # The root sessions' transcript files looked up in this pass.
        "root_path_by_session_id": {},
        # What each transcript file read in this pass holds.
        "content_by_session_id": {},
        # The raw-transcript lines to append.
        "appended_lines": [],
        "is_turn_end_appended": False,
    }


def _append_record(
    stream_pass: dict[str, Any], session_id: str, parent_session_id: Optional[str], body: bytes
) -> None:
    prefix = '{{"session_id":{},"parent_session_id":{},'.format(
        json.dumps(session_id), json.dumps(parent_session_id)
    ).encode("utf-8")
    stream_pass["appended_lines"].append(prefix + body + b"}\n")


def _append_transcript_line(stream_pass: dict[str, Any], session_id: str, entry: dict[str, Any], line: bytes) -> bool:
    """Collect one transcript line; return whether it is the line that ends a subagent's transcript."""
    parent_session_id = entry["parent_session_id"]
    body = '"line_index":{},"read_at":{},'.format(entry["line_count"], json.dumps(stream_pass["read_at"])).encode(
        "utf-8"
    )
    entry["line_count"] += 1
    try:
        record = json.loads(line)
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        _LOGGER.warning("Carried an unparseable line of session %s: %s", session_id, error)
        unparsed = json.dumps(line.decode("utf-8", errors="replace")).encode("utf-8")
        _append_record(stream_pass, session_id, parent_session_id, body + b'"unparsed":' + unparsed)
        return False
    body += b'"record":' + line.strip()
    is_subagent_turn_end = (
        parent_session_id is not None and isinstance(record, dict) and record.get("type") == _TURN_ENDED_RECORD_TYPE
    )
    if is_subagent_turn_end:
        usage = _read_usage_entries(stream_pass["state_dir"], parent_session_id, session_id)
        body += b',"usage":' + json.dumps(usage, separators=(",", ":")).encode("utf-8")
    _append_record(stream_pass, session_id, parent_session_id, body)
    return is_subagent_turn_end


def _stream_lines(stream_pass: dict[str, Any], session_id: str, content: bytes, limit: int) -> None:
    """Collect the complete lines of `content` from where the session's stream stands up to byte `limit`."""
    entry = stream_pass["sessions"][session_id]
    line_start = _streamed_offset(entry)
    if line_start > 0 and content[line_start - 1 : line_start] != b"\n":
        # The file ends before what was streamed, or holds other bytes there: nothing after it can be placed.
        return
    while line_start < limit:
        line_end = content.find(b"\n", line_start, limit) + 1
        if line_end == 0:
            return
        line = content[line_start:line_end]
        is_transcript_ended = bool(line.strip()) and _append_transcript_line(stream_pass, session_id, entry, line)
        if is_transcript_ended:
            entry["stable_offset"] = line_end
            entry["tail"] = []
        else:
            entry["tail"].append([line_end, _line_digest(line)])
        line_start = line_end


def _read_changed_transcripts(stream_pass: dict[str, Any], session_ids: Sequence[str]) -> None:
    for session_id in session_ids:
        entry = stream_pass["sessions"][session_id]
        transcript_path = _find_transcript_path(
            stream_pass["state_dir"], stream_pass["root_path_by_session_id"], session_id, entry
        )
        signature = _read_signature(transcript_path)
        if signature != entry["signature"]:
            entry["signature"] = signature
            stream_pass["content_by_session_id"][session_id] = _read_bytes(transcript_path)


def _read_new_subagent_transcripts(stream_pass: dict[str, Any]) -> None:
    """Track and read each subagent transcript file that no entry tracks yet."""
    unknown_ids = _list_unknown_subagent_ids(
        stream_pass["state_dir"], stream_pass["root_path_by_session_id"], stream_pass["sessions"]
    )
    for subagent_id, root_session_id in unknown_ids:
        stream_pass["sessions"][subagent_id] = _new_session_entry(root_session_id, 0)
    _read_changed_transcripts(stream_pass, [subagent_id for subagent_id, _ in unknown_ids])


def _apply_boundary(
    stream_pass: dict[str, Any],
    session_id: str,
    # The size the session's transcript had when the hook ran.
    position: int,
    # The smallest transcript size among this hook and the session's later ones in hand: a smaller later size
    # means grok took lines out again after this hook ran.
    limit: int,
) -> None:
    """Collect the session's lines up to a hook's transcript size, then make that size its stable offset."""
    entry = stream_pass["sessions"][session_id]
    content = stream_pass["content_by_session_id"].get(session_id)
    if content is None or len(content) < limit:
        content = _read_bytes(
            _find_transcript_path(stream_pass["state_dir"], stream_pass["root_path_by_session_id"], session_id, entry)
        )
    _drop_replaced_tail_lines(entry, content)
    entry["tail"] = [line for line in entry["tail"] if line[0] <= position]
    if position >= entry["stable_offset"]:
        _stream_lines(stream_pass, session_id, content, min(limit, len(content)))
    entry["stable_offset"] = position
    entry["tail"] = []


def _stream_tail(stream_pass: dict[str, Any], session_id: str, limit: Optional[int]) -> None:
    """Collect the lines the session's file, as read in this pass, holds past its stream, up to byte `limit`."""
    content = stream_pass["content_by_session_id"].get(session_id)
    entry = stream_pass["sessions"].get(session_id)
    if content is None or entry is None:
        return
    _drop_replaced_tail_lines(entry, content)
    if _streamed_offset(entry) <= len(content):
        _stream_lines(stream_pass, session_id, content, len(content) if limit is None else min(limit, len(content)))


def _read_recorded_transcript_size(event: Mapping[str, Any]) -> Optional[int]:
    transcript_size = event.get("transcript_size")
    is_size = isinstance(transcript_size, int) and not isinstance(transcript_size, bool) and transcript_size >= 0
    return transcript_size if is_size else None


def _read_boundary_position(event: Mapping[str, Any], session_id: str) -> Optional[int]:
    """A recorded hook's transcript size when the hook bounds the lines of a turn of `session_id`."""
    is_boundary = event["session_id"] == session_id and event.get("type") in _BOUNDARY_EVENT_TYPES
    return _read_recorded_transcript_size(event) if is_boundary else None


def _apply_events(stream_pass: dict[str, Any], events: Sequence[Mapping[str, Any]]) -> None:
    """Collect each recorded hook after the lines its session's transcript held when it ran."""
    for event_index, event in enumerate(events):
        session_id = event["session_id"]
        position = _read_recorded_transcript_size(event)
        if position is None:
            pass
        elif event.get("type") not in _BOUNDARY_EVENT_TYPES:
            _stream_tail(stream_pass, session_id, position)
        elif session_id not in stream_pass["sessions"]:
            stream_pass["sessions"][session_id] = _new_session_entry(None, position)
        else:
            later_positions = [_read_boundary_position(later, session_id) for later in events[event_index + 1 :]]
            limit = min([position, *(later for later in later_positions if later is not None)])
            _apply_boundary(stream_pass, session_id, position, limit)
        body = b'"event":' + json.dumps(event, separators=(",", ":")).encode("utf-8")
        if event.get("type") == _TURN_END_EVENT_TYPE:
            usage = _read_usage_entries(stream_pass["state_dir"], session_id, str(event.get("prompt_id", "")))
            body += b',"usage":' + json.dumps(usage, separators=(",", ":")).encode("utf-8")
            stream_pass["is_turn_end_appended"] = True
        _append_record(stream_pass, session_id, None, body)


def _append_bytes_on_a_fresh_line(output_path: Path, data: bytes) -> None:
    """Append ``data``, first ending a torn last line so the appended lines never join it."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("ab+") as output_file:
        output_file.seek(0, os.SEEK_END)
        if output_file.tell() > 0:
            output_file.seek(-1, os.SEEK_END)
            if output_file.read(1) != b"\n":
                output_file.write(b"\n")
        output_file.write(data)


def stream_new_records_locked(state_dir: Path) -> bool:
    """Append every new transcript line and recorded hook to the raw transcript; the caller holds the convert lock.

    Returns whether a ``turn_end`` was among them.
    """
    state = load_streamer_state(streamer_state_path(state_dir))
    stream_pass = _new_stream_pass(state_dir, state)
    # The files are read before the recorded hooks, so the hooks that bound the lines read are all in hand.
    _read_changed_transcripts(stream_pass, list(state["sessions"]))
    _apply_events(stream_pass, _read_new_events(state_dir, state))
    _read_new_subagent_transcripts(stream_pass)
    for session_id in list(stream_pass["content_by_session_id"]):
        _stream_tail(stream_pass, session_id, None)
    if stream_pass["appended_lines"]:
        _append_bytes_on_a_fresh_line(_raw_transcript_path(state_dir), b"".join(stream_pass["appended_lines"]))
    _save_streamer_state(streamer_state_path(state_dir), state)
    return stream_pass["is_turn_end_appended"]


def run_follow_up_command(arguments: Sequence[str], environ: Mapping[str, str]) -> None:
    try:
        completed = subprocess.run(
            list(arguments),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            env=dict(environ),
            timeout=_FOLLOW_UP_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        _LOGGER.warning("Timed out after %.0fs running %s", _FOLLOW_UP_TIMEOUT_SECONDS, " ".join(arguments))
        return
    except OSError as error:
        _LOGGER.warning("Failed to run %s: %s", " ".join(arguments), error)
        return
    if completed.returncode != 0:
        _LOGGER.warning(
            "Command %s exited %d: %s",
            " ".join(arguments),
            completed.returncode,
            completed.stderr.decode("utf-8", errors="replace").strip(),
        )


def _read_first_line(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return ""
    return text.split("\n", 1)[0].strip()


def read_run_state(state_dir: Path, session_id: str) -> tuple[str, str]:
    """A session's run marker and the turn the hook handler records for it; each empty when there is none."""
    plugin_dir = _grok_plugin_dir(state_dir)
    return (
        _read_first_line(plugin_dir / RUN_MARKER_PATH_FORMAT.format(session_id=session_id)),
        _read_first_line(plugin_dir / "turns" / session_id),
    )


def _sync_run_markers(
    state_dir: Path,
    run_state_by_session_id: Mapping[str, tuple[str, str]],
    synced_run_state_by_session_id: dict[str, tuple[str, str]],
    is_turn_end_streamed: bool,
    environ: Mapping[str, str],
) -> None:
    """Have the hook handler sync each session whose marker and recorded turn differ, once per such pair."""
    unsynced_session_ids = []
    for session_id, (run_marker, recorded_turn) in run_state_by_session_id.items():
        if run_marker == recorded_turn:
            synced_run_state_by_session_id.pop(session_id, None)
        elif (run_marker, recorded_turn) != synced_run_state_by_session_id.get(session_id):
            unsynced_session_ids.append(session_id)
        else:
            pass
    common_transcript_script = state_dir / "commands" / "common_transcript.sh"
    is_turn_ending = any(run_state_by_session_id[session_id][1] for session_id in unsynced_session_ids)
    if (is_turn_ending or is_turn_end_streamed) and common_transcript_script.is_file():
        run_follow_up_command(["bash", str(common_transcript_script), "--single-pass", "--hold-open-steps"], environ)
    for session_id in unsynced_session_ids:
        run_follow_up_command([str(_hook_handler_path(state_dir)), SYNC_RUN_FLAG, session_id], environ)
        synced_run_state_by_session_id[session_id] = run_state_by_session_id[session_id]


def _stream_new_records(state_dir: Path, environ: Mapping[str, str]) -> bool:
    """Stream every new record under the convert lock, unless it stays held or a stop signal is pending."""
    lock_path = convert_lock_path(state_dir)
    with termination_signals_deferred():
        if not acquire_convert_lock(lock_path, read_lock_timeout_seconds(environ)):
            if not is_termination_pending():
                _LOGGER.warning("Deferred a pass: the convert lock at %s stayed held", lock_path)
            return False
        try:
            return stream_new_records_locked(state_dir)
        finally:
            release_convert_lock(lock_path)


def run_stream_pass(
    state_dir: Path, environ: Mapping[str, str], synced_run_state_by_session_id: dict[str, tuple[str, str]]
) -> None:
    """Stream every new record once, then sync the hook handler with the run markers read before the streaming."""
    root_session_ids = read_root_session_ids(_grok_plugin_dir(state_dir) / "roots")
    run_state_by_session_id = {session_id: read_run_state(state_dir, session_id) for session_id in root_session_ids}
    is_turn_end_streamed = False
    if has_unread_records(state_dir, load_streamer_state(streamer_state_path(state_dir))):
        is_turn_end_streamed = _stream_new_records(state_dir, environ)
    _sync_run_markers(
        state_dir, run_state_by_session_id, synced_run_state_by_session_id, is_turn_end_streamed, environ
    )


def run_streamer(state_dir: Path, is_single_pass: bool, environ: Mapping[str, str]) -> None:
    """Run one pass, or poll every POLL_INTERVAL_SECONDS until the agent state directory is gone."""
    synced_run_state_by_session_id: dict[str, tuple[str, str]] = {}
    if is_single_pass:
        run_stream_pass(state_dir, environ, synced_run_state_by_session_id)
        return
    _LOGGER.info("Started streaming raw grok transcripts (pid %d)", os.getpid())
    while state_dir.is_dir():
        run_stream_pass(state_dir, environ, synced_run_state_by_session_id)
        time.sleep(POLL_INTERVAL_SECONDS)


def main(arguments: Sequence[str]) -> int:
    state_dir = Path(os.environ["MNGR_AGENT_STATE_DIR"])
    is_single_pass = "--single-pass" in arguments
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    configure_logging(state_dir)
    run_streamer(state_dir, is_single_pass, os.environ)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
