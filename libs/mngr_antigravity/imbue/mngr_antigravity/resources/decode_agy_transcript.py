"""Decode agy's SQLite conversation store into the raw-transcript record stream.

NOTE -- best-effort black magic, NOT a style exemplar for the rest of the repo. This module
(and ``scripts/extract_antigravity_proto_schema.py``) reverse-engineers an *undocumented*
format: agy publishes no ``.proto`` schema, so the field/enum map below is recovered
empirically from the binary's embedded descriptors. Protobuf keys compatibility on field
*numbers*, and agy's ~weekly releases are normally *additive* (new fields/enum values), which a
number-keyed wire-walk tolerates by construction -- unknown fields are skipped and unknown enum
values fall back to ``STEP_TYPE_<n>``. The one change that would silently mis-decode is agy
*reusing* an existing field number for a new meaning: the walk would still parse, just read the
wrong bytes. Protobuf's own rules forbid that (it would break agy's stored ``.db``s too) and agy
controls both ends, so rather than guard against it at runtime we pin every number/enum this
decoder relies on against the live binary in a release-marked descriptor-diff test (see
``libs/mngr_antigravity/regenerating_protobuf_schema.md`` for the recovery process and that
test). The decode is otherwise deliberately defensive and lossy -- it degrades or skips
malformed or truncated input (empty timestamps, dropped steps, ``utf-8`` ``"replace"``) rather
than guaranteeing a faithful decode, because a best-effort transcript beats a crashed capture
pipeline. Treat these trade-offs as specific to scraping a hostile, opaque format -- do *not*
cargo-cult them as general repo conventions.

Since agy 1.0.4 (2026-06-01) the interactive conversation store is a protobuf SQLite
``.db`` per conversation (``$ANTIGRAVITY_APP_DATA_DIR/conversations/<conv_id>.db``); earlier
versions wrote a per-conversation JSONL transcript that ``stream_transcript.sh`` tailed.
This module replaces that source: it reads new ``steps`` rows from each of this agent's
conversation ``.db`` files and emits one JSON record per step. Each record keeps the old
JSONL's keys (``step_index``/``source``/``type``/``status``/``created_at``/``content`` plus
``_mngr_conv_id``) and adds what only the protobuf store carries (when a settled step
finished, ``completed_at``; tool-call ids, a tool step's ``tool_call``/``exit_code``/
``timed_out``; and a planner step's ``model_name``/``reasoning_effort``/``usage``), which
``common_transcript_convert.py`` maps into ATIF.

Records from a subagent's conversation also carry ``_mngr_is_sidechain`` (and
``_mngr_parent_conv_id`` when the parent is known), which the converter turns into ATIF
``extra.is_sidechain`` / ``extra.parent_conversation_id``. The lineage comes from the
conversation's own ``CortexTrajectoryMetadata`` (``trajectory_metadata_blob``); a ``.db``
without it falls back to the subagent lineage the capture hook recorded in
``antigravity_conversation_parents``. Conversations that neither source marks as a
subagent stay on the main lane rather than being guessed from ``root_conversation``.

``steps.step_payload`` is a serialized ``gemini_coder.Step`` protobuf. agy publishes no
schema; the field/enum map below was recovered from the binary's embedded descriptors (see
``libs/mngr_antigravity/regenerating_protobuf_schema.md`` for the recovery process and how to re-verify it
after an agy release). This decoder is a small, dependency-free protobuf wire-walk -- it
does not need the ``protobuf`` library or any shipped descriptors.

Run on the host (the streamer's environment) under ``python3``; ``stream_transcript.sh``
guards that ``python3`` exists before invoking it. One invocation is a single pass over all
of this agent's conversations; the caller loops.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import time
from collections.abc import Callable
from collections.abc import Iterator
from collections.abc import Sequence
from pathlib import Path

# gemini_coder.Step field numbers (recovered; see regenerating_protobuf_schema.md).
_STEP_TYPE = 1
_STEP_STATUS = 4
_STEP_METADATA = 5
_STEP_CODE_ACTION = 10
_STEP_USER_INPUT = 19
_STEP_PLANNER_RESPONSE = 20
_STEP_ERROR_MESSAGE = 24
# CortexErrorDetails populated directly on Step when a tool invocation fails at the harness layer.
_STEP_ERROR = 31
_STEP_GENERIC = 140
# CortexStepMetadata. created_at and completed_at are google.protobuf.Timestamps { f1 seconds;
# f2 nanos }. created_at is when agy opened the step: for a planner step that is when the model
# request went out, seconds before the reply. completed_at is set as the step settles, and on a
# planner step it is when the model finished generating.
_METADATA_CREATED_AT = 1
_METADATA_COMPLETED_AT = 8
_METADATA_SOURCE = 3
_METADATA_TOOL_CALL = 4
_METADATA_MODEL_USAGE = 9
_METADATA_SOURCE_TRAJECTORY_STEP_INFO = 20
_METADATA_MODEL_INFO = 24
_TIMESTAMP_SECONDS = 1
_TIMESTAMP_NANOS = 2
# CortexStepUserInput: the typed message lands in query (f1) or user_response (f2).
_USER_INPUT_QUERY = 1
_USER_INPUT_RESPONSE = 2
# CortexStepPlannerResponse
_PLANNER_RESPONSE_TEXT = 1
_PLANNER_THINKING = 3
_PLANNER_TOOL_CALLS = 7
# ChatToolCall (exa.codeium_common_pb): f1 id, f2 name, f3 arguments_json.
_TOOL_CALL_ID = 1
_TOOL_CALL_NAME = 2
_TOOL_CALL_ARGS = 3
# CortexStepErrorMessage.error (f3) and Step.error (f31) both hold a CortexErrorDetails
# sub-message: f2 short_error carries the actionable error (e.g. 429 RESOURCE_EXHAUSTED),
# while f1 user_error_message can be a generic banner ("Agent execution terminated due to
# error."); f3 full_error is the last-resort fallback.
_ERROR_MESSAGE_DETAILS = 3
_ERROR_DETAILS_USER_MESSAGE = 1
_ERROR_DETAILS_SHORT_ERROR = 2
_ERROR_DETAILS_FULL_ERROR = 3
# CortexStepGeneric (f140) -> GenericStepResult (f2): f1 result text, f6 google.protobuf.Any payload.
_GENERIC_RESULT = 2
_GENERIC_RESULT_TEXT = 1
_GENERIC_RESULT_PAYLOAD = 6
_ANY_TYPE_URL = 1
_ANY_VALUE = 2
_RUN_COMMAND_TYPE_URL = "type.googleapis.com/exa.cortex.core.tools.RunCommand"
_RUN_COMMAND_EXIT_CODE = 1
_RUN_COMMAND_TIMED_OUT = 2
_RUN_COMMAND_EXIT_CODE_UNKNOWN = 8
# ModelUsageStats (exa.codeium_common_pb): input_tokens is cache-exclusive; output_tokens includes thinking.
_USAGE_INPUT_TOKENS = 2
_USAGE_OUTPUT_TOKENS = 3
_USAGE_CACHE_WRITE_TOKENS = 4
_USAGE_CACHE_READ_TOKENS = 5
_USAGE_MESSAGE_ID = 7
_USAGE_THINKING_OUTPUT_TOKENS = 9
_USAGE_RESPONSE_OUTPUT_TOKENS = 10
# ModelInfo (exa.codeium_common_pb), carried on CortexStepMetadata.model_info when populated.
_MODEL_INFO_MODEL_NAME = 8
# SourceTrajectoryStepInfo (exa.cortex_pb): metadata_index references gen_metadata.idx.
_SOURCE_STEP_METADATA_INDEX = 3
# CortexStepGeneratorMetadata (stored in the sibling gen_metadata SQLite table) -> ChatModelMetadata.
_GEN_METADATA_CHAT_MODEL = 1
_GEN_METADATA_STEP_INDICES = 2
_CHAT_MODEL_USAGE = 4
_CHAT_MODEL_COMPLETION_CONFIG = 15
_CHAT_MODEL_RESPONSE_MODEL = 19
_CHAT_MODEL_DISPLAY_NAME = 21
_COMPLETION_CONFIG_THINKING_LEVEL = 19
# CortexTrajectoryMetadata (stored in the sibling trajectory_metadata_blob SQLite table, id='main').
_TRAJECTORY_META_PARENT_CONVERSATION_ID = 5
_TRAJECTORY_META_ROOT_CONVERSATION_ID = 6
_TRAJECTORY_META_SUBAGENT_SPEC = 8
_TRAJECTORY_META_NESTING_DEPTH = 17

# Enum value -> unprefixed CortexStepType / CortexStepSource / CortexStepStatus name.
# Only the names ``common_transcript.sh`` keys off need to be exact; others are informational
# (it drops every type it does not recognise). Unknown values fall back to ``STEP_TYPE_<n>``.
_STEP_TYPE_NAMES = {
    5: "CODE_ACTION",
    14: "USER_INPUT",
    15: "PLANNER_RESPONSE",
    17: "ERROR_MESSAGE",
    98: "CONVERSATION_HISTORY",
    101: "SYSTEM_MESSAGE",
    132: "GENERIC",
}
_STEP_SOURCE_NAMES = {
    2: "MODEL",
    3: "USER_IMPLICIT",
    4: "USER_EXPLICIT",
    5: "SYSTEM",
    6: "SYSTEM_SDK",
}
_STEP_STATUS_NAMES = {
    1: "PENDING",
    2: "RUNNING",
    3: "DONE",
    4: "INVALID",
    5: "CLEARED",
    6: "CANCELED",
    7: "ERROR",
    8: "GENERATING",
    9: "WAITING",
    11: "QUEUED",
    12: "INTERRUPTED",
}
# A step is "settled" -- safe to emit -- once it reaches one of these terminal statuses. While
# a step is still PENDING/RUNNING/GENERATING/WAITING/QUEUED its content is incomplete, so the
# streamer stops at it and re-checks next pass (preserving in-order, no-skip emission).
_TERMINAL_STATUSES = frozenset({3, 4, 5, 6, 7, 12})

# A 64-bit varint is at most 10 bytes; this bounds every decode loop.
_MAX_VARINT_BYTES = 10
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

# CortexStepType values whose content this decoder surfaces (others carry no transcript text).
_TYPE_USER_INPUT = 14
_TYPE_PLANNER_RESPONSE = 15
_TYPE_ERROR_MESSAGE = 17
_TYPE_GENERIC = 132

# genai.ThinkingLevel values carried on CompletionConfiguration.thinking_level.
_THINKING_LEVEL_EFFORTS = {
    1: "low",
    2: "high",
    3: "minimal",
    4: "medium",
    5: "xhigh",
}
# Parenthesised effort suffixes agy appends to ChatModelMetadata.model_display_name (e.g. "Gemini 4 Carbon (High)").
_DISPLAY_NAME_EFFORTS = frozenset({"minimal", "low", "medium", "high", "max", "xhigh"})
_DISPLAY_EFFORT_RE = re.compile(r"^(?P<base>.+?)\s+\((?P<effort>[A-Za-z]+)\)$")

# agy commits a settled step and its gen_metadata row in separate transactions, so a pass can
# see a DONE planner step before the row naming its model. An unresolved planner step waits out
# these delays (about 2 s), re-reading gen_metadata after each, before it is emitted without a
# model. The schedule is one budget per pass, shared by every step, so a db whose steps really
# lack gen_metadata costs at most one schedule per pass.
_METADATA_SETTLE_DELAYS = (0.05, 0.1, 0.2, 0.4, 0.5, 0.75)

_WIRE_VARINT = 0
_WIRE_64BIT = 1
_WIRE_LEN = 2
_WIRE_32BIT = 5


class _TruncatedError(Exception):
    """A protobuf blob ended mid-field; the step is skipped and retried next pass."""


def _read_varint(blob: bytes, start: int) -> tuple[int, int]:
    value = 0
    shift = 0
    index = start
    for _ in range(_MAX_VARINT_BYTES):
        if index >= len(blob):
            raise _TruncatedError("varint ran past end of blob")
        byte = blob[index]
        index += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, index
        shift += 7
    raise _TruncatedError("varint exceeded 10 bytes")


def _iter_fields(blob: bytes) -> Iterator[tuple[int, int, object]]:
    """Yield ``(field_number, wire_type, value)``; value is an int (varint) or bytes (len)."""
    index = 0
    length = len(blob)
    while index < length:
        tag, index = _read_varint(blob, index)
        field = tag >> 3
        wire = tag & 7
        if wire == _WIRE_VARINT:
            value, index = _read_varint(blob, index)
            yield field, wire, value
        elif wire == _WIRE_LEN:
            size, index = _read_varint(blob, index)
            if index + size > length:
                raise _TruncatedError("length-delimited field ran past end of blob")
            yield field, wire, blob[index : index + size]
            index += size
        elif wire == _WIRE_64BIT:
            if index + 8 > length:
                raise _TruncatedError("64-bit field ran past end of blob")
            yield field, wire, blob[index : index + 8]
            index += 8
        elif wire == _WIRE_32BIT:
            if index + 4 > length:
                raise _TruncatedError("32-bit field ran past end of blob")
            yield field, wire, blob[index : index + 4]
            index += 4
        else:
            # Wire types 3/4 (deprecated groups) and 6/7 (unused) cannot appear in a well-formed
            # blob -- a generic wire-walk skips any *field* it does not know, so an unknown *wire
            # type* means the bytes are truncated or corrupt, not merely schema-drifted (a renumber
            # keeps the wire valid). Treat it like the truncation guards above: stop so the caller
            # skips and retries the step, rather than silently emitting the fields parsed so far.
            raise _TruncatedError(f"unknown wire type {wire}")


def _first(blob: bytes, field_number: int) -> object | None:
    for field, _wire, value in _iter_fields(blob):
        if field == field_number:
            return value
    return None


def _first_str(blob: bytes, field_number: int) -> str:
    value = _first(blob, field_number)
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", "replace")
    return ""


def _first_message(blob: bytes, field_number: int) -> bytes | None:
    value = _first(blob, field_number)
    return bytes(value) if isinstance(value, (bytes, bytearray)) else None


def _all_messages(blob: bytes, field_number: int) -> list[bytes]:
    """Return every length-delimited (sub-message) value for a repeated field, in order."""
    return [
        bytes(value)
        for field, _wire, value in _iter_fields(blob)
        if field == field_number and isinstance(value, (bytes, bytearray))
    ]


def _first_varint(blob: bytes, field_number: int) -> int | None:
    value = _first(blob, field_number)
    return value if isinstance(value, int) else None


def _signed_varint(value: int) -> int:
    """Interpret a protobuf unsigned 64-bit varint as a signed two's-complement integer."""
    return value - (1 << 64) if value >= (1 << 63) else value


