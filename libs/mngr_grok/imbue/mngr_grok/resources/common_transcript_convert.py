#!/usr/bin/env python3
"""Common-transcript converter for grok agents, run by ``common_transcript.sh``.

Reads the raw transcript ``logs/grok_transcript/events.jsonl`` and appends ATIF-shaped records (``header`` /
``step`` / ``observation``, see ``imbue/mngr/agents/common_transcript_records.py``) to
``events/grok/common_transcript/events.jsonl``. Each raw line carries a ``session_id``, a ``parent_session_id`` and
either a line of one of grok's own transcripts (``record``, with ``line_index`` and ``read_at``) or a hook mngr's
handler recorded (``event``); ``grok_transcript_streamer.py`` describes both.

Each session is its own lane; a subagent session's records carry ``extra.is_sidechain`` and
``extra.parent_session_id`` in the same stream. Per lane:

  user_prompt event      -> user step, with the prompt's text, ``extra.prompt_id`` and the time it was submitted,
                            after the lane's held step
  user line              -> in a subagent session, a user step, with the text inside its ``<user_query>`` block. In a
                            top-level session, no step when it is the line of a prompt a ``user_prompt`` event named,
                            matched in the order they were submitted; any other user line is text grok wrote itself
                            (a Stop hook's feedback, the follow-up for a finished subagent) and becomes a system step.
  assistant line         -> one agent step: its text and its ``tool_use`` parts as tool calls; a ``CallDynamicTool``
                            part is a call of the tool its ``toolName`` names, with that tool's ``arguments``, and
                            ``extra.called_through`` holding ``CallDynamicTool`` and its ``namespace``. Grok writes
                            the line of a message that calls a tool as the tool starts, holding the calls alone, and
                            again as the tool ends, with the message's text ahead of them: a call an earlier line
                            gave is left out, and text that follows its calls is a step of its own, whose
                            ``extra.tool_call_ids`` names them. A step with a call is emitted at once. One with no
                            call is held until the lane's next line, or its next event other than a
                            ``subagent_start``, a ``tool_result`` or a compaction's start: grok can report a cancelled
                            turn's end after a compaction queued behind it has started.
  tool_start event       -> an agent step with the ``Task`` call of the spawn it names, with the spawn's
                            ``tool_input`` as its arguments, unless a line gave that call first: grok's
                            transcript does not always hold a ``Task`` call's line while its subagent runs.
  tool_result event      -> an observation record for the call ``tool_use_id`` names, emitted right after the step
                            holding that call, or at once when that step is already out. A subagent's result goes
                            to the lane of its ``subagent_session_id``. The observation of a ``spawn_subagent``
                            result names the session its ``success.agentId`` names as ``extra.subagent_session_id``,
                            and, when that session's ``subagent_start`` event came first, the type it named as
                            ``extra.subagent_type``.
  assistant line or      -> an observation with ``is_error`` and ``is_result_missing``, and no content, for each
  tool_start event of       call the turn made before it that has no result: grok ran none of its result hooks for
  the turn's next message   that call, as after a ``PreToolUse`` hook refuses one. A tool_start leaves out the
                            calls other tool_start events gave, which can be of its own message.
  turn_end event         -> ``extra.finish_reason`` (grok's own word for how the turn ended), ``extra.prompt_id``
                            and ``metrics`` on the held agent step, or on an empty agent step when none is held or
                            the turn's own user line has not arrived
  turn_ended line        -> ``extra.finish_reason`` (its ``status``) and ``metrics`` on the held agent step of a
                            subagent session
  compaction event       -> a system step "Context compaction performed", once grok reports it done
  subagent_start event   -> the subagent's type, for the spawn's result
  session_start or       -> releases the held step
  session_end event

``metrics`` come from the ``usage`` a turn's end carries: the sum of its entries, less what an earlier end of the
same prompt already reported. Grok's transcripts hold no reasoning and no times, so a step's ``timestamp`` is when the
hook ran for a step that stands for a hook, such as a top-level user step, or else when the streamer read its line,
and never earlier than the step before it in its session. An observation's ``timestamp`` is when grok's
``PostToolUse``, ``PostToolUseFailure`` or ``PermissionDenied`` hook ran, or, for a call with no result, when the
streamer read the line that follows it or the next spawn's ``PreToolUse`` hook ran, likewise never earlier than the
record before it. Its one result's ``content`` is the
result's text: grok's text when grok gave text (a failure's error, a result too large to give whole), else the first
text field of the result or of its ``success`` object among ``_RESULT_TEXT_FIELDS`` (a ``Shell`` command's
``output_for_prompt``), else the result as JSON text, and none where grok gave no result. Its ``extra`` holds
``tool_name`` (the call's ``function_name``), ``is_error``, the ``_RESULT_FLAGS`` that apply (``is_truncated`` when
grok gave a large result as text, ``is_permission_denied`` for a call grok's permission rules denied),
``duration_ms``, a command's ``exit_code`` and the lane's ``session_id``, ``parent_session_id`` and ``is_sidechain``.

Records are appended in input order, never sorted. Event ids start ``grok-<agent id>-<session id>-`` and end with the
line index (``line-<n>-<source>``), the prompt id (``<prompt id>-user``, ``<prompt id>-turn-end``), the count of the
session's compactions (``compaction-<n>``) or a digest of the call id (``start-<digest>``, ``result-<digest>``), so
reconverting the same input never duplicates a record, and two agents that resume one session never share an id; a
step still held at the end of the input is emitted only when ``_MNGR_EMIT_OPEN_STEPS=1``, and a result whose call
never arrives is never emitted.

Invoked as ``python3 common_transcript_convert.py`` with ``_INPUT_FILE`` and ``_OUTPUT_FILE`` set; warnings go to
stderr. Standard library only, compatible with Python 3.9.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from collections.abc import Container
from collections.abc import Iterable
from collections.abc import Mapping
from collections.abc import Sequence
from typing import Any
from typing import Final
from typing import Optional

_EMITTER: Final = "grok/common_transcript"
# Must match PINNED_ATIF_SCHEMA_VERSION in imbue/mngr/agents/common_transcript_records.py.
_SCHEMA_VERSION: Final = "ATIF-v1.7"
_USER_QUERY_BLOCK: Final = re.compile(r"<user_query>\n?(.*?)\n?</user_query>", re.DOTALL)
# The hook's name for the tool that starts a subagent, whose result names the subagent's session.
_SPAWN_SUBAGENT_HOOK_TOOL_NAME: Final = "spawn_subagent"
# The transcript's name for that tool.
_SPAWN_SUBAGENT_CALL_NAME: Final = "Task"
# The tool that calls another tool, named by its input's `toolName`, with that tool's input as `arguments`.
_DYNAMIC_TOOL_CALL_NAME: Final = "CallDynamicTool"
_TURN_ENDED_RECORD_TYPE: Final = "turn_ended"
_TOOL_RESULT_EVENT_TYPE: Final = "tool_result"
# The flags of a `tool_result` event an observation's `extra` repeats when set.
_RESULT_FLAGS: Final = ("is_truncated", "is_permission_denied", "is_result_missing")
# The fields grok's own session import reads a tool result's text from, in its order.
_RESULT_TEXT_FIELDS: Final = ("output_for_prompt", "content", "output", "stdout", "result")
_EVENT_ID_DIGEST_LENGTH: Final = 16
# The message of the system step a compaction becomes.
_COMPACTION_MESSAGE: Final = "Context compaction performed"
_COMPACTION_DONE_PHASE: Final = "post"
_METRIC_FIELDS: Final = (
    ("prompt_tokens", "inputTokens"),
    ("completion_tokens", "outputTokens"),
    ("cached_tokens", "cachedReadTokens"),
)
_METRIC_EXTRA_FIELDS: Final = (
    ("total_tokens", "totalTokens"),
    ("reasoning_tokens", "reasoningTokens"),
    ("cache_creation_tokens", "cacheCreationTokens"),
    ("model_calls", "modelCalls"),
)
# The counts read from an entry of grok's usage.json.
USAGE_COUNT_FIELDS: Final = tuple(grok_name for _, grok_name in _METRIC_FIELDS + _METRIC_EXTRA_FIELDS)
_LOGGER: Final = logging.getLogger("grok_common_transcript_convert")


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _as_text(value: Any) -> Optional[str]:
    return value if isinstance(value, str) else None


def _as_count(value: Any) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _header_event_id(agent_id: str) -> str:
    """The stream's header id, hashed from the agent id and emitter so every agent's header is distinct."""
    digest = hashlib.sha256("{}:{}".format(agent_id, _EMITTER).encode("utf-8", "replace")).hexdigest()[:32]
    return "header-" + digest


def build_header_record(agent_id: str) -> dict[str, Any]:
    return {
        "type": "header",
        "event_id": _header_event_id(agent_id),
        "emitter": _EMITTER,
        "schema_version": _SCHEMA_VERSION,
    }


def unwrap_user_text(text: str) -> str:
    """Return what the last ``<user_query>`` block of a user line holds, or the text unchanged without one."""
    blocks = _USER_QUERY_BLOCK.findall(text)
    return blocks[-1] if blocks else text


def sum_usage_entries(entries: Sequence[Any]) -> dict[str, int]:
    """The counts of a turn end's usage entries, summed per field; a field no entry counts is left out."""
    totals: dict[str, int] = {}
    for entry in entries:
        for field_name in USAGE_COUNT_FIELDS:
            count = _as_count(_as_dict(entry).get(field_name))
            if count is not None:
                totals[field_name] = totals.get(field_name, 0) + count
    return totals


