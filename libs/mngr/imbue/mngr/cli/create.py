import os
import shlex
import sys
from collections.abc import Callable
from collections.abc import Generator
from collections.abc import Sequence
from contextlib import contextmanager
from contextlib import nullcontext
from pathlib import Path
from typing import Any
from typing import Final
from typing import assert_never

import click
from click_option_group import optgroup
from loguru import logger
from pydantic import ConfigDict
from pydantic import Field

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.logging import log_span
from imbue.imbue_common.model_update import to_update
from imbue.imbue_common.mutable_model import MutableModel
from imbue.imbue_common.pure import pure
from imbue.mngr.agents.agent_registry import list_selectable_agent_type_names
from imbue.mngr.api.address_parsers import parse_host_location_address
from imbue.mngr.api.connect import connect_to_agent
from imbue.mngr.api.connect import resolve_connect_command
from imbue.mngr.api.connect import run_connect_command
from imbue.mngr.api.create import bootstrap_backend_for_host_creation
from imbue.mngr.api.create import create as api_create
from imbue.mngr.api.create import destroy_new_host_on_create_failure
from imbue.mngr.api.data_types import ConnectionOptions
from imbue.mngr.api.data_types import CreateAgentResult
from imbue.mngr.api.discover import discover_hosts_and_agents
from imbue.mngr.api.find import ResolvedHostLocationAddress
from imbue.mngr.api.find import ensure_agent_started
from imbue.mngr.api.find import ensure_host_started
from imbue.mngr.api.find import get_host_from_list_by_id
from imbue.mngr.api.find import resolve_host_location_address
from imbue.mngr.api.gc import register_generated_source_dir
from imbue.mngr.api.message import send_message_with_resend_guidance
from imbue.mngr.api.providers import get_local_host
from imbue.mngr.api.providers import get_provider_instance
from imbue.mngr.cli.address_params import NEW_AGENT_LOCATION
from imbue.mngr.cli.common_opts import add_common_options
from imbue.mngr.cli.common_opts import is_param_explicit
from imbue.mngr.cli.common_opts import setup_command_context
from imbue.mngr.cli.env_utils import resolve_env_vars
from imbue.mngr.cli.env_utils import resolve_labels
from imbue.mngr.cli.headless_runner import destroy_agent_on_exit
from imbue.mngr.cli.headless_runner import is_streaming_headless_agent_type
from imbue.mngr.cli.headless_runner import stream_or_accumulate_response
from imbue.mngr.cli.help_formatter import CommandHelpMetadata
from imbue.mngr.cli.help_formatter import add_pager_help_option
from imbue.mngr.cli.output_helpers import emit_event
from imbue.mngr.cli.output_helpers import write_human_line
from imbue.mngr.cli.output_helpers import write_json_line
from imbue.mngr.config.agent_alias_registry import normalize_agent_type_name
from imbue.mngr.config.data_types import CreateCliOptions
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.config.data_types import OutputOptions
from imbue.mngr.errors import AgentNotFoundError
from imbue.mngr.errors import MngrError
from imbue.mngr.errors import UserInputError
from imbue.mngr.hosts.common import get_agent_state_dir_path
from imbue.mngr.interfaces.agent import AgentInterface
from imbue.mngr.interfaces.agent import StreamingHeadlessAgentMixin
from imbue.mngr.interfaces.data_types import HostLifecycleOptions
from imbue.mngr.interfaces.host import AgentDataOptions
from imbue.mngr.interfaces.host import AgentEnvironmentOptions
from imbue.mngr.interfaces.host import AgentGitOptions
from imbue.mngr.interfaces.host import AgentLabelOptions
from imbue.mngr.interfaces.host import AgentLifecycleOptions
from imbue.mngr.interfaces.host import AgentProvisioningOptions
from imbue.mngr.interfaces.host import AgentTmuxOptions
from imbue.mngr.interfaces.host import CreateAgentOptions
from imbue.mngr.interfaces.host import HOST_PROVISIONING_FIELD_MAP
from imbue.mngr.interfaces.host import HostEnvironmentOptions
from imbue.mngr.interfaces.host import HostLocation
from imbue.mngr.interfaces.host import HostProvisioningOptions
from imbue.mngr.interfaces.host import NamedCommand
from imbue.mngr.interfaces.host import NewHostBuildOptions
from imbue.mngr.interfaces.host import NewHostOptions
from imbue.mngr.interfaces.host import OnlineHostInterface
from imbue.mngr.interfaces.host import PROVISIONING_FIELD_MAP
from imbue.mngr.interfaces.provider_instance import ProviderInstanceInterface
from imbue.mngr.primitives import ActivitySource
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import AgentName
from imbue.mngr.primitives import AgentNameStyle
from imbue.mngr.primitives import AgentTypeName
from imbue.mngr.primitives import DiscoveredAgent
from imbue.mngr.primitives import DiscoveredHost
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import HostName
from imbue.mngr.primitives import HostNameStyle
from imbue.mngr.primitives import IdleMode
from imbue.mngr.primitives import InvalidPublishedPortError
from imbue.mngr.primitives import LOCAL_PROVIDER_NAME
from imbue.mngr.primitives import LogLevel
from imbue.mngr.primitives import NewAgentLocation
from imbue.mngr.primitives import OutputFormat
from imbue.mngr.primitives import ProviderInstanceName
from imbue.mngr.primitives import PublishedPortDeclaration
from imbue.mngr.primitives import SnapshotName
from imbue.mngr.primitives import TmuxHeight
from imbue.mngr.primitives import TmuxWidth
from imbue.mngr.primitives import TmuxWindowSize
from imbue.mngr.primitives import TransferMode
from imbue.mngr.primitives import parse_published_port_declarations
from imbue.mngr.providers.published_ports import identity_published_endpoints
from imbue.mngr.providers.published_ports import merge_published_endpoints
from imbue.mngr.providers.published_ports import record_published_endpoints_on_host
from imbue.mngr.utils.duration import parse_duration_to_seconds
from imbue.mngr.utils.editor import EditorSession
from imbue.mngr.utils.git_utils import clone_git_url_to_managed_dir
from imbue.mngr.utils.git_utils import derive_project_name_for_source
from imbue.mngr.utils.git_utils import find_git_worktree_root
from imbue.mngr.utils.git_utils import is_git_url
from imbue.mngr.utils.git_utils import parse_project_name_from_url
from imbue.mngr.utils.logging import LoggingConfig
from imbue.mngr.utils.logging import LoggingSuppressor
from imbue.mngr.utils.name_generator import generate_agent_name
from imbue.mngr.utils.name_generator import pick_agent_name_hint

_DEFAULT_NEW_BRANCH_PATTERN: Final[str] = "mngr/*"
_RECOVERED_MESSAGE_FILENAME: Final[str] = "recovered-message.txt"


class _CachedAgentHostLoader(MutableModel):
    """Lazy loader that caches agents grouped by host on first access."""

    mngr_ctx: MngrContext = Field(frozen=True, description="Manager context for loading agents")
    provider_names: tuple[str, ...] | None = Field(
        default=None,
        frozen=True,
        description=(
            "When set, narrows discovery to these providers. None means a full scan across "
            "every configured provider, which is required when at least one consumer (source "
            "resolution, --reuse lookup, or target host lookup) needs to search across providers."
        ),
    )
    cached_result: dict[DiscoveredHost, list[DiscoveredAgent]] | None = Field(
        default=None, description="Cached loading result"
    )

    def __call__(self) -> dict[DiscoveredHost, list[DiscoveredAgent]]:
        if self.cached_result is None:
            self.cached_result = discover_hosts_and_agents(
                self.mngr_ctx,
                provider_names=self.provider_names,
                agent_identifiers=None,
                include_destroyed=False,
                reset_caches=False,
            ).agents_by_host
        return self.cached_result


def _compute_loader_provider_filter(
    opts: CreateCliOptions,
    address: NewAgentLocation,
) -> tuple[str, ...] | None:
    """Compute the providers the agent/host loader needs to query, or None for a full scan.

    The loader is consumed by source resolution (``_resolve_source_location``),
    ``--reuse`` lookup (``_try_reuse_existing_agent``), and existing-host
    lookup (``_parse_target_host``). When every consumer either skips the
    loader (e.g. a bare local source path, a new-host target) or pins a
    provider, we can narrow discovery to just the pinned providers; if any
    consumer would need to search across providers (e.g. ``--reuse`` with no
    provider on the target address), we must fall back to a full scan.
    """
    needed: set[str] = set()

    # Source side
    if opts.source is not None and not is_git_url(opts.source):
        try:
            parsed_source = parse_host_location_address(opts.source)
        except UserInputError:
            # Will surface as a CLI error during resolution; fall back to a full scan.
            return None
        if parsed_source.agent is not None or parsed_source.host is not None:
            if parsed_source.host is not None and parsed_source.host.provider is not None:
                needed.add(str(parsed_source.host.provider))
            else:
                return None

    # Target side: consulted only for an existing host on a real provider.
    target_uses_loader = address.host_name is not None and not _is_creating_new_host(address, opts.new_host)
    if target_uses_loader:
        if address.provider_name is not None:
            needed.add(str(address.provider_name))
        else:
            return None

    # --reuse: searches for an existing agent of the same name; narrowed by the address's provider.
    if opts.reuse:
        if address.provider_name is not None:
            needed.add(str(address.provider_name))
        else:
            return None

    if not needed:
        return None

    return tuple(sorted(needed))


@pure
def _resolve_agent_type_name(
    type_flag: str | None,
    is_type_explicit: bool,
    positional_agent_type: str | None,
    available_agent_types: Sequence[str],
) -> str:
    """Resolve the agent type name from CLI options.

    Called once from create() before headless detection; the resolved
    value is then forwarded to _parse_agent_opts so both paths agree on
    a single agent type.

    ``type_flag`` is ``opts.type`` -- the value of ``--type`` after CLI,
    config (``[commands.create]``), and template (``[create_templates.X]``)
    resolution. ``--type`` has no click-side default, so a value of None
    means nothing was supplied anywhere. ``is_type_explicit`` is True only
    when the user passed ``--type`` on the command line.

    ``available_agent_types`` is every name the user may pass for the type:
    plugin-registered types, user-config-defined types, and registered
    aliases (i.e. ``list_selectable_agent_type_names(config)``). Used only to
    make the error message concrete; never affects which value is returned.

    Precedence:
      1. an explicitly-set ``--type`` flag (``is_type_explicit`` is True),
      2. otherwise the positional agent type if given,
      3. otherwise ``type_flag`` (i.e. the value supplied by config/template).

    Raises UserInputError if none of the three sources supplied a value.
    """
    if not is_type_explicit and positional_agent_type is not None:
        return positional_agent_type
    if type_flag is None:
        available_hint = (
            f"Available agent types: {', '.join(available_agent_types)}.\n" if available_agent_types else ""
        )
        raise UserInputError(
            "No agent type provided. Set a default with:\n"
            "\n"
            "    mngr config set commands.create.type <name> --scope user\n"
            "\n" + available_hint + "Or see `mngr create --help` for how to set it per-command."
        )
    return type_flag