def _all_varints(blob: bytes, field_number: int) -> list[int]:
    """Return every varint for a repeated numeric field, supporting both packed and unpacked encodings."""
    values: list[int] = []
    for field, wire, value in _iter_fields(blob):
        if field != field_number:
            continue
        if wire == _WIRE_VARINT and isinstance(value, int):
            values.append(value)
        elif wire == _WIRE_LEN and isinstance(value, (bytes, bytearray)):
            packed = bytes(value)
            index = 0
            while index < len(packed):
                item, index = _read_varint(packed, index)
                values.append(item)
        else:
            # Fixed-width wire types cannot carry varints, so other encodings are skipped.
            pass
    return values


def _error_details_text(details: bytes | None) -> str:
    if details is None:
        return ""
    return (
        _first_str(details, _ERROR_DETAILS_SHORT_ERROR)
        or _first_str(details, _ERROR_DETAILS_USER_MESSAGE)
        or _first_str(details, _ERROR_DETAILS_FULL_ERROR)
    )


def _decode_tool_call(call: bytes) -> dict[str, str]:
    entry: dict[str, str] = {
        "name": _first_str(call, _TOOL_CALL_NAME),
        "args": _first_str(call, _TOOL_CALL_ARGS),
    }
    call_id = _first_str(call, _TOOL_CALL_ID)
    if call_id:
        entry["id"] = call_id
    return entry


