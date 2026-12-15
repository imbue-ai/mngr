#!/usr/bin/env python3
"""Usage writer for grok agents, run by ``grok_usage.sh``.

For each root session in ``plugin/grok/roots``, reads the token totals grok keeps in
``plugin/grok/home/agent-host/sessions/<session id>/usage.json`` and appends a ``cost_snapshot`` to
``events/grok/usage/events.jsonl`` whenever they change from the last reading that file holds::

    {"timestamp": "<usage.json's mtime>", "type": "cost_snapshot", "event_id": "evt-<hex>", "source": "grok/usage",
     "session_id": "<session id>", "cost": null, "model": "xai/grok-4.7", "cost_mode": "SUBSCRIPTION",
     "tokens": {"input": <uncached input>, "output": <n>, "cache_read": <n>, "cache_creation": <n>}}

The model is the session's ``primaryModelId``, under ``xai/`` when it names a grok model. The cost mode is
``SUBSCRIPTION`` while grok runs on a sign-in and ``API_KEY`` on an API key, from ``plugin/grok/credential``.

The tokens are the session's totals less its totals in ``plugin/grok/usage_baseline.json``, which
``--record-baseline`` writes once, when the agent is provisioned, from every session the agent then holds.

Usage: grok_usage_writer.py [--single-pass | --record-baseline]
Standard library only, compatible with Python 3.9.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
import uuid
from collections.abc import MutableMapping
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from typing import Final
from typing import Optional

_POLL_INTERVAL_SECONDS: Final = 5.0
_EVENT_SOURCE: Final = "grok/usage"
_GROK_PLUGIN_DIR: Final = Path("plugin", "grok")
_ROOTS_PATH: Final = _GROK_PLUGIN_DIR / "roots"
_CREDENTIAL_PATH: Final = _GROK_PLUGIN_DIR / "credential"
_COST_MODE_BY_CREDENTIAL: Final = {"login": "SUBSCRIPTION", "api_key": "API_KEY"}
_GROK_MODEL_ID_PREFIX: Final = "grok-"
_XAI_PRICING_PREFIX: Final = "xai/"
_SESSIONS_DIR: Final = _GROK_PLUGIN_DIR / "home" / "agent-host" / "sessions"
_USAGE_FILENAME: Final = "usage.json"
_TOKEN_COUNT_KEYS: Final = ("inputTokens", "outputTokens", "cachedReadTokens", "cacheCreationTokens")
BASELINE_PATH: Final = _GROK_PLUGIN_DIR / "usage_baseline.json"
EVENTS_PATH: Final = Path("events", "grok", "usage", "events.jsonl")
RECORD_BASELINE_FLAG: Final = "--record-baseline"
SINGLE_PASS_FLAG: Final = "--single-pass"
# A session's token buckets and its model.
SessionReading = tuple[dict[str, int], Optional[str]]


class UnreadableUsageFileError(ValueError):
    """A usage.json that does not hold grok's session token totals."""


def _read_token_count(totals: dict[str, Any], key: str, usage_path: Path) -> int:
    count = totals.get(key)
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        raise UnreadableUsageFileError("{}: session.{} is {!r}, not a token count".format(usage_path, key, count))
    return count