def build_metrics(usage: Mapping[str, int], is_usage_incomplete: bool) -> dict[str, Any]:
    metrics: dict[str, Any] = {
        atif_name: usage[grok_name] for atif_name, grok_name in _METRIC_FIELDS if grok_name in usage
    }
    extra: dict[str, Any] = {
        extra_name: usage[grok_name] for extra_name, grok_name in _METRIC_EXTRA_FIELDS if grok_name in usage
    }
    if is_usage_incomplete:
        extra["usage_is_incomplete"] = True
    if extra:
        metrics["extra"] = extra
    return metrics


def build_tool_arguments(raw_input: Any) -> dict[str, Any]:
    if isinstance(raw_input, dict):
        return raw_input
    if raw_input is None:
        return {}
    return {"_raw": raw_input if isinstance(raw_input, str) else json.dumps(raw_input, separators=(",", ":"))}


def _new_lane(agent_id: str, session_id: str, parent_session_id: Optional[str]) -> dict[str, Any]:
    return {
        "session_id": session_id,
        "parent_session_id": parent_session_id,
        "event_id_prefix": "grok-{}-{}".format(agent_id, session_id),
        "held_step": None,
        # Prompt ids of the `user_prompt` events whose user line has not arrived, oldest first.
        "awaited_prompt_ids": [],
        # The `tool_result` events of calls whose step has not been emitted, by call id.
        "results_by_call_id": {},
        # The function name of each call of an emitted step, by call id.
        "emitted_function_name_by_call_id": {},
        # The function name of each call emitted in the turn in progress that has no result, by call id.
        "unanswered_function_name_by_call_id": {},
        # The ids of the calls a `tool_start` event gave.
        "started_call_ids": set(),
        # The type of each subagent a `subagent_start` event named, by its session id.
        "subagent_type_by_session_id": {},
        # The usage counts already reported for each prompt id.
        "reported_usage_by_prompt_id": {},
        "compaction_count": 0,
        "last_timestamp": "",
    }


