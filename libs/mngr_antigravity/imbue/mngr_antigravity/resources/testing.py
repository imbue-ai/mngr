"""Test helpers for the antigravity resource scripts.

agy stores each conversation as a protobuf SQLite ``.db`` whose ``steps.step_payload`` is a
serialized ``gemini_coder.Step`` (see ``decode_agy_transcript.py`` and ``regenerating_protobuf_schema.md``).
The ``*_step`` / ``make_conversation_db`` helpers are the inverse of the decoder's wire-walk: they
encode minimal ``Step`` blobs and write a ``steps`` table, so tests can exercise decoding/streaming
without a live agy.

The ``*_event`` builders mint decoded raw-transcript events as plain dicts -- the shape
``stream_transcript.sh`` appends and ``common_transcript_convert.py`` reads. They are shared by the
converter's unit tests and the shell-level tests, which JSON-encode them.
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from typing import Final

from imbue.mngr.hosts.common import is_macos
from imbue.mngr.primitives import TurnEndKind
from imbue.mngr.utils.testing import get_subprocess_test_env

# The turn end kind turn_end_hook.sh records for each Stop terminationReason it maps.
TURN_END_KIND_BY_TERMINATION_REASON: Final[Mapping[str, TurnEndKind]] = {
    "NO_TOOL_CALL": TurnEndKind.COMPLETED,
    "ERROR": TurnEndKind.FAILED,
    "USER_CANCELED": TurnEndKind.INTERRUPTED,
    "MAX_INVOCATIONS": TurnEndKind.INTERRUPTED,
    "MAX_FORCED_INVOCATIONS": TurnEndKind.INTERRUPTED,
    "MAX_TOKEN_BUDGET_EXCEEDED": TurnEndKind.INTERRUPTED,
    "TERMINAL_STEP_TYPE": TurnEndKind.INTERRUPTED,
    "TERMINAL_CUSTOM_HOOK": TurnEndKind.INTERRUPTED,
    "INJECTED_RESPONSE": TurnEndKind.INTERRUPTED,
    "EARLY_CONTINUE": TurnEndKind.INTERRUPTED,
    "CHAINED": TurnEndKind.INTERRUPTED,
}

# The JSON keys statusline.sh reads out of agy's statusLine payload, each as its path from the payload's top level.
STATUSLINE_PAYLOAD_FIELD_PATHS: Final[tuple[tuple[str, ...], ...]] = (
    ("agent_state",),
    ("conversation_id",),
    ("task_count",),
    ("subagents", "status"),
    ("model", "id"),
    ("model", "effort"),
    ("tool_confirmation_pending",),
    ("conversation_title",),
    ("quota",),
)

# The `quota` of a real agy 1.5.21 statusLine payload under a Google AI Ultra sign-in.
AGY_STATUSLINE_QUOTA: Final[Mapping[str, Mapping[str, object]]] = {
    "3p-5h": {"remaining_fraction": 1, "reset_time": "1970-01-01T00:00:00Z", "reset_in_seconds": 0},
    "3p-weekly": {"remaining_fraction": 1, "reset_time": "1970-01-01T00:00:00Z", "reset_in_seconds": 0},
    "gemini-5h": {"remaining_fraction": 0.98232585, "reset_time": "2026-12-18T12:29:47Z", "reset_in_seconds": 17479},
    "gemini-weekly": {
        "remaining_fraction": 0.49169424,
        "reset_time": "2026-12-19T21:54:29Z",
        "reset_in_seconds": 137761,
    },
}

# The JSON keys of a statusLine `quota` window that statusline.sh or antigravity_usage_emit.py reads.
STATUSLINE_QUOTA_WINDOW_KEYS: Final[frozenset[str]] = frozenset(
    {"remaining_fraction", "reset_time", "reset_in_seconds", "disabled"}
)

# CortexStepStatus / CortexStepSource values used by the builders.
STATUS_DONE = 3
STATUS_CANCELED = 6
STATUS_ERROR = 7
STATUS_GENERATING = 8
SOURCE_MODEL = 2
SOURCE_USER_EXPLICIT = 4
SOURCE_SYSTEM = 5

_DEFAULT_TRANSCRIPT_TIMESTAMP = "2026-05-21T07:00:00Z"

# The real macOS login keychain dir, resolved at import, before the test fixtures redirect $HOME.
_REAL_MACOS_KEYCHAINS: Final[Path] = Path.home() / "Library" / "Keychains"


def _varint(value: int) -> bytes:
    out = bytearray()
    while value > 0x7F:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    out.append(value & 0x7F)
    return bytes(out)


def _tag(field: int, wire: int) -> bytes:
    return _varint((field << 3) | wire)


def _varint_field(field: int, value: int) -> bytes:
    return _tag(field, 0) + _varint(value)


def _len_field(field: int, payload: bytes) -> bytes:
    return _tag(field, 2) + _varint(len(payload)) + payload


def _signed_varint_field(field: int, value: int) -> bytes:
    unsigned = value + (1 << 64) if value < 0 else value
    return _varint_field(field, unsigned)


def _chat_tool_call_blob(name: str, args: str, call_id: str = "") -> bytes:
    blob = _len_field(2, name.encode()) + _len_field(3, args.encode())
    if call_id:
        blob = _len_field(1, call_id.encode()) + blob
    return blob


def _model_usage_blob(usage: Mapping[str, object]) -> bytes:
    blob = b""
    field_map = (
        ("input_tokens", 2),
        ("output_tokens", 3),
        ("cache_write_tokens", 4),
        ("cache_read_tokens", 5),
        ("thinking_output_tokens", 9),
        ("response_output_tokens", 10),
    )
    for key, field_num in field_map:
        raw_val = usage.get(key)
        if isinstance(raw_val, int) and raw_val > 0:
            blob += _varint_field(field_num, raw_val)
    msg_id = usage.get("message_id")
    if isinstance(msg_id, str) and msg_id:
        blob += _len_field(7, msg_id.encode())
    return blob


def _timestamp_blob(seconds: int, nanos: int) -> bytes:
    """A ``google.protobuf.Timestamp``: seconds (f1) and nanos (f2), each omitted when zero."""
    return (_varint_field(1, seconds) if seconds else b"") + (_varint_field(2, nanos) if nanos else b"")


def _metadata(
    source: int,
    seconds: int,
    *,
    nanos: int = 0,
    completed_at: tuple[int, int] | None = None,
    tool_call: bytes | None = None,
    model_usage: bytes | None = None,
    metadata_index: int | None = None,
    model_info_name: str = "",
) -> bytes:
    blob = b""
    if seconds:
        blob += _len_field(1, _timestamp_blob(seconds, nanos))
    if source:
        blob += _varint_field(3, source)
    if tool_call is not None:
        blob += _len_field(4, tool_call)
    if completed_at is not None:
        blob += _len_field(8, _timestamp_blob(*completed_at))
    if model_usage is not None:
        blob += _len_field(9, model_usage)
    if metadata_index is not None:
        source_info = _varint_field(3, metadata_index) if metadata_index else b""
        blob += _len_field(20, source_info)
    if model_info_name:
        blob += _len_field(24, _len_field(8, model_info_name.encode()))
    return blob


def step_blob(
    step_type: int,
    status: int,
    *,
    source: int = 0,
    seconds: int = 0,
    metadata_bytes: bytes | None = None,
    content_field: int | None = None,
    content: bytes = b"",
    extra_fields: bytes = b"",
) -> bytes:
    """Encode a ``gemini_coder.Step`` with type/status, optional metadata, and content sub-messages."""
    blob = _varint_field(1, step_type) + _varint_field(4, status)
    resolved_metadata = (
        metadata_bytes if metadata_bytes is not None else (_metadata(source, seconds) if (source or seconds) else None)
    )
    if resolved_metadata is not None:
        blob += _len_field(5, resolved_metadata)
    if content_field is not None:
        blob += _len_field(content_field, content)
    blob += extra_fields
    return blob


def user_step(query: str, *, status: int = STATUS_DONE, seconds: int = 0, nanos: int = 0) -> bytes:
    """A USER_INPUT step (type 14) carrying ``query`` in ``CortexStepUserInput.query`` (f19.f1)."""
    inner = _len_field(1, query.encode())
    meta = _metadata(SOURCE_USER_EXPLICIT, seconds, nanos=nanos)
    return step_blob(14, status, metadata_bytes=meta, content_field=19, content=inner)


def assistant_step(
    response: str,
    *,
    thinking: str = "",
    tool_calls: tuple[tuple[str, str] | tuple[str, str, str], ...] = (),
    usage: Mapping[str, object] | None = None,
    metadata_index: int | None = None,
    model_info_name: str = "",
    status: int = STATUS_DONE,
    seconds: int = 0,
    completed_at: tuple[int, int] | None = None,
) -> bytes:
    """A PLANNER_RESPONSE step (type 15).

    ``response`` is f20.f1, ``thinking`` f20.f3, and each entry in ``tool_calls`` is either
    ``(name, args)`` or ``(call_id, name, args)`` encoded as a repeated ``ChatToolCall`` (f20.f7).
    ``completed_at`` is the ``(seconds, nanos)`` the step finished, on its metadata's f8.
    """
    inner = _len_field(1, response.encode())
    if thinking:
        inner += _len_field(3, thinking.encode())
    for spec in tool_calls:
        if len(spec) == 2:
            name, args = spec
            call = _chat_tool_call_blob(name, args)
        else:
            call_id, name, args = spec
            call = _chat_tool_call_blob(name, args, call_id=call_id)
        inner += _len_field(7, call)
    meta = _metadata(
        SOURCE_MODEL,
        seconds,
        completed_at=completed_at,
        model_usage=_model_usage_blob(usage) if usage is not None else None,
        metadata_index=metadata_index,
        model_info_name=model_info_name,
    )
    return step_blob(15, status, metadata_bytes=meta, content_field=20, content=inner)


def generic_tool_step(
    result_text: str,
    *,
    call_id: str = "",
    tool_name: str = "run_command",
    tool_args: str = "{}",
    status: int = STATUS_DONE,
    seconds: int = 0,
    completed_at: tuple[int, int] | None = None,
    error_short: str = "",
    error_full: str = "",
    run_command_exit_code: int | None = None,
    run_command_timed_out: bool = False,
    run_command_exit_code_unknown: bool = False,
) -> bytes:
    """A GENERIC tool-result step (type 132) carrying ``metadata.tool_call`` and ``generic.result``."""
    call_blob = _chat_tool_call_blob(tool_name, tool_args, call_id=call_id) if (call_id or tool_name) else None
    meta = _metadata(SOURCE_MODEL, seconds, completed_at=completed_at, tool_call=call_blob)
    result_msg = _len_field(1, result_text.encode()) if result_text else b""
    if run_command_exit_code is not None or run_command_timed_out or run_command_exit_code_unknown:
        rc_blob = b""
        if run_command_exit_code:
            rc_blob += _signed_varint_field(1, run_command_exit_code)
        if run_command_timed_out:
            rc_blob += _varint_field(2, 1)
        if run_command_exit_code_unknown:
            rc_blob += _varint_field(8, 1)
        any_blob = _len_field(1, b"type.googleapis.com/exa.cortex.core.tools.RunCommand") + _len_field(2, rc_blob)
        result_msg += _len_field(6, any_blob)
    generic_msg = _len_field(2, result_msg)
    extra = _step_error_field(error_short, error_full)
    return step_blob(132, status, metadata_bytes=meta, content_field=140, content=generic_msg, extra_fields=extra)


def _step_error_field(error_short: str, error_full: str) -> bytes:
    """``Step.error`` (f31), a ``CortexErrorDetails`` with short_error (f2) and full_error (f3); empty when both are."""
    if not (error_short or error_full):
        return b""
    err_details = b""
    if error_short:
        err_details += _len_field(2, error_short.encode())
    if error_full:
        err_details += _len_field(3, error_full.encode())
    return _len_field(31, err_details)


def tool_call_step(
    step_type: int,
    *,
    call_id: str = "",
    tool_name: str = "",
    status: int = STATUS_DONE,
    error_short: str = "",
) -> bytes:
    """A non-GENERIC step carrying an optional ``metadata.tool_call`` and ``Step.error``, with no content sub-message."""
    call_blob = _chat_tool_call_blob(tool_name, "{}", call_id=call_id) if (call_id or tool_name) else None
    meta = _metadata(SOURCE_MODEL, 0, tool_call=call_blob)
    return step_blob(step_type, status, metadata_bytes=meta, extra_fields=_step_error_field(error_short, ""))


def generator_metadata_blob(
    *,
    response_model: str = "",
    model_display_name: str = "",
    step_indices: tuple[int, ...] = (),
    packed_step_indices: bool = True,
    thinking_level: int | None = None,
    message_id: str = "",
) -> bytes:
    """A ``CortexStepGeneratorMetadata`` blob stored in ``gen_metadata.data``."""
    chat_model = b""
    if message_id:
        chat_model += _len_field(4, _len_field(7, message_id.encode()))
    if thinking_level is not None:
        chat_model += _len_field(15, _varint_field(19, thinking_level))
    if response_model:
        chat_model += _len_field(19, response_model.encode())
    if model_display_name:
        chat_model += _len_field(21, model_display_name.encode())
    blob = _len_field(1, chat_model)
    if step_indices:
        if packed_step_indices:
            blob += _len_field(2, b"".join(_varint(i) for i in step_indices))
        else:
            for idx in step_indices:
                blob += _varint_field(2, idx)
    return blob


def error_step(
    text: str = "",
    *,
    short_error: str = "",
    full_error: str = "",
    status: int = STATUS_DONE,
    seconds: int = 0,
) -> bytes:
    """An ERROR_MESSAGE step (type 17) carrying a ``CortexErrorDetails`` sub-message (f24.f3)."""
    details = b""
    if text:
        details += _len_field(1, text.encode())
    if short_error:
        details += _len_field(2, short_error.encode())
    if full_error:
        details += _len_field(3, full_error.encode())
    inner = _len_field(3, details)
    return step_blob(17, status, source=SOURCE_SYSTEM, seconds=seconds, content_field=24, content=inner)


def trajectory_metadata_blob(
    *,
    parent_conversation_id: str = "",
    root_conversation_id: str = "",
    subagent_type: str = "",
    subagent_role: str = "",
    nesting_depth: int = 0,
) -> bytes:
    """A ``CortexTrajectoryMetadata`` blob stored in ``trajectory_metadata_blob.data`` (id='main')."""
    blob = b""
    if parent_conversation_id:
        blob += _len_field(5, parent_conversation_id.encode())
    if root_conversation_id:
        blob += _len_field(6, root_conversation_id.encode())
    if subagent_type or subagent_role:
        spec = b""
        if subagent_type:
            spec += _len_field(1, subagent_type.encode())
        if subagent_role:
            spec += _len_field(2, subagent_role.encode())
        blob += _len_field(8, spec)
    if nesting_depth:
        blob += _varint_field(17, nesting_depth)
    return blob


def make_conversation_db(
    path: Path,
    rows: list[tuple[int, int, int, bytes]],
    *,
    gen_metadata_rows: list[tuple[int, bytes]] | None = None,
    trajectory_metadata: bytes | None = None,
) -> None:
    """Create a minimal agy ``steps`` (and optional ``gen_metadata`` / ``trajectory_metadata_blob``) SQLite db at ``path``."""
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            "CREATE TABLE steps (idx integer, step_type integer, status integer, step_payload blob, PRIMARY KEY (idx))"
        )
        connection.executemany("INSERT INTO steps (idx, step_type, status, step_payload) VALUES (?, ?, ?, ?)", rows)
        if gen_metadata_rows is not None:
            connection.execute("CREATE TABLE gen_metadata (idx integer, data blob, size integer, PRIMARY KEY (idx))")
            connection.executemany(
                "INSERT INTO gen_metadata (idx, data, size) VALUES (?, ?, ?)",
                [(idx, blob, len(blob)) for idx, blob in gen_metadata_rows],
            )
        if trajectory_metadata is not None:
            connection.execute(
                "CREATE TABLE trajectory_metadata_blob (id text DEFAULT 'main', data blob, PRIMARY KEY (id))"
            )
            connection.execute(
                "INSERT INTO trajectory_metadata_blob (id, data) VALUES ('main', ?)", (trajectory_metadata,)
            )
        connection.commit()
    finally:
        connection.close()


def make_agent_conversation(
    tmp_path: Path,
    conv_id: str,
    rows: list[tuple[int, int, int, bytes]],
    *,
    gen_metadata_rows: list[tuple[int, bytes]] | None = None,
    trajectory_metadata: bytes | None = None,
) -> tuple[Path, Path]:
    """Create an agent state dir and agy app-data dir holding one conversation db and its ids file.

    Returns ``(state_dir, app_data_dir)``, the two directories ``decode_agy_transcript.run_once`` reads.
    """
    state_dir = tmp_path / "state"
    app_data_dir = tmp_path / "appdata"
    (app_data_dir / "conversations").mkdir(parents=True)
    state_dir.mkdir(parents=True)
    make_conversation_db(
        app_data_dir / "conversations" / f"{conv_id}.db",
        rows,
        gen_metadata_rows=gen_metadata_rows,
        trajectory_metadata=trajectory_metadata,
    )
    (state_dir / "antigravity_conversation_ids").write_text(conv_id + "\n")
    return state_dir, app_data_dir


def transcript_event(
    *,
    conv_id: str,
    step_index: int,
    source: str,
    type_: str,
    timestamp: str = _DEFAULT_TRANSCRIPT_TIMESTAMP,
    completed_at: str | None = None,
    # Deliberately untyped: tests seed malformed raw-stream shapes through these too.
    content: Any = None,
    tool_calls: list[Any] | None = None,
    tool_call: Any = None,
    thinking: str | None = None,
    model_name: Any = None,
    reasoning_effort: Any = None,
    usage: Any = None,
    exit_code: Any = None,
    timed_out: Any = None,
    status: str = "DONE",
    is_sidechain: bool = False,
    parent_conv_id: str = "",
) -> dict[str, Any]:
    """One raw-transcript event, including the ``_mngr_conv_id`` the streamer adds."""
    body: dict[str, Any] = {
        "step_index": step_index,
        "source": source,
        "type": type_,
        "status": status,
        "created_at": timestamp,
        "_mngr_conv_id": conv_id,
    }
    if completed_at is not None:
        body["completed_at"] = completed_at
    if is_sidechain:
        body["_mngr_is_sidechain"] = True
        if parent_conv_id:
            body["_mngr_parent_conv_id"] = parent_conv_id
    if content is not None:
        body["content"] = content
    if tool_calls is not None:
        body["tool_calls"] = tool_calls
    if tool_call is not None:
        body["tool_call"] = tool_call
    if thinking is not None:
        body["thinking"] = thinking
    if model_name is not None:
        body["model_name"] = model_name
    if reasoning_effort is not None:
        body["reasoning_effort"] = reasoning_effort
    if usage is not None:
        body["usage"] = usage
    if exit_code is not None:
        body["exit_code"] = exit_code
    if timed_out is not None:
        body["timed_out"] = timed_out
    return body


def user_input_event(conv_id: str, step_index: int, prompt_text: Any, **kwargs: Any) -> dict[str, Any]:
    """USER_EXPLICIT/USER_INPUT carrying the clean typed text agy's SQLite store records."""
    return transcript_event(
        conv_id=conv_id,
        step_index=step_index,
        source="USER_EXPLICIT",
        type_="USER_INPUT",
        content=prompt_text,
        **kwargs,
    )