def _resolve_or_generate_agent_name(address: NewAgentLocation, opts: CreateCliOptions) -> AgentName:
    """Return the agent name from the location, or auto-generate one from --name-style."""
    if address.name is not None:
        return address.name
    return generate_agent_name(AgentNameStyle(opts.name_style.upper()))


# Flags rejected on the headless path. Everything else (source resolution,
# transfer, git, env, provisioning, agent identity) flows through the
# shared pipeline and works for headless too. See
# ``_reject_incompatible_headless_flags`` for rationale.
_HEADLESS_INCOMPATIBLE_FLAGS: tuple[tuple[str, str], ...] = (
    ("edit_message", "--edit-message"),
    ("session_command", "--session-command"),
    ("connect_command", "--connect-command"),
)


# Boolean-pair flags where only the positive form conflicts; passing
# ``--no-<flag>`` is tolerated since it just re-asserts the headless default.
# The value getter is a direct attribute access (rather than ``getattr``) so
# the type checker verifies each field exists on ``CreateCliOptions``.
_HEADLESS_INCOMPATIBLE_BOOLEAN_PAIR_FLAGS: tuple[tuple[str, Callable[[CreateCliOptions], bool], str], ...] = (
    ("connect", lambda o: o.connect, "--connect"),
    ("reconnect", lambda o: o.reconnect, "--reconnect"),
    ("reuse", lambda o: o.reuse, "--reuse"),
    ("update", lambda o: o.update, "--update"),
    ("start_on_boot", lambda o: o.start_on_boot, "--start-on-boot"),
)


def _reject_incompatible_headless_flags(
    ctx: click.Context,
    agent_type_name: str,
    opts: CreateCliOptions,
) -> None:
    """Raise UserInputError if any flags incompatible with the headless path were explicitly set.

    Headless agents stream and auto-destroy after one pass, so the
    interactive post-create flow (connect, attach, reconnect-on-drop) does
    not apply, neither does the send_message path used by --edit-message,
    nor do long-lived-agent flags like --reuse/--update/--start-on-boot.
    Everything else -- source resolution, transfer, git, env, provisioning,
    agent identity -- is shared with the non-headless path and works
    normally. This function catches the small set of genuinely incompatible
    flags early so they are not silently ignored.
    """
    explicit_flags: list[str] = [
        display_name for param_name, display_name in _HEADLESS_INCOMPATIBLE_FLAGS if is_param_explicit(ctx, param_name)
    ]

    # Boolean-pair flags: only the positive form conflicts with headless
    # semantics. The --no-* form is redundant-but-compatible and is tolerated.
    # Checks both is_param_explicit (to catch explicit use) and the resolved
    # value (to distinguish --flag from --no-flag when they share a click
    # param).
    for param_name, value_getter, positive_display_name in _HEADLESS_INCOMPATIBLE_BOOLEAN_PAIR_FLAGS:
        if is_param_explicit(ctx, param_name) and value_getter(opts):
            explicit_flags.append(positive_display_name)

    if explicit_flags:
        flags_str = ", ".join(explicit_flags)
        raise UserInputError(
            f"Headless agent type '{agent_type_name}' does not support: {flags_str}. "
            f"The headless flow streams output and auto-destroys, so flags for the "
            f"post-create connect/attach phase (e.g. --reconnect, --session-command), "
            f"for send-message-based delivery (--edit-message), and for long-lived "
            f"agents (--reuse, --update, --start-on-boot) do not apply."
        )


@pure
def _is_new_host_implied(address: NewAgentLocation) -> bool:
    """True when the location implies creating a new host (``NAME@.PROVIDER`` form)."""
    return address.host_name is None and address.provider_name is not None


@pure
def _is_creating_new_host(address: NewAgentLocation, new_host_flag: bool) -> bool:
    """Whether this location combined with the --new-host flag means creating a new host."""
    return new_host_flag or _is_new_host_implied(address)


@pure
def _make_name_style_choices() -> list[str]:
    """Get lowercase name style choices."""
    return [s.value.lower() for s in AgentNameStyle]


@pure
def _make_host_name_style_choices() -> list[str]:
    """Get lowercase host name style choices."""
    return [s.value.lower() for s in HostNameStyle]


@pure
def _make_log_level_choices() -> list[str]:
    """Get log level choices."""
    return [level.value for level in LogLevel]


@pure
def _make_idle_mode_choices() -> list[str]:
    """Get lowercase idle mode choices."""
    return [m.value.lower() for m in IdleMode]


@pure
def _make_output_format_choices() -> list[str]:
    """Get lowercase output format choices."""
    return [f.value.lower() for f in OutputFormat]


class _CreateCommand(click.Command):
    """Custom Command subclass that correctly handles -- for agent arg passthrough.

    Click's default behavior fills unfilled optional positional arguments from
    args after -- before putting the rest into the variadic. For example, in
    ``mngr create selene --type claude -- --dangerously-skip-permissions``,
    Click would assign ``--dangerously-skip-permissions`` to
    ``positional_agent_type`` instead of ``agent_args``.

    This override strips everything after -- before Click's parser runs, then
    appends the stripped args to ``agent_args`` after parsing completes.
    """

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        if "--" in args:
            idx = args.index("--")
            after_dash = tuple(args[idx + 1 :])
            args = args[:idx]
        else:
            after_dash = ()
        result = super().parse_args(ctx, args)
        ctx.params["agent_args"] = ctx.params.get("agent_args", ()) + after_dash
        return result