def _lane_extra(lane: Mapping[str, Any]) -> dict[str, Any]:
    extra: dict[str, Any] = {"session_id": lane["session_id"]}
    if lane["parent_session_id"] is not None:
        extra["parent_session_id"] = lane["parent_session_id"]
        extra["is_sidechain"] = True
    return extra


def _build_step(event_id: str, timestamp: str, source: str, message: str, extra: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "type": "step",
        "event_id": event_id,
        "emitter": _EMITTER,
        "timestamp": timestamp,
        "source": source,
        "message": message,
        "extra": dict(extra),
    }


def _advance_lane_time(lane: dict[str, Any], timestamp: str) -> str:
    """The time of the lane's next step: `timestamp`, or the time of the step before it when that is later."""
    lane["last_timestamp"] = max(lane["last_timestamp"], timestamp)
    return lane["last_timestamp"]


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:_EVENT_ID_DIGEST_LENGTH]


def build_result_content(result: Any) -> Optional[str]:
    """The text of a tool's result: a text result as it is, else the first of ``_RESULT_TEXT_FIELDS`` that holds text
    in the result or in its ``success`` object, else the result as JSON text."""
    if result is None or isinstance(result, str):
        return result
    for fields in (_as_dict(result), _as_dict(_as_dict(result).get("success"))):
        for field_name in _RESULT_TEXT_FIELDS:
            text = _as_text(fields.get(field_name))
            if text is not None:
                return text
    return json.dumps(result, ensure_ascii=False, separators=(",", ":"))


