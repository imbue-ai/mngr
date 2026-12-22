#!/usr/bin/env python3
"""Usage emitter for antigravity agents, run by ``antigravity_usage.sh``.

Each pass reads the complete lines mngr's raw agy transcript (``RAW_TRANSCRIPT_PATH``) gained since the byte offset in
``CURSOR_PATH``, and appends one ``cost_snapshot`` per model request (a ``PLANNER_RESPONSE`` record with ``usage``) to
``EVENTS_PATH``::

    {"timestamp": "2026-12-18T07:38:27.119122000Z", "type": "cost_snapshot", "event_id": "evt-<hex>",
     "source": "antigravity/usage", "session_id": "<root conversation id>", "message_id": "<conversation id>:<step>",
     "cost": null, "model": "gemini/gemini-4-neon", "cost_mode": "SUBSCRIPTION",
     "tokens": {"input": <uncached input>, "output": <n>, "cache_read": <n>, "cache_creation": <n>}}

A subagent conversation's requests count in the session of its root conversation, followed through the parent each
record names. The cost mode is ``API_KEY`` while the agent's agy settings (``SETTINGS_PATH``) set
``modelProvider`` to ``gemini``, and ``SUBSCRIPTION`` otherwise.

A pass also maps the quota windows mngr's statusLine script records from agy (``QUOTA_PATH``) to ``mngr usage``
windows and, when they differ from the ones last reported (``REPORTED_WINDOWS_PATH``), appends one event that carries
only them, timed when the script recorded them, in the session ``QUOTA_SESSION_ID``::

    {"timestamp": "2026-12-18T07:40:02.512000000Z", "type": "cost_snapshot", "event_id": "evt-<hex>",
     "source": "antigravity/usage", "session_id": "<QUOTA_SESSION_ID>", "cost": null,
     "rate_limits": {"five_hour": {"used_percentage": 1.767415, "resets_at": 1797596987, "window_seconds": 18000,
                                   "label": "gemini 5h"}, "seven_day": {...}}}

A window agy reports disabled, as an amount with no ``remaining_fraction``, or with its reset time at the epoch
(not started), is left out.

Nothing is emitted before ``--record-baseline`` writes ``BASELINE_PATH``, and a request created before the time it
holds is skipped. A pass holds an exclusive lock on ``_LOCK_PATH``.

Usage: antigravity_usage_emit.py [--record-baseline]
Standard library only, compatible with Python 3.9.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import sys
import uuid
from collections.abc import Generator
from collections.abc import Mapping
from collections.abc import MutableMapping
from collections.abc import Sequence
from contextlib import contextmanager
from datetime import datetime
from datetime import timezone
from pathlib import Path
from typing import Any
from typing import BinaryIO
from typing import Final
from typing import Optional

_EVENT_SOURCE: Final = "antigravity/usage"
_PLANNER_RESPONSE_TYPE: Final = "PLANNER_RESPONSE"
_ANTIGRAVITY_PLUGIN_DIR: Final = Path("plugin", "antigravity")
_LOCK_PATH: Final = _ANTIGRAVITY_PLUGIN_DIR / "usage.lock"
_API_KEY_MODEL_PROVIDER: Final = "gemini"
_PRICING_PROVIDER_BY_MODEL_PREFIX: Final = {"gemini-": "gemini/", "claude-": "anthropic/"}
_ISO_TIME_PATTERN: Final = re.compile(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})?")
RAW_TRANSCRIPT_PATH: Final = Path("logs", "antigravity_transcript", "events.jsonl")
EVENTS_PATH: Final = Path("events", "antigravity", "usage", "events.jsonl")
CURSOR_PATH: Final = _ANTIGRAVITY_PLUGIN_DIR / "usage_cursor.json"
BASELINE_PATH: Final = _ANTIGRAVITY_PLUGIN_DIR / "usage_baseline.json"
SETTINGS_PATH: Final = _ANTIGRAVITY_PLUGIN_DIR / "home" / ".gemini" / "antigravity-cli" / "settings.json"
QUOTA_PATH: Final = Path("antigravity_quota.json")
REPORTED_WINDOWS_PATH: Final = _ANTIGRAVITY_PLUGIN_DIR / "usage_reported_windows.json"
QUOTA_SESSION_ID: Final = "antigravity-quota"
RECORD_BASELINE_FLAG: Final = "--record-baseline"
_UNSTARTED_WINDOW_RESET_TIME: Final = datetime(1970, 1, 1, tzinfo=timezone.utc)
_FIVE_HOURS_IN_SECONDS: Final = 5 * 60 * 60
_SEVEN_DAYS_IN_SECONDS: Final = 7 * 24 * 60 * 60

# Each of agy's quota windows as its ``mngr usage`` window key, label and duration.
_USAGE_WINDOW_BY_QUOTA_NAME: Final = {
    "gemini-5h": ("five_hour", "gemini 5h", _FIVE_HOURS_IN_SECONDS),
    "gemini-weekly": ("seven_day", "gemini 7d", _SEVEN_DAYS_IN_SECONDS),
    "3p-5h": ("third_party_five_hour", "third-party 5h", _FIVE_HOURS_IN_SECONDS),
    "3p-weekly": ("third_party_seven_day", "third-party 7d", _SEVEN_DAYS_IN_SECONDS),
}


class UnreadableUsageStateError(ValueError):
    """A baseline or agy settings file the emitter cannot read."""


def parse_record_time(value: object) -> Optional[datetime]:
    """A time such as ``2026-12-18T07:38:27.119122Z`` as a UTC datetime, to the microsecond; None when malformed.

    A time with no zone is UTC.
    """
    match = _ISO_TIME_PATTERN.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        return None
    whole_seconds, fraction, zone = match.groups()
    microseconds = (fraction or "").ljust(6, "0")[:6]
    try:
        parsed = datetime.fromisoformat(
            "{}.{}{}".format(whole_seconds, microseconds, "+00:00" if zone in (None, "Z") else zone)
        )
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def format_event_timestamp(moment: datetime) -> str:
    """A UTC time in mngr's event format, e.g. ``2026-12-18T07:38:27.119122000Z``."""
    utc_moment = moment.astimezone(timezone.utc)
    return utc_moment.strftime("%Y-%m-%dT%H:%M:%S") + ".{:06d}000Z".format(utc_moment.microsecond)


