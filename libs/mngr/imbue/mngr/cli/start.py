from collections.abc import Sequence
from typing import Any
from typing import assert_never

import click
from click_option_group import optgroup
from loguru import logger
from pydantic import Field

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.logging import log_span
from imbue.mngr.api.connect import connect_to_agent
from imbue.mngr.api.connect import resolve_connect_command
from imbue.mngr.api.connect import run_connect_command
from imbue.mngr.api.data_types import ConnectionOptions
from imbue.mngr.api.discovery_events import emit_discovery_events_for_host
from imbue.mngr.api.find import AgentMatch
from imbue.mngr.api.find import ensure_host_started
from imbue.mngr.api.find import find_all_agents
from imbue.mngr.api.find import group_agents_by_host
from imbue.mngr.api.find import start_agents_locked_for_readiness_wait
from imbue.mngr.api.find import wait_for_started_agent_ready
from imbue.mngr.api.message import send_message_with_resend_guidance
from imbue.mngr.api.providers import get_provider_instance
from imbue.mngr.cli.address_params import AGENT_ADDRESS
from imbue.mngr.cli.address_params import HOST_ADDRESS
from imbue.mngr.cli.address_params import parse_agent_addresses_or_raise
from imbue.mngr.cli.common_opts import add_common_options
from imbue.mngr.cli.common_opts import setup_command_context
from imbue.mngr.cli.exit_codes import EXIT_CODE_ERROR
from imbue.mngr.cli.help_formatter import CommandHelpMetadata
from imbue.mngr.cli.help_formatter import add_pager_help_option
from imbue.mngr.cli.output_helpers import emit_event
from imbue.mngr.cli.output_helpers import emit_format_template_lines
from imbue.mngr.cli.output_helpers import write_human_line
from imbue.mngr.cli.output_helpers import write_json_line
from imbue.mngr.cli.stdin_utils import STDIN_PLACEHOLDER
from imbue.mngr.cli.stdin_utils import expand_stdin_placeholder
from imbue.mngr.config.data_types import CommonCliOptions
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.config.data_types import OutputOptions
from imbue.mngr.errors import AgentNotFoundOnHostError
from imbue.mngr.errors import AgentStartError
from imbue.mngr.errors import SendMessageError
from imbue.mngr.interfaces.agent import AgentInterface
from imbue.mngr.interfaces.host import OnlineHostInterface
from imbue.mngr.primitives import AgentAddress
from imbue.mngr.primitives import AgentLifecycleState
from imbue.mngr.primitives import AgentName
from imbue.mngr.primitives import HostAddress
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import OutputFormat
from imbue.mngr.utils.polling import poll_until


class StartCliOptions(CommonCliOptions):
    """Options passed from the CLI to the start command."""

    agents: tuple[str, ...]
    agent_list: tuple[AgentAddress, ...]
    connect: bool
    connect_command: str | None
    restart: bool
    no_resume: bool
    resume_message: str | None
    dry_run: bool
    # Planned features (not yet implemented)
    host: tuple[HostAddress, ...]


class AgentNotReady(FrozenModel):
    """An agent ``mngr start`` started that did not become ready in time."""

    agent_name: AgentName = Field(description="The agent's name")
    reason: str = Field(description="Why the agent is not ready, in its harness's words")


def _output(message: str, output_opts: OutputOptions) -> None:
    """Output a message according to the format."""
    if output_opts.output_format == OutputFormat.HUMAN:
        write_human_line(message)


