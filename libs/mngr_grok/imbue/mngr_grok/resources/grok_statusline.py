#!/usr/bin/env python3
"""mngr's silent ``[ui.status_line]`` command for grok; writes ``$MNGR_AGENT_STATE_DIR/model_state.json``, e.g.::

    {"model":"grok-4.6","effort":"high","fast":false}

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
_MODEL_STATE_TEMPORARY_FILENAME: Final[str] = f"{MODEL_STATE_FILENAME}.tmp"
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


def _read_text_if_present(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None


def write_model_state(state_dir: Path, model_state: Mapping[str, Any]) -> None:
    """Write model_state.json atomically unless it already holds this state."""
    model_state_path = state_dir / MODEL_STATE_FILENAME
    text = json.dumps(dict(model_state), separators=(",", ":"))
    if _read_text_if_present(model_state_path) == text:
        return
    temporary_path = state_dir / _MODEL_STATE_TEMPORARY_FILENAME
    temporary_path.write_text(text, encoding="utf-8")
    os.replace(temporary_path, model_state_path)


def _write_model_state_for_payload(state_dir: Path, raw_payload: bytes) -> None:
    payload = json.loads(raw_payload)
    model_state = build_model_state(payload) if isinstance(payload, dict) else None
    if model_state is not None:
        write_model_state(state_dir, model_state)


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


def main(stdin: BinaryIO, environ: Mapping[str, str], silenced_descriptors: tuple[int, ...]) -> int:
    """Run once after pointing ``silenced_descriptors`` at ``/dev/null``, since grok shows what the command prints."""
    state_dir_value = environ.get("MNGR_AGENT_STATE_DIR", "")
    _silence_descriptors(silenced_descriptors)
    raw_payload = stdin.read()
    if state_dir_value == "" or environ.get("GROK_AGENT") == "1":
        return 0
    try:
        _write_model_state_for_payload(Path(state_dir_value), raw_payload)
    except (ValueError, OSError) as error:
        _append_failure_log_line(Path(state_dir_value), error)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.stdin.buffer, os.environ, _STANDARD_STREAM_DESCRIPTORS))