def planner_response_event(
    conv_id: str,
    step_index: int,
    text: Any = "",
    tool_calls: list[Any] | None = None,
    thinking: str | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    return transcript_event(
        conv_id=conv_id,
        step_index=step_index,
        source="MODEL",
        type_="PLANNER_RESPONSE",
        content=text,
        tool_calls=tool_calls,
        thinking=thinking,
        **kwargs,
    )


def code_action_event(
    conv_id: str,
    step_index: int,
    content: Any,
    status: str = "DONE",
    **kwargs: Any,
) -> dict[str, Any]:
    return transcript_event(
        conv_id=conv_id,
        step_index=step_index,
        source="MODEL",
        type_="CODE_ACTION",
        content=content,
        status=status,
        **kwargs,
    )


def generic_tool_event(
    conv_id: str,
    step_index: int,
    content: Any,
    *,
    call_id: str = "",
    tool_name: str = "run_command",
    tool_args: str = "{}",
    status: str = "DONE",
    **kwargs: Any,
) -> dict[str, Any]:
    tool_call: dict[str, Any] = {"name": tool_name, "args": tool_args}
    if call_id:
        tool_call["id"] = call_id
    return transcript_event(
        conv_id=conv_id,
        step_index=step_index,
        source="MODEL",
        type_="GENERIC",
        content=content,
        tool_call=tool_call,
        status=status,
        **kwargs,
    )


def conversation_history_event(conv_id: str, step_index: int) -> dict[str, Any]:
    """SYSTEM/CONVERSATION_HISTORY bookkeeping, which the converter must drop."""
    return transcript_event(conv_id=conv_id, step_index=step_index, source="SYSTEM", type_="CONVERSATION_HISTORY")


def agent_env(state_dir: Path) -> dict[str, str]:
    """The environment an agy agent's shell commands see, for an agent whose state dir is ``state_dir``."""
    # Drop TMUX so the wait-for sub-shell can't reach a real tmux server during
    # tests; the `|| true` guard makes it a no-op regardless.
    env = {k: v for k, v in os.environ.items() if k != "TMUX"}
    env["MNGR_AGENT_STATE_DIR"] = str(state_dir)
    return env


def read_installed_agy_version() -> str:
    """The version the ``agy`` on PATH reports, e.g. ``1.5.12``, or ``unknown`` when it reports none."""
    result = subprocess.run(
        ["agy", "--version"],
        env={**os.environ, "AGY_CLI_DISABLE_AUTO_UPDATE": "true"},
        capture_output=True,
        text=True,
        timeout=30.0,
    )
    return result.stdout.strip() or "unknown"


def build_release_test_env(tmp_path: Path) -> dict[str, str]:
    """A subprocess env for a release test, with a project config that allows pytest and disables remote providers."""
    env = get_subprocess_test_env(root_name="mngr-antigravity-release-test")
    project_config_dir = tmp_path / ".mngr-antigravity-test"
    project_config_dir.mkdir(parents=True, exist_ok=True)
    (project_config_dir / "settings.local.toml").write_text(
        "is_allowed_in_pytest = true\n\n[providers.modal]\nis_enabled = false\n\n[providers.docker]\nis_enabled = false\n"
    )
    env["MNGR_PROJECT_CONFIG_DIR"] = str(project_config_dir)
    return env


def seed_macos_keychains(home: Path) -> None:
    """Symlink the real login keychain dir into a redirected ``home`` on macOS.

    agy's os_crypt looks for a keychain under the agent's home, which the plugin links to ``home``'s; finding none, it
    blocks on a modal dialog.
    """
    if is_macos() and _REAL_MACOS_KEYCHAINS.exists():
        seeded_keychains = home / "Library" / "Keychains"
        seeded_keychains.parent.mkdir(parents=True, exist_ok=True)
        seeded_keychains.symlink_to(_REAL_MACOS_KEYCHAINS)


def run_statusline(state_dir: Path, payload: str) -> subprocess.CompletedProcess[str]:
    """Run ``statusline.sh`` for an agent whose state dir is ``state_dir``, with ``payload`` on stdin."""
    return subprocess.run(
        ["bash", str(Path(__file__).parent / "statusline.sh")],
        input=payload,
        env=agent_env(state_dir),
        capture_output=True,
        text=True,
        check=True,
    )
