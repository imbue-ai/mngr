import json
import sys
from pathlib import Path
from typing import Any
from typing import assert_never

import click
from click_option_group import optgroup
from loguru import logger
from pydantic import Field

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.mngr.api.events import EventsTarget
from imbue.mngr.api.events import build_events_target_for_discovered_agent
from imbue.mngr.api.events import read_common_transcript_content
from imbue.mngr.api.events import resolve_events_target
from imbue.mngr.api.find import ResolvedAgentAddress
from imbue.mngr.api.find import UnresolvedAgentAddress
from imbue.mngr.api.find import find_each_agent_by_address
from imbue.mngr.api.preservation import PreservedAgentArchive
from imbue.mngr.api.preservation import discover_preserved_agent_archives
from imbue.mngr.api.trajectory import build_trajectory_for_agent
from imbue.mngr.api.trajectory import build_trajectory_for_preserved_agent
from imbue.mngr.api.trajectory import find_one_preserved_archive
from imbue.mngr.api.trajectory import read_preserved_common_transcript
from imbue.mngr.api.transcript import OldFormatTranscriptError
from imbue.mngr.api.transcript import assert_agent_type_is_resolvable
from imbue.mngr.api.transcript import assert_discovered_agent_type_is_resolvable
from imbue.mngr.api.transcript import format_transcript_human
from imbue.mngr.api.transcript import parse_transcript_events
from imbue.mngr.api.transcript import read_live_transcript_events
from imbue.mngr.cli.address_params import AGENT_OR_HOST_ADDRESS
from imbue.mngr.cli.common_opts import add_common_options
from imbue.mngr.cli.common_opts import is_param_explicit
from imbue.mngr.cli.common_opts import setup_command_context
from imbue.mngr.cli.help_formatter import CommandHelpMetadata
from imbue.mngr.cli.help_formatter import add_pager_help_option
from imbue.mngr.cli.output_helpers import write_command_stdout_and_stderr
from imbue.mngr.cli.output_helpers import write_human_line
from imbue.mngr.cli.output_helpers import write_stderr_line
from imbue.mngr.cli.target_outcomes import TargetOutcome
from imbue.mngr.cli.target_outcomes import emit_target_outcomes
from imbue.mngr.config.data_types import CommonCliOptions
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.config.data_types import OutputOptions
from imbue.mngr.errors import AgentNameNotFoundError
from imbue.mngr.errors import AgentNotFoundError
from imbue.mngr.errors import HostNameNotFoundError
from imbue.mngr.errors import MngrError
from imbue.mngr.errors import NoMatchingHostsError
from imbue.mngr.errors import UserInputError
from imbue.mngr.primitives import AgentAddress
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import AgentOrHostAddress
from imbue.mngr.primitives import HostAddress
from imbue.mngr.primitives import OutputFormat


class TranscriptCliOptions(CommonCliOptions):
    """Options passed from the CLI to the transcript command."""

    targets: tuple[AgentOrHostAddress, ...]
    role: tuple[str, ...]
    tail: int | None
    head: int | None
    output: str | None
    full: bool
    preserved: bool
    preserved_only: bool


class PreservedTranscriptTarget(FrozenModel):
    """A resolved preserved archive, with the listing it was resolved from."""

    archive: PreservedAgentArchive = Field(description="The archive the requested agent resolved to")
    archives: tuple[PreservedAgentArchive, ...] = Field(
        description="Every caller-local archive the same discovery walk found"
    )


# The transcript-specific --format value that emits a full ATIF trajectory document
# instead of rendering the stream (see specs/atif-transcript-alignment/spec.md).
_ATIF_FORMAT_NAME = "atif"


def _emit_transcript(
    events: list[dict[str, Any]],
    output_opts: OutputOptions,
    is_full: bool,
) -> None:
    """Emit transcript events in the requested format."""
    match output_opts.output_format:
        case OutputFormat.JSONL:
            for event in events:
                sys.stdout.write(json.dumps(event, separators=(",", ":")) + "\n")
            sys.stdout.flush()

        case OutputFormat.JSON:
            sys.stdout.write(json.dumps(events, indent=2) + "\n")
            sys.stdout.flush()

        case OutputFormat.HUMAN:
            sys.stdout.write(format_transcript_human(events, is_full=is_full))
            sys.stdout.flush()

        case _ as unreachable:
            assert_never(unreachable)