@click.command(cls=_CreateCommand)
@click.argument("positional_name", type=NEW_AGENT_LOCATION, default=None, required=False)
@click.argument("positional_agent_type", default=None, required=False)
@click.argument("agent_args", nargs=-1, type=click.UNPROCESSED)
@optgroup.group("Agent Options")
@optgroup.option(
    "-t",
    "--template",
    multiple=True,
    help="Use a named template from create_templates config [repeatable, stacks in order]",
)
@optgroup.option(
    "-n",
    "--name",
    type=NEW_AGENT_LOCATION,
    help="Agent address (alternative to positional argument, mutually exclusive) [default: auto-generated]",
)
@optgroup.option(
    "--id",
    help="Explicit agent ID [default: auto-generated]. Reusing an existing agent's id means "
    "'this is the same agent' (ids are unique per host, not globally); to make an "
    "independent copy, use 'mngr clone' instead, which mints a new id.",
)
@optgroup.option(
    "--name-style",
    type=click.Choice(_make_name_style_choices(), case_sensitive=False),
    default="coolname",
    show_default=True,
    help="Auto-generated name style",
)
@optgroup.option(
    "--type",
    default=None,
    help="Which type of agent to run",
)
# FOLLOWUP: hmm... I wonder if the name of this should be changed to something more like "window" to be more closely aligned with the tmux primitive it actually creates...
#  more generally, we probably need to do a pass at refining *all* of these option names...
@optgroup.option(
    "-w",
    "--extra-window",
    multiple=True,
    help='Run extra command in additional window. Use name="command" to set window name. Note: ALL_UPPERCASE names (e.g., FOO="bar") are treated as env var assignments, not window names',
)
@optgroup.option("--label", multiple=True, help="Agent label KEY=VALUE [repeatable] [experimental]")
@optgroup.option(
    "--project",
    default=".",
    help="Project name for the agent (sets the 'project' label; '.' inherits from source agent's project label when --from references an agent, else uses the source's git remote origin, else the source's folder name) [default: .]",
)
@optgroup.option(
    "--tmux-width",
    type=int,
    default=None,
    help="Width (columns) of the agent's tmux window [default: 200]",
)
@optgroup.option(
    "--tmux-height",
    type=int,
    default=None,
    help="Height (rows) of the agent's tmux window [default: 50]",
)
@optgroup.option(
    "--tmux-window-size",
    type=click.Choice(["manual", "latest", "largest", "smallest"]),
    default=None,
    help="tmux window resize policy; 'manual' pins the window to its width/height and never resizes on attach [default: latest]",
)
@optgroup.group("Host Options")
@optgroup.option(
    "--provider",
    help="Provider for the host (alternative to .PROVIDER in the address, e.g. --provider docker)",
)
@optgroup.option(
    "--new-host",
    is_flag=True,
    default=False,
    help="Force creating a new host (requires a provider via address or --provider)",
)
@optgroup.option("--host-label", multiple=True, help="Host metadata label KEY=VALUE [repeatable]")
@optgroup.option(
    "--host-name-style",
    type=click.Choice(_make_host_name_style_choices(), case_sensitive=False),
    default="coolname",
    show_default=True,
    help="Auto-generated host name style",
)
@optgroup.group("Behavior")
@optgroup.option(
    "--reuse/--no-reuse",
    default=False,
    show_default=True,
    help="Reuse existing agent with the same name if it exists (idempotent create)",
)
@optgroup.option(
    "--update/--no-update",
    default=False,
    show_default=True,
    help="When combined with --reuse, stop and fully re-create the agent (update work_dir, re-provision, restart). Requires --reuse",
)
@optgroup.option("--connect/--no-connect", default=True, help="Connect to the agent after creation [default: connect]")
@optgroup.option(
    "--foreground",
    is_flag=True,
    default=False,
    help="Run a headless agent in the foreground, streaming output and auto-destroying when done. Required for headless agent types",
)
@optgroup.option(
    "--auto-start/--no-auto-start",
    "start_host",
    default=True,
    show_default=True,
    help="Automatically start offline hosts (source and target) before proceeding",
)
@optgroup.group("Source Data (what to include in the new agent)")
@optgroup.option(
    "--from",
    "--source",
    "source",
    help=(
        "Source data for the agent [AGENT[@HOST[.PROVIDER]][:PATH] | @HOST:PATH | :PATH | GIT_URL]. "
        "A bare name refers to an agent; use :PATH for a directory. GIT_URL (e.g. "
        "https://github.com/owner/repo or git@gitlab.com:owner/repo.git) is cloned to "
        "~/.mngr/clones/<name>-<id>/ using local git auth. Defaults to git root if omitted"
    ),
)
@optgroup.option(
    "--adopt",
    "--adopt-session",
    "adopt_session",
    multiple=True,
    help=(
        "Adopt an existing session into this newly created agent so it resumes that conversation. "
        "Accepts a session id or a path to the session file; a session id is searched across the "
        "relevant user/config store, every live local mngr agent, and preserved sessions from "
        "destroyed agents. Repeatable: every named session is copied in, and the last is resumed on "
        "startup (unless combined with --from, in which case the source agent's session is resumed)."
    ),
)
@optgroup.option(
    "--rsync/--no-rsync",
    default=None,
    help="Use rsync for file transfer [default: yes if rsync-args are present or if git is disabled]",
)
@optgroup.option("--rsync-args", help="Additional arguments to pass to rsync")
@optgroup.group("Target (where to put the new agent)")
@optgroup.option(
    "--target-path",
    help="Directory to mount source inside agent host (alternative to :PATH in address). Incompatible with --transfer=none",
)
@optgroup.option(
    "--transfer",
    type=click.Choice(["none", "rsync", "git-mirror", "git-worktree"], case_sensitive=False),
    default=None,
    help="How to transfer the project into the agent. "
    "none: run in-place (no transfer). "
    "rsync: copy via rsync (non-git projects). "
    "git-mirror: push all local branches and tags via git (git projects). "
    "git-worktree: create a git worktree (git projects; source and target must be on the same host). "
    "[default: git-worktree when source and target are on the same host (local or remote), "
    "git-mirror for cross-host git repos, rsync for non-git]",
)
@optgroup.group("Git Configuration")
@optgroup.option(
    "--branch",
    default=f":{_DEFAULT_NEW_BRANCH_PATTERN}",
    show_default=True,
    help="Branch spec as [BASE][:NEW]. "
    "BASE defaults to current branch. "
    "NEW creates a fresh branch (* is replaced by agent name). "
    "Omit :NEW to use BASE directly without creating a branch. "
    f"Empty NEW (e.g. 'main:') defaults to {_DEFAULT_NEW_BRANCH_PATTERN}.",
)
@optgroup.option(
    "--ensure-clean/--no-ensure-clean", default=True, show_default=True, help="Abort if working tree is dirty"
)
@optgroup.option(
    "--include-unclean/--exclude-unclean",
    "include_unclean",
    default=None,
    help="Include uncommitted files [default: include if --no-ensure-clean]",
)
@optgroup.option(
    "--include-gitignored/--no-include-gitignored",
    default=False,
    show_default=True,
    help="Include gitignored files",
)
@optgroup.option(
    "--worktree-base-folder",
    default=None,
    type=click.Path(),
    help="Base folder for git worktrees [default: <host_dir>/worktrees]",
)
@optgroup.group("Environment Variables")
@optgroup.option("--env", multiple=True, help="Set environment variable KEY=VALUE")
@optgroup.option(
    "--env-file",
    type=click.Path(exists=True),
    multiple=True,
    help="Load env",
)
@optgroup.option("--pass-env", multiple=True, help="Forward variable from shell")
@optgroup.group("Provisioning")
@optgroup.option(
    "--extra-provision-command",
    "extra_provision_command",
    multiple=True,
    help="Run custom shell command during provisioning [repeatable]",
)
@optgroup.option(
    "--upload-file",
    "upload_file",
    multiple=True,
    help="Upload LOCAL:REMOTE file pair, or LOCAL:REMOTE:MODE to write it with octal permissions such as 0600 "
    "[repeatable]",
)
@optgroup.group("New Host Environment Variables")
@optgroup.option("--host-env", multiple=True, help="Set environment variable KEY=VALUE for host [repeatable]")
@optgroup.option(
    "--host-env-file", type=click.Path(exists=True), multiple=True, help="Load env file for host [repeatable]"
)
@optgroup.option("--pass-host-env", multiple=True, help="Forward variable from shell for host [repeatable]")
@optgroup.group("New Host Build")
@optgroup.option("--snapshot", help="Use existing snapshot instead of building")
@optgroup.option(
    "-b",
    "--build-arg",
    multiple=True,
    help="Build argument as key=value or --key=value (e.g., -b gpu=h100 -b cpu=2) [repeatable]",
)
@optgroup.option("-s", "--start-arg", multiple=True, help="Argument for start [repeatable]")
@optgroup.option(
    "--publish",
    "publish",
    multiple=True,
    help="Guest port the new host's workload listens on, as PORT or PORT/PROTOCOL (tcp or udp; default tcp). "
    "The provider publishes it and 'mngr list' reports where it is reachable under host.published_endpoints. "
    "Ports are declared at create only. [repeatable]",
)
@optgroup.option(
    "--post-host-create-command",
    "post_host_create_command",
    multiple=True,
    help="Shell command to run inside the new host after it is created, before any agent "
    "work_dir setup. Runs synchronously; non-zero exit aborts the create. [repeatable]",
)
@optgroup.option(
    "--post-host-create-outer-command",
    "post_host_create_outer_command",
    multiple=True,
    help="Shell command to run once on the host's outer machine (the underlying VM/daemon "
    "host) after the host is created. Runs synchronously; non-zero exit aborts the create. "
    "Skipped (with a warning) when the provider has no outer host. [repeatable]",
)
@optgroup.group("Host Lifecycle")
@optgroup.option(
    "--idle-timeout",
    type=str,
    help="Shutdown after idle for specified duration (e.g., 30s, 5m, 1h, or plain seconds) [default: none]",
)
@optgroup.option(
    "--idle-mode",
    type=click.Choice(_make_idle_mode_choices(), case_sensitive=False),
    help="When to consider host idle [default: io if remote, disabled if local]",
)
@optgroup.option("--activity-sources", help="Activity sources for idle detection (comma-separated)")
@optgroup.option(
    "--start-on-boot/--no-start-on-boot",
    "start_on_boot",
    default=False,
    show_default=True,
    help="Restart on host boot",
)
@optgroup.group("Connection Options")
@optgroup.option(
    "--reconnect/--no-reconnect", default=True, show_default=True, help="Automatically reconnect if dropped"
)
@optgroup.option("--message", help="Initial message to send after the agent starts")
@optgroup.option("--message-file", type=click.Path(exists=True), help="File containing initial message to send")
@optgroup.option(
    "--edit-message",
    is_flag=True,
    help="Open an editor to compose the initial message (uses $EDITOR). Editor runs in parallel with agent creation. If --message or --message-file is provided, their content is used as initial editor content.",
)
@optgroup.option("--session-command", help="Command to run instead of attaching to main session")
@optgroup.option(
    "--connect-command",
    help="Command to run instead of the builtin connect. MNGR_AGENT_NAME and MNGR_SESSION_NAME env vars are set.",
)
@optgroup.group("Automation")
@optgroup.option(
    "-y",
    "--yes",
    is_flag=True,
    default=False,
    help="Auto-approve all prompts (e.g., skill installation) without asking",
)
@add_common_options
@click.pass_context
def create(ctx: click.Context, **kwargs) -> None:
    # Setup command context (config, logging, output options)
    # This loads the config, applies defaults, and creates the final options
    mngr_ctx, output_opts, opts = setup_command_context(
        ctx=ctx,
        command_name="create",
        command_class=CreateCliOptions,
    )
    logging_config: LoggingConfig = ctx.meta["logging_config"]

    # Start capturing output early when --edit-message is set so that logs from
    # address parsing, provider merging, and other pre-editor work are included
    # in the replay after the editor closes (which clears the screen).
    # On the happy path, suppression is disabled by _on_editor_exit or
    # _finish_create (with clear_screen=True). This context manager is the
    # safety net: if something raises before those run, it restores
    # stdout/stderr so error messages are not swallowed (clear_screen=False
    # because on an error path we don't want to hide prior output).
    suppressor = (
        LoggingSuppressor.suppressed(logging_config.console_level, clear_screen=False)
        if opts.edit_message
        else nullcontext()
    )
    with suppressor:
        # Pick up the parsed agent location from the positional argument or
        # --name flag. Both are typed as NewAgentLocation by Click; they are
        # equivalent but mutually exclusive.
        if opts.positional_name is not None and opts.name is not None:
            raise UserInputError("Cannot specify both a positional agent address and --name. Use one or the other.")
        address: NewAgentLocation = opts.positional_name or opts.name or NewAgentLocation()
        target_path = address.path

        # Merge --provider flag into the address (alternative to .PROVIDER in the address).
        if opts.provider:
            flag_provider = ProviderInstanceName(opts.provider)
            if address.provider_name is not None and address.provider_name != flag_provider:
                raise UserInputError(
                    f"Conflicting providers: address has '{address.provider_name}' "
                    f"but --provider is '{flag_provider}'. Use one or the other."
                )
            if address.provider_name is None:
                address = address.model_copy_update(
                    to_update(address.field_ref().provider_name, flag_provider),
                )

        # Merge --target-path flag into the address (alternative to :PATH in the address).
        if opts.target_path:
            flag_target_path = Path(opts.target_path)
            if target_path is not None and target_path != flag_target_path:
                raise UserInputError(
                    f"Conflicting target paths: address has '{target_path}' "
                    f"but --target-path is '{flag_target_path}'. Use one or the other."
                )
            if target_path is None:
                target_path = flag_target_path

        # Apply --yes flag to auto-approve prompts (e.g., skill installation)
        if opts.yes:
            mngr_ctx = mngr_ctx.model_copy_update(
                to_update(mngr_ctx.field_ref().is_auto_approve, True),
            )

        # Validate --update requires --reuse
        if opts.update and not opts.reuse:
            raise UserInputError("--update requires --reuse. Use --reuse --update together.")

        # Validate conflicting agent types early (before the headless path
        # returns). This is the single check; the resolution helper below
        # (and _parse_agent_opts, which receives the resolved value) assume
        # no conflict.
        is_type_explicit = is_param_explicit(ctx, "type")
        if opts.positional_agent_type and is_type_explicit and opts.type != opts.positional_agent_type:
            raise UserInputError(
                f"Conflicting agent types: positional argument says '{opts.positional_agent_type}' "
                f"but --type says '{opts.type}'. Use one or the other."
            )

        # Detect headless agent types and enforce the --foreground flag.
        # --foreground is required for headless types (makes the behavior explicit)
        # and rejected for non-headless types (it doesn't apply).
        selected_agent_type = _resolve_agent_type_name(
            opts.type,
            is_type_explicit,
            opts.positional_agent_type,
            list_selectable_agent_type_names(mngr_ctx.config),
        )
        # Normalize an alias (e.g. "agy") to its canonical type ("antigravity")
        # at the single entry point, so headless detection, the persisted
        # data.json "type", and everything downstream use the canonical name.
        resolved_agent_type = normalize_agent_type_name(selected_agent_type)
        is_headless = is_streaming_headless_agent_type(resolved_agent_type, mngr_ctx.config)

        if is_headless and not opts.foreground:
            raise UserInputError(
                f"Agent type '{resolved_agent_type}' is a headless agent type. "
                f"Use --foreground to run it (streams output and auto-destroys when done)."
            )
        if opts.foreground and not is_headless:
            raise UserInputError(
                f"--foreground is only valid with headless agent types, but '{resolved_agent_type}' is not headless."
            )

        if is_headless:
            _reject_incompatible_headless_flags(ctx, resolved_agent_type, opts)

        # Collect plugin-registered CLI params so they can be merged into plugin_data.
        # Filter None (unset single options) and empty tuples (unset multiple options).
        plugin_cli_params: dict[str, Any] = {
            k: v for k, v in ctx.meta.get("plugin_cli_params", {}).items() if v is not None and v != ()
        }

        # Setup (validation, editor session, source resolution, etc.)
        setup = _setup_create(mngr_ctx, output_opts, opts, logging_config, address, plugin_cli_params, target_path)

        # Create agent. Shared across headless and non-headless so that
        # source resolution, transfer, git, env, and provisioning all work
        # the same way for both. The fork is what happens afterwards: a
        # headless agent is streamed and destroyed; an interactive agent
        # is connected to and the command returns after finish.
        create_result, connection_opts = _create_agent(mngr_ctx, output_opts, opts, setup, resolved_agent_type)

        if is_headless:
            _stream_and_destroy_headless_agent(create_result, output_opts)
        else:
            _post_create(create_result, connection_opts, opts, mngr_ctx)
            _finish_create(create_result, setup, output_opts)