def _build_observation(lane: dict[str, Any], result_event: Mapping[str, Any], function_name: str) -> dict[str, Any]:
    tool_call_id = result_event["tool_use_id"]
    extra: dict[str, Any] = {
        **_lane_extra(lane),
        "tool_name": function_name,
        "is_error": result_event.get("is_error") is True,
    }
    for flag in _RESULT_FLAGS:
        if result_event.get(flag) is True:
            extra[flag] = True
    duration_ms = _as_count(result_event.get("duration_ms"))
    if duration_ms is not None:
        extra["duration_ms"] = duration_ms
    exit_code = _as_count(_as_dict(result_event.get("result")).get("exit_code"))
    if exit_code is not None:
        extra["exit_code"] = exit_code
    subagent_session_id = _read_spawned_session_id(result_event)
    if subagent_session_id is not None:
        extra["subagent_session_id"] = subagent_session_id
        subagent_type = lane["subagent_type_by_session_id"].get(subagent_session_id)
        if subagent_type:
            extra["subagent_type"] = subagent_type
    return {
        "type": "observation",
        "event_id": "{}-result-{}".format(lane["event_id_prefix"], _digest(tool_call_id)),
        "emitter": _EMITTER,
        "timestamp": _advance_lane_time(lane, _as_text(result_event.get("timestamp")) or ""),
        "results": [
            {
                "source_call_id": tool_call_id,
                "content": build_result_content(result_event.get("result")),
                "extra": extra,
            }
        ],
    }


def _read_spawned_session_id(result_event: Mapping[str, Any]) -> Optional[str]:
    """The subagent session a spawn's result names in its ``success.agentId``, or None for any other result."""
    if result_event.get("tool_name") != _SPAWN_SUBAGENT_HOOK_TOOL_NAME:
        return None
    return _as_text(_as_dict(_as_dict(result_event.get("result")).get("success")).get("agentId"))


def _emit_step(lane: dict[str, Any], step: dict[str, Any], records: list[dict[str, Any]]) -> None:
    """Emit a step, then the result already recorded for each of its calls."""
    observations = []
    for tool_call in step.get("tool_calls", ()):
        tool_call_id = tool_call["tool_call_id"]
        lane["emitted_function_name_by_call_id"][tool_call_id] = tool_call["function_name"]
        result_event = lane["results_by_call_id"].pop(tool_call_id, None)
        if result_event is None:
            lane["unanswered_function_name_by_call_id"][tool_call_id] = tool_call["function_name"]
        else:
            observations.append(_build_observation(lane, result_event, tool_call["function_name"]))
    records.append(step)
    records.extend(observations)


def _release_held_step(lane: dict[str, Any], records: list[dict[str, Any]]) -> None:
    if lane["held_step"] is not None:
        _emit_step(lane, lane["held_step"], records)
        lane["held_step"] = None


def _close_unanswered_calls(
    lane: dict[str, Any], timestamp: str, records: list[dict[str, Any]], kept_call_ids: Container[str]
) -> None:
    """Emit, for each call of the turn in progress that has no result and is not in ``kept_call_ids``, a result
    saying grok reported none."""
    unanswered = lane["unanswered_function_name_by_call_id"]
    for tool_call_id, function_name in unanswered.items():
        if tool_call_id not in kept_call_ids:
            missing_result = {
                "tool_use_id": tool_call_id,
                "timestamp": timestamp,
                "is_error": True,
                "is_result_missing": True,
            }
            records.append(_build_observation(lane, missing_result, function_name))
    lane["unanswered_function_name_by_call_id"] = {
        tool_call_id: function_name
        for tool_call_id, function_name in unanswered.items()
        if tool_call_id in kept_call_ids
    }


