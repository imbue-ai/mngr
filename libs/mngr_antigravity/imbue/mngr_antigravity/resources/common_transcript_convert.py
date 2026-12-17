#!/usr/bin/env python3
"""Common-transcript converter for antigravity agents (invoked by common_transcript.sh).

Reads the raw antigravity transcript (``logs/antigravity_transcript/events.jsonl``,
produced by stream_transcript.sh with each event augmented to carry
``_mngr_conv_id``) and appends semantically important events to
``events/antigravity/common_transcript/events.jsonl`` as ATIF-shaped stream
records (``header`` / ``step`` / ``observation``; see
``specs/atif-transcript-alignment/spec.md`` and the canonical schema in
``imbue/mngr/agents/common_transcript_records.py``).

It emits:
  USER_EXPLICIT/USER_INPUT     -> user step  (agy's clean typed text)
  MODEL/PLANNER_RESPONSE       -> agent step (tool_calls, model_name, reasoning_effort,
                                    and token usage metrics attached; the planner's
                                    thinking becomes reasoning_content)
  GENERIC (or tool_call step)  -> observation record (paired by native ChatToolCall.id
                                    with its originating PLANNER_RESPONSE tool_call)
  MODEL/CODE_ACTION            -> observation record (fallback for call-id-less action
                                    records, paired with the most recent tool_call in
                                    the conversation)
  everything else              -> dropped (bookkeeping / forward-compat)

Planner thinking is *not* a record of its own: ``decode_agy_transcript.py`` reads it
from ``CortexStepPlannerResponse``'s thinking field and hangs it on the same
PLANNER_RESPONSE record as a ``thinking`` key, so it lands directly on that step's
``reasoning_content`` with no cross-record merging to do.

A user step is stamped when agy recorded the message (``created_at``); an agent
step and an observation are stamped when their step finished (``completed_at``),
falling back to ``created_at`` for a step that carries no finish. A planner step's
``created_at`` is when the model request went out, seconds before the reply it
holds existed.

Records are appended in input-stream order, never sorted: the doc-builder treats
append order as authoritative, and a record whose ``created_at`` the decoder
degraded takes conversion time as its timestamp, which would sort a tool output
away from the step that called it.

Tool-call ids prefer agy's native ``ChatToolCall.id`` when present, falling back to
synthetic ``"<conv_id>-<step_index>-tc<idx>"`` ids when absent. Event ids are
deterministic, so re-processing the same input never produces duplicates (dedup
against the set of event_ids already in the output file, the ``header`` line
included).

Nothing is truncated: ``arguments`` is the complete decoded args object (agy
serializes them as a JSON string; anything that does not parse to an object rides
whole under ``_raw``) and observation ``content`` is the full output text. agy's
own per-conversation annotations (``conversation_id``, ``step_index``, and for
directly invoked subagents ``is_sidechain: true`` plus ``parent_conversation_id``
when known) live under the ATIF ``extra`` objects, since every other field on a
record is an ATIF field.

Invoked as ``python3 common_transcript_convert.py`` with the input/output paths
passed via the ``_INPUT_FILE`` / ``_OUTPUT_FILE`` environment variables that
common_transcript.sh sets. Malformed or null lines are dropped silently; only an
uncaught exception writes to stderr, which the shell reports as a convert error
(the count of appended records is printed to stdout for common_transcript.sh to
capture). Split out of
the shell script (it used to be an inline ``python3`` heredoc) so the logic is
lintable, type-checked, and unit-testable directly rather than only through a
subprocess.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from typing import Any
from typing import Union

# A parsed-JSON value of unspecified shape. Stdlib-only (pydantic isn't importable
# under the host's bare python3). Spelled with Union, not ``|``: this assignment runs
# at import, and ``|`` on types needs python 3.10+. noqa stops ruff rewriting it.
JsonValue = Union[str, int, float, bool, None, list, dict]  # noqa: UP007

_EMITTER = "antigravity/common_transcript"
# The ATIF revision these records follow; must match PINNED_ATIF_SCHEMA_VERSION in
# imbue/mngr/agents/common_transcript_records.py.
_SCHEMA_VERSION = "ATIF-v1.7"


def _parse_arguments(args: JsonValue) -> dict[str, Any]:
    """Return the complete ATIF ``arguments`` object for a decoded tool call.

    agy's ``ChatToolCall.args`` is a JSON string. Whatever does not parse to a JSON
    object rides whole under ``_raw`` so nothing is lost.
    """
    if isinstance(args, dict):
        return args
    if isinstance(args, str):
        # An absent or empty native payload means "no arguments", not a raw empty string.
        if not args.strip():
            return {}
        try:
            parsed = json.loads(args)
        except json.JSONDecodeError:
            return {"_raw": args}
        return parsed if isinstance(parsed, dict) else {"_raw": args}
    return {"_raw": json.dumps(args, separators=(",", ":"))}


def _tool_call_id(conv_id: str, step_index: JsonValue, idx: int) -> str:
    return f"{conv_id}-{step_index}-tc{idx}"


def _iso_timestamp(value: JsonValue) -> str:
    """Return the record's ISO 8601 timestamp, falling back to conversion time.

    ATIF step and observation records require a timestamp, and the decoder degrades
    a corrupt or absent ``created_at`` to "". Conversion time is the closest
    approximation available on the host, and the doc-builder orders by stream
    position rather than by timestamp.
    """
    if isinstance(value, str) and value:
        return value
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _header_event_id(agent_id: str) -> str:
    """A per-stream header id, hashed from the agent id and emitter.

    A fixed "header" id repeats identically for every agent on every host, so
    analytics' fleet-wide event-id dedupe collapses all header rows to one --
    destroying the per-agent (emitter, schema_version) mix. The agent id is a
    UUID4-based value, so distinct agents never collide; a migrated agent keeps
    its id on the new host, which is the right grain for its one logical stream.
    """
    digest = hashlib.sha256(f"{agent_id}:{_EMITTER}".encode("utf-8", "replace")).hexdigest()[:32]
    return f"header-{digest}"


def _header_record(agent_id: str) -> dict[str, Any]:
    return {
        "type": "header",
        "event_id": _header_event_id(agent_id),
        "emitter": _EMITTER,
        "schema_version": _SCHEMA_VERSION,
    }


def _annotations(
    conv_id: str,
    step_index: JsonValue,
    *,
    is_sidechain: bool = False,
    parent_conv_id: str = "",
) -> dict[str, Any]:
    """agy's per-conversation annotations, as they ride under an ATIF ``extra`` object."""
    extra: dict[str, Any] = {"conversation_id": conv_id, "step_index": step_index}
    if is_sidechain:
        extra["is_sidechain"] = True
        if parent_conv_id and parent_conv_id != conv_id:
            extra["parent_conversation_id"] = parent_conv_id
    return extra