def _output_result(
    started_agents: Sequence[str],
    output_opts: OutputOptions,
    *,
    not_ready_agents: Sequence[AgentNotReady],
    is_restart: bool = False,
    was_host_started: bool = False,
) -> None:
    """Output the final result.

    ``was_host_started`` reports whether this invocation actually brought a host
    up, as opposed to finding every host it needed already running. ``mngr start``
    is idempotent and starts a named agent whatever state it is in, so that
    difference is invisible in the agent list beside it -- and it is exactly what
    a caller that dispatched a start to revive an unresponsive host needs,
    since a start that booted nothing cannot be the explanation for what happens
    next.
    """
    if output_opts.format_template is not None:
        items = [{"name": name} for name in started_agents]
        emit_format_template_lines(output_opts.format_template, items)
        return
    result_data = {
        "started_agents": started_agents,
        "count": len(started_agents),
        "failed_agents": [
            {"agent": str(not_ready_agent.agent_name), "error": not_ready_agent.reason}
            for not_ready_agent in not_ready_agents
        ],
        "was_host_started": was_host_started,
    }
    match output_opts.output_format:
        case OutputFormat.JSON:
            write_json_line(result_data)
        case OutputFormat.JSONL:
            emit_event("start_result", result_data, OutputFormat.JSONL)
        case OutputFormat.HUMAN:
            if started_agents:
                verb = "restarted" if is_restart else "started"
                write_human_line("Successfully {} {} agent(s)", verb, len(started_agents))
        case _ as unreachable:
            assert_never(unreachable)


def _send_resume_message_if_configured(
    agent: AgentInterface,
    output_opts: OutputOptions,
    # Overrides the agent's stored resume message for this invocation when set.
    resume_message_override: str | None,
) -> None:
    """Send the resume message to an agent if one is configured."""
    resume_message = resume_message_override if resume_message_override is not None else agent.get_resume_message()
    if resume_message is None:
        return

    _output(f"Sending resume message to {agent.name}...", output_opts)
    # Wait for the agent to signal readiness via the WAITING lifecycle state.
    # Agents like Claude configure hooks that remove the 'active' file when idle.
    # If the timeout expires (agent doesn't support hooks or is slow), proceed anyway.
    timeout = agent.get_ready_timeout_seconds()
    with log_span("Waiting for agent to become ready before sending resume message"):
        is_ready = poll_until(
            lambda: agent.get_lifecycle_state() == AgentLifecycleState.WAITING,
            timeout=timeout,
            poll_interval=0.2,
        )
    if is_ready:
        logger.debug("Signaled agent readiness via WAITING state")
    else:
        logger.debug(
            "Failed to reach WAITING state within {}s, proceeding anyway",
            timeout,
        )
    send_message_with_resend_guidance(agent, resume_message, "started and resumed")
    logger.debug("Sent resume message to agent {}", agent.name)


@click.command(name="start")
@click.argument("agents", nargs=-1, required=False)
@optgroup.group("Target Selection")
@optgroup.option(
    "--agent",
    "agent_list",
    type=AGENT_ADDRESS,
    multiple=True,
    help="Agent address (NAME[@HOST[.PROVIDER]]) to start (can be specified multiple times)",
)
@optgroup.option(
    "--host",
    type=HOST_ADDRESS,
    multiple=True,
    help="Host(s) to start all stopped agents on [repeatable] [future]",
)
@optgroup.group("Behavior")
@optgroup.option(
    "--restart",
    is_flag=True,
    help="Stop the agent first if it is already running, ensuring a clean start.",
)
@optgroup.option(
    "--no-resume",
    is_flag=True,
    help="Skip sending the resume message after starting.",
)
@optgroup.option(
    "--resume-message",
    help="Message to send after starting, overriding any resume message stored on the agent. "
    "Cannot be combined with --no-resume.",
)
@optgroup.option(
    "--dry-run",
    is_flag=True,
    help="Show what would be started without actually starting anything",
)
@optgroup.option(
    "--connect/--no-connect",
    default=False,
    help="Connect to the agent after starting (only valid for single agent)",
)
@optgroup.option(
    "--connect-command",
    help="Command to run instead of the builtin connect. MNGR_AGENT_NAME and MNGR_SESSION_NAME env vars are set.",
)
@add_common_options
@click.pass_context
def start(ctx: click.Context, **kwargs: Any) -> None:
    mngr_ctx, output_opts, opts = setup_command_context(
        ctx=ctx,
        command_name="start",
        command_class=StartCliOptions,
        is_format_template_supported=True,
    )

    # Check for unsupported [future] options
    if opts.host:
        raise NotImplementedError("--host is not implemented yet")

    # Validate input
    agent_addresses: list[AgentAddress] = parse_agent_addresses_or_raise(expand_stdin_placeholder(opts.agents)) + list(
        opts.agent_list
    )

    if not agent_addresses:
        if STDIN_PLACEHOLDER not in opts.agents:
            raise click.UsageError("Must specify at least one agent (use '-' to read from stdin)")
        return

    if opts.connect and len(agent_addresses) > 1:
        raise click.UsageError("--connect can only be used with a single agent")

    if opts.resume_message is not None and opts.no_resume:
        raise click.UsageError("--resume-message cannot be combined with --no-resume")

    if _start_agents(agent_addresses, mngr_ctx, output_opts, opts):
        ctx.exit(EXIT_CODE_ERROR)