def record_baseline(state_dir: Path, now: datetime) -> None:
    """Write ``now`` as the time the agent counts usage from, unless a baseline is already written."""
    baseline_path = state_dir / BASELINE_PATH
    if baseline_path.exists():
        return
    baseline_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = baseline_path.with_name(baseline_path.name + ".tmp")
    temporary_path.write_text(json.dumps({"recorded_at": format_event_timestamp(now)}), encoding="utf-8")
    os.replace(temporary_path, baseline_path)


def read_baseline(state_dir: Path) -> Optional[datetime]:
    """The time the agent counts usage from; None before one is recorded."""
    baseline_path = state_dir / BASELINE_PATH
    try:
        baseline_text = baseline_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    try:
        document = json.loads(baseline_text)
    except json.JSONDecodeError as error:
        raise UnreadableUsageStateError("{}: {}".format(baseline_path, error)) from error
    recorded_at = parse_record_time(document.get("recorded_at") if isinstance(document, dict) else None)
    if recorded_at is None:
        raise UnreadableUsageStateError("{}: no recorded_at time".format(baseline_path))
    return recorded_at


def read_cost_mode(state_dir: Path) -> str:
    """``API_KEY`` while agy's settings select the Gemini API key provider, else ``SUBSCRIPTION``."""
    settings_path = state_dir / SETTINGS_PATH
    try:
        settings_text = settings_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return "SUBSCRIPTION"
    try:
        settings = json.loads(settings_text) if settings_text.strip() else {}
    except json.JSONDecodeError as error:
        raise UnreadableUsageStateError("{}: {}".format(settings_path, error)) from error
    if not isinstance(settings, dict):
        raise UnreadableUsageStateError("{}: not a JSON object".format(settings_path))
    return "API_KEY" if settings.get("modelProvider") == _API_KEY_MODEL_PROVIDER else "SUBSCRIPTION"


def to_pricing_model(model_name: object) -> Optional[str]:
    """The model as mngr_usage keys its price (``gemini-4-neon`` is ``gemini/gemini-4-neon``); None for another."""
    if not isinstance(model_name, str):
        return None
    for model_prefix, pricing_provider in _PRICING_PROVIDER_BY_MODEL_PREFIX.items():
        if model_name.startswith(model_prefix):
            return pricing_provider + model_name
    return None