def build_tool_call(tool_call_id: str, name: str, raw_input: Any) -> dict[str, Any]:
    """A tool call; one made through CallDynamicTool is the call of the tool it names, the wrapper under `extra`."""
    dynamic_tool_name = _as_text(raw_input.get("toolName")) if isinstance(raw_input, dict) else None
    if name != _DYNAMIC_TOOL_CALL_NAME or not dynamic_tool_name:
        return {"tool_call_id": tool_call_id, "function_name": name, "arguments": build_tool_arguments(raw_input)}
    called_through = {"function_name": name}
    namespace = _as_text(raw_input.get("namespace"))
    if namespace:
        called_through["namespace"] = namespace
    return {
        "tool_call_id": tool_call_id,
        "function_name": dynamic_tool_name,
        "arguments": build_tool_arguments(raw_input.get("arguments")),
        "extra": {"called_through": called_through},
    }


def _build_tool_calls(content: Sequence[Any]) -> list[dict[str, Any]]:
    tool_calls: list[dict[str, Any]] = []
    for part in content:
        part_fields = _as_dict(part)
        tool_call_id = _as_text(part_fields.get("id"))
        if part_fields.get("type") == "tool_use" and tool_call_id is not None:
            tool_calls.append(
                build_tool_call(tool_call_id, _as_text(part_fields.get("name")) or "", part_fields.get("input"))
            )
    return tool_calls


def _join_text_parts(content: Sequence[Any]) -> str:
    texts = [_as_text(_as_dict(part).get("text")) for part in content if _as_dict(part).get("type") == "text"]
    return "\n".join(text for text in texts if text is not None)


def _on_message_line(
    lane: dict[str, Any], record: Mapping[str, Any], line_index: int, read_at: str, records: list[dict[str, Any]]
) -> None:
    role = record.get("role")
    content = _as_list(_as_dict(record.get("message")).get("content"))
    event_id_prefix = "{}-line-{}".format(lane["event_id_prefix"], line_index)
    if role == "user":
        _release_held_step(lane, records)
        lane["unanswered_function_name_by_call_id"] = {}
        if lane["awaited_prompt_ids"]:
            lane["awaited_prompt_ids"].pop(0)
            return
        source = "system" if lane["parent_session_id"] is None else "user"
        timestamp = _advance_lane_time(lane, read_at)
        message = unwrap_user_text(_join_text_parts(content))
        records.append(
            _build_step("{}-{}".format(event_id_prefix, source), timestamp, source, message, _lane_extra(lane))
        )
    elif role == "assistant":
        _on_assistant_line(lane, content, event_id_prefix + "-agent", read_at, records)
    else:
        pass


def _on_assistant_line(
    lane: dict[str, Any], content: Sequence[Any], event_id: str, read_at: str, records: list[dict[str, Any]]
) -> None:
    """Emit or hold the step of a message of the model, less the calls a line of that message already gave."""
    _release_held_step(lane, records)
    tool_calls = _build_tool_calls(content)
    new_tool_calls = [
        tool_call
        for tool_call in tool_calls
        if tool_call["tool_call_id"] not in lane["emitted_function_name_by_call_id"]
    ]
    timestamp = _advance_lane_time(lane, read_at)
    if len(new_tool_calls) == len(tool_calls):
        _close_unanswered_calls(lane, timestamp, records, kept_call_ids=frozenset())
    text = _join_text_parts(content)
    step = _build_step(event_id, timestamp, "agent", text, _lane_extra(lane))
    if not tool_calls:
        lane["held_step"] = step
    elif new_tool_calls:
        step["tool_calls"] = new_tool_calls
        _emit_step(lane, step, records)
    elif text:
        step["extra"]["tool_call_ids"] = [tool_call["tool_call_id"] for tool_call in tool_calls]
        _emit_step(lane, step, records)
    else:
        pass