class _AutoLabels(FrozenModel):
    """Auto-derived agent labels. Field names are the label keys."""

    project: str = Field(description="Project name (from git remote or folder name)")
    remote: str | None = Field(
        default=None,
        description="Git remote origin URL (stored verbatim, may include credentials if the remote uses HTTPS with an embedded PAT)",
    )


class _CreateSetup(FrozenModel):
    """Per-invocation state shared between _setup_create and _create_agent."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    address: NewAgentLocation = Field(description="Parsed agent location from the positional argument")
    target_path: Path | None = Field(
        default=None, description="Target path from :PATH in the address or --target-path"
    )
    initial_message: str | None = Field(
        description="Resolved initial message content (from --message or --message-file)"
    )
    editor_session: EditorSession | None = Field(default=None, description="Editor session for --edit-message")
    agent_and_host_loader: _CachedAgentHostLoader = Field(description="Lazy loader for agents grouped by host")
    resolved_source: ResolvedHostLocationAddress = Field(
        description="Resolved source location and optional source agent"
    )
    auto_labels: _AutoLabels = Field(description="Auto-derived labels for the new agent")
    host_lifecycle: HostLifecycleOptions = Field(description="Host lifecycle options")
    plugin_cli_params: dict[str, Any] = Field(
        default_factory=dict, description="Plugin-registered CLI params to merge into plugin_data"
    )


def _resolve_initial_message_content(opts: CreateCliOptions) -> str | None:
    """Return the message content from --message / --message-file, or None.

    Raises UserInputError if both flags are set. Shared between the
    headless and non-headless create paths so they resolve the same way.
    """
    if opts.message is not None and opts.message_file is not None:
        raise UserInputError("Cannot provide both --message and --message-file")
    if opts.message_file is not None:
        return Path(opts.message_file).read_text()
    return opts.message


def _setup_create(
    mngr_ctx: MngrContext,
    output_opts: OutputOptions,
    opts: CreateCliOptions,
    logging_config: LoggingConfig,
    address: NewAgentLocation,
    plugin_cli_params: dict[str, Any] | None = None,
    target_path: Path | None = None,
) -> _CreateSetup:
    """Validate options, resolve messages, start editor session, resolve source location."""
    # Read message from --message or --message-file (used as initial content for editor if --edit-message)
    initial_message_content: str | None = _resolve_initial_message_content(opts)

    # If --edit-message is set, start the editor immediately
    # The editor runs in parallel with agent creation
    # We suppress logging while the editor is open to avoid writing to the terminal
    editor_session: EditorSession | None = None
    if opts.edit_message:
        editor_session = EditorSession.create(initial_content=initial_message_content)
        # Start editor with callback that restores logging when it exits
        editor_session.start(on_exit=_on_editor_exit)
        # When using editor, don't pass message to api_create (we'll send it after editor finishes)
        initial_message = None
    else:
        initial_message = initial_message_content

    # Create a lazy loader for agents grouped by host (only loads if needed).
    # Narrow discovery to the providers actually needed by the source/target/--reuse
    # consumers; falls back to a full scan when any of them needs to search across providers.
    loader_provider_filter = _compute_loader_provider_filter(opts, address)
    agent_and_host_loader = _CachedAgentHostLoader(mngr_ctx=mngr_ctx, provider_names=loader_provider_filter)

    # figure out where the source data is coming from
    resolved_source = _resolve_source_location(opts, agent_and_host_loader, mngr_ctx, is_start_desired=opts.start_host)

    # derive auto-labels from the source location
    remote_url = _get_source_remote_url(resolved_source.location)
    auto_labels = _AutoLabels(
        project=_parse_project_name(resolved_source, opts, remote_url),
        remote=remote_url,
    )

    # Parse host lifecycle options (these go on the host, not the agent)
    host_lifecycle = _parse_host_lifecycle_options(opts)

    return _CreateSetup(
        address=address,
        target_path=target_path,
        initial_message=initial_message,
        editor_session=editor_session,
        agent_and_host_loader=agent_and_host_loader,
        resolved_source=resolved_source,
        auto_labels=auto_labels,
        host_lifecycle=host_lifecycle,
        plugin_cli_params=plugin_cli_params or {},
    )


def _create_agent(
    mngr_ctx: MngrContext,
    output_opts: OutputOptions,
    opts: CreateCliOptions,
    setup: _CreateSetup,
    resolved_agent_type: str,
) -> tuple[CreateAgentResult, ConnectionOptions]:
    """Parse opts, resolve host, create agent."""
    address = setup.address

    # Parse target host (existing or new)
    target_host = _parse_target_host(
        opts=opts,
        address=address,
        agent_and_host_loader=setup.agent_and_host_loader,
        lifecycle=setup.host_lifecycle,
    )

    # Reject lifecycle options on the local provider (idle timeout, idle mode).
    # The local host cannot be stopped by mngr, so idle detection is meaningless.
    _is_local = target_host is None or (
        isinstance(target_host, DiscoveredHost) and target_host.provider_name == ProviderInstanceName("local")
    )
    published_port_declarations = _parse_published_ports(opts.publish)
    if isinstance(target_host, DiscoveredHost) and not _is_local:
        _refuse_published_ports_on_existing_remote_host(published_port_declarations)
    if _is_local and setup.host_lifecycle != HostLifecycleOptions():
        raise UserInputError(
            "Idle timeout and idle mode are not supported for the local provider. "
            "Use a remote provider (e.g. --provider modal) for idle detection."
        )

    # Compute source agent state location from the resolved agent. The host
    # carried alongside the path may be remote (e.g. cloning a modal agent).
    source_agent_state_location: HostLocation | None = None
    if setup.resolved_source.agent is not None:
        source_agent_state_location = HostLocation(
            host=setup.resolved_source.location.host,
            path=get_agent_state_dir_path(
                setup.resolved_source.location.host.host_dir, setup.resolved_source.agent.agent_id
            ),
        )

    # Parse agent options
    agent_opts, has_explicit_base = _parse_agent_opts(
        opts=opts,
        address=address,
        target_host=target_host,
        initial_message=setup.initial_message,
        source_location=setup.resolved_source.location,
        source_agent_state_location=source_agent_state_location,
        mngr_ctx=mngr_ctx,
        target_path=setup.target_path,
        resolved_agent_type=resolved_agent_type,
    )

    # Merge plugin-registered CLI params into plugin_data so plugin hooks can access them
    if setup.plugin_cli_params:
        merged = {**agent_opts.plugin_data, **setup.plugin_cli_params}
        agent_opts = agent_opts.model_copy_update(
            to_update(agent_opts.field_ref().plugin_data, merged),
        )

    # parse the connection options
    connection_opts = ConnectionOptions(
        is_reconnect=opts.reconnect,
        message=None,
        retry_count=mngr_ctx.config.retry.connect_retry_times,
        retry_delay=mngr_ctx.config.retry.connect_retry_delay,
        session_command=opts.session_command,
    )

    # If --reuse is set, try to find and reuse an existing agent with the same name
    update_host: OnlineHostInterface | None = None
    if opts.reuse and agent_opts.name is not None:
        reuse_result = _try_reuse_existing_agent(
            agent_name=agent_opts.name,
            provider_name=address.provider_name,
            host_name=address.host_name,
            mngr_ctx=mngr_ctx,
            agent_and_host_loader=setup.agent_and_host_loader,
        )
        if reuse_result is not None:
            if opts.update:
                # --reuse --update: stop the existing agent, then re-create in place
                existing_agent, existing_host = reuse_result
                if not existing_host.is_local:
                    _refuse_published_ports_on_existing_remote_host(published_port_declarations)
                logger.info("Updating existing agent: {}", existing_agent.name)
                existing_host.stop_agents([existing_agent.id])
                # If the user didn't specify a target path (via :PATH in the address
                # or --target-path), default to the existing agent's work_dir so we
                # update in place. If they did set one, honor it (the agent moves
                # to the new path).
                resolved_target = (
                    agent_opts.target_path if agent_opts.target_path is not None else existing_agent.work_dir
                )
                agent_opts = agent_opts.model_copy_update(
                    to_update(agent_opts.field_ref().agent_id, existing_agent.id),
                    to_update(agent_opts.field_ref().target_path, resolved_target),
                    to_update(agent_opts.field_ref().is_update, True),
                )
                update_host = existing_host
                # Fall through to the normal create path below
            else:
                agent, host = reuse_result
                logger.info("Reusing existing agent: {}", agent.name)

                # Handle --edit-message if editor session was started,
                # or send initial message directly if --message/--message-file was provided
                with _editor_cleanup_scope(setup.editor_session):
                    if setup.editor_session is not None:
                        # Hold the host lock while waiting for the editor to prevent
                        # idle shutdown during long editing sessions (block indefinitely)
                        with host.lock_cooperatively(timeout_seconds=None):
                            _handle_editor_message(
                                editor_session=setup.editor_session,
                                agent=agent,
                            )
                    elif setup.initial_message is not None:
                        # Send initial message directly (from --message or --message-file)
                        logger.info("Sending message to agent")
                        send_message_with_resend_guidance(agent, setup.initial_message, "reused and running")
                    else:
                        pass

                return CreateAgentResult(agent=agent, host=host), connection_opts

    # If ensure-clean is set, verify the source work_dir is clean.
    # Skip the check when using an explicit base branch, since the agent will be
    # created from that branch and uncommitted changes in the current working tree
    # are irrelevant (regardless of transfer mode).
    is_from_explicit_base = agent_opts.git is not None and has_explicit_base
    if opts.ensure_clean and not is_from_explicit_base:
        _ensure_clean_work_dir(setup.resolved_source.location)

    # figure out the target host (if we just have a reference)
    # In update mode, use the host from the existing agent directly
    if update_host is not None:
        resolved_target_host: OnlineHostInterface | NewHostOptions = update_host
    else:
        resolved_target_host = _resolve_target_host(target_host, mngr_ctx, is_start_desired=opts.start_host)

    # Set host labels on existing hosts (for new hosts, labels are passed via NewHostOptions).
    # This ensures local hosts get any --host-label values.
    if isinstance(resolved_target_host, OnlineHostInterface):
        _apply_host_labels(resolved_target_host, opts.host_label)
        _apply_published_ports_to_existing_host(resolved_target_host, published_port_declarations)

    # Set auto-derived labels (project, remote) on the agent (labels are agent-level, not host-level).
    # User-specified --label values take precedence over auto-derived ones.
    auto_labels = setup.auto_labels.model_dump(exclude_none=True)
    agent_opts = agent_opts.model_copy_update(
        to_update(
            agent_opts.field_ref().label_options,
            AgentLabelOptions(labels={**auto_labels, **agent_opts.label_options.labels}),
        ),
    )

    # Resolve the provider that owns a freshly-created host so the post-api_create
    # edit-message send (which happens outside api_create's own teardown guard)
    # can still tear the new host down on failure. None when we adopted an
    # existing host -- in that case the guard below is a no-op and never destroys.
    # Bootstrap first so backends with one-time per-user bootstrap (Modal's
    # environment) do not raise ProviderEmptyError here on the very first create.
    # ``api_create`` re-bootstraps the same (cached) instance below; bootstrap is
    # idempotent, so doing it here too is cheap.
    new_host_provider: ProviderInstanceInterface | None = None
    if _is_creating_new_host(address, opts.new_host) and isinstance(resolved_target_host, NewHostOptions):
        bootstrap_backend_for_host_creation(resolved_target_host.provider, mngr_ctx)
        new_host_provider = get_provider_instance(resolved_target_host.provider, mngr_ctx)

    # Call the API create function
    with _editor_cleanup_scope(setup.editor_session):
        create_result = api_create(
            source_location=setup.resolved_source.location,
            target_host=resolved_target_host,
            agent_options=agent_opts,
            mngr_ctx=mngr_ctx,
        )

        # If --edit-message was used, wait for editor and send the message.
        # Re-acquire the host lock to prevent idle shutdown while the user edits
        # (api_create releases its lock before returning). This send happens
        # after api_create returns -- outside its teardown guard -- so wrap it in
        # the same guard here: if the initial-message send fails for a host we
        # just created, tear that host down (respecting the debug retain flag)
        # rather than leaking it.
        if setup.editor_session is not None:
            with destroy_new_host_on_create_failure(create_result.host, new_host_provider):
                with create_result.host.lock_cooperatively(timeout_seconds=None):
                    _handle_editor_message(
                        editor_session=setup.editor_session,
                        agent=create_result.agent,
                    )

    return create_result, connection_opts


def _stream_and_destroy_headless_agent(
    create_result: CreateAgentResult,
    output_opts: OutputOptions,
) -> None:
    """Stream the just-created headless agent's output and destroy it on exit.

    Used instead of _post_create / _finish_create when the agent type is a
    StreamingHeadlessAgentMixin. We reuse the full _setup_create +
    _create_agent pipeline (so source resolution, transfer, git,
    provisioning, etc. work identically to the interactive path) and only
    diverge after the agent has been created.
    """
    agent = create_result.agent
    # Put the runtime isinstance check inside the destroy-on-exit scope so any
    # failure after the agent has been created still triggers cleanup. Matches
    # the same pattern in ``headless_agent_output`` in cli/headless_runner.py.
    with destroy_agent_on_exit(create_result.host, agent):
        if not isinstance(agent, StreamingHeadlessAgentMixin):
            raise MngrError(f"Expected streaming headless agent, got {type(agent).__name__}")
        stream_or_accumulate_response(
            chunks=agent.stream_output(),
            output_format=output_opts.output_format,
        )


def _post_create(
    create_result: CreateAgentResult,
    connection_opts: ConnectionOptions,
    opts: CreateCliOptions,
    mngr_ctx: MngrContext,
) -> None:
    """Post-creation: connect."""
    if opts.connect:
        resolved_connect_command = resolve_connect_command(opts.connect_command, mngr_ctx)
        if resolved_connect_command is not None:
            session_name = create_result.agent.session_name
            run_connect_command(
                resolved_connect_command,
                str(create_result.agent.name),
                session_name,
                is_local=create_result.host.is_local,
            )
        else:
            connect_to_agent(create_result.agent, create_result.host, mngr_ctx, connection_opts)


def _finish_create(
    result: CreateAgentResult,
    setup: _CreateSetup,
    output_opts: OutputOptions,
) -> None:
    """Wrap-up: editor cleanup, output result."""
    # Ensure editor cleanup on all exit paths (may already be cleaned up by _create_agent)
    if setup.editor_session is not None and not setup.editor_session.is_finished():
        setup.editor_session.cleanup()
    if LoggingSuppressor.is_suppressed():
        LoggingSuppressor.disable_and_replay(clear_screen=True)

    _output_result(result, output_opts)


def _on_editor_exit() -> None:
    """Callback invoked when the editor process exits.

    Restores logging by disabling suppression and replaying buffered messages.
    This is called from a background thread as soon as the editor exits.
    """
    LoggingSuppressor.disable_and_replay(clear_screen=True)


@contextmanager
def _editor_cleanup_scope(
    editor_session: EditorSession | None,
    recovery_dir: Path | None = None,
) -> Generator[None, None, None]:
    """Ensure editor session cleanup and logging suppressor restoration on exit.

    On failure, saves any editor content to a recovery file before cleanup so
    the user does not lose their work.

    Safe to nest: EditorSession.cleanup() is idempotent, and
    LoggingSuppressor.disable_and_replay() is a no-op when not suppressed.
    """
    try:
        yield
    finally:
        if editor_session is not None:
            # If exiting due to an exception, rescue the editor content before
            # cleanup deletes the temp file
            if sys.exc_info()[0] is not None:
                _rescue_editor_content(editor_session, recovery_dir=recovery_dir)
            editor_session.cleanup()
        if LoggingSuppressor.is_suppressed():
            LoggingSuppressor.disable_and_replay(clear_screen=True)


def _rescue_editor_content(
    editor_session: EditorSession,
    recovery_dir: Path | None = None,
) -> None:
    """Save editor content to a recovery file so the user does not lose their work.

    Reads the content from the editor's temp file (which still exists before cleanup)
    and writes it to ~/.mngr/recovered-message.txt.
    """
    if not editor_session.temp_file_path.exists():
        return

    try:
        content = editor_session.temp_file_path.read_text().rstrip()
    except OSError as e:
        logger.trace("Failed to read editor temp file for recovery: {}", e)
        return

    if not content:
        return

    # Save to ~/.mngr/recovered-message.txt
    resolved_recovery_dir = recovery_dir if recovery_dir is not None else Path.home() / ".mngr"
    resolved_recovery_dir.mkdir(parents=True, exist_ok=True)
    recovery_path = resolved_recovery_dir / _RECOVERED_MESSAGE_FILENAME

    try:
        recovery_path.write_text(content)
    except OSError as e:
        logger.trace("Failed to write recovery file {}: {}", recovery_path, e)
        return

    logger.info("Your editor message has been saved to: {}", recovery_path)


def _handle_editor_message(
    editor_session: EditorSession,
    agent: AgentInterface,
) -> None:
    """Wait for the editor to finish and send the edited message to the agent.

    If the editor exits with a non-zero code, is cancelled, or the content is empty,
    no message is sent and a warning is logged.

    Note: No message delay is applied here because by the time the user finishes
    editing, the agent has been running in parallel and is already ready.

    Logging suppression is disabled automatically by the editor's on_exit callback
    as soon as the editor process exits. By the time wait_for_result() returns,
    the callback has already restored logging.
    """
    with _editor_cleanup_scope(editor_session):
        with log_span("Waiting for editor to finish..."):
            edited_message = editor_session.wait_for_result()

        # By this point, the on_exit callback has already restored logging
        # (it's called as soon as the editor process exits)

        if edited_message is None:
            logger.warning("No message to send (editor was closed without saving or content is empty)")
            return

        logger.info("Sending edited message...")
        send_message_with_resend_guidance(agent, edited_message, "created and running")
        logger.debug("Message sent successfully")


def _get_source_remote_url(source_location: HostLocation) -> str | None:
    """Get the git remote origin URL from the source location via execute_command.

    Returns the URL verbatim, which may include embedded credentials (e.g. a
    GitHub PAT in an HTTPS URL). This is intentional -- stripping credentials
    would break gh CLI auth for repos that rely on PAT-based HTTPS remotes.
    """
    result = source_location.host.execute_idempotent_command("git remote get-url origin", cwd=source_location.path)
    if result.success and result.stdout.strip():
        return result.stdout.strip()
    return None


def _parse_project_name(
    resolved_source: ResolvedHostLocationAddress,
    opts: CreateCliOptions,
    remote_url: str | None,
) -> str:
    """Determine the project name for a new agent.

    Priority: --project flag (when not the literal "." sentinel) > source agent's
    project label > git remote > folder name. "." is the click default and triggers
    the derivation chain (it is not used as a literal project name).
    """
    if opts.project and opts.project != ".":
        return opts.project
    source_project_label = resolved_source.agent.labels.get("project") if resolved_source.agent is not None else None
    return derive_project_name_for_source(
        resolved_source.location.path,
        remote_url=remote_url,
        source_project_label=source_project_label,
    )


@pure
def _is_host_in_reuse_scope(
    discovered_host: DiscoveredHost,
    provider_name: ProviderInstanceName | None,
    host_name: HostName | HostId | None,
) -> bool:
    """Whether ``discovered_host`` matches the address parts that were specified.

    An unspecified (``None``) provider or host does not constrain the match.

    Examples (caller args -> which discovered hosts are in scope):

    - ``provider_name=None, host_name=None`` -> every host
    - ``provider_name="modal", host_name=None`` -> every host on modal
    - ``provider_name=None, host_name=HostName("h2")`` -> every host named "h2"
    - ``provider_name="modal", host_name=HostName("h2")`` -> the "h2" host on modal
    - ``provider_name=None, host_name=HostId("host-1")`` -> the host with that exact id
    """
    if provider_name is not None and discovered_host.provider_name != provider_name:
        return False
    if host_name is None:
        return True
    if isinstance(host_name, HostId):
        return discovered_host.host_id == host_name
    return discovered_host.host_name == host_name


def _try_reuse_existing_agent(
    agent_name: AgentName,
    provider_name: ProviderInstanceName | None,
    host_name: HostName | HostId | None,
    mngr_ctx: MngrContext,
    agent_and_host_loader: Callable[[], dict[DiscoveredHost, list[DiscoveredAgent]]],
) -> tuple[AgentInterface, OnlineHostInterface] | None:
    """Try to find and start an existing agent with the given name.

    Searches for an agent matching the name, scoped by provider and host if specified.
    If found, ensures the agent is started and returns it along with its host.
    If not found, returns None so the caller can proceed with creating a new agent.

    ``host_name`` is the host designated by the create address (e.g. ``babatest``
    in ``system-services@babatest.docker``). When the address names a host, reuse
    is scoped to that host even if it does not exist yet -- a brand-new host has
    nothing to reuse, so the lookup returns None and the caller creates a fresh
    agent. This matters when the agent name is shared across many hosts (minds
    names every workspace's primary agent the constant ``system-services`` and
    relies on the host name for identity): without host scoping the lookup would
    match every same-named agent on the provider and fail to disambiguate.
    """
    agents_by_host = agent_and_host_loader()

    matching_agents: list[tuple[DiscoveredHost, DiscoveredAgent]] = []

    for host_ref, agent_refs in agents_by_host.items():
        if not _is_host_in_reuse_scope(host_ref, provider_name, host_name):
            continue

        for agent_ref in agent_refs:
            if agent_ref.agent_name == agent_name:
                matching_agents.append((host_ref, agent_ref))

    if len(matching_agents) == 0:
        logger.debug("Failed to find existing agent with name: {}", agent_name)
        return None

    if len(matching_agents) > 1:
        raise UserInputError(
            f"Multiple agents found with name '{agent_name}'. Use address syntax (e.g. '{agent_name}@HOST.PROVIDER') to target a specific host."
        )

    host_ref, agent_ref = matching_agents[0]
    logger.debug("Found existing agent {} on host {}", agent_ref.agent_id, host_ref.host_name)

    # Get the provider and host
    provider = get_provider_instance(host_ref.provider_name, mngr_ctx)
    host = provider.get_host(host_ref.host_id)

    # Ensure the host is started
    online_host, _was_started = ensure_host_started(host, is_start_desired=True, provider=provider)

    # Find the agent interface on the online host
    agent: AgentInterface | None = None
    for a in online_host.get_agents():
        if a.id == agent_ref.agent_id:
            agent = a
            break

    if agent is None:
        # Agent not found on online host - this could happen if the host came online
        # but the agent data is stale. Return None to create a new agent.
        logger.info("Agent {} not found on host after starting, will create new agent", agent_name)
        return None

    # Ensure the agent is started (reusing shared logic from find.py)
    ensure_agent_started(agent, online_host, is_start_desired=True)

    return agent, online_host


def _check_source_does_not_contain_state_dir(source_path: Path, mngr_ctx: MngrContext) -> None:
    """Raise if the source directory contains the mngr state directory.

    Agent work directories are created inside the state dir (e.g. ~/.mngr/copies/).
    If the source directory contains the state dir, rsync would copy the source
    into a subdirectory of itself, creating an infinite recursive copy.
    """
    state_dir = mngr_ctx.config.default_host_dir.expanduser().resolve()
    resolved_source = source_path.resolve()
    if state_dir == resolved_source or state_dir.is_relative_to(resolved_source):
        raise UserInputError(
            f"Source directory '{source_path}' contains the mngr state directory "
            f"('{state_dir}'). Copying this directory would recursively copy agent "
            f"data (including the copy destination itself). "
            f"Use --from with a more specific path (e.g. --from :path/to/subdir)."
        )


def _resolve_source_location(
    opts: CreateCliOptions,
    agent_and_host_loader: Callable[[], dict[DiscoveredHost, list[DiscoveredAgent]]],
    mngr_ctx: MngrContext,
    *,
    is_start_desired: bool,
) -> ResolvedHostLocationAddress:
    """Resolve the source location and optionally the source agent ID and labels."""
    if opts.source is None:
        # No --from specified: default to git root
        git_root = find_git_worktree_root(None, mngr_ctx.concurrency_group)
        if git_root is not None:
            source_path = str(git_root)
        else:
            raise UserInputError(
                "Not inside a git repository. Either run from within a git repo, "
                "or specify --from to set the source explicitly."
            )
        _check_source_does_not_contain_state_dir(Path(source_path), mngr_ctx)
        online_host = get_local_host(mngr_ctx)
        return ResolvedHostLocationAddress(location=HostLocation(host=online_host, path=Path(source_path)))

    # Git URL: clone to a managed directory and treat as a local path
    if is_git_url(opts.source):
        online_host = get_local_host(mngr_ctx)
        clones_base = online_host.host_dir / "clones"
        positional_hint = (
            str(opts.positional_name.name) if opts.positional_name and opts.positional_name.name else None
        )
        name_hint_arg = str(opts.name.name) if opts.name and opts.name.name else None
        name_hint = pick_agent_name_hint(positional_hint, name_hint_arg, parse_project_name_from_url(opts.source))
        cloned_path = clone_git_url_to_managed_dir(opts.source, clones_base, name_hint, mngr_ctx.concurrency_group)
        register_generated_source_dir(online_host, cloned_path)
        return ResolvedHostLocationAddress(location=HostLocation(host=online_host, path=cloned_path))

    # Parse the --from string once
    parsed = parse_host_location_address(opts.source)

    # When --from is just a local path (no agent or host component),
    # resolve it locally without loading all providers. Loading all
    # providers is expensive and can fail if a provider's external service
    # (e.g. Docker daemon, Modal credentials) is unavailable.
    if parsed.agent is None and parsed.host is None:
        source_path = str(parsed.path) if parsed.path is not None else os.getcwd()
        _check_source_does_not_contain_state_dir(Path(source_path), mngr_ctx)
        online_host = get_local_host(mngr_ctx)
        return ResolvedHostLocationAddress(location=HostLocation(host=online_host, path=Path(source_path)))

    # Need full resolution across providers
    agents_by_host = agent_and_host_loader()
    return resolve_host_location_address(
        parsed,
        agents_by_host,
        mngr_ctx,
        is_start_desired=is_start_desired,
    )


def _resolve_target_host(
    target_host: DiscoveredHost | NewHostOptions | None,
    mngr_ctx: MngrContext,
    *,
    is_start_desired: bool,
) -> OnlineHostInterface | NewHostOptions:
    resolved_target_host: OnlineHostInterface | NewHostOptions
    if target_host is None:
        # No host specified, use the local provider's default host
        resolved_target_host = get_local_host(mngr_ctx)
    elif isinstance(target_host, DiscoveredHost):
        provider = get_provider_instance(target_host.provider_name, mngr_ctx)
        host = provider.get_host(target_host.host_id)
        resolved_target_host, _ = ensure_host_started(host, is_start_desired=is_start_desired, provider=provider)
    else:
        resolved_target_host = target_host
    return resolved_target_host


def _get_current_git_branch(source_location: HostLocation) -> str | None:
    """Return the current git branch at the source location, or None if unavailable.

    Runs via the host interface so it works for both local and remote sources.
    """
    result = source_location.host.execute_idempotent_command(
        "git rev-parse --abbrev-ref HEAD",
        cwd=source_location.path,
    )
    if not result.success:
        return None
    return result.stdout.strip() or None


def _is_git_repo(path: Path, cg: ConcurrencyGroup) -> bool:
    """Check if the given path is inside a git repository."""
    return find_git_worktree_root(path, cg) is not None


def _parse_published_ports(values: tuple[str, ...]) -> tuple[PublishedPortDeclaration, ...]:
    """Parse the --publish declarations; raises UserInputError for a malformed or duplicated one."""
    try:
        return parse_published_port_declarations(values)
    except InvalidPublishedPortError as e:
        raise UserInputError(f"Invalid --publish value: {e}") from e


def _refuse_published_ports_on_existing_remote_host(declarations: Sequence[PublishedPortDeclaration]) -> None:
    """Refuse --publish for an existing host other than the local one; raises UserInputError.

    Ports are published at create only (a provider cannot publish a port on a running host),
    so the one existing host that can honour a declaration is the local machine. Called before
    the create stops or starts anything, so a refused create leaves the host as it found it.
    """
    if declarations:
        raise UserInputError(
            "--publish only applies when creating a new host (or to the local host): ports cannot be "
            "published on an existing host after it was created."
        )


def _apply_published_ports_to_existing_host(
    host: OnlineHostInterface, declarations: Sequence[PublishedPortDeclaration]
) -> None:
    """Record identity endpoints for --publish on the local host, where the workload binds the port itself."""
    if not declarations:
        return
    if not host.is_local:
        _refuse_published_ports_on_existing_remote_host(declarations)
    endpoints = merge_published_endpoints(host.get_published_endpoints(), identity_published_endpoints(declarations))
    record_published_endpoints_on_host(host, endpoints)


@pure
def _split_cli_args(args: tuple[str, ...]) -> list[str]:
    """Shell-tokenize each CLI arg and flatten into a single list.

    Handles cases like -b "--cpu 16" where the shell passes "--cpu 16" as a
    single string that needs to be split into ["--cpu", "16"].
    """
    return [token for arg in args for token in shlex.split(arg)]


_TRANSFER_MODE_FROM_CLI: dict[str, TransferMode] = {
    "none": TransferMode.NONE,
    "rsync": TransferMode.RSYNC,
    "git-mirror": TransferMode.GIT_MIRROR,
    "git-worktree": TransferMode.GIT_WORKTREE,
}


@pure
def _is_source_target_same_host(
    source_location: HostLocation,
    target_host: DiscoveredHost | NewHostOptions | None,
) -> bool:
    """Decide whether the source and target resolve to the same physical host.

    A NewHostOptions target is never the same host (it does not yet exist).
    A None target means "local default host", which matches a local source.
    A DiscoveredHost target matches the source iff their host IDs are equal.
    """
    if isinstance(target_host, NewHostOptions):
        return False
    if target_host is None:
        return source_location.host.is_local
    return target_host.host_id == source_location.host.id


def _resolve_transfer_mode(
    opts: CreateCliOptions,
    target_host: DiscoveredHost | NewHostOptions | None,
    source_location: HostLocation,
    mngr_ctx: MngrContext,
    target_path: Path | None,
) -> TransferMode:
    """Resolve the transfer mode from CLI flags and context.

    Validates the combination of transfer mode, project type (git vs non-git),
    and source/target locality. ``git-worktree`` requires source and target to
    be the same host (the only constraint the worktree implementation actually
    has); the host need not be local.
    """
    is_git_repo = (
        _is_git_repo(source_location.path, mngr_ctx.concurrency_group) if source_location.host.is_local else True
    )
    is_same_host = _is_source_target_same_host(source_location, target_host)

    # Check if target path points to the same location as source
    is_same_path = False
    if target_path is not None and is_same_host:
        target_resolved = target_path.resolve()
        source_resolved = source_location.path.resolve()
        if target_resolved == source_resolved:
            is_same_path = True

    if opts.transfer is not None:
        # Explicit --transfer flag
        transfer_mode = _TRANSFER_MODE_FROM_CLI[opts.transfer.lower()]
    elif is_same_path:
        # Target path is the same as source path: must be none
        transfer_mode = TransferMode.NONE
    elif is_git_repo and is_same_host:
        transfer_mode = TransferMode.GIT_WORKTREE
    elif is_git_repo:
        transfer_mode = TransferMode.GIT_MIRROR
    else:
        # Non-git project: use rsync (generates a target directory if needed)
        transfer_mode = TransferMode.RSYNC

    # Validate the transfer mode against the context
    if is_same_path and transfer_mode != TransferMode.NONE:
        raise UserInputError(
            f"--transfer={opts.transfer} is not compatible with a target path pointing to the source directory. "
            f"Use --transfer=none or omit the target path."
        )

    if is_git_repo and transfer_mode == TransferMode.RSYNC:
        raise UserInputError(
            "--transfer=rsync is not supported for git repositories. "
            "Use --transfer=git-mirror, --transfer=git-worktree, or --transfer=none."
        )

    if not is_git_repo and transfer_mode in (TransferMode.GIT_MIRROR, TransferMode.GIT_WORKTREE):
        raise UserInputError(
            f"--transfer={opts.transfer} requires a git repository, but the source is not a git repo. "
            f"Use --transfer=rsync or --transfer=none."
        )

    if not is_same_host and transfer_mode == TransferMode.GIT_WORKTREE:
        raise UserInputError(
            "--transfer=git-worktree requires the source and target to be on the same host. "
            "Use --transfer=git-mirror for cross-host transfers."
        )

    if transfer_mode == TransferMode.NONE and target_path is not None and not is_same_path:
        raise UserInputError(
            "--transfer=none is incompatible with a target path pointing to a different directory. "
            "Use a different --transfer mode, or omit the target path."
        )

    return transfer_mode


def _parse_agent_opts(
    opts: CreateCliOptions,
    address: NewAgentLocation,
    target_host: DiscoveredHost | NewHostOptions | None,
    initial_message: str | None,
    source_location: HostLocation,
    mngr_ctx: MngrContext,
    resolved_agent_type: str,
    source_agent_state_location: HostLocation | None = None,
    target_path: Path | None = None,
) -> tuple[CreateAgentOptions, bool]:
    # Get agent name from address (which incorporates both positional and --name),
    # otherwise auto-generate.
    parsed_agent_name = _resolve_or_generate_agent_name(address, opts)

    # Determine transfer mode
    transfer_mode = _resolve_transfer_mode(opts, target_host, source_location, mngr_ctx, target_path)

    # Parse --branch flag: [BASE_BRANCH][:NEW_BRANCH]
    base_branch, new_branch_name, has_explicit_base = _parse_branch_flag(opts.branch, parsed_agent_name)

    # Worktree mode supports both:
    #   --branch foo       -> check out existing branch 'foo' in the worktree
    #   --branch foo:bar   -> create new branch 'bar' from 'foo' in the worktree

    # if the user didn't specify whether to include unclean, then infer from ensure_clean
    if opts.include_unclean is None:
        is_include_unclean = False if opts.ensure_clean else True
    else:
        is_include_unclean = opts.include_unclean

    # Build git options (None if transfer_mode is NONE or RSYNC -- no git involved)
    git: AgentGitOptions | None
    if transfer_mode in (TransferMode.NONE, TransferMode.RSYNC):
        git = None
    else:
        git = AgentGitOptions(
            base_branch=base_branch or _get_current_git_branch(source_location),
            new_branch_name=new_branch_name,
            is_include_unclean=is_include_unclean,
            is_include_gitignored=opts.include_gitignored,
        )

    # parse source data options
    data_options = AgentDataOptions(
        is_rsync_enabled=bool(
            opts.rsync or opts.rsync_args or transfer_mode in (TransferMode.NONE, TransferMode.RSYNC)
        ),
        rsync_args=opts.rsync_args or "",
    )

    # Parse environment options
    env_vars = resolve_env_vars(opts.pass_env, opts.env)
    env_files = tuple(Path(f) for f in opts.env_file)

    environment = AgentEnvironmentOptions(
        env_vars=env_vars,
        env_files=env_files,
    )

    # Parse agent lifecycle options
    lifecycle = AgentLifecycleOptions(
        is_start_on_boot=opts.start_on_boot,
    )

    # Parse label options
    label_options = resolve_labels(opts.label)

    # Parse provisioning options using the shared field map.
    # getattr with default () because not all map entries have CLI flags
    # (e.g. create_directory is agent-type-only).
    prov_kwargs: dict[str, tuple[Any, ...]] = {}
    for config_field, target_field, parser in PROVISIONING_FIELD_MAP:
        raw_values: tuple[str, ...] = getattr(opts, config_field, ())
        if raw_values:
            prov_kwargs[target_field] = tuple(parser(s) for s in raw_values)
    provisioning = AgentProvisioningOptions(**prov_kwargs)

    # target_path comes from :PATH in the address or --target-path (merged upstream)

    # Agent type is resolved in the create() entry point and passed in.
    resolved_agent_args = opts.agent_args

    # Parse worktree base folder
    parsed_worktree_base_folder = Path(opts.worktree_base_folder).expanduser() if opts.worktree_base_folder else None

    tmux_options = AgentTmuxOptions(
        width=TmuxWidth(opts.tmux_width) if opts.tmux_width is not None else None,
        height=TmuxHeight(opts.tmux_height) if opts.tmux_height is not None else None,
        window_size=TmuxWindowSize(opts.tmux_window_size.upper()) if opts.tmux_window_size is not None else None,
    )

    agent_opts = CreateAgentOptions(
        agent_id=AgentId(opts.id) if opts.id else None,
        agent_type=AgentTypeName(resolved_agent_type),
        name=parsed_agent_name,
        additional_commands=tuple(NamedCommand.from_string(c) for c in opts.extra_window),
        agent_args=resolved_agent_args,
        target_path=target_path,
        worktree_base_folder=parsed_worktree_base_folder,
        transfer_mode=transfer_mode,
        initial_message=initial_message,
        data_options=data_options,
        git=git,
        environment=environment,
        lifecycle=lifecycle,
        label_options=label_options,
        provisioning=provisioning,
        tmux=tmux_options,
        adopt_session=opts.adopt_session,
        source_agent_state_location=source_agent_state_location,
    )
    return agent_opts, has_explicit_base


def _parse_host_lifecycle_options(opts: CreateCliOptions) -> HostLifecycleOptions:
    """Parse host lifecycle options from CLI args.

    These options control when a host is considered idle and should be shut down.
    They are separate from agent lifecycle options (like is_start_on_boot).
    """
    parsed_idle_mode = IdleMode(opts.idle_mode.upper()) if opts.idle_mode else None
    parsed_activity_sources = (
        tuple(ActivitySource(s.strip().upper()) for s in opts.activity_sources.split(","))
        if opts.activity_sources
        else None
    )
    parsed_idle_timeout = int(parse_duration_to_seconds(opts.idle_timeout)) if opts.idle_timeout is not None else None
    return HostLifecycleOptions(
        idle_timeout_seconds=parsed_idle_timeout,
        idle_mode=parsed_idle_mode,
        activity_sources=parsed_activity_sources,
    )


def _parse_target_host(
    opts: CreateCliOptions,
    address: NewAgentLocation,
    agent_and_host_loader: Callable[[], dict[DiscoveredHost, list[DiscoveredAgent]]],
    lifecycle: HostLifecycleOptions,
) -> DiscoveredHost | NewHostOptions | None:
    if address.host_name is None and address.provider_name is None:
        # No host specified in address, use local host
        return None

    is_new_host = _is_creating_new_host(address, opts.new_host)

    if is_new_host:
        # Creating a new host - provider is required
        if address.provider_name is None:
            raise UserInputError(
                "--new-host requires a provider in the agent address. "
                "Use NAME@HOST.PROVIDER --new-host or NAME@.PROVIDER."
            )

        # The local provider has a single fixed host; skip the new-host path
        # and use the existing localhost instead.
        if address.provider_name.lower() == LOCAL_PROVIDER_NAME:
            return None

        # New hosts must be named with a (fresh) HostName, not an existing HostId.
        new_host_name: HostName | None
        if address.host_name is None:
            new_host_name = None
        elif isinstance(address.host_name, HostId):
            raise UserInputError(
                f"--new-host cannot be combined with a host ID ('{address.host_name}'); "
                "specify a fresh host name instead."
            )
        else:
            new_host_name = address.host_name

        # Parse host-level labels
        host_labels_dict: dict[str, str] = {}
        for label_string in opts.host_label:
            if "=" not in label_string:
                raise UserInputError(f"Host label must be in KEY=VALUE format, got: {label_string}")
            key, value = label_string.split("=", 1)
            host_labels_dict[key.strip()] = value.strip()

        # Parse host environment
        host_env_vars = resolve_env_vars(opts.pass_host_env, opts.host_env)
        host_env_files = tuple(Path(f) for f in opts.host_env_file)

        combined_build_args = _split_cli_args(opts.build_arg)
        combined_start_args = _split_cli_args(opts.start_arg)
        published_ports = _parse_published_ports(opts.publish)

        # Parse build options
        build_options = NewHostBuildOptions(
            snapshot=SnapshotName(opts.snapshot) if opts.snapshot else None,
            build_args=tuple(combined_build_args),
            start_args=tuple(combined_start_args),
        )

        # Parse host provisioning options using the shared field map (parallels
        # AgentProvisioningOptions; lets template-stacking + CLI use one
        # definition).
        host_prov_kwargs: dict[str, tuple[Any, ...]] = {}
        for config_field, target_field, parser in HOST_PROVISIONING_FIELD_MAP:
            raw_values: tuple[str, ...] = getattr(opts, config_field, ())
            if raw_values:
                host_prov_kwargs[target_field] = tuple(parser(s) for s in raw_values)
        host_provisioning = HostProvisioningOptions(**host_prov_kwargs)

        parsed_host_name_style = HostNameStyle(opts.host_name_style.upper())
        return NewHostOptions(
            provider=address.provider_name,
            name=new_host_name,
            name_style=parsed_host_name_style,
            tags=host_labels_dict,
            build=build_options,
            environment=HostEnvironmentOptions(
                env_vars=host_env_vars,
                env_files=host_env_files,
            ),
            lifecycle=lifecycle,
            provisioning=host_provisioning,
            published_ports=published_ports,
        )

    # Targeting an existing host. ``host_name is None`` here would imply only
    # ``provider_name`` was set, which ``_is_new_host_implied`` catches above.
    if address.host_name is None:
        raise UserInputError("Cannot target an existing host without a host name.")

    agents_by_host = agent_and_host_loader()
    all_hosts = list(agents_by_host.keys())

    host_ref = _find_existing_host(address.host_name, address.provider_name, all_hosts)
    if host_ref is None:
        raise UserInputError(f"Could not find host: {address.host_name}")

    return host_ref


def _find_existing_host(
    host: HostName | HostId,
    provider_name: ProviderInstanceName | None,
    all_hosts: list[DiscoveredHost],
) -> DiscoveredHost | None:
    """Look up an existing host by name or ID, using provider for disambiguation."""
    if isinstance(host, HostId):
        return get_host_from_list_by_id(host, all_hosts)

    host_name = host

    matching = [h for h in all_hosts if h.host_name == host_name]

    # Use provider for disambiguation when there are multiple matches
    if len(matching) > 1 and provider_name is not None:
        filtered = [h for h in matching if h.provider_name == provider_name]
        if filtered:
            matching = filtered

    match len(matching):
        case 0:
            return None
        case 1:
            return matching[0]
        case _:
            host_list = ", ".join(f"{h.host_name} ({h.provider_name})" for h in matching)
            raise UserInputError(
                f"Multiple hosts found with name '{host_name}': {host_list}. "
                "Add .PROVIDER to the address for disambiguation (e.g., NAME@HOST.PROVIDER)."
            )


@pure
def _parse_branch_flag(branch: str, agent_name: AgentName) -> tuple[str | None, str | None, bool]:
    """Parse a --branch flag value in [BASE_BRANCH][:NEW_BRANCH] format.

    Returns (base_branch, new_branch_name, has_explicit_base) where:
    - base_branch is None if not specified (meaning "current branch")
    - new_branch_name is None if no colon is present (meaning "no new branch")
    - new_branch_name has any * replaced with the agent name
    - has_explicit_base is True if a non-empty base branch was specified
    """
    if ":" not in branch:
        # No colon: just a base branch, no new branch
        return (branch or None, None, bool(branch))

    base, new = branch.split(":", 1)
    if not new:
        new = _DEFAULT_NEW_BRANCH_PATTERN
    if new.count("*") > 1:
        raise UserInputError("--branch: at most one '*' is allowed in the new branch name")

    resolved_new = new.replace("*", str(agent_name))
    return (base or None, resolved_new, bool(base))


def _apply_host_labels(host: OnlineHostInterface, label_strings: tuple[str, ...]) -> None:
    """Parse KEY=VALUE host label strings and apply them to an existing host.

    Raises UserInputError for any entry without ``=``. Mirrors the new-host
    validation in ``_parse_target_host``; on the existing-host and local-host
    branches this helper is the only place that validates --host-label.
    """
    labels_to_add: dict[str, str] = {}
    for label_string in label_strings:
        if "=" not in label_string:
            raise UserInputError(f"Host label must be in KEY=VALUE format, got: {label_string}")
        key, value = label_string.split("=", 1)
        labels_to_add[key.strip()] = value.strip()
    if labels_to_add:
        host.add_tags(labels_to_add)


def _ensure_clean_work_dir(location: HostLocation) -> None:
    """Verify the source work_dir has no uncommitted changes."""
    result = location.host.execute_idempotent_command("git status --porcelain", cwd=location.path)
    if not result.success:
        # Not a git repo or git command failed, skip the check
        logger.debug("Failed to check git status: {}", result.stderr)
        return

    if result.stdout.strip():
        raise UserInputError(
            f"Working tree at {location.path} has uncommitted changes. "
            "Use --no-ensure-clean to proceed anyway, or commit/stash your changes first."
        )


def _assemble_result(
    agent_id: AgentId,
    host_id: HostId,
) -> tuple[AgentId, HostId]:
    """Assemble the result for output."""
    return (agent_id, host_id)


def _find_agent_in_host(host: OnlineHostInterface, agent_id: AgentId) -> AgentInterface:
    """Find an agent by ID in a host."""
    for agent in host.get_agents():
        if agent.id == agent_id:
            return agent

    raise AgentNotFoundError(str(agent_id))


def _build_create_result_data(result: CreateAgentResult) -> dict[str, Any]:
    """Build the machine-readable create result payload.

    Always includes ``agent_id`` / ``host_id`` / ``host_name``. For a remote
    host it adds the agent SSH connection (``ssh_user`` / ``ssh_host`` /
    ``ssh_port`` / ``ssh_key_path``); when the provider exposes a separate
    outer/management sshd (e.g. a slice's VM-root port reached via a
    box-forwarded port) it also adds ``outer_ssh_port``; ``published_endpoints``
    carries the host-side endpoints of the create's ``--publish`` declarations
    (empty when none). Pool-bake tooling consumes these to build a pool row --
    and to reach the host for any post-bake SSH steps -- without a second
    ``mngr list`` round-trip.
    """
    result_data: dict[str, Any] = {
        "agent_id": str(result.agent.id),
        "host_id": str(result.host.id),
        "host_name": str(result.host.get_name()),
    }
    ssh_connection = result.host.get_ssh_connection_info()
    if ssh_connection is not None:
        ssh_user, ssh_host, ssh_port, key_path = ssh_connection
        result_data["ssh_user"] = ssh_user
        result_data["ssh_host"] = ssh_host
        result_data["ssh_port"] = ssh_port
        result_data["ssh_key_path"] = str(key_path)
    outer_ssh_port = result.host.get_outer_ssh_port()
    if outer_ssh_port is not None:
        result_data["outer_ssh_port"] = outer_ssh_port
    # Baked sshd host public keys (when the provider generates them at bake time),
    # so pool-bake tooling can persist them for strict host-key pinning instead of
    # scanning the host later.
    outer_host_public_key, container_host_public_key = result.host.get_ssh_host_public_keys()
    if outer_host_public_key is not None:
        result_data["outer_host_public_key"] = outer_host_public_key
    if container_host_public_key is not None:
        result_data["container_host_public_key"] = container_host_public_key
    # The host-side endpoints of the create's --publish declarations
    # (specs/published-ports), so the pool bake can record them on the row.
    result_data["published_endpoints"] = [
        endpoint.model_dump(mode="json") for endpoint in result.host.get_published_endpoints()
    ]
    return result_data


def _output_result(result: CreateAgentResult, opts: OutputOptions) -> None:
    """Output the create result according to output options."""
    if opts.is_quiet:
        return

    result_data = _build_create_result_data(result)
    match opts.output_format:
        case OutputFormat.JSON:
            write_json_line(result_data)
        case OutputFormat.JSONL:
            emit_event("created", result_data, OutputFormat.JSONL)
        case OutputFormat.HUMAN:
            write_human_line("Done.")
        case _ as unreachable:
            assert_never(unreachable)


# Register help metadata for git-style help formatting
_CREATE_HELP_METADATA = CommandHelpMetadata(
    key="create",
    one_line_description="Create and run an agent",
    synopsis="""mngr [create|c] [<ADDRESS>] [<AGENT_TYPE>] [-t <TEMPLATE>] [--new-host] [-w WINDOW_NAME=COMMAND]
    [--label KEY=VALUE] [--host-label KEY=VALUE] [--project <PROJECT>] [--from <SOURCE>] [--adopt <SESSION>] [--transfer <MODE>]
    [--[no-]rsync] [--rsync-args <ARGS>] [--branch [BASE][:NEW]] [--[no-]ensure-clean]
    [--snapshot <ID>] [-b <BUILD_ARG>] [-s <START_ARG>] [--publish <PORT[/PROTOCOL]>] [--post-host-create-command <COMMAND>] [--post-host-create-outer-command <COMMAND>]
    [--env <KEY=VALUE>] [--env-file <FILE>] [--pass-env <KEY>] [--extra-provision-command <COMMAND>] [--upload-file <LOCAL:REMOTE[:MODE]>]
    [--idle-timeout <SECONDS>] [--idle-mode <MODE>] [--start-on-boot|--no-start-on-boot] [--reuse|--no-reuse]
    [--message <TEXT>] [--message-file <FILE>] [--edit-message]
    [--[no-]connect] [--[no-]auto-start] [-y|--yes] [--] [<AGENT_ARGS>...]""",
    aliases=("c",),
    arguments_description="""- `ADDRESS`: Agent address in `[NAME][@[HOST][.PROVIDER]][:PATH]` format (all parts optional):
  - `NAME` -- agent name only, creates on local host (default)
  - `NAME@HOST` -- agent on existing host
  - `NAME@HOST.PROVIDER` -- agent on existing host (with provider for disambiguation)
  - `NAME@.PROVIDER` -- agent on a new host (auto-generated host name); implies `--new-host`
  - `NAME@HOST.PROVIDER --new-host` -- agent on a new host with the given name
  - `NAME:PATH` -- agent with a target path for the working directory
  - `:PATH` -- auto-named agent with a target path (equivalent to omitting the name)