def _emit_atif_document(
    target: AgentAddress,
    output_path: str | None,
    mngr_ctx: MngrContext,
    *,
    preserved_target: PreservedTranscriptTarget | None,
    include_preserved: bool,
) -> None:
    """Build the agent's stream into a full ATIF document and write it out."""
    build_result = (
        build_trajectory_for_preserved_agent(preserved_target.archive, preserved_target.archives)
        if preserved_target is not None
        else build_trajectory_for_agent(target, mngr_ctx, include_preserved=include_preserved)
    )
    for warning in build_result.warnings:
        logger.warning("Trajectory build: {}", warning)
    document_json = json.dumps(build_result.trajectory.to_json_dict(), indent=2) + "\n"
    if output_path is None:
        sys.stdout.write(document_json)
        sys.stdout.flush()
        return
    try:
        Path(output_path).write_text(document_json)
    except OSError as e:
        raise UserInputError(f"Could not write the ATIF document to '{output_path}': {e}") from e
    logger.info("Wrote ATIF trajectory to {}", output_path)


def _warn_preserved_snapshot(archive: PreservedAgentArchive) -> None:
    """Warn that an archive is a destruction-time snapshot rather than a live stream."""
    timestamp = f" from {archive.manifest.preserved_at.isoformat()}" if archive.manifest is not None else ""
    write_stderr_line(
        f"Warning: reading preserved transcript snapshot for '{archive.agent_name}' at {archive.path}{timestamp}; "
        "it is not live."
    )


def _is_missing_live_target(error: MngrError) -> bool:
    """Return whether live discovery conclusively found no matching target."""
    return isinstance(
        error,
        (AgentNameNotFoundError, AgentNotFoundError, HostNameNotFoundError, NoMatchingHostsError),
    )


def _find_preserved_target(address: AgentOrHostAddress, mngr_ctx: MngrContext) -> PreservedTranscriptTarget:
    """Resolve an agent target against caller-local preservation archives, in one walk.

    The whole listing is kept alongside the resolved archive because building an ATIF
    document embeds the agent's preserved children from it, and resolving twice could
    answer with two different archives.
    """
    match address:
        case AgentAddress() as preserved_address:
            archives = discover_preserved_agent_archives(Path(mngr_ctx.config.default_host_dir).expanduser())
            archive = find_one_preserved_archive(preserved_address, archives)
        case HostAddress():
            raise UserInputError("Preserved transcript lookup requires an agent target (not a host)")
        case _ as unreachable:
            assert_never(unreachable)
    _warn_preserved_snapshot(archive)
    return PreservedTranscriptTarget(archive=archive, archives=tuple(archives))


