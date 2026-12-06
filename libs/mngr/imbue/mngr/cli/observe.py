from pathlib import Path
from typing import Any

import click
from loguru import logger

from imbue.imbue_common.event_envelope import EventEnvelope
from imbue.mngr.api.observe import AgentObserver
from imbue.mngr.api.observe import acquire_observe_lock
from imbue.mngr.api.observe import get_default_events_base_dir
from imbue.mngr.api.observe import release_observe_lock
from imbue.mngr.api.provider_discovery_stream import run_per_provider_discovery_stream
from imbue.mngr.cli.common_opts import add_common_options
from imbue.mngr.cli.common_opts import setup_command_context
from imbue.mngr.cli.help_formatter import CommandHelpMetadata
from imbue.mngr.cli.help_formatter import add_pager_help_option
from imbue.mngr.cli.output_helpers import write_json_line
from imbue.mngr.config.data_types import CommonCliOptions
from imbue.mngr.utils.parent_process import start_parent_death_watcher


def _echo_agents_event_to_stdout(event: EventEnvelope) -> None:
    """Sink for AgentObserver that streams each agents-stream event to stdout as JSONL."""
    write_json_line(event.model_dump(mode="json"))


class ObserveCliOptions(CommonCliOptions):
    """Options for the observe command."""

    events_dir: Path | None = None
    discovery_only: bool = False
    stream_events: bool = False
    daemonize: bool = False


@click.command(name="observe")
@click.option(
    "--events-dir",
    type=click.Path(path_type=Path),
    default=None,
    help="Base directory for the full observer's event output files and lock. Defaults to "
    "MNGR_HOST_DIR (~/.mngr). Has no effect with --discovery-only (the discovery log always "
    "lives under the default host dir).",
)
@click.option(
    "--discovery-only",
    is_flag=True,
    help="Stream only discovery events as JSONL (hosts and agents discovered/destroyed). "
    "Polls each provider independently on its own loop, emitting a per-provider snapshot "
    "as each finishes, then tails the event file for updates. Between a provider's polls, "
    "each host its last poll listed as running is re-read every few seconds "
    "(host_discovery_poll_interval_seconds), and only what changed is emitted as per-host events. "
    "Does not start activity streams or emit agent state events.",
)
@click.option(
    "--stream-events",
    is_flag=True,
    help="Echo each agents-stream event (AGENT_STATE, AGENTS_FULL_STATE, AGENT_REMOVED) "
    "to stdout as compact JSONL, in addition to writing the event files. Lets a parent "
    "process consume live agent lifecycle state (including event-driven process death) by "
    "reading this observer's stdout. Cannot be combined with --discovery-only.",
)
@click.option(
    "--daemonize/--no-daemonize",
    default=False,
    show_default=True,
    help="When not daemonized (default), exit if the parent process dies. "
    "Use --daemonize to keep running independently.",
)
@add_common_options
@click.pass_context
def observe(ctx: click.Context, **kwargs: Any) -> None:
    mngr_ctx, _output_opts, opts = setup_command_context(
        ctx=ctx,
        command_name="observe",
        command_class=ObserveCliOptions,
        is_format_template_supported=False,
    )

    # Start parent death watcher unless running as a daemon
    if not opts.daemonize:
        start_parent_death_watcher(mngr_ctx.concurrency_group)

    # The discovery log always lives under the default host dir, so --events-dir
    # (which only relocates the full observer's agent-state events and lock) has no
    # effect in --discovery-only mode. Fail loudly rather than silently ignore it.
    if opts.discovery_only and opts.events_dir is not None:
        raise click.UsageError(
            "--events-dir has no effect with --discovery-only (the discovery log always lives under "
            "the default host dir); pass only one of them."
        )

    # --stream-events is a property of the full observer (it echoes the agents
    # stream); --discovery-only runs a different code path entirely, so combining
    # them is contradictory rather than additive.
    if opts.discovery_only and opts.stream_events:
        raise click.UsageError(
            "--stream-events cannot be combined with --discovery-only; --stream-events applies to the "
            "full observer's agents stream."
        )

    if opts.discovery_only:
        run_per_provider_discovery_stream(mngr_ctx=mngr_ctx)
        return

    events_base_dir = opts.events_dir
    if events_base_dir is None:
        events_base_dir = get_default_events_base_dir(mngr_ctx.config)

    # Acquire an exclusive lock per output directory
    lock_fd = acquire_observe_lock(events_base_dir)
    try:
        logger.info("Starting agent observer writing to {} (Ctrl+C to stop)", events_base_dir)
        observer = AgentObserver(
            mngr_ctx=mngr_ctx,
            events_base_dir=events_base_dir,
            agents_event_sink=_echo_agents_event_to_stdout if opts.stream_events else None,
        )
        observer.run()
    finally:
        release_observe_lock(lock_fd)


# Register help metadata for git-style help formatting
CommandHelpMetadata(
    key="observe",
    one_line_description="Observe agent state changes across all hosts [experimental]",
    synopsis="mngr observe [--events-dir DIR] [--discovery-only] [--stream-events]",
    arguments_description="",
    description="""Continuously monitors agent state across all hosts and writes
events to local JSONL files:

- <events-dir>/events/mngr/agents/events.jsonl: individual and full agent state snapshots
- <events-dir>/events/mngr/agent_states/events.jsonl: only when the lifecycle state field changes

The agents file is rotated to events.jsonl.<timestamp> once it reaches 50 MiB,
just before a full state snapshot, so the live file always begins with one.
Only the most recent rotated file is kept.

The observer:
1. Loads base state from event history (if available) to detect state changes since last run
2. Runs host discovery to track which hosts are online
3. Streams activity events from each online host (agent hooks write them, and
   mngr create writes one once the agent it made is up)
4. When activity is detected, fetches and emits agent state for the affected host
5. Periodically (every 5 minutes) emits a full state snapshot of all agents

Only one instance per output directory can run at a time (enforced via file lock).
Use --events-dir to write events to a different directory, allowing multiple
observers to run simultaneously for different output locations.

With --discovery-only, only the host/agent discovery stream is emitted as JSONL
to stdout. This is useful for programmatically tracking which agents and hosts
exist without the full observe overhead.

With --stream-events, the full observer additionally echoes each agents-stream
event (AGENT_STATE, AGENTS_FULL_STATE, AGENT_REMOVED) to stdout as compact JSONL,
in addition to writing the usual event files. A parent process can then consume
live agent lifecycle state -- including event-driven detection of an agent
process dying on its own -- by reading this observer's stdout.

Press Ctrl+C to stop.""",
    examples=(
        ("Start observing all agents", "mngr observe"),
        ("Write events to a custom directory", "mngr observe --events-dir /path/to/events"),
        ("Start in quiet mode", "mngr observe --quiet"),
        ("Stream only discovery events", "mngr observe --discovery-only"),
        ("Stream full agent state events to stdout", "mngr observe --stream-events"),
    ),
    see_also=(
        ("list", "List available agents"),
        ("event", "View events from an agent or host"),
    ),
).register()

# Add pager-enabled help option
add_pager_help_option(observe)