def _decode_model_usage(usage_blob: bytes | None) -> dict[str, object] | None:
    """Decode a ``ModelUsageStats`` sub-message, or return ``None`` when no token counters are present.

    In proto3 a zero counter is omitted on the wire, so an inference that reported usage has at
    least one non-zero token field while any omitted sibling counter defaults to zero. Returning
    ``None`` when no counter field is present avoids fabricating zero-token metrics for steps that
    never recorded usage.
    """
    if usage_blob is None:
        return None
    input_tokens = _first_varint(usage_blob, _USAGE_INPUT_TOKENS)
    output_tokens = _first_varint(usage_blob, _USAGE_OUTPUT_TOKENS)
    cache_write_tokens = _first_varint(usage_blob, _USAGE_CACHE_WRITE_TOKENS)
    cache_read_tokens = _first_varint(usage_blob, _USAGE_CACHE_READ_TOKENS)
    thinking_output_tokens = _first_varint(usage_blob, _USAGE_THINKING_OUTPUT_TOKENS)
    response_output_tokens = _first_varint(usage_blob, _USAGE_RESPONSE_OUTPUT_TOKENS)
    if all(
        counter is None
        for counter in (
            input_tokens,
            output_tokens,
            cache_write_tokens,
            cache_read_tokens,
            thinking_output_tokens,
            response_output_tokens,
        )
    ):
        return None
    resolved_output = (
        output_tokens if output_tokens is not None else (thinking_output_tokens or 0) + (response_output_tokens or 0)
    )
    usage: dict[str, object] = {
        "input_tokens": input_tokens or 0,
        "output_tokens": resolved_output,
        "cache_read_tokens": cache_read_tokens or 0,
    }
    if cache_write_tokens is not None:
        usage["cache_write_tokens"] = cache_write_tokens
    if thinking_output_tokens is not None:
        usage["thinking_output_tokens"] = thinking_output_tokens
    message_id = _first_str(usage_blob, _USAGE_MESSAGE_ID)
    if message_id:
        usage["message_id"] = message_id
    return usage