@click.command(name="transcript")
@click.argument("targets", type=AGENT_OR_HOST_ADDRESS, nargs=-1, required=True)
@optgroup.group("Filtering")
@optgroup.option(
    "--role",
    multiple=True,
    help="Only show messages with this role (repeatable; user, agent, system, tool)",
)
@optgroup.group("Display")
@optgroup.option(
    "--tail",
    type=click.IntRange(min=1),
    default=None,
    help="Show only the last N transcript events",
)
@optgroup.option(
    "--head",
    type=click.IntRange(min=1),
    default=None,
    help="Show only the first N transcript events",
)
@optgroup.option(
    "--preserved/--no-preserved",
    default=False,
    help="Include caller-local preserved data: a destroyed agent when no live one matches, and (with --format atif) a live agent's destroyed subagents",
)
@optgroup.option(
    "--preserved-only",
    is_flag=True,
    default=False,
    help="Read only caller-local preserved data, without live discovery",
)
@optgroup.option(
    "--output",
    type=click.Path(),
    default=None,
    help="Write the built ATIF document to this file instead of stdout (only with --format atif)",
)
@optgroup.option(
    "--full",
    is_flag=True,
    default=False,
    help="Disable display-time truncation of tool inputs/outputs and thinking (human output only)",
)
@add_common_options
@click.pass_context
def transcript(ctx: click.Context, **kwargs: Any) -> None:
    mngr_ctx, output_opts, opts = setup_command_context(
        ctx=ctx,
        command_name="transcript",
        command_class=TranscriptCliOptions,
        is_format_template_supported=False,
        extra_builtin_format_names=frozenset({_ATIF_FORMAT_NAME}),
    )

    if opts.head is not None and opts.tail is not None:
        raise UserInputError("Cannot specify both --head and --tail")
    if opts.preserved_only and not opts.preserved and is_param_explicit(ctx, "preserved"):
        raise UserInputError("Cannot specify both --preserved-only and --no-preserved")
    if len(opts.targets) > 1:
        _emit_multiple_transcripts(ctx, opts, output_opts, mngr_ctx)
        return
    target_address = opts.targets[0]

    # --format atif emits a whole document rather than a rendered event list, so the
    # rendering flags do not apply to it and --output applies to nothing else.
    atif_target: AgentAddress | None = None
    if output_opts.extra_format == _ATIF_FORMAT_NAME:
        if opts.role or opts.head is not None or opts.tail is not None:
            raise UserInputError(
                "--role/--head/--tail do not apply to --format atif (the document is always complete)"
            )
        if not isinstance(target_address, AgentAddress):
            raise UserInputError("--format atif requires an agent target (not a host)")
        atif_target = target_address
    if atif_target is None and opts.output is not None:
        raise UserInputError("--output is only supported with --format atif")
    preserved_target: PreservedTranscriptTarget | None = None
    if opts.preserved_only:
        preserved_target = _find_preserved_target(target_address, mngr_ctx)
    else:
        try:
            assert_agent_type_is_resolvable(target_address, mngr_ctx)
        except MngrError as error:
            if not opts.preserved or not _is_missing_live_target(error):
                raise
            preserved_target = _find_preserved_target(target_address, mngr_ctx)

    if atif_target is not None:
        _emit_atif_document(
            atif_target,
            opts.output,
            mngr_ctx,
            preserved_target=preserved_target,
            include_preserved=opts.preserved,
        )
        return

    if preserved_target is not None:
        event_path, content = read_preserved_common_transcript(preserved_target.archive)
        all_events = parse_transcript_events(
            content,
            roles=opts.role,
            source_description=(
                f"transcript file '{event_path}' for preserved agent '{preserved_target.archive.agent_name}'"
            ),
        )
    else:
        all_events = read_live_transcript_events(address=target_address, roles=opts.role, mngr_ctx=mngr_ctx)

    _emit_transcript(
        _window_transcript_events(all_events, opts, output_opts.output_format), output_opts, is_full=opts.full
    )


def _window_transcript_events(
    events: list[dict[str, Any]],
    opts: TranscriptCliOptions,
    output_format: OutputFormat,
) -> list[dict[str, Any]]:
    """Apply the human-only header drop and --head/--tail to a parsed, role-filtered stream."""
    # The stream header is container framing, not conversation content, so human
    # output drops it before windowing -- otherwise `--head 1` spends its window on
    # a record it will not render. JSON/JSONL emit the raw stream, header included.
    if output_format == OutputFormat.HUMAN:
        events = [event for event in events if event.get("type") != "header"]

    if opts.head is not None:
        return events[: opts.head]
    elif opts.tail is not None:
        return events[-opts.tail :]
    else:
        return events


class _TranscriptSource(FrozenModel):
    """One target's located stream, before parsing."""

    content: str = Field(description="The whole stream, rotated segments included")
    source_description: str = Field(description="Where the stream was read from, for parse warnings")
    agent_id: AgentId | None = Field(description="The agent the stream belongs to, when the target names one")
    name: str = Field(description="The agent (or host) the stream belongs to")


class _TargetTranscript(TargetOutcome):
    """One target's outcome in a multi-target transcript: its events, or why there are none."""

    events: tuple[dict[str, Any], ...] | None = Field(
        description="The stream's records, unmodified, or None when the target failed"
    )