def _step_record(event_id: str, timestamp: str, source: str, message: str, extra: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "step",
        "event_id": event_id,
        "emitter": _EMITTER,
        "timestamp": timestamp,
        "source": source,
        "message": message,
        "extra": extra,
    }


def _non_negative_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _build_metrics(usage: Any) -> dict[str, Any] | None:
    """Map agy's ``ModelUsageStats`` dict onto ATIF ``metrics``.

    agy's ``input_tokens`` is cache-exclusive, whereas ATIF's ``prompt_tokens`` is
    cache-inclusive (every prompt token, fresh or cached), so the fresh, cache-read,
    and cache-write buckets are summed into ``prompt_tokens``. ``output_tokens``
    already includes ``thinking_output_tokens``.
    """
    if not isinstance(usage, dict):
        return None
    input_tokens = _non_negative_int(usage.get("input_tokens"))
    output_tokens = _non_negative_int(usage.get("output_tokens"))
    cache_read_tokens = _non_negative_int(usage.get("cache_read_tokens"))
    cache_write_tokens = _non_negative_int(usage.get("cache_write_tokens"))
    thinking_output_tokens = _non_negative_int(usage.get("thinking_output_tokens"))
    if all(
        counter is None
        for counter in (
            input_tokens,
            output_tokens,
            cache_read_tokens,
            cache_write_tokens,
            thinking_output_tokens,
        )
    ):
        return None
    resolved_cache_read = cache_read_tokens or 0
    resolved_cache_write = cache_write_tokens or 0
    metrics: dict[str, Any] = {
        "prompt_tokens": (input_tokens or 0) + resolved_cache_read + resolved_cache_write,
        "completion_tokens": output_tokens or 0,
        "cached_tokens": resolved_cache_read,
    }
    metrics_extra: dict[str, Any] = {}
    if cache_write_tokens is not None:
        metrics_extra["cache_creation_input_tokens"] = cache_write_tokens
    if thinking_output_tokens is not None:
        metrics_extra["reasoning_output_tokens"] = thinking_output_tokens
    if metrics_extra:
        metrics["extra"] = metrics_extra
    return metrics