def _start_agents(
    agent_addresses: list[AgentAddress],
    mngr_ctx: MngrContext,
    output_opts: OutputOptions,
    opts: StartCliOptions,
) -> list[AgentNotReady]:
    is_restart = opts.restart
    send_resume = not opts.no_resume

    # Find agents: STOPPED only for normal start, any state for restart
    target_state = None if is_restart else AgentLifecycleState.STOPPED
    matched_agents = find_all_agents(
        addresses=agent_addresses,
        filter_all=False,
        target_state=target_state,
        mngr_ctx=mngr_ctx,
    )

    if not matched_agents:
        if is_restart:
            _output("No agents found matching the given addresses", output_opts)
        else:
            _output("No stopped agents found to start", output_opts)
        return []

    # Handle dry-run mode: report what would be started without touching any hosts.
    if opts.dry_run:
        verb = "restarted" if is_restart else "started"
        _output(f"Would be {verb}:", output_opts)
        for match in matched_agents:
            _output(f"  - {match.agent_name} (on host {match.host_id})", output_opts)
        return []

    started_agents: list[str] = []
    not_ready_agents: list[AgentNotReady] = []
    last_started_agent = None
    last_started_host = None
    was_host_started = False

    # Group agents by host to avoid starting the same host multiple times
    agents_by_host = group_agents_by_host(matched_agents)

    for host_key, agent_list in agents_by_host.items():
        host_id_str, _ = host_key.split(":", 1)
        # Get provider from first agent (all agents in list have same provider)
        provider_name = agent_list[0].provider_name

        provider = get_provider_instance(provider_name, mngr_ctx)
        host = provider.get_host(HostId(host_id_str))

        # Ensure host is started (always start since this is the start command).
        # start_host is idempotent (returns early if the host is already running),
        # so concurrent starts do not need to coordinate around this step.
        online_host, was_this_host_started = ensure_host_started(host, is_start_desired=True, provider=provider)
        was_host_started = was_host_started or was_this_host_started

        agents = _get_matched_agents_on_host(online_host, agent_list)

        start_agents_locked_for_readiness_wait(online_host, agents, is_restart=is_restart)

        # Emit discovery events for agents and host
        emit_discovery_events_for_host(mngr_ctx.config, online_host)

        for agent in agents:
            not_ready_reason = _wait_for_ready(agent)
            if not_ready_reason is not None:
                not_ready_agents.append(AgentNotReady(agent_name=agent.name, reason=not_ready_reason))
                if output_opts.output_format == OutputFormat.HUMAN:
                    logger.error("Agent {} is not ready: {}", agent.name, not_ready_reason)
                continue

            verb = "Restarted" if is_restart else "Started"
            started_agents.append(str(agent.name))
            _output(f"{verb} agent: {agent.name}", output_opts)
            if send_resume:
                _send_resume_message_if_configured(agent, output_opts, opts.resume_message)

            if opts.connect:
                last_started_agent = agent
                last_started_host = online_host

    # Output final result
    _output_result(
        started_agents,
        output_opts,
        not_ready_agents=not_ready_agents,
        is_restart=is_restart,
        was_host_started=was_host_started,
    )

    # Connect if requested and we started exactly one agent
    _maybe_connect(opts, last_started_agent, last_started_host, mngr_ctx)
    return not_ready_agents