def _emit_multiple_transcripts(
    ctx: click.Context,
    opts: TranscriptCliOptions,
    output_opts: OutputOptions,
    mngr_ctx: MngrContext,
) -> None:
    """Read every target's transcript against one discovery pass, reporting each target's failure on its own."""
    if output_opts.extra_format == _ATIF_FORMAT_NAME:
        raise UserInputError("--format atif builds one document, so it takes a single target")
    if opts.output is not None:
        raise UserInputError("--output writes one document, so it takes a single target")

    # Live agent targets share one discovery pass; host targets and --preserved-only
    # reads resolve on their own, exactly as a single target would.
    live_agent_addresses = (
        () if opts.preserved_only else tuple(address for address in opts.targets if isinstance(address, AgentAddress))
    )
    resolutions = find_each_agent_by_address(live_agent_addresses, mngr_ctx) if live_agent_addresses else []
    resolution_by_address = {resolution.address: resolution for resolution in resolutions}

    transcripts = (
        _read_one_target_transcript(
            address, resolution_by_address.get(address), opts, output_opts.output_format, mngr_ctx
        )
        for address in opts.targets
    )
    is_any_failed = emit_target_outcomes(
        transcripts,
        output_opts.output_format,
        lambda target_transcript, is_first_block: _write_human_transcript_block(
            target_transcript, is_first_block, is_full=opts.full
        ),
    )
    if is_any_failed:
        ctx.exit(1)


def _read_one_target_transcript(
    address: AgentOrHostAddress,
    # The address's entry from the shared lookup; None for a target that resolves on its own
    resolution: ResolvedAgentAddress | UnresolvedAgentAddress | None,
    opts: TranscriptCliOptions,
    output_format: OutputFormat,
    mngr_ctx: MngrContext,
) -> _TargetTranscript:
    try:
        source = _locate_target_transcript(address, resolution, opts, mngr_ctx)
    except MngrError as e:
        resolved_agent_ref = resolution.agent_ref if isinstance(resolution, ResolvedAgentAddress) else None
        return _TargetTranscript(
            target=str(address),
            agent_id=resolved_agent_ref.agent_id if resolved_agent_ref is not None else None,
            name=str(resolved_agent_ref.agent_name) if resolved_agent_ref is not None else None,
            error=str(e),
            events=None,
        )
    try:
        parsed_events = parse_transcript_events(
            source.content, roles=opts.role, source_description=source.source_description
        )
    except OldFormatTranscriptError as e:
        return _TargetTranscript(
            target=str(address), agent_id=source.agent_id, name=source.name, error=str(e), events=None
        )
    events = _window_transcript_events(parsed_events, opts, output_format)
    return _TargetTranscript(
        target=str(address), agent_id=source.agent_id, name=source.name, error=None, events=tuple(events)
    )


def _locate_target_transcript(
    address: AgentOrHostAddress,
    resolution: ResolvedAgentAddress | UnresolvedAgentAddress | None,
    opts: TranscriptCliOptions,
    mngr_ctx: MngrContext,
) -> _TranscriptSource:
    """Find and read one target's stream, applying the same --preserved rules as a single target."""
    match resolution:
        case None:
            if opts.preserved_only:
                return _read_preserved_transcript_source(_find_preserved_target(address, mngr_ctx))
            events_target = resolve_events_target(address=address, mngr_ctx=mngr_ctx)
            return _read_live_transcript_source(events_target, agent_id=None, name=str(address))
        case UnresolvedAgentAddress(error=error):
            if not opts.preserved or not _is_missing_live_target(error):
                raise error
            return _read_preserved_transcript_source(_find_preserved_target(address, mngr_ctx))
        case ResolvedAgentAddress(host_ref=host_ref, agent_ref=agent_ref):
            assert_discovered_agent_type_is_resolvable(agent_ref, mngr_ctx)
            events_target = build_events_target_for_discovered_agent(host_ref, agent_ref, mngr_ctx)
            return _read_live_transcript_source(
                events_target, agent_id=agent_ref.agent_id, name=str(agent_ref.agent_name)
            )
        case _ as unreachable:
            assert_never(unreachable)


def _read_live_transcript_source(
    events_target: EventsTarget, agent_id: AgentId | None, name: str
) -> _TranscriptSource:
    event_file_name, content = read_common_transcript_content(events_target)
    return _TranscriptSource(
        content=content,
        source_description=f"transcript file '{event_file_name}' for {events_target.display_name}",
        agent_id=agent_id,
        name=name,
    )


def _read_preserved_transcript_source(preserved_target: PreservedTranscriptTarget) -> _TranscriptSource:
    event_path, content = read_preserved_common_transcript(preserved_target.archive)
    return _TranscriptSource(
        content=content,
        source_description=f"transcript file '{event_path}' for preserved agent '{preserved_target.archive.agent_name}'",
        agent_id=preserved_target.archive.agent_id,
        name=str(preserved_target.archive.agent_name),
    )


