#!/usr/bin/env python3
"""mngr's silent ``[ui.status_line]`` command for grok; writes two files in ``$MNGR_AGENT_STATE_DIR``.

``model_state.json``, e.g.::

    {"model":"grok-4.6","effort":"high","fast":false}

SESSION_TITLE_RELATIVE_PATH, the ``session_name`` grok sends, e.g. ``Fix login bug``.

Standard library only, compatible with Python 3.9.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping
from datetime import datetime
from datetime import timezone
from pathlib import Path
from typing import Any
from typing import BinaryIO
from typing import Final
from typing import Optional

MODEL_STATE_FILENAME: Final[str] = "model_state.json"
SESSION_TITLE_RELATIVE_PATH: Final[Path] = Path("status", "session_title")
_LOG_PATH_PARTS: Final[tuple[str, ...]] = ("logs", "grok_statusline.log")
_STANDARD_STREAM_DESCRIPTORS: Final[tuple[int, ...]] = (1, 2)


def build_model_state(payload: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    """The model_state.json content for one status-line payload, or None when it names no model."""
    model = payload.get("model")
    model_id = model.get("id") if isinstance(model, dict) else None
    if not isinstance(model_id, str) or model_id == "":
        return None
    effort = payload.get("effort")
    effort_level = effort.get("level") if isinstance(effort, dict) else None
    return {"model": model_id, "effort": effort_level if isinstance(effort_level, str) else None, "fast": False}


def read_session_title(payload: Mapping[str, Any]) -> Optional[str]:
    """The payload's ``session_name`` as grok sent it, or None when it is absent or blank."""
    session_name = payload.get("session_name")
    if not isinstance(session_name, str) or session_name.strip() == "":
        return None
    return session_name


def _read_bytes_if_present(path: Path) -> Optional[bytes]:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _write_and_replace(temporary_path: Path, path: Path, content: bytes) -> None:
    temporary_path.write_bytes(content)
    os.replace(temporary_path, path)


def _replace_file_unless_unchanged(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` through a temporary file beside it, unless ``path`` already holds it."""
    content = text.encode("utf-8")
    if _read_bytes_if_present(path) == content:
        return
    temporary_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        _write_and_replace(temporary_path, path, content)
    except OSError:
        temporary_path.unlink(missing_ok=True)
        raise


def write_model_state(state_dir: Path, model_state: Mapping[str, Any]) -> None:
    """Write model_state.json atomically unless it already holds this state."""
    _replace_file_unless_unchanged(
        state_dir / MODEL_STATE_FILENAME, json.dumps(dict(model_state), separators=(",", ":"))
    )


def _write_model_state_for_payload(state_dir: Path, payload: Mapping[str, Any]) -> None:
    model_state = build_model_state(payload)
    if model_state is not None:
        write_model_state(state_dir, model_state)


def _write_session_title_for_payload(state_dir: Path, payload: Mapping[str, Any]) -> None:
    session_title = read_session_title(payload)
    if session_title is not None:
        session_title_path = state_dir / SESSION_TITLE_RELATIVE_PATH
        session_title_path.parent.mkdir(parents=True, exist_ok=True)
        _replace_file_unless_unchanged(session_title_path, session_title)


def _silence_descriptors(descriptors: tuple[int, ...]) -> None:
    devnull_descriptor = os.open(os.devnull, os.O_WRONLY)
    for descriptor in descriptors:
        os.dup2(devnull_descriptor, descriptor)
    os.close(devnull_descriptor)


def _append_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as text_file:
        text_file.write(text)


def _append_failure_log_line(state_dir: Path, error: Exception) -> None:
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    log_line = f"{timestamp} error:{type(error).__name__}: {error}\n"
    try:
        _append_text(state_dir.joinpath(*_LOG_PATH_PARTS), log_line)
    except OSError:
        # The log is the only diagnostic channel, so a failure to write it has nowhere to go.
        return


def _write_state_files_for_payload(state_dir: Path, raw_payload: bytes) -> None:
    """Write each state file the payload holds a value for, logging a failure without skipping the other file."""
    try:
        payload = json.loads(raw_payload)
    except ValueError as error:
        _append_failure_log_line(state_dir, error)
        return
    if not isinstance(payload, dict):
        return
    for write_state_file_for_payload in (_write_model_state_for_payload, _write_session_title_for_payload):
        try:
            write_state_file_for_payload(state_dir, payload)
        except (ValueError, OSError) as error:
            _append_failure_log_line(state_dir, error)


def main(stdin: BinaryIO, environ: Mapping[str, str], silenced_descriptors: tuple[int, ...]) -> int:
    """Run once after pointing ``silenced_descriptors`` at ``/dev/null``, since grok shows what the command prints."""
    state_dir_value = environ.get("MNGR_AGENT_STATE_DIR", "")
    _silence_descriptors(silenced_descriptors)
    raw_payload = stdin.read()
    if state_dir_value == "" or environ.get("GROK_AGENT") == "1":
        return 0
    _write_state_files_for_payload(Path(state_dir_value), raw_payload)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.stdin.buffer, os.environ, _STANDARD_STREAM_DESCRIPTORS))