def _as_non_negative_int(value: object) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def read_request_tokens(usage: Mapping[str, Any]) -> Optional[dict[str, int]]:
    """One request's token buckets from a planner record's ``usage``; None when a count is malformed.

    agy's ``input_tokens`` leaves out the cached tokens and its ``output_tokens`` includes the thinking tokens. mngr's
    decoder writes ``cache_write_tokens`` only when agy records one, so an absent one is 0.
    """
    tokens = {
        "input": _as_non_negative_int(usage.get("input_tokens")),
        "output": _as_non_negative_int(usage.get("output_tokens")),
        "cache_read": _as_non_negative_int(usage.get("cache_read_tokens")),
        "cache_creation": _as_non_negative_int(usage.get("cache_write_tokens", 0)),
    }
    token_counts = {bucket: count for bucket, count in tokens.items() if count is not None}
    return token_counts if len(token_counts) == len(tokens) else None


def learn_parent_conversation(record: Mapping[str, Any], parent_by_conversation: MutableMapping[str, str]) -> None:
    """Record the parent conversation a subagent record names."""
    conversation_id = record.get("_mngr_conv_id")
    parent_conversation_id = record.get("_mngr_parent_conv_id")
    if (
        record.get("_mngr_is_sidechain") is True
        and isinstance(conversation_id, str)
        and isinstance(parent_conversation_id, str)
        and parent_conversation_id
        and parent_conversation_id != conversation_id
    ):
        parent_by_conversation[conversation_id] = parent_conversation_id


def resolve_root_conversation(conversation_id: str, parent_by_conversation: Mapping[str, str]) -> str:
    """The conversation reached by following known parents from ``conversation_id``."""
    seen_conversation_ids = {conversation_id}
    current_conversation_id = conversation_id
    while current_conversation_id in parent_by_conversation:
        parent_conversation_id = parent_by_conversation[current_conversation_id]
        if parent_conversation_id in seen_conversation_ids:
            break
        seen_conversation_ids.add(parent_conversation_id)
        current_conversation_id = parent_conversation_id
    return current_conversation_id


def build_usage_event(
    record: Mapping[str, Any],
    parent_by_conversation: Mapping[str, str],
    cost_mode: str,
    baseline: datetime,
) -> Optional[dict[str, Any]]:
    """The ``cost_snapshot`` for a planner record with usage created at or after ``baseline``; None for any other."""
    usage = record.get("usage")
    if record.get("type") != _PLANNER_RESPONSE_TYPE or not isinstance(usage, dict):
        return None
    conversation_id = record.get("_mngr_conv_id")
    step_index = _as_non_negative_int(record.get("step_index"))
    created_at = parse_record_time(record.get("created_at"))
    completed_at = parse_record_time(record.get("completed_at"))
    request_created_at = created_at if created_at is not None else completed_at
    request_completed_at = completed_at if completed_at is not None else created_at
    tokens = read_request_tokens(usage)
    if not isinstance(conversation_id, str) or not conversation_id or step_index is None:
        logging.warning(
            "Skipped planner record %r:%r, which has no conversation id or step index", conversation_id, step_index
        )
        return None
    if request_created_at is None or request_completed_at is None:
        logging.warning("Skipped planner record %s:%s, which has no time", conversation_id, step_index)
        return None
    if tokens is None:
        logging.warning("Skipped planner record %s:%s with malformed usage %r", conversation_id, step_index, usage)
        return None
    if request_created_at < baseline:
        return None
    return {
        "timestamp": format_event_timestamp(request_completed_at),
        "type": "cost_snapshot",
        "event_id": "evt-" + uuid.uuid4().hex,
        "source": _EVENT_SOURCE,
        "session_id": resolve_root_conversation(conversation_id, parent_by_conversation),
        "message_id": "{}:{}".format(conversation_id, step_index),
        "cost": None,
        "model": to_pricing_model(record.get("model_name")),
        "cost_mode": cost_mode,
        "tokens": tokens,
    }


def _as_fraction(value: object) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 1:
        return None
    return float(value)


def _build_usage_window(
    quota_name: str, quota_window: object, label: str, window_seconds: int
) -> Optional[dict[str, Any]]:
    """The ``mngr usage`` window for one of agy's quota windows.

    None for one that is disabled, has no ``remaining_fraction``, is not started or is malformed.
    """
    if (
        not isinstance(quota_window, dict)
        or quota_window.get("disabled") is True
        or "remaining_fraction" not in quota_window
    ):
        return None
    remaining_fraction = _as_fraction(quota_window.get("remaining_fraction"))
    reset_time = parse_record_time(quota_window.get("reset_time"))
    if remaining_fraction is None or reset_time is None:
        logging.warning("Skipped quota window %s with malformed fields %r", quota_name, quota_window)
        return None
    if reset_time <= _UNSTARTED_WINDOW_RESET_TIME:
        return None
    return {
        "used_percentage": round((1 - remaining_fraction) * 100, 6),
        "resets_at": int(reset_time.timestamp()),
        "window_seconds": window_seconds,
        "label": label,
    }