def _emit_turn_closing_step(
    lane: dict[str, Any],
    step: dict[str, Any],
    extra: Mapping[str, Any],
    usage: Mapping[str, int],
    usage_entries: Sequence[Any],
    records: list[dict[str, Any]],
) -> None:
    """Emit an agent step carrying how its turn ended, the usage not yet reported for it and the model it ran on."""
    step["extra"].update(extra)
    is_usage_incomplete = any(_as_dict(entry).get("usageIsIncomplete") is True for entry in usage_entries)
    metrics = build_metrics(usage, is_usage_incomplete)
    if metrics:
        step["metrics"] = metrics
    model_name = _find_model_name(usage_entries)
    if model_name is not None:
        step["model_name"] = model_name
    _emit_step(lane, step, records)


def _find_model_name(usage_entries: Sequence[Any]) -> Optional[str]:
    model_names = [_as_text(_as_dict(entry).get("primaryModelId")) for entry in usage_entries]
    return next((model_name for model_name in model_names if model_name), None)


def _on_turn_end_event(
    lane: dict[str, Any], event: Mapping[str, Any], usage_entries: Sequence[Any], records: list[dict[str, Any]]
) -> None:
    prompt_id = _as_text(event.get("prompt_id")) or ""
    extra: dict[str, Any] = {"prompt_id": prompt_id}
    for extra_name, event_name in (("finish_reason", "native_type"), ("error_details", "error_details")):
        value = _as_text(event.get(event_name))
        if value:
            extra[extra_name] = value
    usage = sum_usage_entries(usage_entries)
    reported_usage = lane["reported_usage_by_prompt_id"].get(prompt_id, {})
    lane["reported_usage_by_prompt_id"][prompt_id] = usage
    unreported_usage = {
        field_name: max(0, count - reported_usage.get(field_name, 0)) for field_name, count in usage.items()
    }
    step = lane["held_step"]
    if step is None:
        event_id = "{}-{}-turn-end".format(lane["event_id_prefix"], prompt_id)
        timestamp = _advance_lane_time(lane, _as_text(event.get("timestamp")) or "")
        step = _build_step(event_id, timestamp, "agent", "", _lane_extra(lane))
    lane["held_step"] = None
    _emit_turn_closing_step(lane, step, extra, unreported_usage, usage_entries, records)


def _on_compaction_event(lane: dict[str, Any], event: Mapping[str, Any], records: list[dict[str, Any]]) -> None:
    if event.get("phase") != _COMPACTION_DONE_PHASE:
        return
    _release_held_step(lane, records)
    prompt_id = _as_text(event.get("prompt_id")) or ""
    extra = {**_lane_extra(lane), "context_management": {"type": "compaction", "boundary": "replace"}}
    for extra_name, value in (("prompt_id", prompt_id), ("trigger", _as_text(event.get("source")))):
        if value:
            extra[extra_name] = value
    event_id = "{}-compaction-{}".format(lane["event_id_prefix"], lane["compaction_count"])
    lane["compaction_count"] += 1
    timestamp = _advance_lane_time(lane, _as_text(event.get("timestamp")) or "")
    records.append(_build_step(event_id, timestamp, "system", _COMPACTION_MESSAGE, extra))


def _on_tool_result_event(lane: dict[str, Any], event: Mapping[str, Any], records: list[dict[str, Any]]) -> None:
    """Emit a tool call's result after its call's step, holding it until that step is emitted."""
    tool_call_id = _as_text(event.get("tool_use_id"))
    if not tool_call_id:
        return
    function_name = lane["emitted_function_name_by_call_id"].get(tool_call_id)
    if function_name is None:
        lane["results_by_call_id"][tool_call_id] = event
    else:
        lane["unanswered_function_name_by_call_id"].pop(tool_call_id, None)
        records.append(_build_observation(lane, event, function_name))


def _on_user_prompt_event(
    lane: dict[str, Any], event: Mapping[str, Any], prompt_id: str, records: list[dict[str, Any]]
) -> None:
    """Emit a submitted prompt's user step, after the step held for the turn before it."""
    _release_held_step(lane, records)
    lane["awaited_prompt_ids"].append(prompt_id)
    event_id = "{}-{}-user".format(lane["event_id_prefix"], prompt_id)
    timestamp = _advance_lane_time(lane, _as_text(event.get("timestamp")) or "")
    message = _as_text(event.get("prompt")) or ""
    records.append(_build_step(event_id, timestamp, "user", message, {**_lane_extra(lane), "prompt_id": prompt_id}))