def _parse_display_model_and_effort(display_name: str) -> tuple[str, str]:
    """Split an agy display name like ``Gemini 4 Carbon (High)`` into ``("Gemini 4 Carbon", "high")``."""
    match = _DISPLAY_EFFORT_RE.match(display_name.strip())
    if match is not None:
        effort = match.group("effort").lower()
        if effort in _DISPLAY_NAME_EFFORTS:
            return match.group("base").strip(), effort
    return display_name.strip(), ""


_GeneratorModelEntry = tuple[str, str]
_GeneratorModelLookup = tuple[
    dict[int, _GeneratorModelEntry],
    dict[int, _GeneratorModelEntry],
    dict[str, _GeneratorModelEntry],
]


def _resolve_generator_model(
    lookup: _GeneratorModelLookup,
    step_idx: int,
    metadata: bytes | None,
) -> _GeneratorModelEntry:
    by_step_idx, by_gen_idx, by_message_id = lookup
    direct = by_step_idx.get(step_idx)
    if direct is not None:
        return direct
    if metadata is not None:
        source_info = _first_message(metadata, _METADATA_SOURCE_TRAJECTORY_STEP_INFO)
        if source_info is not None:
            gen_idx = _first_varint(source_info, _SOURCE_STEP_METADATA_INDEX) or 0
            by_gen = by_gen_idx.get(gen_idx)
            if by_gen is not None:
                return by_gen
        usage = _first_message(metadata, _METADATA_MODEL_USAGE)
        if usage is not None:
            msg_id = _first_str(usage, _USAGE_MESSAGE_ID)
            if msg_id and msg_id in by_message_id:
                return by_message_id[msg_id]
    return "", ""


