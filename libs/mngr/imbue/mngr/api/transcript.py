import json
from collections.abc import Sequence
from typing import Any
from typing import Final

from loguru import logger

from imbue.imbue_common.pure import pure
from imbue.mngr.agents.common_transcript_records import LEGACY_RECORD_TYPE_NAMES
from imbue.mngr.agents.common_transcript_records import OLD_FORMAT_STREAM_EXPLANATION
from imbue.mngr.api.events import read_common_transcript_content
from imbue.mngr.api.events import resolve_events_target
from imbue.mngr.api.find import find_one_agent
from imbue.mngr.config.agent_config_registry import resolve_agent_type
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.errors import MngrError
from imbue.mngr.primitives import AgentAddress
from imbue.mngr.primitives import AgentOrHostAddress
from imbue.mngr.primitives import DiscoveredAgent
from imbue.mngr.utils.jsonl_warn import MalformedJsonLineWarner

# Display-time truncation caps for human rendering; `is_full` disables them.
_TOOL_INPUT_DISPLAY_LIMIT: Final[int] = 200
_TOOL_OUTPUT_DISPLAY_LIMIT: Final[int] = 2000
_REASONING_DISPLAY_LIMIT: Final[int] = 500

# The roles --role accepts: the ATIF step sources plus 'tool' for observation records.
_ROLE_VOCABULARY: Final[tuple[str, ...]] = ("user", "agent", "system", "tool")


class OldFormatTranscriptError(MngrError):
    """Raised when an agent's stream predates the ATIF cutover and so cannot be rendered."""

    user_help_text = (
        "The raw native transcript is still available under logs/<agent_type>_transcript/, and "
        "'mngr event <agent>' still shows the raw records."
    )


def _truncate_for_display(text: str, limit: int, is_full: bool) -> str:
    if is_full or len(text) <= limit:
        return text
    return text[:limit] + "..."


def _dict_items(value: Any) -> list[dict[str, Any]]:
    """The dict entries of a value that should be a list of objects (empty if it is not)."""
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _observation_results(observation: Any) -> list[dict[str, Any]]:
    """The result objects of a value that should be an ATIF observation (empty if it is not)."""
    return _dict_items(observation.get("results")) if isinstance(observation, dict) else []


def _render_content(content: Any) -> str:
    """Render an ATIF content value: a plain string, or a list of multimodal content parts.

    Image parts have no text to show, so they render as a placeholder naming their
    media type; text parts contribute their text.
    """
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return str(content)
    rendered: list[str] = []
    for part in _dict_items(content):
        match part.get("type"):
            case "text":
                rendered.append(str(part.get("text") or ""))
            case "image":
                source = part.get("source")
                media_type = source.get("media_type", "unknown") if isinstance(source, dict) else "unknown"
                rendered.append(f"[image: {media_type}]")
            case _:
                continue
    return "\n".join(rendered)


def assert_agent_type_is_resolvable(address: AgentOrHostAddress, mngr_ctx: MngrContext) -> None:
    """Raise if the targeted agent's type cannot be resolved; a resolved type is never refused here.

    The common transcript is a file contract, not a class one: an agent type whose class does not implement
    ``HasCommonTranscriptMixin`` (e.g. a config-defined ``command`` subtype whose process writes the
    ``common_transcript`` convention itself, like a chat room's reader) still reads fine, and one that wrote
    nothing gets the discovery's own clear "No common transcript found" answer. No-op for HostAddress targets;
    only agent-scoped lookups are validated here.
    """
    if not isinstance(address, AgentAddress):
        return
    _host_ref, agent_ref = find_one_agent(address, mngr_ctx)
    assert_discovered_agent_type_is_resolvable(agent_ref, mngr_ctx)


def assert_discovered_agent_type_is_resolvable(agent_ref: DiscoveredAgent, mngr_ctx: MngrContext) -> None:
    """``assert_agent_type_is_resolvable`` for an agent the caller has already discovered."""
    agent_type = agent_ref.agent_type
    if agent_type is None:
        # Agent's data.json lacks 'type'; defer to downstream error rather than blocking.
        return
    # Resolve through the parent_type chain (and aliases) so a config-defined
    # subtype (a custom [agent_types.X] whose parent_type is e.g. 'claude') maps
    # to its parent's class, rather than failing a flat class-registry lookup.
    # A type we cannot resolve raises here (UnknownAgentTypeError, or MngrError if
    # its plugin is disabled), which is correct: if we cannot resolve the type we
    # do not know how to read it, so block rather than fall through to discovery.
    resolve_agent_type(agent_type, mngr_ctx.config)