def _on_tool_start_event(lane: dict[str, Any], event: Mapping[str, Any], records: list[dict[str, Any]]) -> None:
    """Emit the step of a spawn's ``Task`` call that no line gave yet."""
    tool_call_id = _as_text(event.get("tool_use_id"))
    is_spawn = event.get("tool_name") == _SPAWN_SUBAGENT_HOOK_TOOL_NAME
    if not tool_call_id or not is_spawn or tool_call_id in lane["emitted_function_name_by_call_id"]:
        return
    _release_held_step(lane, records)
    event_id = "{}-start-{}".format(lane["event_id_prefix"], _digest(tool_call_id))
    timestamp = _advance_lane_time(lane, _as_text(event.get("timestamp")) or "")
    _close_unanswered_calls(lane, timestamp, records, kept_call_ids=lane["started_call_ids"])
    lane["started_call_ids"].add(tool_call_id)
    step = _build_step(event_id, timestamp, "agent", "", _lane_extra(lane))
    step["tool_calls"] = [build_tool_call(tool_call_id, _SPAWN_SUBAGENT_CALL_NAME, event.get("tool_input"))]
    _emit_step(lane, step, records)


def _on_subagent_start_event(lane: dict[str, Any], event: Mapping[str, Any]) -> None:
    subagent_session_id = _as_text(event.get("subagent_id"))
    subagent_type = _as_text(event.get("subagent_type"))
    if subagent_session_id is not None and subagent_type:
        lane["subagent_type_by_session_id"][subagent_session_id] = subagent_type


def _on_event(
    lane: dict[str, Any], event: Mapping[str, Any], usage_entries: Sequence[Any], records: list[dict[str, Any]]
) -> None:
    event_type = event.get("type")
    prompt_id = _as_text(event.get("prompt_id"))
    if event_type == "turn_end":
        if prompt_id in lane["awaited_prompt_ids"]:
            _release_held_step(lane, records)
        _on_turn_end_event(lane, event, usage_entries, records)
        lane["awaited_prompt_ids"] = [awaited for awaited in lane["awaited_prompt_ids"] if awaited != prompt_id]
        lane["unanswered_function_name_by_call_id"] = {}
    elif event_type == "compaction":
        _on_compaction_event(lane, event, records)
    elif event_type == "subagent_start":
        _on_subagent_start_event(lane, event)
    elif event_type == "user_prompt":
        if prompt_id is not None:
            _on_user_prompt_event(lane, event, prompt_id, records)
    elif event_type == "tool_start":
        _on_tool_start_event(lane, event, records)
    elif event_type == _TOOL_RESULT_EVENT_TYPE:
        _on_tool_result_event(lane, event, records)
    elif event_type in ("session_start", "session_end"):
        _release_held_step(lane, records)
        lane["awaited_prompt_ids"] = []
        lane["unanswered_function_name_by_call_id"] = {}
    else:
        pass


def _apply_raw_entry(
    agent_id: str, lanes: dict[str, dict[str, Any]], entry: Mapping[str, Any], records: list[dict[str, Any]]
) -> None:
    """Fold one raw-transcript line into its session's lane, appending any records it completes."""
    session_id = _as_text(entry.get("session_id"))
    if session_id is None:
        return
    parent_session_id = _as_text(entry.get("parent_session_id"))
    event = entry.get("event")
    if isinstance(event, dict) and event.get("type") == _TOOL_RESULT_EVENT_TYPE:
        subagent_session_id = _as_text(event.get("subagent_session_id"))
        if subagent_session_id:
            session_id, parent_session_id = subagent_session_id, session_id
    if session_id not in lanes:
        lanes[session_id] = _new_lane(agent_id, session_id, parent_session_id)
    lane = lanes[session_id]
    usage_entries = _as_list(entry.get("usage"))
    record = entry.get("record")
    line_index = _as_count(entry.get("line_index"))
    read_at = _as_text(entry.get("read_at"))
    if isinstance(event, dict):
        _on_event(lane, event, usage_entries, records)
    elif not isinstance(record, dict) or line_index is None or read_at is None:
        pass
    elif record.get("type") == _TURN_ENDED_RECORD_TYPE:
        step = lane["held_step"]
        lane["held_step"] = None
        if step is not None:
            status = _as_text(record.get("status"))
            extra = {"finish_reason": status} if status else {}
            _emit_turn_closing_step(lane, step, extra, sum_usage_entries(usage_entries), usage_entries, records)
    else:
        _on_message_line(lane, record, line_index, read_at, records)