def _has_table(connection: sqlite3.Connection, table_name: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table_name,),
    ).fetchone()
    return row is not None


def _has_gen_metadata_table(connection: sqlite3.Connection) -> bool:
    """Older agy dbs have no ``gen_metadata`` table; their planner steps carry no generator model."""
    return _has_table(connection, "gen_metadata")


def _load_conversation_lineage(connection: sqlite3.Connection, conv_id: str) -> tuple[bool, str] | None:
    """Read ``(is_sidechain, parent_conversation_id)`` from ``trajectory_metadata_blob``, or ``None`` when absent.

    agy stores a serialized ``CortexTrajectoryMetadata`` under ``id = 'main'``. A subagent
    conversation carries ``parent_conversation_id`` (f5), a ``root_conversation_id`` (f6)
    distinct from ``conv_id``, a ``subagent_spec`` (f8), or ``nesting_depth`` (f17) > 0; a
    root conversation carries none of them. ``parent_conversation_id`` is returned only when
    f5 itself names a distinct conversation (``root_conversation_id`` is not substituted as
    parent, since a nested subagent's root differs from its parent). Returning ``None`` when
    the table or row is absent lets the caller fall back to hook-captured lineage.
    """
    if not _has_table(connection, "trajectory_metadata_blob"):
        return None
    row = connection.execute("SELECT data FROM trajectory_metadata_blob WHERE id = 'main'").fetchone()
    if row is None or not isinstance(row[0], (bytes, bytearray, memoryview)):
        return None
    blob = bytes(row[0])
    if not blob:
        return None
    try:
        parent_conv_id = _first_str(blob, _TRAJECTORY_META_PARENT_CONVERSATION_ID).strip()
        root_conv_id = _first_str(blob, _TRAJECTORY_META_ROOT_CONVERSATION_ID).strip()
        subagent_spec = _first_message(blob, _TRAJECTORY_META_SUBAGENT_SPEC)
        nesting_depth = _first_varint(blob, _TRAJECTORY_META_NESTING_DEPTH) or 0
    except _TruncatedError:
        return None
    has_parent = bool(parent_conv_id and parent_conv_id != conv_id)
    has_different_root = bool(root_conv_id and root_conv_id != conv_id)
    is_sidechain = has_parent or has_different_root or subagent_spec is not None or nesting_depth > 0
    resolved_parent = parent_conv_id if has_parent else ""
    return is_sidechain, resolved_parent


def _load_generator_models(connection: sqlite3.Connection) -> _GeneratorModelLookup:
    """Read model slugs and reasoning efforts from the sibling ``gen_metadata`` table when present."""
    by_step_idx: dict[int, _GeneratorModelEntry] = {}
    by_gen_idx: dict[int, _GeneratorModelEntry] = {}
    by_message_id: dict[str, _GeneratorModelEntry] = {}
    lookup: _GeneratorModelLookup = (by_step_idx, by_gen_idx, by_message_id)
    # Any sqlite error propagates so run_once retries the conversation instead of emitting
    # planner steps without their model.
    if not _has_gen_metadata_table(connection):
        return lookup
    rows = connection.execute("SELECT idx, data FROM gen_metadata").fetchall()
    for gen_idx, raw_data in rows:
        if not isinstance(raw_data, (bytes, bytearray, memoryview)):
            continue
        blob = bytes(raw_data)
        try:
            chat_model = _first_message(blob, _GEN_METADATA_CHAT_MODEL)
            if chat_model is None:
                continue
            response_model = _first_str(chat_model, _CHAT_MODEL_RESPONSE_MODEL).strip()
            display_name = _first_str(chat_model, _CHAT_MODEL_DISPLAY_NAME)
            base_display, display_effort = _parse_display_model_and_effort(display_name)
            completion_config = _first_message(chat_model, _CHAT_MODEL_COMPLETION_CONFIG)
            thinking_level = (
                _first_varint(completion_config, _COMPLETION_CONFIG_THINKING_LEVEL)
                if completion_config is not None
                else None
            )
            effort = _THINKING_LEVEL_EFFORTS.get(thinking_level or 0, "") or display_effort
            model_name = response_model or base_display
            if not model_name and not effort:
                continue
            resolved: _GeneratorModelEntry = (model_name, effort)
            if isinstance(gen_idx, int):
                by_gen_idx[gen_idx] = resolved
            for step_idx in _all_varints(blob, _GEN_METADATA_STEP_INDICES):
                by_step_idx[step_idx] = resolved
            usage = _first_message(chat_model, _CHAT_MODEL_USAGE)
            if usage is not None:
                msg_id = _first_str(usage, _USAGE_MESSAGE_ID)
                if msg_id:
                    by_message_id[msg_id] = resolved
        except _TruncatedError:
            continue
    return lookup