def read_session_reading(usage_path: Path) -> Optional[SessionReading]:
    """A session's token totals as non-overlapping buckets, and its model; None while its usage.json is absent.

    Grok counts the cached tokens inside ``inputTokens`` and the reasoning tokens inside ``outputTokens``.
    """
    try:
        document = json.loads(usage_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        raise UnreadableUsageFileError("{}: {}".format(usage_path, error)) from error
    totals = document.get("session") if isinstance(document, dict) else None
    if not isinstance(totals, dict):
        raise UnreadableUsageFileError("{}: no session totals".format(usage_path))
    input_tokens, output_tokens, cache_read, cache_creation = (
        _read_token_count(totals, key, usage_path) for key in _TOKEN_COUNT_KEYS
    )
    tokens = {
        "input": input_tokens - cache_read - cache_creation,
        "output": output_tokens,
        "cache_read": cache_read,
        "cache_creation": cache_creation,
    }
    return tokens, to_pricing_model(totals.get("primaryModelId"))


def to_pricing_model(model_id: object) -> Optional[str]:
    """The model as mngr_usage keys its price: ``grok-4.7`` becomes ``xai/grok-4.7``; another model keeps its name."""
    if not isinstance(model_id, str):
        return None
    if model_id.startswith(_GROK_MODEL_ID_PREFIX):
        return _XAI_PRICING_PREFIX + model_id
    return model_id


def read_cost_mode(state_dir: Path) -> Optional[str]:
    """``SUBSCRIPTION`` or ``API_KEY`` for the credential grok's launch recorded; None before a launch recorded one."""
    try:
        credential = (state_dir / _CREDENTIAL_PATH).read_text(encoding="utf-8", errors="replace").strip()
    except FileNotFoundError:
        return None
    return _COST_MODE_BY_CREDENTIAL.get(credential)


def record_baseline(state_dir: Path) -> None:
    """Write the token totals of every session in the agent's session store as its baseline, unless one is written."""
    baseline_path = state_dir / BASELINE_PATH
    if baseline_path.exists():
        return
    baseline: dict[str, dict[str, int]] = {}
    for usage_path in sorted((state_dir / _SESSIONS_DIR).glob("*/" + _USAGE_FILENAME)):
        reading = read_session_reading(usage_path)
        if reading is not None:
            baseline[usage_path.parent.name] = reading[0]
    temporary_path = baseline_path.with_name(baseline_path.name + ".tmp")
    temporary_path.write_text(json.dumps(baseline), encoding="utf-8")
    os.replace(temporary_path, baseline_path)


def read_last_readings(state_dir: Path) -> dict[str, SessionReading]:
    """The last reading the writer reported for each session, from its events file."""
    events_path = state_dir / EVENTS_PATH
    try:
        event_lines = events_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except FileNotFoundError:
        return {}
    last_reading_by_session: dict[str, SessionReading] = {}
    for line in event_lines:
        try:
            event = json.loads(line)
        except json.JSONDecodeError as error:
            logging.warning("Skipped an unreadable line of %s: %s", events_path, error)
            continue
        if (
            isinstance(event, dict)
            and isinstance(event.get("session_id"), str)
            and isinstance(event.get("tokens"), dict)
        ):
            last_reading_by_session[event["session_id"]] = (event["tokens"], event.get("model"))
    return last_reading_by_session


def _read_root_session_ids(state_dir: Path) -> list[str]:
    try:
        roots_text = (state_dir / _ROOTS_PATH).read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    return list(dict.fromkeys(line.strip() for line in roots_text.splitlines() if line.strip()))


def _format_event_timestamp(epoch_nanoseconds: int) -> str:
    """A UTC time in mngr's event format, e.g. ``2026-12-04T10:34:21.275183000Z``."""
    seconds, nanoseconds = divmod(epoch_nanoseconds, 1_000_000_000)
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(seconds)) + ".{:09d}Z".format(nanoseconds)


def _build_event(
    session_id: str, tokens: dict[str, int], model: Optional[str], cost_mode: Optional[str], timestamp: str
) -> dict[str, Any]:
    return {
        "timestamp": timestamp,
        "type": "cost_snapshot",
        "event_id": "evt-" + uuid.uuid4().hex,
        "source": _EVENT_SOURCE,
        "session_id": session_id,
        "cost": None,
        "model": model,
        "cost_mode": cost_mode,
        "tokens": tokens,
    }


def run_pass(state_dir: Path, last_reading_by_session: MutableMapping[str, SessionReading]) -> None:
    """Append an event for each root session whose own tokens changed since the last one; nothing before a baseline."""
    try:
        baseline = json.loads((state_dir / BASELINE_PATH).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    cost_mode = read_cost_mode(state_dir)
    events: list[dict[str, Any]] = []
    for session_id in _read_root_session_ids(state_dir):
        usage_path = state_dir / _SESSIONS_DIR / session_id / _USAGE_FILENAME
        try:
            reading = read_session_reading(usage_path)
        except UnreadableUsageFileError as error:
            logging.warning("Skipped a usage file this pass: %s", error)
            continue
        if reading is None:
            continue
        tokens, model = reading
        baseline_tokens = baseline.get(session_id, {})
        own_tokens = {bucket: count - baseline_tokens.get(bucket, 0) for bucket, count in tokens.items()}
        if not any(own_tokens.values()) or last_reading_by_session.get(session_id) == (own_tokens, model):
            continue
        last_reading_by_session[session_id] = (own_tokens, model)
        timestamp = _format_event_timestamp(usage_path.stat().st_mtime_ns)
        events.append(_build_event(session_id, own_tokens, model, cost_mode, timestamp))
    if events:
        with (state_dir / EVENTS_PATH).open("a", encoding="utf-8") as events_file:
            events_file.write("".join(json.dumps(event, separators=(",", ":")) + "\n" for event in events))


def main(arguments: Sequence[str]) -> int:
    state_dir = Path(os.environ["MNGR_AGENT_STATE_DIR"])
    if RECORD_BASELINE_FLAG in arguments:
        record_baseline(state_dir)
        return 0
    (state_dir / EVENTS_PATH).parent.mkdir(parents=True, exist_ok=True)
    last_reading_by_session = read_last_readings(state_dir)
    while state_dir.is_dir():
        run_pass(state_dir, last_reading_by_session)
        if SINGLE_PASS_FLAG in arguments:
            break
        time.sleep(_POLL_INTERVAL_SECONDS)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