- `AGENT_TYPE`: Which type of agent to run. Can also be specified via `--type`.
- `AGENT_ARGS`: Additional arguments passed to the agent""",
    description="""This command sets up an agent's working directory, optionally provisions a
new host (or uses an existing one), runs the specified agent process, and
connects to it by default.

By default, agents run locally in a new git worktree (for git repositories)
or an rsync copy (for non-git projects). Specify a host in the agent address
(e.g. NAME@HOST.PROVIDER) to target a remote host, or use NAME@.PROVIDER
to create a new one.

Arguments after -- are passed directly to the agent command. To run an
arbitrary shell command, use the built-in 'command' agent type:
`mngr create my-task --type command -- sleep 3600`.

Headless agent types (those implementing StreamingHeadlessAgentMixin,
like headless_command and headless_claude) require the --foreground flag.
The agent streams its output to stdout and is destroyed when done instead
of being connected to.

When the source and the agent are on the same host (local or a single remote
provider host), mngr creates a git worktree that shares objects with the source
repository. When they are on different hosts, the repo is transferred by
pushing all local branches and tags via git. Use --transfer to override the default.

With --format jsonl, the create streams its progress on stdout ahead of the final
`created` event, one `{"event": "progress", ...}` line per report: a `plan` naming
the phases the create will run (`preparing`, `creating_host`, `setting_up_host`,
`transferring_project`, `provisioning`, `starting_agent`; phases that do not apply
are left out), then `started`, `advanced` (with `completed` and `total` for a step
that counts its inner units, such as Dockerfile stages), `completed` (with
`elapsed_seconds`) and `skipped` (a step whose work was already done, such as a
cached Dockerfile stage: behind the create like a completed step, but not a
measurement of it) per step. Providers report finer steps under the phase that
contains them, with ids namespaced by backend (`docker.build`, `vps.wait_active`,
`lima.start_vm`, `modal.build`, `imbue_cloud.lease`), and an image build reports
each Dockerfile stage as a step under it, named by its instruction
(`docker.build.run_bash_system_3f9a1c`: the same instruction keeps its id when
stages are added around it) plus `docker.build.export` for the image export; every
`started` carries a human `label`, so a caller can caption a step it has never
seen. Step ids are stable across releases; a failed step is never reported
completed, the `error` event follows instead.""",
    examples=(
        ("Create an agent locally in a new git worktree (default)", "mngr create my-agent"),
        ("Create an agent in a new Docker container", "mngr create my-agent@.docker"),
        ("Create an agent in a new Modal sandbox", "mngr create my-agent@.modal"),
        ("Create using a named template", "mngr create my-agent --template modal"),
        ("Stack multiple templates", "mngr create my-agent -t modal -t codex"),
        ("Create a codex agent instead of the default", "mngr create my-agent codex"),
        ("Pass arguments to the agent", "mngr create my-agent -- --model opus"),
        ("Create on an existing host", "mngr create my-agent@my-dev-box"),
        ("Create on existing host with provider", "mngr create my-agent@my-dev-box.modal"),
        ("Create a new named host", "mngr create my-agent@my-host.modal --new-host"),
        ("Clone from an existing agent", "mngr create new-agent --source other-agent"),
        ("Run directly in-place (no transfer)", "mngr create my-agent --transfer=none"),
        ("Create without connecting", "mngr create my-agent --no-connect"),
        ("Add extra tmux windows", 'mngr create my-agent -w server="npm run dev"'),
        ("Reuse existing agent or create if not found", "mngr create my-agent --reuse"),
        ("Run a headless agent", "mngr create --type headless_command --foreground -t my-command-template"),
    ),
    see_also=(
        ("connect", "Connect to an existing agent"),
        ("list", "List existing agents"),
        ("destroy", "Destroy agents"),
        ("limit", "Configure agent resource limits"),
    ),
    group_intros=(
        (
            "Connection Options",
            "See [connect options](./connect.md) for full details (only applies if `--connect` is specified).",
        ),
        (
            "Host Options",
            "By default, `mngr create` uses the local host. Use the agent address to specify a different host.",
        ),
    ),
)

_CREATE_HELP_METADATA.register()

# Add pager-enabled help option to the create command
add_pager_help_option(create)