def _iso_timestamp(metadata: bytes | None, field_number: int) -> str:
    """Render one of ``metadata``'s protobuf Timestamps as ``YYYY-MM-DDTHH:MM:SS.ffffffZ``.

    agy stamps to the microsecond, so the fraction is kept: whole seconds would misplace a step
    by up to a second, and reorder steps that land within one.
    """
    if metadata is None:
        return ""
    timestamp = _first_message(metadata, field_number)
    if timestamp is None:
        return ""
    seconds = _first_varint(timestamp, _TIMESTAMP_SECONDS)
    if seconds is None:
        return ""
    nanos = _first_varint(timestamp, _TIMESTAMP_NANOS) or 0
    # A varint is unsigned and unbounded, but ``time.gmtime`` rejects values outside the
    # platform's ``time_t`` range (raising OverflowError, or OSError on some libc). Timestamps
    # are informational, so an out-of-range value -- from a corrupt or truncated payload, not
    # normal schema drift -- must degrade to an empty timestamp, not propagate out and abort the
    # whole decode pass. Valid nanos are below 10**9; anything else is equally corrupt.
    if nanos >= 1_000_000_000:
        return ""
    try:
        whole_seconds = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(seconds))
    except (OverflowError, OSError, ValueError):
        return ""
    # Always six digits, so the stamps sort as strings too.
    return f"{whole_seconds}.{nanos // 1000:06d}Z"


def decode_step(
    conv_id: str,
    idx: int,
    step_type: int,
    status: int,
    payload: bytes,
    *,
    model_name: str = "",
    reasoning_effort: str = "",
    is_sidechain: bool = False,
    parent_conv_id: str = "",
) -> dict[str, object]:
    """Decode one ``steps`` row into an old-JSONL-shaped record for ``common_transcript.sh``.

    Raises :class:`_TruncatedError` if the protobuf is incomplete (mid-write); the caller
    skips the step and retries on the next pass.
    """
    metadata = _first_message(payload, _STEP_METADATA)
    source_value = _first_varint(metadata, _METADATA_SOURCE) if metadata is not None else None
    record: dict[str, object] = {
        "step_index": idx,
        # ``source_value`` is ``int | None`` (None when metadata/source is absent); coerce it to
        # 0 so the key is always an int for this ``dict[int, str]`` lookup. 0 is not a mapped
        # source, so an absent source still falls through to the ``STEP_SOURCE_None`` label.
        "source": _STEP_SOURCE_NAMES.get(source_value or 0, f"STEP_SOURCE_{source_value}"),
        "type": _STEP_TYPE_NAMES.get(step_type, f"STEP_TYPE_{step_type}"),
        "status": _STEP_STATUS_NAMES.get(status, f"STEP_STATUS_{status}"),
        "created_at": _iso_timestamp(metadata, field_number=_METADATA_CREATED_AT),
        "_mngr_conv_id": conv_id,
    }
    completed_at = _iso_timestamp(metadata, field_number=_METADATA_COMPLETED_AT)
    if completed_at:
        record["completed_at"] = completed_at
    if is_sidechain:
        record["_mngr_is_sidechain"] = True
        if parent_conv_id and parent_conv_id != conv_id:
            record["_mngr_parent_conv_id"] = parent_conv_id
    if step_type == _TYPE_USER_INPUT:
        user_input = _first_message(payload, _STEP_USER_INPUT)
        if user_input is not None:
            record["content"] = _first_str(user_input, _USER_INPUT_QUERY) or _first_str(
                user_input, _USER_INPUT_RESPONSE
            )
    elif step_type == _TYPE_PLANNER_RESPONSE:
        planner = _first_message(payload, _STEP_PLANNER_RESPONSE)
        if planner is not None:
            record["content"] = _first_str(planner, _PLANNER_RESPONSE_TEXT)
            thinking = _first_str(planner, _PLANNER_THINKING)
            if thinking:
                record["thinking"] = thinking
            # tool_calls is a repeated ChatToolCall carrying id (f1), name (f2), and arguments_json (f3).
            tool_calls = [_decode_tool_call(call) for call in _all_messages(planner, _PLANNER_TOOL_CALLS)]
            if tool_calls:
                record["tool_calls"] = tool_calls
        resolved_model = model_name
        if not resolved_model and metadata is not None:
            model_info = _first_message(metadata, _METADATA_MODEL_INFO)
            if model_info is not None:
                resolved_model = _first_str(model_info, _MODEL_INFO_MODEL_NAME).strip()
        if resolved_model:
            record["model_name"] = resolved_model
        if reasoning_effort:
            record["reasoning_effort"] = reasoning_effort
        usage = _decode_model_usage(_first_message(metadata, _METADATA_MODEL_USAGE)) if metadata is not None else None
        if usage is not None:
            record["usage"] = usage
    elif step_type == _TYPE_ERROR_MESSAGE:
        error = _first_message(payload, _STEP_ERROR_MESSAGE)
        details = _first_message(error, _ERROR_MESSAGE_DETAILS) if error is not None else None
        if details is not None:
            record["content"] = _error_details_text(details)
    else:
        record.update(_decode_tool_result_fields(step_type, payload, metadata))
    return record