def _agent_step_record(
    event_id: str,
    timestamp: str,
    raw: dict[str, Any],
    text: str,
    tool_calls: list[dict[str, Any]],
    conv_id: str,
    step_index: JsonValue,
    *,
    is_sidechain: bool = False,
    parent_conv_id: str = "",
) -> dict[str, Any]:
    """Build the ATIF agent step for a PLANNER_RESPONSE record, with its model, reasoning, calls, and metrics."""
    step_extra = _annotations(conv_id, step_index, is_sidechain=is_sidechain, parent_conv_id=parent_conv_id)
    raw_usage = raw.get("usage")
    if isinstance(raw_usage, dict):
        message_id = raw_usage.get("message_id")
        if isinstance(message_id, str) and message_id:
            step_extra["message_id"] = message_id
    step = _step_record(event_id, timestamp, "agent", text, step_extra)
    model_name = raw.get("model_name")
    if isinstance(model_name, str) and model_name:
        step["model_name"] = model_name
    reasoning_effort = raw.get("reasoning_effort")
    if isinstance(reasoning_effort, str) and reasoning_effort:
        step["reasoning_effort"] = reasoning_effort
    thinking = raw.get("thinking")
    if isinstance(thinking, str) and thinking:
        step["reasoning_content"] = thinking
    if tool_calls:
        step["tool_calls"] = tool_calls
    metrics = _build_metrics(raw_usage)
    if metrics is not None:
        step["metrics"] = metrics
    return step


def _tool_result_record(
    event_id: str,
    timestamp: str,
    raw: dict[str, Any],
    content: str,
    call_id: str,
    tool_name: str,
    conv_id: str,
    step_index: JsonValue,
    *,
    is_sidechain: bool = False,
    parent_conv_id: str = "",
) -> dict[str, Any]:
    """Build the ATIF observation answering ``call_id``, flagging non-DONE, non-zero-exit, and timed-out results."""
    exit_code = raw.get("exit_code")
    has_exit_code = isinstance(exit_code, int) and not isinstance(exit_code, bool)
    is_error = (
        raw.get("status", "DONE") != "DONE" or (has_exit_code and exit_code != 0) or raw.get("timed_out") is True
    )
    result_extra: dict[str, Any] = {
        "is_error": is_error,
        "tool_name": tool_name,
        **_annotations(conv_id, step_index, is_sidechain=is_sidechain, parent_conv_id=parent_conv_id),
    }
    if has_exit_code:
        result_extra["exit_code"] = exit_code
    return {
        "type": "observation",
        "event_id": event_id,
        "emitter": _EMITTER,
        "timestamp": timestamp,
        "results": [{"source_call_id": call_id, "content": content, "extra": result_extra}],
    }