def build_usage_windows(quota: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """The ``mngr usage`` windows, keyed by window key, for the quota windows agy reports that are in use."""
    usage_windows: dict[str, dict[str, Any]] = {}
    for quota_name, (window_key, label, window_seconds) in _USAGE_WINDOW_BY_QUOTA_NAME.items():
        window = _build_usage_window(quota_name, quota.get(quota_name), label, window_seconds)
        if window is not None:
            usage_windows[window_key] = window
    return usage_windows


def build_quota_event(usage_windows: Mapping[str, Any], recorded_at: datetime) -> dict[str, Any]:
    """The event reporting ``usage_windows``, which carries no request."""
    return {
        "timestamp": format_event_timestamp(recorded_at),
        "type": "cost_snapshot",
        "event_id": "evt-" + uuid.uuid4().hex,
        "source": _EVENT_SOURCE,
        "session_id": QUOTA_SESSION_ID,
        "cost": None,
        "rate_limits": dict(usage_windows),
    }


def _read_quota(state_dir: Path) -> Optional[tuple[dict[str, Any], datetime]]:
    """agy's quota windows as last recorded and when they were; None while none are recorded or they are unreadable."""
    quota_path = state_dir / QUOTA_PATH
    try:
        with quota_path.open(encoding="utf-8") as quota_file:
            recorded_at = datetime.fromtimestamp(os.fstat(quota_file.fileno()).st_mtime, timezone.utc)
            quota_text = quota_file.read()
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as error:
        logging.warning("Skipped unreadable quota windows %s: %s", quota_path, error)
        return None
    try:
        quota = json.loads(quota_text)
    except json.JSONDecodeError as error:
        logging.warning("Skipped unreadable quota windows %s: %s", quota_path, error)
        return None
    if not isinstance(quota, dict):
        logging.warning("Skipped quota windows %s, which are not a JSON object", quota_path)
        return None
    return quota, recorded_at


def _read_reported_windows(state_dir: Path) -> Optional[dict[str, Any]]:
    """The ``mngr usage`` windows last reported; None before any are, or when the record of them is unreadable."""
    reported_windows_path = state_dir / REPORTED_WINDOWS_PATH
    try:
        reported_windows_text = reported_windows_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    try:
        reported_windows = json.loads(reported_windows_text)
    except json.JSONDecodeError as error:
        logging.warning("Reporting the quota windows again after an unreadable %s: %s", reported_windows_path, error)
        return None
    return reported_windows if isinstance(reported_windows, dict) else None


def _write_reported_windows(state_dir: Path, usage_windows: Mapping[str, Any]) -> None:
    reported_windows_path = state_dir / REPORTED_WINDOWS_PATH
    temporary_path = reported_windows_path.with_name(reported_windows_path.name + ".tmp")
    temporary_path.write_text(json.dumps(usage_windows), encoding="utf-8")
    os.replace(temporary_path, reported_windows_path)


def _append_events(state_dir: Path, events: Sequence[Mapping[str, Any]]) -> None:
    events_path = state_dir / EVENTS_PATH
    events_path.parent.mkdir(parents=True, exist_ok=True)
    with events_path.open("a", encoding="utf-8") as events_file:
        events_file.write("".join(json.dumps(event, separators=(",", ":")) + "\n" for event in events))


def _report_changed_quota(state_dir: Path) -> None:
    """Append an event for agy's quota windows when the ``mngr usage`` windows they map to changed."""
    recorded_quota = _read_quota(state_dir)
    if recorded_quota is None:
        return
    quota, recorded_at = recorded_quota
    usage_windows = build_usage_windows(quota)
    if not usage_windows or usage_windows == _read_reported_windows(state_dir):
        return
    _append_events(state_dir, [build_quota_event(usage_windows, recorded_at)])
    _write_reported_windows(state_dir, usage_windows)


def _read_cursor(state_dir: Path) -> tuple[int, dict[str, str]]:
    """The transcript byte offset already read and the subagent parents learned; from the top when unreadable."""
    cursor_path = state_dir / CURSOR_PATH
    try:
        cursor_text = cursor_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return 0, {}
    try:
        cursor = json.loads(cursor_text)
    except json.JSONDecodeError as error:
        logging.warning("Reread the raw transcript from the top after an unreadable cursor %s: %s", cursor_path, error)
        return 0, {}
    offset = _as_non_negative_int(cursor.get("offset")) if isinstance(cursor, dict) else None
    parents = cursor.get("parent_by_conversation") if isinstance(cursor, dict) else None
    if offset is None or not isinstance(parents, dict):
        logging.warning("Reread the raw transcript from the top after a malformed cursor %s", cursor_path)
        return 0, {}
    return offset, {str(child): str(parent) for child, parent in parents.items()}


def _write_cursor(state_dir: Path, offset: int, parent_by_conversation: Mapping[str, str]) -> None:
    cursor_path = state_dir / CURSOR_PATH
    temporary_path = cursor_path.with_name(cursor_path.name + ".tmp")
    temporary_path.write_text(
        json.dumps({"offset": offset, "parent_by_conversation": dict(parent_by_conversation)}), encoding="utf-8"
    )
    os.replace(temporary_path, cursor_path)


def _parse_transcript_line(raw_line: bytes, transcript_path: Path) -> Optional[dict[str, Any]]:
    if not raw_line.strip():
        return None
    try:
        record = json.loads(raw_line.decode("utf-8", errors="replace"))
    except json.JSONDecodeError as error:
        logging.warning("Skipped an unreadable line of %s: %s", transcript_path, error)
        return None
    return record if isinstance(record, dict) else None


@contextmanager
def _held_usage_lock(state_dir: Path) -> Generator[None, None, None]:
    """Hold the exclusive lock on ``_LOCK_PATH`` for the block."""
    lock_path = state_dir / _LOCK_PATH
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        yield


def _read_usage_events(
    transcript_file: BinaryIO,
    transcript_path: Path,
    parent_by_conversation: MutableMapping[str, str],
    cost_mode: str,
    baseline: datetime,
) -> tuple[list[dict[str, Any]], int]:
    """The events for the complete lines from the file's position on, and the bytes those lines span.

    Learns each subagent's parent on the way, and stops at a last line that has no newline yet.
    """
    events: list[dict[str, Any]] = []
    read_length = 0
    for raw_line in transcript_file:
        if not raw_line.endswith(b"\n"):
            break
        read_length += len(raw_line)
        record = _parse_transcript_line(raw_line, transcript_path)
        if record is None:
            continue
        learn_parent_conversation(record, parent_by_conversation)
        event = build_usage_event(record, parent_by_conversation, cost_mode, baseline)
        if event is not None:
            events.append(event)
    return events, read_length


def _report_new_requests(state_dir: Path, baseline: datetime) -> None:
    """Append an event per model request in the transcript lines gained since the cursor."""
    transcript_path = state_dir / RAW_TRANSCRIPT_PATH
    if not transcript_path.is_file():
        return
    stored_offset, parent_by_conversation = _read_cursor(state_dir)
    transcript_size = transcript_path.stat().st_size
    if transcript_size == stored_offset:
        return
    if transcript_size < stored_offset:
        logging.warning("Reread %s from the top after it shrank below the cursor", transcript_path)
    offset = 0 if transcript_size < stored_offset else stored_offset
    cost_mode = read_cost_mode(state_dir)
    with transcript_path.open("rb") as transcript_file:
        transcript_file.seek(offset)
        events, read_length = _read_usage_events(
            transcript_file, transcript_path, parent_by_conversation, cost_mode, baseline
        )
    if events:
        _append_events(state_dir, events)
    if offset + read_length != stored_offset:
        _write_cursor(state_dir, offset + read_length, parent_by_conversation)


def run_pass(state_dir: Path) -> None:
    """Append the events for changed quota windows and for new model requests; nothing before a baseline."""
    baseline = read_baseline(state_dir)
    if baseline is None:
        return
    with _held_usage_lock(state_dir):
        _report_changed_quota(state_dir)
        _report_new_requests(state_dir, baseline)


def main(arguments: Sequence[str]) -> int:
    state_dir = Path(os.environ["MNGR_AGENT_STATE_DIR"])
    if RECORD_BASELINE_FLAG in arguments:
        record_baseline(state_dir, datetime.now(timezone.utc))
        return 0
    run_pass(state_dir)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