def _decode_run_command_fields(generic_result: bytes) -> dict[str, object]:
    """Read ``exit_code`` / ``timed_out`` from a ``RunCommand`` carried in ``GenericStepResult.payload``."""
    fields: dict[str, object] = {}
    any_payload = _first_message(generic_result, _GENERIC_RESULT_PAYLOAD)
    if any_payload is None or _first_str(any_payload, _ANY_TYPE_URL) != _RUN_COMMAND_TYPE_URL:
        return fields
    run_cmd = _first_message(any_payload, _ANY_VALUE)
    if run_cmd is None:
        return fields
    if not _first_varint(run_cmd, _RUN_COMMAND_EXIT_CODE_UNKNOWN):
        raw_exit = _first_varint(run_cmd, _RUN_COMMAND_EXIT_CODE)
        fields["exit_code"] = 0 if raw_exit is None else _signed_varint(raw_exit)
    if _first_varint(run_cmd, _RUN_COMMAND_TIMED_OUT):
        fields["timed_out"] = True
    return fields


def _decode_tool_result_fields(step_type: int, payload: bytes, metadata: bytes | None) -> dict[str, object]:
    """Decode the tool attribution and output of a ``GENERIC`` (or other tool-call-carrying) step."""
    fields: dict[str, object] = {}
    tool_call = _first_message(metadata, _METADATA_TOOL_CALL) if metadata is not None else None
    if tool_call is not None:
        decoded_call = _decode_tool_call(tool_call)
        if decoded_call.get("id") or decoded_call.get("name"):
            fields["tool_call"] = decoded_call
    if step_type != _TYPE_GENERIC and "tool_call" not in fields:
        return fields
    generic = _first_message(payload, _STEP_GENERIC)
    generic_result = _first_message(generic, _GENERIC_RESULT) if generic is not None else None
    output_text = _first_str(generic_result, _GENERIC_RESULT_TEXT) if generic_result is not None else ""
    if not output_text:
        # Failed tool calls leave GenericStepResult.result empty and store the error on Step.error.
        output_text = _error_details_text(_first_message(payload, _STEP_ERROR))
    if step_type == _TYPE_GENERIC or output_text:
        fields["content"] = output_text
    if generic_result is not None:
        fields.update(_decode_run_command_fields(generic_result))
    return fields


def _conversation_ids(conversation_ids_file: Path) -> list[str]:
    """Return the distinct, validated conversation UUIDs this agent owns (capture-hook file)."""
    if not conversation_ids_file.is_file():
        return []
    seen: list[str] = []
    for line in conversation_ids_file.read_text().splitlines():
        candidate = line.strip()
        if _UUID_RE.match(candidate) and candidate not in seen:
            seen.append(candidate)
    return seen


def _read_conversation_parents(state_dir: Path) -> dict[str, str]:
    """Return ``{conv_id: parent_id}`` for subagents recorded by ``capture_conversation_id.sh``.

    A two-token line (``<conv_id> <parent_id>``) records both sidechain status and parent; a
    one-token line (``<conv_id>``) records sidechain status with an empty parent.
    """
    parents_file = state_dir / "antigravity_conversation_parents"
    if not parents_file.is_file():
        return {}
    parent_by_conv_id: dict[str, str] = {}
    for line in parents_file.read_text().splitlines():
        parts = line.strip().split()
        if len(parts) == 1:
            conv_id = parts[0]
            if _UUID_RE.match(conv_id):
                parent_by_conv_id.setdefault(conv_id, "")
        elif len(parts) == 2:
            conv_id, parent_id = parts
            if _UUID_RE.match(conv_id) and _UUID_RE.match(parent_id) and conv_id != parent_id:
                parent_by_conv_id.setdefault(conv_id, parent_id)
        else:
            continue
    return parent_by_conv_id


def _read_offset(offset_dir: Path, conv_id: str) -> int:
    offset_file = offset_dir / conv_id
    if not offset_file.is_file():
        return -1
    text = offset_file.read_text().strip()
    # A corrupt offset file must reset to -1, not crash the pass. ``lstrip("-").isdigit()``
    # alone is not enough (e.g. "--5" passes it but ``int`` rejects it), so parse defensively.
    try:
        return int(text)
    except ValueError:
        return -1