def _is_tool_result(source: Any, type_: Any, raw: dict[str, Any]) -> bool:
    if type_ == "GENERIC" or (source == "MODEL" and type_ == "CODE_ACTION"):
        return True
    return type_ not in ("USER_INPUT", "PLANNER_RESPONSE", "ERROR_MESSAGE") and isinstance(raw.get("tool_call"), dict)


def _pair_tool_result(
    raw: dict[str, Any],
    conv_id: str,
    tool_name_by_call_id: dict[tuple[str, str], str],
    last_tool_call_by_conv_out: dict[str, tuple[str, str]],
) -> tuple[str, str] | None:
    """Return the ``(tool_call_id, tool_name)`` a tool-result record answers, or ``None`` for an orphan.

    A native ``tool_call.id`` pairs directly; a record without one consumes the conversation's
    most recent pending call from ``last_tool_call_by_conv_out``.
    """
    raw_tc = raw.get("tool_call")
    if not isinstance(raw_tc, dict):
        return last_tool_call_by_conv_out.pop(conv_id, None)
    tc_id = raw_tc.get("id")
    tc_name = raw_tc.get("name")
    explicit_name = tc_name if isinstance(tc_name, str) else ""
    if isinstance(tc_id, str) and tc_id:
        pending_call = last_tool_call_by_conv_out.get(conv_id)
        if pending_call is not None and pending_call[0] == tc_id:
            del last_tool_call_by_conv_out[conv_id]
        return (tc_id, explicit_name or tool_name_by_call_id.get((conv_id, tc_id), ""))
    pending = last_tool_call_by_conv_out.pop(conv_id, None)
    if pending is None:
        return None
    return (pending[0], explicit_name or pending[1])