def _get_matched_agents_on_host(host: OnlineHostInterface, matches: Sequence[AgentMatch]) -> list[AgentInterface]:
    agent_by_id = {agent.id: agent for agent in host.get_agents()}
    missing_matches = [match for match in matches if match.agent_id not in agent_by_id]
    if missing_matches:
        raise AgentNotFoundOnHostError(missing_matches[0].agent_id, host.id)
    return [agent_by_id[match.agent_id] for match in matches]


def _wait_for_ready(agent: AgentInterface) -> str | None:
    """None once ``agent`` is ready, or at once for a type with no readiness signal; otherwise its harness's reason."""
    try:
        wait_for_started_agent_ready(agent)
    except (AgentStartError, SendMessageError) as e:
        return e.reason
    return None


def _maybe_connect(
    opts: StartCliOptions,
    last_started_agent: AgentInterface | None,
    last_started_host: OnlineHostInterface | None,
    mngr_ctx: MngrContext,
) -> None:
    if not opts.connect or last_started_agent is None or last_started_host is None:
        return

    resolved_command = resolve_connect_command(opts.connect_command, mngr_ctx)
    if resolved_command is not None:
        session_name = last_started_agent.session_name
        run_connect_command(
            resolved_command,
            str(last_started_agent.name),
            session_name,
            is_local=last_started_host.is_local,
        )
    else:
        connection_opts = ConnectionOptions(
            is_reconnect=True,
            retry_count=mngr_ctx.config.retry.connect_retry_times,
            retry_delay=mngr_ctx.config.retry.connect_retry_delay,
            session_command=None,
            is_unknown_host_allowed=False,
        )
        logger.info("Connecting to agent: {}", last_started_agent.name)
        connect_to_agent(last_started_agent, last_started_host, mngr_ctx, connection_opts)


# Register help metadata for git-style help formatting
CommandHelpMetadata(
    key="start",
    one_line_description="Start stopped agent(s)",
    synopsis="mngr start [AGENTS...|-] [--agent <AGENT>] [--host <HOST>] [--restart] [--no-resume] [--resume-message <TEXT>] [--connect] [--dry-run]",
    description="""For remote hosts, this restores from the most recent snapshot and starts
the container/instance. For local agents, this starts the agent's tmux
session.

If multiple agents share a host, they will all be started together when
the host starts.

Each started agent is then waited for until it is ready, as its agent type
defines readiness. An agent that is not ready in time is reported as failed
and left as it is, and the command exits non-zero.

Use --restart to stop any running agents first, ensuring a clean start.
Use --no-resume to skip sending the resume message after starting.
Use --resume-message to send a specific message after starting, overriding
any resume message stored on the agent (cannot be combined with --no-resume).

Use '-' in place of agent names to read them from stdin, one per line.

Supports custom format templates via --format. Available fields: name.

With --format json or --format jsonl the result also carries failed_agents,
each agent that was not ready with the reason, and was_host_started, which
says whether a host was actually brought up rather than found already
running.""",
    aliases=(),
    examples=(
        ("Start an agent by name", "mngr start my-agent"),
        ("Start multiple agents", "mngr start agent1 agent2"),
        ("Restart a running agent cleanly", "mngr start my-agent --restart"),
        ("Start and connect", "mngr start my-agent --connect"),
        ("Start all stopped agents", "mngr list --ids | mngr start -"),
        ("Preview what would be started", "mngr list --ids | mngr start - --dry-run"),
        ("Custom format template output", "mngr start agent1 agent2 --format '{name}'"),
    ),
    see_also=(
        ("stop", "Stop running agents"),
        ("connect", "Connect to an agent"),
        ("list", "List existing agents"),
    ),
).register()

# Add pager-enabled help option to the start command
add_pager_help_option(start)
