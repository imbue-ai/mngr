#!/usr/bin/env python3
"""Common-transcript converter for grok agents, run by ``common_transcript.sh``.

Reads the raw transcript ``logs/grok_transcript/events.jsonl`` and appends ATIF-shaped records (``header`` /
``step``, see ``imbue/mngr/agents/common_transcript_records.py``) to
``events/grok/common_transcript/events.jsonl``. Each raw line carries a ``session_id``, a ``parent_session_id`` and
either a line of one of grok's own transcripts (``record``, with ``line_index`` and ``read_at``) or a hook mngr's
handler recorded (``event``); ``grok_transcript_streamer.py`` describes both.

Each session is its own lane; a subagent session's records carry ``extra.is_sidechain`` and
``extra.parent_session_id`` in the same stream. Per lane:

  user line              -> user step, with the text inside its ``<user_query>`` block. In a top-level session it
                            is a user step only when a ``user_prompt`` event names its prompt, which
                            ``extra.prompt_id`` then holds; any other user line is text grok wrote itself (a Stop
                            hook's feedback, the follow-up for a finished subagent) and becomes a system step.
  assistant line         -> one agent step: its text and its ``tool_use`` parts as tool calls. The step is held
                            until the lane's next line, or its next event other than a ``user_prompt``, a
                            ``subagent_start`` or a compaction's start: grok can report a cancelled turn's end
                            after what was queued behind it has started.
  turn_end event         -> ``extra.finish_reason`` (grok's own word for how the turn ended), ``extra.prompt_id``
                            and ``metrics`` on the held agent step, or on an empty agent step when none is held or
                            the turn's own user line has not arrived
  turn_ended line        -> ``extra.finish_reason`` (its ``status``) and ``metrics`` on the held agent step of a
                            subagent session
  compaction event       -> a system step "Context compaction performed", once grok reports it done
  subagent_start event   -> ``extra`` link to the subagent session on the ``Task`` call that started it
  session_start or       -> releases the held step
  session_end event

``metrics`` come from the ``usage`` a turn's end carries: the sum of its entries, less what an earlier end of the
same prompt already reported. Grok's transcripts hold no tool results, no reasoning and no times, so a step's
``timestamp`` is when the streamer read its line, or when the hook ran for a step that stands for no line, and never
earlier than the step before it in its session.

Records are appended in input order, never sorted. Event ids start ``grok-<agent id>-<session id>-`` and end with the
line index (``line-<n>-<source>``), the prompt id (``<prompt id>-turn-end``) or the count of the session's compactions
(``compaction-<n>``), so reconverting the same input never duplicates a record, and two agents that resume one session
never share an id; a step still held at the end of the input is emitted only when ``_MNGR_EMIT_OPEN_STEPS=1``.

Invoked as ``python3 common_transcript_convert.py`` with ``_INPUT_FILE`` and ``_OUTPUT_FILE`` set; warnings go to
stderr. Standard library only, compatible with Python 3.9.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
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
_SPAWN_SUBAGENT_TOOL_NAME: Final = "Task"
_TURN_ENDED_RECORD_TYPE: Final = "turn_ended"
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
        # Links of the `subagent_start` events whose `Task` call has not arrived, oldest first.
        "awaited_subagent_links": [],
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


def _release_held_step(lane: dict[str, Any], records: list[dict[str, Any]]) -> None:
    if lane["held_step"] is not None:
        records.append(lane["held_step"])
        lane["held_step"] = None


def _link_subagent(tool_call: dict[str, Any], link: Mapping[str, Any]) -> None:
    tool_call["extra"] = {name: value for name, value in link.items() if name != "description"}


def _find_unlinked_spawn_call(
    tool_calls: Sequence[dict[str, Any]], description: Optional[str]
) -> Optional[dict[str, Any]]:
    """The subagent-starting call without a link whose description matches, else the first one without a link."""
    candidates = [
        call for call in tool_calls if call["function_name"] == _SPAWN_SUBAGENT_TOOL_NAME and "extra" not in call
    ]
    matching = [call for call in candidates if _as_text(call["arguments"].get("description")) == description]
    return (matching or candidates or [None])[0]


def _build_tool_calls(lane: dict[str, Any], content: Sequence[Any]) -> list[dict[str, Any]]:
    tool_calls: list[dict[str, Any]] = []
    for part in content:
        part_fields = _as_dict(part)
        tool_call_id = _as_text(part_fields.get("id"))
        if part_fields.get("type") != "tool_use" or tool_call_id is None:
            continue
        tool_calls.append(
            {
                "tool_call_id": tool_call_id,
                "function_name": _as_text(part_fields.get("name")) or "",
                "arguments": build_tool_arguments(part_fields.get("input")),
            }
        )
    for link in list(lane["awaited_subagent_links"]):
        spawn_call = _find_unlinked_spawn_call(tool_calls, link["description"])
        if spawn_call is not None:
            _link_subagent(spawn_call, link)
            lane["awaited_subagent_links"].remove(link)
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
        timestamp = _advance_lane_time(lane, read_at)
        extra = _lane_extra(lane)
        is_user_prompt = lane["parent_session_id"] is not None or bool(lane["awaited_prompt_ids"])
        if lane["awaited_prompt_ids"]:
            extra["prompt_id"] = lane["awaited_prompt_ids"].pop(0)
        source = "user" if is_user_prompt else "system"
        message = unwrap_user_text(_join_text_parts(content))
        records.append(_build_step("{}-{}".format(event_id_prefix, source), timestamp, source, message, extra))
    elif role == "assistant":
        _release_held_step(lane, records)
        timestamp = _advance_lane_time(lane, read_at)
        step = _build_step(
            event_id_prefix + "-agent", timestamp, "agent", _join_text_parts(content), _lane_extra(lane)
        )
        tool_calls = _build_tool_calls(lane, content)
        if tool_calls:
            step["tool_calls"] = tool_calls
        lane["held_step"] = step
    else:
        pass


def _emit_turn_closing_step(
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
    records.append(step)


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
    _emit_turn_closing_step(step, extra, unreported_usage, usage_entries, records)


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


def _on_subagent_start_event(lane: dict[str, Any], event: Mapping[str, Any]) -> None:
    subagent_session_id = _as_text(event.get("subagent_id"))
    if subagent_session_id is None:
        return
    link: dict[str, Any] = {
        "subagent_session_id": subagent_session_id,
        "description": _as_text(event.get("description")),
    }
    subagent_type = _as_text(event.get("subagent_type"))
    if subagent_type:
        link["subagent_type"] = subagent_type
    held_tool_calls = _as_dict(lane["held_step"]).get("tool_calls", [])
    spawn_call = _find_unlinked_spawn_call(held_tool_calls, link["description"])
    if spawn_call is not None:
        _link_subagent(spawn_call, link)
    else:
        lane["awaited_subagent_links"].append(link)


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
        lane["awaited_subagent_links"] = []
    elif event_type == "compaction":
        _on_compaction_event(lane, event, records)
    elif event_type == "subagent_start":
        _on_subagent_start_event(lane, event)
    elif event_type == "user_prompt":
        lane["awaited_subagent_links"] = []
        if prompt_id is not None:
            lane["awaited_prompt_ids"].append(prompt_id)
    elif event_type in ("session_start", "session_end"):
        _release_held_step(lane, records)
        lane["awaited_prompt_ids"] = []
        lane["awaited_subagent_links"] = []
    else:
        pass


def _apply_raw_entry(
    agent_id: str, lanes: dict[str, dict[str, Any]], entry: Mapping[str, Any], records: list[dict[str, Any]]
) -> None:
    """Fold one raw-transcript line into its session's lane, appending any records it completes."""
    session_id = _as_text(entry.get("session_id"))
    if session_id is None:
        return
    if session_id not in lanes:
        lanes[session_id] = _new_lane(agent_id, session_id, _as_text(entry.get("parent_session_id")))
    lane = lanes[session_id]
    usage_entries = _as_list(entry.get("usage"))
    event = entry.get("event")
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
            _emit_turn_closing_step(step, extra, sum_usage_entries(usage_entries), usage_entries, records)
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