def _load_existing_ids(output_file: str) -> set[str]:
    ids: set[str] = set()
    if not os.path.isfile(output_file):
        return ids
    with open(output_file, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                ids.add(json.loads(line)["event_id"])
            except (json.JSONDecodeError, KeyError):
                continue
    return ids


def convert(input_file: str, output_file: str, agent_id: str = "") -> int:
    """Append new common-transcript records from ``input_file`` to ``output_file``; return the count.

    ``agent_id`` seeds the stream's header event id; the production entrypoint
    passes the agent state directory's basename.
    """
    existing_ids = _load_existing_ids(output_file)
    if not os.path.isfile(input_file):
        return 0

    # Records in input-stream order: the doc-builder treats append order as
    # authoritative, so an observation must never precede its own call's step.
    records: list[dict[str, Any]] = []
    # Track every emitted tool call by (conv_id, call_id) for native-id pairing on
    # GENERIC tool steps, plus the most recent call per conversation for call-id-less
    # CODE_ACTION events.
    tool_name_by_call_id: dict[tuple[str, str], str] = {}
    last_tool_call_by_conv: dict[str, tuple[str, str]] = {}

    with open(input_file, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                raw = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(raw, dict):
                continue

            conv_id = raw.get("_mngr_conv_id", "")
            if not conv_id:
                continue
            step_index = raw.get("step_index")
            if step_index is None:
                continue
            created_timestamp = _iso_timestamp(raw.get("created_at"))
            finished_timestamp = _iso_timestamp(raw.get("completed_at") or raw.get("created_at"))
            source = raw.get("source", "")
            type_ = raw.get("type", "")
            is_sidechain = raw.get("_mngr_is_sidechain") is True
            raw_parent_conv_id = raw.get("_mngr_parent_conv_id")
            parent_conv_id = raw_parent_conv_id if isinstance(raw_parent_conv_id, str) else ""

            if source == "USER_EXPLICIT" and type_ == "USER_INPUT":
                event_id = f"{conv_id}-{step_index}-user"
                if event_id in existing_ids:
                    continue
                # agy's SQLite store records the clean typed text directly in
                # CortexStepUserInput.query, so content is already the user's message.
                # A non-string content is a real schema break and an empty one carries
                # no signal, so both are dropped.
                content = raw.get("content")
                text = content.strip() if isinstance(content, str) else ""
                if not text:
                    continue
                records.append(
                    _step_record(
                        event_id,
                        created_timestamp,
                        "user",
                        text,
                        _annotations(conv_id, step_index, is_sidechain=is_sidechain, parent_conv_id=parent_conv_id),
                    )
                )

            elif source == "MODEL" and type_ == "PLANNER_RESPONSE":
                text = raw.get("content", "")
                raw_tool_calls = raw.get("tool_calls") or []
                tool_calls: list[dict[str, Any]] = []
                last_call: tuple[str, str] | None = None
                for idx, tc in enumerate(raw_tool_calls):
                    if not isinstance(tc, dict):
                        continue
                    name = tc.get("name")
                    tool_name = name if isinstance(name, str) else ""
                    raw_id = tc.get("id")
                    call_id = raw_id if isinstance(raw_id, str) and raw_id else _tool_call_id(conv_id, step_index, idx)
                    tool_calls.append(
                        {
                            "tool_call_id": call_id,
                            "function_name": tool_name,
                            "arguments": _parse_arguments(tc.get("args")),
                        }
                    )
                    tool_name_by_call_id[(conv_id, call_id)] = tool_name
                    last_call = (call_id, tool_name)

                event_id = f"{conv_id}-{step_index}-assistant"
                if event_id not in existing_ids:
                    records.append(
                        _agent_step_record(
                            event_id,
                            finished_timestamp,
                            raw,
                            text if isinstance(text, str) else "",
                            tool_calls,
                            conv_id,
                            step_index,
                            is_sidechain=is_sidechain,
                            parent_conv_id=parent_conv_id,
                        )
                    )
                if last_call is not None:
                    last_tool_call_by_conv[conv_id] = last_call

            elif _is_tool_result(source, type_, raw):
                paired = _pair_tool_result(raw, conv_id, tool_name_by_call_id, last_tool_call_by_conv)
                # ATIF requires source_call_id on every streamed result; drop orphan actions
                # that neither carry a native call id nor follow a pending tool call.
                if paired is None:
                    continue
                event_id = f"{conv_id}-{step_index}-tool_result"
                if event_id in existing_ids:
                    continue
                # A non-string content (JSON null, or a list/dict) carries no usable
                # output text, so drop it rather than emit an unpopulated result.
                content = raw.get("content")
                if not isinstance(content, str):
                    continue
                call_id, tool_name = paired
                records.append(
                    _tool_result_record(
                        event_id,
                        finished_timestamp,
                        raw,
                        content,
                        call_id,
                        tool_name,
                        conv_id,
                        step_index,
                        is_sidechain=is_sidechain,
                        parent_conv_id=parent_conv_id,
                    )
                )

            else:
                # Bookkeeping (SYSTEM/CONVERSATION_HISTORY) and any future agy
                # source/type combination we don't recognize: dropped best-effort.
                continue

    if not records:
        return 0

    # The header is the first line of the stream, written on the first append and
    # deduped by its event_id like every other record.
    if _header_event_id(agent_id) not in existing_ids:
        records.insert(0, _header_record(agent_id))

    os.makedirs(os.path.dirname(output_file), exist_ok=True)
    with open(output_file, "a", encoding="utf-8") as f:
        for record in records:
            f.write(json.dumps(record, separators=(",", ":")) + "\n")

    return len(records)


if __name__ == "__main__":
    _state_dir = os.environ.get("MNGR_AGENT_STATE_DIR", "")
    _agent_id = os.path.basename(os.path.normpath(_state_dir)) if _state_dir else ""
    print(convert(os.environ["_INPUT_FILE"], os.environ["_OUTPUT_FILE"], agent_id=_agent_id))