def parse_transcript_events(
    content: str,
    roles: tuple[str, ...],
    source_description: str,
) -> list[dict[str, Any]]:
    """Parse JSONL content into transcript events, optionally filtering by role.

    Raises :class:`OldFormatTranscriptError` for a stream carrying the retired
    pre-ATIF record types: its records cannot be rendered, and the check runs
    before role filtering so it fires whatever filters were passed.
    """
    events: list[dict[str, Any]] = []
    record_count = 0
    warner = MalformedJsonLineWarner(source_description=source_description)
    for line in content.splitlines():
        parsed = warner.parse(line)
        if parsed is None:
            continue
        event, _ = parsed
        record_count += 1
        record_type = event.get("type")
        if record_type in LEGACY_RECORD_TYPE_NAMES:
            raise OldFormatTranscriptError(
                f"The {source_description} uses the retired pre-ATIF format ('{record_type}' records) and "
                f"cannot be rendered: {OLD_FORMAT_STREAM_EXPLANATION}"
            )
        if roles and _get_event_role(event) not in roles:
            continue
        events.append(event)
    # A filter that matches nothing on a stream that does have records is almost always a
    # mistyped role, which would otherwise look like an empty transcript.
    if roles and record_count > 0 and len(events) == 0:
        logger.warning(
            "No records in the {} match --role {} (valid roles: {})",
            source_description,
            ", ".join(roles),
            ", ".join(_ROLE_VOCABULARY),
        )
    return events


def read_live_transcript_events(
    address: AgentOrHostAddress,
    roles: tuple[str, ...],
    mngr_ctx: MngrContext,
) -> list[dict[str, Any]]:
    """Read a live target's whole common transcript, keeping the records in ``roles`` (all when empty)."""
    target = resolve_events_target(address=address, mngr_ctx=mngr_ctx)
    event_file_name, content = read_common_transcript_content(target)
    return parse_transcript_events(
        content,
        roles=roles,
        source_description=f"transcript file '{event_file_name}' for {target.display_name}",
    )


def _get_event_role(event: dict[str, Any]) -> str | None:
    """Extract the role from a common transcript event.

    A step's role is its ATIF source ('user' | 'agent' | 'system'), an
    observation's role is 'tool', and the header (stream framing) has none.
    """
    match event.get("type", ""):
        case "step":
            source = event.get("source")
            return str(source) if source is not None else None
        case "observation":
            return "tool"
        case _:
            return None


def _format_atif_step_human(event: dict[str, Any], timestamp: str, is_full: bool) -> str:
    source = event.get("source", "unknown")
    lines: list[str] = []
    reasoning = event.get("reasoning_content")
    if reasoning:
        lines.append(f"  (thinking) {_truncate_for_display(str(reasoning), _REASONING_DISPLAY_LIMIT, is_full)}")
    message = event.get("message", "")
    if message:
        lines.append(str(message))
    for tool_call in _dict_items(event.get("tool_calls")):
        function_name = tool_call.get("function_name", "unknown")
        arguments_preview = _truncate_for_display(
            json.dumps(tool_call.get("arguments") or {}, separators=(",", ":")), _TOOL_INPUT_DISPLAY_LIMIT, is_full
        )
        lines.append(f"  -> {function_name}({arguments_preview})")
    # System steps may carry their result inline.
    for result in _observation_results(event.get("observation")):
        content = _render_content(result.get("content") or "")
        if content:
            lines.append(_truncate_for_display(content, _TOOL_OUTPUT_DISPLAY_LIMIT, is_full))
    body = "\n".join(lines) if lines else "(no content)"
    return f"[{timestamp}] {source}:\n{body}"


def _format_atif_observation_human(event: dict[str, Any], timestamp: str, is_full: bool) -> str:
    blocks: list[str] = []
    for result in _observation_results(event):
        extra = result.get("extra")
        extra_fields = extra if isinstance(extra, dict) else {}
        tool_name = extra_fields.get("tool_name", "unknown")
        error_marker = " [ERROR]" if extra_fields.get("is_error") else ""
        content = _truncate_for_display(
            _render_content(result.get("content") or ""), _TOOL_OUTPUT_DISPLAY_LIMIT, is_full
        )
        blocks.append(f"[{timestamp}] tool ({tool_name}){error_marker}:\n{content}")
    if not blocks:
        return f"[{timestamp}] tool: (no results)"
    return "\n\n".join(blocks)


def _format_event_human(event: dict[str, Any], is_full: bool) -> str:
    """Format a single transcript event for human-readable display."""
    event_type = event.get("type", "unknown")
    timestamp = event.get("timestamp", "")

    # Trim sub-second precision for readability
    if "." in timestamp:
        timestamp = timestamp.split(".")[0] + "Z"

    match event_type:
        case "step":
            return _format_atif_step_human(event, timestamp, is_full)

        case "observation":
            return _format_atif_observation_human(event, timestamp, is_full)

        case _:
            return f"[{timestamp}] {event_type}: {json.dumps(event)}"


@pure
def format_transcript_human(events: Sequence[dict[str, Any]], is_full: bool) -> str:
    """The events in `mngr transcript`'s human format, e.g. ``<event>\\n\\n<event>\\n``."""
    return "\n".join(f"{_format_event_human(event, is_full)}\n" for event in events)