def stream_conversation(
    db_path: Path,
    conv_id: str,
    offset: int,
    *,
    is_sidechain_fallback: bool = False,
    parent_conv_id_fallback: str = "",
    metadata_settle_delays: Sequence[float] = _METADATA_SETTLE_DELAYS,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[list[str], int]:
    """Return ``(json_lines, new_offset)`` for steps after ``offset`` in ``db_path``.

    Stops at the first non-terminal (still-generating) step so emission stays in order and
    nothing partial is written; that step is picked up once it settles. A settled planner step
    whose ``gen_metadata`` row is not yet committed waits on ``metadata_settle_delays`` (see
    ``_METADATA_SETTLE_DELAYS``) before it is emitted without a model.

    Opened ``mode=ro`` (read-only) -- deliberately NOT ``immutable=1``: agy is concurrently
    writing this db (typically WAL), so it is *not* immutable, and ``immutable=1`` would skip
    locking/WAL handling and risk inconsistent or stale reads. ``mode=ro`` reads committed data
    safely; a rare ``SQLITE_BUSY`` during a checkpoint surfaces as ``sqlite3.Error`` and ``run_once``
    just retries that conversation next pass. (Static-snapshot tooling that reads a completed,
    no-longer-written db could use ``immutable=1``; a live streamer must not.)
    """
    # Autocommit: every SELECT starts a fresh read transaction, so a gen_metadata re-read sees
    # rows agy committed to the WAL after the steps were read.
    connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, isolation_level=None)
    lines: list[str] = []
    new_offset = offset
    try:
        lineage = _load_conversation_lineage(connection, conv_id)
        if lineage is not None:
            is_sidechain, parent_conv_id = lineage
            if is_sidechain and not parent_conv_id and parent_conv_id_fallback and parent_conv_id_fallback != conv_id:
                parent_conv_id = parent_conv_id_fallback
        else:
            is_sidechain = is_sidechain_fallback
            parent_conv_id = parent_conv_id_fallback if is_sidechain else ""
        rows = connection.execute(
            "SELECT idx, step_type, status, step_payload FROM steps WHERE idx > ? ORDER BY idx",
            (offset,),
        ).fetchall()
        # Read gen_metadata after fetching steps so its rows are at least as fresh as any
        # settled step row read above, and only when a planner step needs a model resolved.
        has_planner_step = any(step_type == _TYPE_PLANNER_RESPONSE for _, step_type, _, _ in rows)
        gen_models: _GeneratorModelLookup = _load_generator_models(connection) if has_planner_step else ({}, {}, {})
        settle_delays = iter(
            metadata_settle_delays if has_planner_step and _has_gen_metadata_table(connection) else ()
        )
        for idx, step_type, status, payload in rows:
            if status not in _TERMINAL_STATUSES:
                break
            payload_bytes = bytes(payload)
            try:
                model_name = ""
                reasoning_effort = ""
                if step_type == _TYPE_PLANNER_RESPONSE:
                    metadata = _first_message(payload_bytes, _STEP_METADATA)
                    model_name, reasoning_effort = _resolve_generator_model(gen_models, idx, metadata)
                    if not model_name:
                        for delay in settle_delays:
                            sleep(delay)
                            gen_models = _load_generator_models(connection)
                            model_name, reasoning_effort = _resolve_generator_model(gen_models, idx, metadata)
                            if model_name:
                                break
                record = decode_step(
                    conv_id,
                    idx,
                    step_type,
                    status,
                    payload_bytes,
                    model_name=model_name,
                    reasoning_effort=reasoning_effort,
                    is_sidechain=is_sidechain,
                    parent_conv_id=parent_conv_id,
                )
            except _TruncatedError:
                # The step's protobuf is still being written (read mid-flush); stop here without
                # advancing the offset so it is re-read in full on the next pass.
                break
            lines.append(json.dumps(record, separators=(",", ":")))
            new_offset = idx
    finally:
        connection.close()
    return lines, new_offset


def run_once(state_dir: Path, app_data_dir: Path) -> int:
    """Do one pass over every conversation this agent owns; return the number of records emitted."""
    conversation_ids_file = state_dir / "antigravity_conversation_ids"
    output_file = state_dir / "logs" / "antigravity_transcript" / "events.jsonl"
    offset_dir = state_dir / "plugin" / "antigravity" / ".transcript_offsets"
    output_file.parent.mkdir(parents=True, exist_ok=True)
    offset_dir.mkdir(parents=True, exist_ok=True)

    parent_by_conv_id = _read_conversation_parents(state_dir)

    emitted = 0
    with output_file.open("a") as sink:
        for conv_id in _conversation_ids(conversation_ids_file):
            db_path = app_data_dir / "conversations" / f"{conv_id}.db"
            if not db_path.is_file():
                continue
            offset = _read_offset(offset_dir, conv_id)
            is_sidechain_fallback = conv_id in parent_by_conv_id
            parent_conv_id_fallback = parent_by_conv_id.get(conv_id, "")
            try:
                lines, new_offset = stream_conversation(
                    db_path,
                    conv_id,
                    offset,
                    is_sidechain_fallback=is_sidechain_fallback,
                    parent_conv_id_fallback=parent_conv_id_fallback,
                )
            except sqlite3.Error:
                # A transiently locked or mid-checkpoint db: skip this conversation this pass and
                # retry next pass rather than failing the whole cycle.
                continue
            for line in lines:
                sink.write(line + "\n")
            emitted += len(lines)
            if new_offset != offset:
                (offset_dir / conv_id).write_text(str(new_offset))
    return emitted


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Decode agy SQLite conversations into raw transcript records.")
    parser.add_argument("--state-dir", type=Path, required=True, help="$MNGR_AGENT_STATE_DIR")
    parser.add_argument("--app-data-dir", type=Path, required=True, help="$ANTIGRAVITY_APP_DATA_DIR")
    args = parser.parse_args(argv)
    run_once(args.state_dir, args.app_data_dir)


if __name__ == "__main__":
    main()