def _write_human_transcript_block(target_transcript: _TargetTranscript, is_first_block: bool, is_full: bool) -> None:
    """Write one target's events under a ``==> name <==`` header, or its failure to stderr."""
    if target_transcript.events is None:
        logger.error("{}: {}", target_transcript.target, target_transcript.error)
        return
    if not is_first_block:
        write_human_line("")
    write_human_line("==> {} <==", target_transcript.name)
    write_command_stdout_and_stderr(format_transcript_human(target_transcript.events, is_full=is_full), "")


# Register help metadata for git-style help formatting
CommandHelpMetadata(
    key="transcript",
    one_line_description="View the message transcript for one or more agents",
    synopsis="mngr transcript TARGETS... [--preserved|--preserved-only] [--role ROLE] [--tail N] [--head N] [--full] [--format human|json|jsonl|atif] [--output PATH]",
    arguments_description="- `TARGETS`: Name(s) or ID(s) of the agent(s) whose transcripts to view",
    description="""View the common transcript for an agent. The transcript contains
user turns, agent turns, and tool results in a common, agent-agnostic format.

The command automatically finds the correct transcript file regardless
of the agent type (e.g. claude, codex).

Pass --preserved to fall back to a destroyed agent in the preservation
archives when no live agent matches. With --format atif it also reaches
destroyed subagents of an agent that IS live, so a document built for a live
parent embeds the children it delegated to that no longer exist. Pass
--preserved-only to skip live discovery. The archives are under the caller's
local mngr host directory. Preserved agents can be selected by name or id; use
the id (or a host qualifier, for archives that recorded their origin host)
when names are ambiguous. The preserved snapshot reflects the bytes available
at destruction time and is not a live or automatically refreshed stream.

Use --role to filter by message role (user, agent, system, tool). This
option is repeatable to include multiple roles.

Human output truncates long tool inputs, tool outputs, and thinking for
readability; pass --full to see them untruncated. Only the display is
truncated -- the underlying stream (and --format json/jsonl/atif) always
carries the complete text.

Use --format to control output:
  - human (default): nicely formatted, readable output
  - jsonl: raw JSONL, one event per line (for piping)
  - json: full JSON array (for programmatic use)
  - atif: a single validated ATIF trajectory document assembled from the
    stream (Agent Trajectory Interchange Format; embeds resolvable
    subagent trajectories). Use --output PATH to write it to a file.

Several agents can be read in one call, which resolves all of them in a
single discovery pass; --role, --head, --tail and --preserved apply to each
target on its own. A target that fails (one that does not exist, or one with
no transcript to read) reports its own error and the rest are still read;
the exit code is 1 if any target failed. With more than one target, human
output puts a '==> NAME <==' header before each agent's events, and
--format json/jsonl emits one record per target with the fields target,
agent_id, name, error and events (the stream's records, unmodified): json as
an array, jsonl one record per line, each written as soon as that target is
done. --format atif and --output take a single target. A single target's
output is unchanged.""",
    examples=(
        ("View full transcript", "mngr transcript my-agent"),
        ("View only user messages", "mngr transcript my-agent --role user"),
        ("View user and agent messages", "mngr transcript my-agent --role user --role agent"),
        ("View last 20 events", "mngr transcript my-agent --tail 20"),
        ("Output as JSONL for piping", "mngr transcript my-agent --format jsonl"),
        ("Output as JSON", "mngr transcript my-agent --format json"),
        ("Build a full ATIF trajectory document", "mngr transcript my-agent --format atif"),
        ("Read several agents as JSONL", "mngr transcript agent-1 agent-2 --format jsonl"),
        ("Include a destroyed agent", "mngr transcript my-agent --preserved"),
        ("Read only a preserved snapshot", "mngr transcript my-agent --preserved-only"),
    ),
    see_also=(
        ("event", "View all events from an agent or host"),
        ("message", "Send a message to an agent"),
        ("multi_target", "Behavior when targeting multiple agents"),
    ),
).register()

# Add pager-enabled help option to the transcript command
add_pager_help_option(transcript)