def build_common_records(
    entries: Iterable[Mapping[str, Any]], is_emitting_open_steps: bool, agent_id: str
) -> list[dict[str, Any]]:
    """Convert an agent's raw-transcript entries to common records, in emission order (no header, no dedup)."""
    lanes: dict[str, dict[str, Any]] = {}
    records: list[dict[str, Any]] = []
    for entry in entries:
        _apply_raw_entry(agent_id, lanes, entry, records)
    if is_emitting_open_steps:
        for lane in lanes.values():
            _release_held_step(lane, records)
    return records


def _read_raw_entries(input_file: str) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    with open(input_file, encoding="utf-8", errors="replace") as raw_file:
        for line_index, line in enumerate(raw_file):
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError as error:
                _LOGGER.warning("Skipped unparseable raw transcript line %d: %s", line_index + 1, error)
                continue
            if isinstance(entry, dict):
                entries.append(entry)
    return entries


def _load_existing_event_ids(output_file: str) -> set[str]:
    event_ids: set[str] = set()
    if not os.path.isfile(output_file):
        return event_ids
    with open(output_file, encoding="utf-8", errors="replace") as output:
        for line_index, line in enumerate(output):
            if not line.strip():
                continue
            try:
                event_id = _as_dict(json.loads(line)).get("event_id")
            except json.JSONDecodeError as error:
                _LOGGER.warning("Ignored unparseable common transcript line %d: %s", line_index + 1, error)
                continue
            if isinstance(event_id, str):
                event_ids.add(event_id)
    return event_ids


def _select_new_records(
    records: Sequence[Mapping[str, Any]], existing_event_ids: set[str], agent_id: str
) -> list[Mapping[str, Any]]:
    new_records: list[Mapping[str, Any]] = []
    seen_event_ids = set(existing_event_ids)
    for record in records:
        if record["event_id"] not in seen_event_ids:
            seen_event_ids.add(record["event_id"])
            new_records.append(record)
    if new_records and _header_event_id(agent_id) not in existing_event_ids:
        new_records.insert(0, build_header_record(agent_id))
    return new_records


def _append_on_a_fresh_line(output_file: str, data: bytes) -> None:
    """Append ``data``, first ending a torn last line so the appended lines never join it."""
    with open(output_file, "ab+") as output:
        output.seek(0, os.SEEK_END)
        if output.tell() > 0:
            output.seek(-1, os.SEEK_END)
            if output.read(1) != b"\n":
                output.write(b"\n")
        output.write(data)


def convert(input_file: str, output_file: str, is_emitting_open_steps: bool, agent_id: str) -> int:
    """Append the not-yet-emitted common records for ``input_file`` to ``output_file``; return how many."""
    if not os.path.isfile(input_file):
        return 0
    records = build_common_records(_read_raw_entries(input_file), is_emitting_open_steps, agent_id)
    new_records = _select_new_records(records, _load_existing_event_ids(output_file), agent_id)
    if not new_records:
        return 0
    os.makedirs(os.path.dirname(output_file), exist_ok=True)
    lines = "".join(json.dumps(record, separators=(",", ":")) + "\n" for record in new_records)
    _append_on_a_fresh_line(output_file, lines.encode("utf-8"))
    return len(new_records)


def convert_from_environment(environ: Mapping[str, str]) -> int:
    """Run ``convert`` on the files, flag and agent state directory ``common_transcript.sh`` passes in ``environ``."""
    state_dir = environ.get("MNGR_AGENT_STATE_DIR", "")
    agent_id = os.path.basename(os.path.normpath(state_dir)) if state_dir else ""
    return convert(
        environ["_INPUT_FILE"],
        environ["_OUTPUT_FILE"],
        is_emitting_open_steps=environ.get("_MNGR_EMIT_OPEN_STEPS") == "1",
        agent_id=agent_id,
    )


def main() -> None:
    logging.basicConfig(format="%(message)s", level=logging.WARNING)
    convert_from_environment(os.environ)


if __name__ == "__main__":
    main()
