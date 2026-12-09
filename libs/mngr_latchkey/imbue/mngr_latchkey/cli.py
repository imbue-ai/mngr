"""Click entry points for ``mngr latchkey``.

Three subcommands wire the standalone-CLI workflow:

* ``create-agent-env`` -- Wraps
  :func:`prepare_agent_latchkey` and emits the resulting env vars +
  opaque permissions handle path as a single JSON object on stdout.
* ``link-permissions`` -- one-shot. Wraps
  :func:`finalize_host_permissions` to swing the opaque handle's
  symlink to the canonical host-keyed permissions path.
* ``forward`` -- long-running. Drives ``mngr observe`` and wires every
  discovered agent into :class:`LatchkeyDiscoveryHandler` /
  :class:`LatchkeyDestructionHandler`. Stops the shared gateway on
  shutdown (coupled-lifetime semantics, per the spec).

All three resolve their per-invocation settings (the latchkey root
directory and the path to the upstream ``latchkey`` binary) via the
same documented precedence chain: CLI flag > env var > ``[plugins.latchkey]``
in ``settings.toml`` > built-in default. Any :class:`LatchkeyError` /
:class:`LatchkeyStoreError` raised by the underlying library is
surfaced as a non-zero exit (no ``--allow-degraded`` mode).
"""

import os
import signal
import socket
import threading
from collections.abc import Callable
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from typing import Final

import click
from loguru import logger
from pydantic import ConfigDict
from pydantic import Field

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.pure import pure
from imbue.imbue_common.sentry.core import flush_sentry_on_shutdown
from imbue.mngr.api.discovery_events import resolve_hosts_for_identifiers
from imbue.mngr.api.providers import get_provider_instance
from imbue.mngr.cli.common_opts import add_common_options
from imbue.mngr.cli.common_opts import setup_command_context
from imbue.mngr.cli.help_formatter import CommandHelpMetadata
from imbue.mngr.cli.help_formatter import add_pager_help_option
from imbue.mngr.cli.output_helpers import write_human_line
from imbue.mngr.cli.output_helpers import write_json_line
from imbue.mngr.config.data_types import CommonCliOptions
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.errors import MngrError
from imbue.mngr.interfaces.host import OuterHostInterface
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import PluginName
from imbue.mngr.providers.deploy_utils import detect_mngr_install_mode
from imbue.mngr.providers.local.instance import get_or_create_local_host_id
from imbue.mngr.utils.parent_process import start_pid_death_watcher
from imbue.mngr.utils.pyinfra_install import take_pyinfra_install_snapshot
from imbue.mngr.utils.thread_cleanup import start_mngr_thread
from imbue.mngr_forward.ssh_tunnel import SSHTunnelManager
from imbue.mngr_latchkey.agent_setup import LatchkeyGatewayLocation
from imbue.mngr_latchkey.agent_setup import finalize_host_permissions
from imbue.mngr_latchkey.agent_setup import prepare_agent_latchkey
from imbue.mngr_latchkey.agent_setup import register_agent_for_host
from imbue.mngr_latchkey.config import LatchkeyPluginConfig
from imbue.mngr_latchkey.core import AGENT_SIDE_SIGNED_LISTENER_PORT
from imbue.mngr_latchkey.core import LATCHKEY_BINARY
from imbue.mngr_latchkey.core import Latchkey
from imbue.mngr_latchkey.core import LatchkeyError
from imbue.mngr_latchkey.devices import DesktopDeviceId
from imbue.mngr_latchkey.devices import DesktopDeviceIdentity
from imbue.mngr_latchkey.discovery import LatchkeyDestructionHandler
from imbue.mngr_latchkey.discovery import LatchkeyDiscoveryHandler
from imbue.mngr_latchkey.discovery_stream import DiscoveryStreamConsumer
from imbue.mngr_latchkey.doorway_source import DEFAULT_DOORWAY_SOURCE
from imbue.mngr_latchkey.doorway_source import DOORWAY_CHANNEL_WORDS
from imbue.mngr_latchkey.doorway_source import DOORWAY_REPOSITORY_WORDS
from imbue.mngr_latchkey.doorway_source import DoorwaySource
from imbue.mngr_latchkey.doorway_source import doorway_channel_of_word
from imbue.mngr_latchkey.doorway_source import doorway_channel_word
from imbue.mngr_latchkey.doorway_source import doorway_repository_of_word
from imbue.mngr_latchkey.doorway_source import doorway_repository_word
from imbue.mngr_latchkey.gateway_preparation import install_service_plugins_before_gateway_start
from imbue.mngr_latchkey.gateway_preparation import migrate_hosts_without_a_machine
from imbue.mngr_latchkey.migrations.interface import PermissionsMigrationContext
from imbue.mngr_latchkey.migrations.interface import PermissionsMigrationError
from imbue.mngr_latchkey.remote._machine import COMMAND_TRANSPORT_FAILURES
from imbue.mngr_latchkey.remote._machine import DOORWAY_MACHINE_GENERATION
from imbue.mngr_latchkey.remote._machine import MACHINE_GENERATION
from imbue.mngr_latchkey.remote.credentials import MachineCredentials
from imbue.mngr_latchkey.remote.credentials import has_machine_of_its_own
from imbue.mngr_latchkey.remote.credentials import is_host_policy_this_computers_own
from imbue.mngr_latchkey.remote.credentials import is_machine_recorded_as_newer
from imbue.mngr_latchkey.remote.credentials import read_host_permissions
from imbue.mngr_latchkey.remote.doorway_package import DoorwayMachinePackage
from imbue.mngr_latchkey.remote.doorway_package import describe_local_packages
from imbue.mngr_latchkey.remote.doorway_package import doorway_package_for_source
from imbue.mngr_latchkey.remote.doorway_package import load_doorway_machine_package
from imbue.mngr_latchkey.remote.errors import RemoteGatewayError
from imbue.mngr_latchkey.remote.provisioning import DEFAULT_REMOTE_PACKAGE_LAYOUT
from imbue.mngr_latchkey.remote.provisioning import set_machine_generation
from imbue.mngr_latchkey.sentry import setup_forward_sentry
from imbue.mngr_latchkey.store import LatchkeyStoreError
from imbue.mngr_latchkey.store import acquire_forward_lock
from imbue.mngr_latchkey.store import load_forward_owner
from imbue.mngr_latchkey.store import probe_forward_lock
from imbue.mngr_latchkey.store import update_forward_owner_gateway_port

# Env-var overrides for the two resolved settings; documented in the
# CLI help and in the spec.
ENV_LATCHKEY_DIRECTORY: Final[str] = "MNGR_LATCHKEY_DIRECTORY"
ENV_LATCHKEY_BINARY: Final[str] = "MNGR_LATCHKEY_BINARY"
# Env-var override for the id ``mngr latchkey forward`` announces itself to
# remote hosts' machines under; an embedder passes its own device id.
ENV_DEVICE_ID: Final[str] = "MNGR_LATCHKEY_DEVICE_ID"

# Built-in fallback for the latchkey root directory when no override is
# supplied via CLI flag, env var, or ``settings.toml``.
_DEFAULT_LATCHKEY_DIRECTORY: Final[Path] = Path("~/.mngr/latchkey")

# Rotated-log size cap (in MB) for the forward supervisor's dedicated
# ``events.jsonl`` (pointed at via ``--log-file``). Smaller than the general
# mngr default so this long-running daemon's log stays bounded, matching the
# 10MB cap the minds desktop client uses for its own rotated logs.
_FORWARD_LOG_MAX_SIZE_MB: Final[int] = 10

# How often the supervisor's gateway health check polls the shared
# ``latchkey gateway`` subprocess's liveness. A dead gateway takes all agent
# traffic down, so we detect it quickly; the poll itself is cheap (a
# non-blocking ``poll()`` on the tracked subprocess, no network I/O).
_GATEWAY_HEALTH_CHECK_INTERVAL_SECONDS: Final[float] = 10.0

# Plugin-config registry key. Must match the name passed to
# ``register_plugin_config`` in :mod:`imbue.mngr_latchkey.plugin`.
_LATCHKEY_PLUGIN_NAME: Final[str] = "latchkey"


class _LatchkeyCommonCliOptions(CommonCliOptions):
    """Shared command options for every ``mngr latchkey`` subcommand."""

    latchkey_directory: str | None = None
    latchkey_binary: str | None = None


class _CreateAgentEnvCliOptions(_LatchkeyCommonCliOptions):
    """Backing options object for ``mngr latchkey create-agent-env``."""

    gateway_location: LatchkeyGatewayLocation = LatchkeyGatewayLocation.DESKTOP


class _AdminJwtCliOptions(_LatchkeyCommonCliOptions):
    """Backing options object for ``mngr latchkey admin-jwt``."""


class _GatewayInfoCliOptions(_LatchkeyCommonCliOptions):
    """Backing options object for ``mngr latchkey gateway-info``."""


class _LinkPermissionsCliOptions(_LatchkeyCommonCliOptions):
    """Backing options object for ``mngr latchkey link-permissions``."""

    host_id: str
    opaque_path: str


class _RegisterAgentCliOptions(_LatchkeyCommonCliOptions):
    """Backing options object for ``mngr latchkey register-agent``."""

    host_id: str
    agent_id: str


class _SetMachineGenerationCliOptions(_LatchkeyCommonCliOptions):
    """Backing options object for ``mngr latchkey set-machine-generation``."""

    host_id: str
    agent_id: str
    generation: int
    doorway_package_directory: str | None = None
    doorway_repository: str = doorway_repository_word(DEFAULT_DOORWAY_SOURCE.repository)
    doorway_channel: str = doorway_channel_word(DEFAULT_DOORWAY_SOURCE.channel)


class _ForwardCliOptions(_LatchkeyCommonCliOptions):
    """Backing options object for ``mngr latchkey forward``."""

    mngr_binary: str = "mngr"
    device_id: str | None = None
    parent_pid: int | None = None
    gateway_port: int | None = None
    signed_listener_port: int | None = None
    doorway_package_directory: str | None = None
    doorway_repository: str = doorway_repository_word(DEFAULT_DOORWAY_SOURCE.repository)
    doorway_channel: str = doorway_channel_word(DEFAULT_DOORWAY_SOURCE.channel)


def _doorway_source_options(command: Callable[..., Any]) -> Callable[..., Any]:
    """Attach ``--doorway-repository`` and ``--doorway-channel``: where a machine takes the doorway from."""
    with_channel = click.option(
        "--doorway-channel",
        "doorway_channel",
        type=click.Choice(DOORWAY_CHANNEL_WORDS),
        default=doorway_channel_word(DEFAULT_DOORWAY_SOURCE.channel),
        show_default=True,
        help=(
            "The release channel a machine that runs the doorway is set to follow in that repository: the suite "
            "its apt source names, which it installs from, and follows until its workspace's update names "
            "another. A machine that already holds an apt source for the doorway keeps it, and one whose "
            "repository apt cannot read is given none."
        ),
    )(command)
    return click.option(
        "--doorway-repository",
        "doorway_repository",
        type=click.Choice(DOORWAY_REPOSITORY_WORDS),
        default=doorway_repository_word(DEFAULT_DOORWAY_SOURCE.repository),
        show_default=True,
        help=(
            "The apt repository a machine that runs the doorway is set to follow, and takes the doorway from "
            "when it is given no package: Imbue's releases, or its development builds. A package that "
            "--doorway-package-directory holds is given to a machine only with 'dev'; with 'release' it is left "
            "alone, with a warning."
        ),
    )(with_channel)


@pure
def _doorway_source_of_options(doorway_repository: str, doorway_channel: str) -> DoorwaySource:
    """What ``--doorway-repository`` and ``--doorway-channel`` came to."""
    return DoorwaySource(
        repository=doorway_repository_of_word(doorway_repository), channel=doorway_channel_of_word(doorway_channel)
    )


def _add_common_latchkey_options(command: click.Command) -> click.Command:
    """Attach the two shared ``--latchkey-*`` flags to a subcommand.

    Centralized so the precedence chain (CLI > env > settings > default)
    has exactly one definition site. Both flags accept ``None`` and we
    do the env-var / settings.toml fallback in :func:`_resolve_latchkey_settings`.
    """
    command = click.option(
        "--latchkey-binary",
        "latchkey_binary",
        default=None,
        help=(
            "Path to the upstream ``latchkey`` CLI. "
            f"Falls back to ${ENV_LATCHKEY_BINARY}, then ``[plugins.latchkey].latchkey_binary`` "
            f"in settings.toml, then {LATCHKEY_BINARY!r} on PATH."
        ),
    )(command)
    command = click.option(
        "--latchkey-directory",
        "latchkey_directory",
        default=None,
        type=click.Path(),
        help=(
            "Root directory for ``LATCHKEY_DIRECTORY`` and the plugin's ``mngr_latchkey/`` "
            f"metadata subtree. Falls back to ${ENV_LATCHKEY_DIRECTORY}, then "
            f"``[plugins.latchkey].directory`` in settings.toml, then {str(_DEFAULT_LATCHKEY_DIRECTORY)!r}."
        ),
    )(command)
    return command


def _resolve_latchkey_settings(
    mngr_ctx: MngrContext,
    cli_directory: str | None,
    cli_binary: str | None,
) -> tuple[Path, str]:
    """Resolve the (directory, binary) pair using the documented precedence chain.

    Order, highest to lowest: CLI flag > env var > ``[plugins.latchkey]``
    in ``settings.toml`` > built-in default. The plugin config is read
    off ``mngr_ctx.config.plugins[PluginName("latchkey")]`` and is
    expected to be a :class:`LatchkeyPluginConfig` (the registry
    parses it as one); when the user has no such section, the entry is
    either absent or a base :class:`PluginConfig`, both of which we
    treat as "no settings.toml value".
    """
    plugin_config = mngr_ctx.config.plugins.get(PluginName(_LATCHKEY_PLUGIN_NAME))
    settings_directory: Path | None = None
    settings_binary: str | None = None
    if isinstance(plugin_config, LatchkeyPluginConfig):
        settings_directory = plugin_config.directory
        settings_binary = plugin_config.latchkey_binary

    env_directory = os.environ.get(ENV_LATCHKEY_DIRECTORY)
    env_binary = os.environ.get(ENV_LATCHKEY_BINARY)

    if cli_directory is not None:
        resolved_directory = Path(cli_directory).expanduser()
    elif env_directory:
        resolved_directory = Path(env_directory).expanduser()
    elif settings_directory is not None:
        resolved_directory = settings_directory.expanduser()
    else:
        resolved_directory = _DEFAULT_LATCHKEY_DIRECTORY.expanduser()

    if cli_binary is not None:
        resolved_binary = cli_binary
    elif env_binary:
        resolved_binary = env_binary
    elif settings_binary is not None:
        resolved_binary = settings_binary
    else:
        resolved_binary = LATCHKEY_BINARY

    return resolved_directory, resolved_binary


def _build_initialized_latchkey(
    mngr_ctx: MngrContext,
    cli_directory: str | None,
    cli_binary: str | None,
    # The desktop the shared gateway reports itself as; only ``forward``, which
    # spawns that gateway, has one to give.
    device: DesktopDeviceIdentity | None = None,
    # The port of a gateway the caller of ``forward`` runs for this directory, in place of the one it would spawn.
    external_gateway_port: int | None = None,
) -> Latchkey:
    """Build a :class:`Latchkey`, run ``initialize()``, translate failures to ``ClickException``.

    The per-directory encryption key is loaded lazily by ``Latchkey``
    itself on every subprocess spawn (see :meth:`Latchkey._load_encryption_key`).
    ``initialize()`` triggers the first such load via ``latchkey --version``,
    so a missing-or-corrupt key file surfaces here as a
    :class:`LatchkeyError` and is translated to ``ClickException`` below.
    """
    directory, binary = _resolve_latchkey_settings(mngr_ctx, cli_directory, cli_binary)
    latchkey = Latchkey(
        latchkey_binary=binary,
        latchkey_directory=directory,
        device=device,
        external_gateway_port=external_gateway_port,
    )
    try:
        latchkey.initialize()
    except LatchkeyError as e:
        # Surface the underlying failure verbatim. ``ClickException``
        # turns this into a clean non-zero exit with the message on
        # stderr, matching the spec's hard-fail policy.
        raise click.ClickException(f"latchkey initialization failed: {e}") from e
    return latchkey


# Subcommand: create-agent-env


@click.command(name="create-agent-env")
@click.option(
    "--gateway-location",
    type=click.Choice([location.value for location in LatchkeyGatewayLocation], case_sensitive=False),
    default=LatchkeyGatewayLocation.DESKTOP.value,
    show_default=True,
    help="Location of the workspace's active gateway (desktop or VPS).",
)
@add_common_options
@click.pass_context
def _create_agent_env_command(ctx: click.Context, **kwargs: Any) -> None:
    """Emit the LATCHKEY_* env vars for a new agent as JSON on stdout."""
    del kwargs
    mngr_ctx, _output_opts, opts = setup_command_context(
        ctx=ctx,
        command_name="latchkey.create-agent-env",
        command_class=_CreateAgentEnvCliOptions,
        is_format_template_supported=False,
    )

    latchkey = _build_initialized_latchkey(mngr_ctx, opts.latchkey_directory, opts.latchkey_binary)

    try:
        setup = prepare_agent_latchkey(
            latchkey,
            is_tunneled=True,
            gateway_location=opts.gateway_location,
        )
    except (LatchkeyError, LatchkeyStoreError) as e:
        raise click.ClickException(f"prepare_agent_latchkey failed: {e}") from e

    # ``is_tunneled=True`` with a real Latchkey always produces a
    # non-None opaque path (the library only returns None in the
    # no-Latchkey degraded mode, which we don't reach here). Assert it
    # so the JSON output is always shaped the way the spec promises.
    if setup.opaque_permissions_path is None:
        raise click.ClickException(
            "prepare_agent_latchkey returned no opaque permissions path; this should be unreachable"
        )

    payload = {
        "env": dict(setup.env),
        "opaque_permissions_path": str(setup.opaque_permissions_path),
    }
    # ``write_json_line`` is the project's standard helper for emitting
    # a single JSON object on stdout (used by every ``mngr`` command
    # that supports ``--format=json`` final output).
    write_json_line(payload)


_add_common_latchkey_options(_create_agent_env_command)

CommandHelpMetadata(
    key="latchkey.create-agent-env",
    one_line_description="Emit LATCHKEY_* env vars (+ opaque permissions handle) for a new agent",
    synopsis="mngr latchkey create-agent-env [OPTIONS]",
    description="""Wraps :func:`imbue.mngr_latchkey.agent_setup.prepare_agent_latchkey`
in tunneled mode and emits its result as a single JSON object on stdout:

```
{
  "env": {
    "LATCHKEY_GATEWAY": "...",
    "LATCHKEY_GATEWAY_PASSWORD": "...",
    "LATCHKEY_GATEWAY_PERMISSIONS_OVERRIDE": "...",
    "LATCHKEY_DISABLE_COUNTING": "1"
  },
  "opaque_permissions_path": "..."
}
```

The example above is the desktop-gateway shape. With
``--gateway-location VPS``, the permissions-override entry is omitted and the
VPS gateway authorizes native workspace requests with its synchronized default
permissions file.

Pipe the ``env`` values into ``mngr create --host-env KEY=VALUE``
so every agent on the host inherits the same gateway wiring, then
call ``mngr latchkey link-permissions`` with the
``opaque_permissions_path`` and the canonical host id once
``mngr create`` returns it. The gateway URL is a constant: the
agent-side loopback URL (``http://127.0.0.1:1989``) for a desktop
gateway, which a running ``mngr latchkey forward`` is expected to
bridge to the desktop gateway, or the outer-host URL
(``http://host.docker.internal:1989``) for a VPS gateway, which the
agent's container reaches directly over its docker bridge. There is
no on-host (DEV) mode.""",
    examples=(
        (
            "Wire env vars into mngr create",
            'eval "$(mngr latchkey create-agent-env | jq -r \'.env | to_entries[] | "--host-env \\(.key)=\\(.value)"\')"',
        ),
    ),
).register()

add_pager_help_option(_create_agent_env_command)


# Subcommand: link-permissions


@click.command(name="link-permissions")
@click.option(
    "--host-id",
    "host_id",
    required=True,
    help="Canonical host ID returned by ``mngr create``.",
)
@click.option(
    "--opaque-path",
    "opaque_path",
    required=True,
    type=click.Path(),
    help="Opaque permissions handle emitted by ``mngr latchkey create-agent-env``.",
)
@add_common_options
@click.pass_context
def _link_permissions_command(ctx: click.Context, **kwargs: Any) -> None:
    """Replace the opaque permissions handle with a symlink to the canonical host path."""
    del kwargs
    mngr_ctx, _output_opts, opts = setup_command_context(
        ctx=ctx,
        command_name="latchkey.link-permissions",
        command_class=_LinkPermissionsCliOptions,
        is_format_template_supported=False,
    )

    latchkey = _build_initialized_latchkey(mngr_ctx, opts.latchkey_directory, opts.latchkey_binary)

    try:
        host_id = HostId(opts.host_id)
    except ValueError as e:
        raise click.UsageError(f"--host-id is not a valid host ID: {e}") from e

    opaque_path = Path(opts.opaque_path).expanduser()
    if not opaque_path.exists() and not opaque_path.is_symlink():
        raise click.UsageError(f"--opaque-path does not exist: {opaque_path}")

    try:
        finalize_host_permissions(latchkey, opaque_path, host_id)
    except LatchkeyStoreError as e:
        raise click.ClickException(f"finalize_host_permissions failed: {e}") from e

    logger.info("Linked opaque latchkey permissions handle {} to host {}", opaque_path, host_id)


_add_common_latchkey_options(_link_permissions_command)

CommandHelpMetadata(
    key="latchkey.link-permissions",
    one_line_description="Link an opaque permissions handle to a canonical host ID",
    synopsis="mngr latchkey link-permissions --host-id ID --opaque-path PATH [OPTIONS]",
    description="""Wraps :func:`imbue.mngr_latchkey.agent_setup.finalize_host_permissions`.
Idempotent: re-running for the same host preserves prior grants and
discards the freshly-created baseline.""",
    examples=(
        (
            "Finalize permissions for a freshly-created host",
            "mngr latchkey link-permissions --host-id $HOST_ID --opaque-path /path/from/create-agent-env.json",
        ),
    ),
).register()

add_pager_help_option(_link_permissions_command)


# Subcommand: register-agent


@click.command(name="register-agent")
@click.option(
    "--host-id",
    "host_id",
    required=True,
    help="Canonical host ID the agent runs on. Identifies which per-host permissions file to edit.",
)
@click.option(
    "--agent-id",
    "agent_id",
    required=True,
    help="Canonical agent ID to add to the host's allowed-agent enum.",
)
@add_common_options
@click.pass_context
def _register_agent_command(ctx: click.Context, **kwargs: Any) -> None:
    """Register ``agent_id`` for the host, granting access to ``/minds-api-proxy/api/v1/agents/<agent_id>/...``.

    Wraps :func:`imbue.mngr_latchkey.agent_setup.register_agent_for_host`.
    The default per-host permissions baseline rejects every Minds API
    proxy request with an empty allowed-agent enum; this command
    appends the supplied ``agent_id`` to the enum so the gateway will
    let that agent through to its own ``/api/v1/agents/<id>/...``
    subtree. Idempotent: re-running for an already-registered agent is a
    no-op.

    A host with a machine of its own (a remote host whose gateway was
    provisioned from this computer) owns its policy, and another of the
    user's computers may have granted something to it that this computer's
    copy has never seen. So the machine's policy is read and adopted first,
    the agent is registered on that fresh copy, and the result is handed back
    to the machine, since its gateway enforces its own copy. A machine that
    cannot be read still gets the agent registered in the copy here, which
    the desktop gateway's own per-agent gate reads, and the exit says so. So
    does a machine recorded as running software of a newer generation than
    this build's, which is not contacted at all.

    A host whose machine keeps a policy of its own is the exception: the file
    here is this computer's own, which its gateway checks the machine's
    forwarded requests against, so the agent is registered in it and nothing
    is read from the machine or sent to it.
    """
    del kwargs
    mngr_ctx, _output_opts, opts = setup_command_context(
        ctx=ctx,
        command_name="latchkey.register-agent",
        command_class=_RegisterAgentCliOptions,
        is_format_template_supported=False,
    )

    latchkey = _build_initialized_latchkey(mngr_ctx, opts.latchkey_directory, opts.latchkey_binary)

    try:
        host_id = HostId(opts.host_id)
    except ValueError as e:
        raise click.UsageError(f"--host-id is not a valid host ID: {e}") from e
    try:
        agent_id = AgentId(opts.agent_id)
    except ValueError as e:
        raise click.UsageError(f"--agent-id is not a valid agent ID: {e}") from e

    try:
        # CLEANUP: register locally alone, and drop every read and push below, in phase 14 of
        # specs/web-desktop-consolidation/spec.md, once every machine keeps a policy of its own.
        is_machine_to_update = has_machine_of_its_own(
            latchkey.plugin_data_dir, host_id
        ) and not is_host_policy_this_computers_own(latchkey.plugin_data_dir, host_id)
    except LatchkeyStoreError as e:
        _register_agent_locally(latchkey, host_id, agent_id)
        raise click.ClickException(
            f"Registered locally, but could not tell whether host {host_id} has a machine of its own: {e}"
        ) from e
    if not is_machine_to_update:
        _register_agent_locally(latchkey, host_id, agent_id)
        return
    if is_machine_recorded_as_newer(latchkey.plugin_data_dir, host_id):
        _register_agent_locally(latchkey, host_id, agent_id)
        raise click.ClickException(
            f"Registered locally, but the machine of host {host_id} was set up by a newer version of mngr than "
            "this one, which leaves it alone: the agent is not registered there. Update mngr, or the app that runs "
            "it, on this computer and register the agent again."
        )

    try:
        with _machine_of_host(mngr_ctx, latchkey, host_id, agent_id) as machine:
            _register_agent_with_machine(mngr_ctx, latchkey, machine, agent_id)
    except _MachineUnavailableError as e:
        _register_agent_locally(latchkey, host_id, agent_id)
        raise click.ClickException(f"Registered locally, but {e}") from e


def _register_agent_with_machine(
    mngr_ctx: MngrContext, latchkey: Latchkey, machine: MachineCredentials, agent_id: AgentId
) -> None:
    """Register ``agent_id`` on the copy just read from ``machine``, and hand the copy back when it is one.

    The read is what settles whether the file here is a copy of the machine's
    policy: a machine it finds keeping a policy of its own takes none, and the
    registration here is then the whole change.

    Raises:
        _MachineUnavailableError: when the machine's policy cannot be read first.
        click.ClickException: when the agent is registered here and the
            machine did not take the file, or it cannot be told whether the
            machine is to take it.
    """
    _read_machine_policy(mngr_ctx, machine)
    is_file_changed = _register_agent_locally(latchkey, machine.host_id, agent_id)
    if not is_file_changed:
        return
    try:
        is_policy_this_computers_own = is_host_policy_this_computers_own(latchkey.plugin_data_dir, machine.host_id)
    except LatchkeyStoreError as e:
        raise click.ClickException(
            f"Registered locally, but could not tell whether the machine of host {machine.host_id} takes the "
            f"updated permissions: {e}"
        ) from e
    if is_policy_this_computers_own:
        return
    _push_host_permissions(latchkey, machine)
    logger.info("Pushed the updated permissions of host {} to its machine", machine.host_id)


def _register_agent_locally(latchkey: Latchkey, host_id: HostId, agent_id: AgentId) -> bool:
    """Register ``agent_id`` in this computer's copy of ``host_id``'s policy; whether the copy changed."""
    try:
        is_file_changed = register_agent_for_host(latchkey.plugin_data_dir, host_id, agent_id)
    except LatchkeyStoreError as e:
        raise click.ClickException(f"register_agent_for_host failed: {e}") from e
    logger.info("Registered agent {} on host {}; access to the Minds API proxy granted", agent_id, host_id)
    return is_file_changed


class _MachineUnavailableError(LatchkeyError):
    """Raised when a host's machine cannot be reached or read, so a registration has to stop at the copy here."""


@contextmanager
def _outer_host_of_agent(
    mngr_ctx: MngrContext, host_id: HostId, agent_id: AgentId
) -> Generator[OuterHostInterface, None, None]:
    """Open the outer host ``host_id``'s container runs on, reached through the provider that owns the host.

    The provider is what the SSH-free discovery event stream records against
    the agent. Raises :class:`_MachineUnavailableError` when there is no
    machine to open.
    """
    try:
        resolved = resolve_hosts_for_identifiers(mngr_ctx, [str(agent_id)])[str(agent_id)]
    except MngrError as e:
        raise _MachineUnavailableError(
            f"could not find which provider runs agent {agent_id} to reach its machine: {e}"
        ) from e
    if resolved.host_id != host_id:
        raise _MachineUnavailableError(
            f"agent {agent_id} is recorded on host {resolved.host_id}, not {host_id}; "
            "not touching a machine the agent does not run on"
        )
    try:
        provider = get_provider_instance(resolved.provider_name, mngr_ctx)
    except MngrError as e:
        raise _MachineUnavailableError(
            f"could not load provider {resolved.provider_name} to reach the machine of host {host_id}: {e}"
        ) from e
    is_machine_handed_over = False
    try:
        with provider.outer_host_for(host_id) as outer:
            if outer is None or outer.is_local:
                raise _MachineUnavailableError(
                    f"provider {resolved.provider_name} offers no remote machine for host {host_id}"
                )
            is_machine_handed_over = True
            yield outer
    except (MngrError, OSError) as e:
        # Past the handover the caller's exchange owns the failure and reports it itself.
        if is_machine_handed_over:
            raise
        raise _MachineUnavailableError(f"the machine of host {host_id} could not be reached: {e}") from e


@contextmanager
def _machine_of_host(
    mngr_ctx: MngrContext, latchkey: Latchkey, host_id: HostId, agent_id: AgentId
) -> Generator[MachineCredentials, None, None]:
    """Open ``host_id``'s machine for one exchange (see :func:`_outer_host_of_agent`).

    Raises :class:`_MachineUnavailableError` when there is no machine to open,
    so the caller can say the local registration stands.
    """
    with _outer_host_of_agent(mngr_ctx, host_id, agent_id) as outer:
        yield MachineCredentials(host=outer, latchkey=latchkey, host_id=host_id)


def _read_machine_policy(mngr_ctx: MngrContext, machine: MachineCredentials) -> None:
    """Make this computer's copy of the host's policy say what its machine holds (see ``MachineCredentials.refresh``).

    A connection that drops arrives as the gateway error of the read it
    interrupted, and is reported the same way as a machine that refused.
    """
    device = _resolve_device_identity(mngr_ctx, None)
    try:
        machine.refresh(PermissionsMigrationContext(device_id=device.device_id))
    except (MngrError, OSError, RemoteGatewayError, PermissionsMigrationError, LatchkeyStoreError) as e:
        raise _MachineUnavailableError(
            f"the permissions of host {machine.host_id} could not be read from its machine first: {e}"
        ) from e


def _push_host_permissions(latchkey: Latchkey, machine: MachineCredentials) -> None:
    """Make this computer's canonical policy for the host the one its machine enforces."""
    try:
        permissions_json = read_host_permissions(latchkey.plugin_data_dir, machine.host_id)
    except LatchkeyStoreError as e:
        raise click.ClickException(
            f"Registered locally, but the permissions of host {machine.host_id} could not be read to push them: {e}"
        ) from e
    if permissions_json is None:
        raise click.ClickException(
            f"Host {machine.host_id} has no permissions file to push right after registering into it"
        )
    try:
        machine.set_permissions(permissions_json)
    except (MngrError, OSError, RemoteGatewayError) as e:
        raise click.ClickException(
            f"Registered locally, but the machine of host {machine.host_id} did not take the updated permissions: {e}"
        ) from e
    except LatchkeyStoreError as e:
        # The record is read before the push and rewritten after it, so the machine may or may not hold the policy.
        raise click.ClickException(
            f"Registered locally, but what this computer keeps on record of the policy the machine of host "
            f"{machine.host_id} holds could not be read or written, so the updated permissions are not known to "
            f"have reached it: {e}"
        ) from e


_add_common_latchkey_options(_register_agent_command)

CommandHelpMetadata(
    key="latchkey.register-agent",
    one_line_description="Register an agent on a host, granting it access to the Minds API proxy",
    synopsis="mngr latchkey register-agent --host-id ID --agent-id ID [OPTIONS]",
    description="""Wraps :func:`imbue.mngr_latchkey.agent_setup.register_agent_for_host`.
The per-host ``latchkey_permissions.json`` ships with an empty
allowed-agent enum on the first rule (the one that gates
``/minds-api-proxy/api/v1/agents/<id>/...``); this command appends
the supplied agent ID to that enum so the gateway will let that
agent through to its own ``/api/v1/agents/<id>/...`` subtree.
Idempotent: re-running for an already-registered agent is a no-op.

A host with a machine of its own (a remote host whose gateway was
provisioned from this computer) owns its policy, so that policy is read
back and adopted here first, the agent is registered on that fresh copy,
and when that changed the file it is pushed to the machine, since its
gateway enforces its own copy. A machine that cannot be read or will not
take the file still gets the agent registered in the copy here, and the
command fails saying so.

A host whose machine keeps a policy of its own is the exception: the file
here is this computer's own, so the agent is registered in it and nothing
is read from the machine or sent to it.""",
    examples=(
        (
            "Register an agent for the Minds API proxy",
            "mngr latchkey register-agent --host-id $HOST_ID --agent-id $AGENT_ID",
        ),
    ),
).register()

add_pager_help_option(_register_agent_command)


def _move_machine(
    outer: OuterHostInterface,
    opts: _SetMachineGenerationCliOptions,
    host_id: HostId,
    latchkey: Latchkey,
    desktop_gateway_password: str,
    device: DesktopDeviceIdentity,
    doorway_package: DoorwayMachinePackage | None,
) -> None:
    """Move the machine ``outer`` is to the generation the command line names, with what it says of a doorway's source."""
    doorway_source = _doorway_source_of_options(opts.doorway_repository, opts.doorway_channel)
    set_machine_generation(
        outer,
        host_id=host_id,
        target_generation=opts.generation,
        latchkey=latchkey,
        desktop_gateway_password=desktop_gateway_password,
        package_layout=DEFAULT_REMOTE_PACKAGE_LAYOUT,
        migration_context=PermissionsMigrationContext(device_id=device.device_id),
        doorway_package=_doorway_package_given_to_machines(doorway_package, doorway_source, opts.generation),
        doorway_source=doorway_source,
    )


def _doorway_package_given_to_machines(
    held_package: DoorwayMachinePackage | None,
    doorway_source: DoorwaySource,
    # The generation the machine is moved to: only a move to the doorway's installs a doorway.
    target_generation: int,
) -> DoorwayMachinePackage | None:
    """What the directory held, as a machine of an env that follows ``doorway_source`` is given it.

    The packages it held are left off a machine that follows the release
    repository, and a move that installs the doorway says so.
    """
    if held_package is None:
        return None
    given_package = doorway_package_for_source(held_package, doorway_source)
    if given_package != held_package and target_generation == DOORWAY_MACHINE_GENERATION:
        logger.warning(
            "Left the doorway packages the directory holds ({}) off the machine: it follows the {} repository, "
            "whose machines install a released doorway from it",
            describe_local_packages(held_package),
            doorway_repository_word(doorway_source.repository),
        )
    return given_package


@click.command(name="set-machine-generation")
@click.option(
    "--host-id",
    "host_id",
    required=True,
    help="Canonical mngr host id (``host-<32 hex>``) of the host whose machine is moved.",
)
@click.option(
    "--agent-id",
    "agent_id",
    required=True,
    help="Canonical mngr agent id (``agent-<32 hex>``) of an agent on that host, which names its provider.",
)
@click.option(
    "--generation",
    "generation",
    type=click.IntRange(min=MACHINE_GENERATION, max=DOORWAY_MACHINE_GENERATION),
    required=True,
    help=(
        f"The generation of software the machine is to run: {MACHINE_GENERATION} for the ``mngr-latchkey`` "
        f"package (a gateway driven by shell commands), {DOORWAY_MACHINE_GENERATION} for the doorway."
    ),
)
@click.option(
    "--doorway-package-directory",
    "doorway_package_directory",
    type=click.Path(),
    default=None,
    help=(
        "The directory holding the doorway's installer for a machine, and any package built beside it, which "
        "is installed only with --doorway-repository dev. "
        f"Required to move a machine to generation {DOORWAY_MACHINE_GENERATION}."
    ),
)
@_doorway_source_options
@add_common_options
@click.pass_context
def _set_machine_generation_command(ctx: click.Context, **kwargs: Any) -> None:
    """Move a remote host's machine to another generation of its software."""
    del kwargs
    mngr_ctx, _output_opts, opts = setup_command_context(
        ctx=ctx,
        command_name="latchkey.set-machine-generation",
        command_class=_SetMachineGenerationCliOptions,
        is_format_template_supported=False,
    )
    try:
        host_id = HostId(opts.host_id)
    except ValueError as e:
        raise click.UsageError(f"--host-id is not a valid host ID: {e}") from e
    try:
        agent_id = AgentId(opts.agent_id)
    except ValueError as e:
        raise click.UsageError(f"--agent-id is not a valid agent ID: {e}") from e
    latchkey = _build_initialized_latchkey(mngr_ctx, opts.latchkey_directory, opts.latchkey_binary)
    device = _resolve_device_identity(mngr_ctx, None)
    try:
        doorway_package = (
            load_doorway_machine_package(Path(opts.doorway_package_directory).expanduser())
            if opts.doorway_package_directory is not None
            else None
        )
        with _outer_host_of_agent(mngr_ctx, host_id, agent_id) as outer:
            _move_machine(outer, opts, host_id, latchkey, latchkey.derive_gateway_password(), device, doorway_package)
    except (_MachineUnavailableError, LatchkeyError, LatchkeyStoreError, *COMMAND_TRANSPORT_FAILURES) as e:
        raise click.ClickException(
            f"Failed to move the machine of host {host_id} to generation {opts.generation}: {e}"
        ) from e
    write_human_line(f"The machine of host {host_id} runs generation {opts.generation}.")


_add_common_latchkey_options(_set_machine_generation_command)

CommandHelpMetadata(
    key="latchkey.set-machine-generation",
    one_line_description="Move a remote host's machine to another generation of its software",
    synopsis=(
        "mngr latchkey set-machine-generation --host-id <host_id> --agent-id <agent_id> "
        "--generation <1|2> [--doorway-package-directory <dir>] [--doorway-repository <release|dev>] "
        "[--doorway-channel <stable|beta|alpha>]"
    ),
    description="""A remote host's machine runs one of two generations of
software: the ``mngr-latchkey`` package (generation 1: a gateway under
supervisord, driven by shell commands) or the doorway (generation 2: one
process that serves agents and answers the same requests itself). The
machine records which in ``/etc/mngr-machine/generation``, and every
provisioning pass installs the software of the generation it finds there.

This command marks the machine as the generation given and then provisions
it, so the software changes with the command. The move keeps the machine's
key, its gateway's password and its credential store. A doorway rewrites the
machine's policy as it starts, in format 2: the grants for the user's
computers leave it for ``device_grants_before_split.json``. A running ``mngr latchkey forward`` that drives the
machine follows it without being told, because every command it sends reads
the generation. One that left the machine alone, having no doorway package
for a machine marked generation 2, looks at it again when it is restarted or
the host stops and starts.

A machine whose container reaches the gateway over the reverse tunnel is not
moved to the doorway, which has no tunnel. Moving a machine to the doorway
needs the doorway's installer (--doorway-package-directory), which installs
the doorway as a provisioning pass does: a package built beside the installer
when there is one and --doorway-repository is dev, and otherwise the version
--doorway-channel names in the apt repository --doorway-repository names.

A machine is not moved back to the ``mngr-latchkey`` package once its doorway
has rewritten its policy in the format a machine keeps from then on (format
2), which that package's side does not read. A machine that was moved back is
moved to the doorway again by the next provisioning pass of any forward that
holds the doorway's installer, which every packaged app's does.

This command is for moving one machine by hand.""",
    examples=(
        (
            "Move a machine to the doorway",
            "mngr latchkey set-machine-generation --host-id $HOST_ID --agent-id $AGENT_ID --generation 2 "
            "--doorway-package-directory libs/doorway/dist-package",
        ),
        (
            "Take a machine back to the mngr-latchkey package",
            "mngr latchkey set-machine-generation --host-id $HOST_ID --agent-id $AGENT_ID --generation 1",
        ),
    ),
).register()

add_pager_help_option(_set_machine_generation_command)


# Subcommand: forward


@click.command(name="forward")
@click.option(
    "--mngr-binary",
    "mngr_binary",
    default="mngr",
    show_default=True,
    help="Path to the mngr binary used to spawn the underlying ``mngr observe`` subprocess.",
)
@click.option(
    "--device-id",
    "device_id",
    default=None,
    help=(
        "The id this computer announces itself to remote hosts' machines under, so an agent can tell the "
        f"user's desktops apart. Falls back to ${ENV_DEVICE_ID}, then to the mngr local host id."
    ),
)
@click.option(
    "--parent-pid",
    "parent_pid",
    type=int,
    default=None,
    help=(
        "Exit when this process is gone. An embedder that spawns the forward as a child passes its own pid, "
        "so a forward never outlives the app that started it. Without it the forward runs until signalled."
    ),
)
@click.option(
    "--gateway-port",
    "gateway_port",
    type=click.IntRange(min=1, max=65535),
    default=None,
    help=(
        "The loopback port of a gateway the caller runs over this latchkey directory, and has prepared the "
        "directory for. The forward then starts, watches and stops no gateway of its own, migrates nothing "
        "and installs no plugin: it records the port and wires it into every discovered agent."
    ),
)
@click.option(
    "--signed-listener-port",
    "signed_listener_port",
    type=click.IntRange(min=1, max=65535),
    default=None,
    help=(
        "The loopback port of the signed listener of the doorway the caller runs as the gateway of "
        "--gateway-port. The forward then keeps a second reverse tunnel in every agent that gateway serves, "
        f"from port {AGENT_SIDE_SIGNED_LISTENER_PORT} of the agent's loopback to this port. Without it no "
        "signed listener is wired into any agent."
    ),
)
@click.option(
    "--doorway-package-directory",
    "doorway_package_directory",
    type=click.Path(),
    default=None,
    help=(
        "The directory holding what installs the doorway on a machine: the doorway's installer, a manifest, "
        "and a .deb for each architecture a package was built for. A remote host's machine that runs the "
        "doorway is installed from it: with the .deb for its architecture on every pass when "
        "--doorway-repository is dev, and otherwise, or when the directory holds no .deb, from the apt "
        "repository, once. Without it such a machine is left alone."
    ),
)
@_doorway_source_options
@add_common_options
@click.pass_context
def _forward_command(ctx: click.Context, **kwargs: Any) -> None:
    """Run the shared Latchkey gateway and wire a gateway into every discovered agent."""
    del kwargs
    mngr_ctx, _output_opts, opts = setup_command_context(
        ctx=ctx,
        command_name="latchkey.forward",
        command_class=_ForwardCliOptions,
        is_format_template_supported=False,
        max_log_size_mb=_FORWARD_LOG_MAX_SIZE_MB,
    )

    if opts.signed_listener_port is not None and opts.gateway_port is None:
        raise click.UsageError(
            "--signed-listener-port names the signed listener of the gateway --gateway-port names, so it "
            "needs --gateway-port."
        )
    if opts.signed_listener_port is not None and opts.signed_listener_port == opts.gateway_port:
        raise click.UsageError(
            "--signed-listener-port and --gateway-port name two listeners, so they cannot name one port."
        )

    # Must run before the forward record is published (in
    # ``_run_forward_supervisor``): from that point an embedder may SIGHUP this
    # pid, and the default disposition would terminate us mid-startup.
    _ignore_sighup_until_handlers_installed()

    # An embedder names itself by pid rather than this process watching
    # ``getppid()``: wrapper processes (``uv run``, a shell shim) can sit
    # between the two, and the embedder's own pid is the one whose death
    # should end this forward. The watcher SIGTERMs this process, which is
    # the same shutdown SIGINT/SIGTERM trigger; SIGHUP instead bounces only
    # the ``mngr observe`` child (see the signal handlers below) so an embedder
    # can refresh our provider set mid-session without dropping the gateway or
    # any reverse tunnels.
    if opts.parent_pid is not None:
        start_pid_death_watcher(opts.parent_pid, "Embedder process", mngr_ctx.concurrency_group)
    device = _resolve_device_identity(mngr_ctx, opts.device_id)
    latchkey = _build_initialized_latchkey(
        mngr_ctx,
        opts.latchkey_directory,
        opts.latchkey_binary,
        device=device,
        external_gateway_port=opts.gateway_port,
    )

    # Initialize Sentry for this long-running daemon now that ``setup_command_context``
    # has wired up the loguru sinks and the latchkey paths are known. Off unless opted
    # in via ``MNGR_LATCHKEY_SENTRY_*`` env vars (published by the minds desktop client,
    # derived from its own Sentry settings). The daemon's structured + raw logs live
    # flat in the plugin data dir, so that is the folder Sentry attaches log files from.
    setup_forward_sentry(log_folder=latchkey.plugin_data_dir)

    # Run the supervisor body inside a single error-reporting boundary (logs unhandled errors through
    # loguru so they reach Sentry with the daemon's logs attached, then flushes on every exit path).
    _run_forward_with_error_reporting(
        lambda: _run_forward_supervisor(mngr_ctx=mngr_ctx, opts=opts, latchkey=latchkey, device=device)
    )


def _resolve_device_identity(mngr_ctx: MngrContext, cli_device_id: str | None) -> DesktopDeviceIdentity:
    """Who this computer is to the machines it connects to: CLI flag > env var > the mngr local host id.

    The local host id is what early installs of the desktop app adopted as
    their device id, so a standalone forward and the app agree on it. The
    hostname is this computer's own, for a human reading a list of desktops.
    """
    env_device_id = os.environ.get(ENV_DEVICE_ID)
    if cli_device_id is not None:
        raw_device_id = cli_device_id
    elif env_device_id:
        raw_device_id = env_device_id
    else:
        raw_device_id = str(get_or_create_local_host_id(mngr_ctx.config.default_host_dir.expanduser()))
    try:
        device_id = DesktopDeviceId(raw_device_id)
    except ValueError as e:
        raise click.ClickException(f"Invalid device id {raw_device_id!r}: {e}") from e
    return DesktopDeviceIdentity(device_id=device_id, hostname=socket.gethostname())


def _run_forward_with_error_reporting(run_supervisor: Callable[[], None]) -> None:
    """Run the supervisor body, reporting an unhandled error to Sentry with logs, and always flushing.

    A long-running daemon's unhandled exception would otherwise reach Sentry only via the SDK's
    excepthook integration, which bypasses our loguru handler -- so the report would carry no logs.
    Logging it through loguru here routes it through the loguru -> Sentry handler (which attaches the
    daemon's logs + traceback), then we re-raise so the CLI still exits non-zero. ``click``
    control-flow exceptions are expected exits, not faults, so they are surfaced without becoming
    Sentry events. The ``finally`` flushes late-captured events and their pending S3 attachment
    uploads once, on every exit path; it is a no-op when Sentry was never set up.
    """
    try:
        run_supervisor()
    except (click.ClickException, click.Abort):
        raise
    except Exception as e:
        logger.opt(exception=e).error("mngr latchkey forward exited with an unhandled error")
        raise
    finally:
        flush_sentry_on_shutdown()


def _build_discovery_handler(
    mngr_ctx: MngrContext,
    opts: _ForwardCliOptions,
    latchkey: Latchkey,
    device: DesktopDeviceIdentity,
    tunnel_manager: SSHTunnelManager,
) -> LatchkeyDiscoveryHandler:
    """The handler of discovered agents, holding what the forward's options say of a machine's doorway."""
    return LatchkeyDiscoveryHandler(
        latchkey=latchkey,
        tunnel_manager=tunnel_manager,
        concurrency_group=mngr_ctx.concurrency_group,
        mngr_ctx=mngr_ctx,
        device=device,
        signed_listener_port=opts.signed_listener_port,
        doorway_package_directory=(
            Path(opts.doorway_package_directory).expanduser() if opts.doorway_package_directory is not None else None
        ),
        doorway_source=_doorway_source_of_options(opts.doorway_repository, opts.doorway_channel),
    )


def _run_forward_supervisor(
    mngr_ctx: MngrContext,
    opts: _ForwardCliOptions,
    latchkey: Latchkey,
    device: DesktopDeviceIdentity,
) -> None:
    """Run the shared gateway + reverse-tunnel supervisor until shutdown is signalled.

    Extracted from :func:`_forward_command` so the latter can wrap it in a single error-logging +
    Sentry-flush boundary; see that function for why an unhandled error is logged through loguru.
    """
    # Exclusive ownership of this directory, held until the shutdown ``finally``
    # releases it -- or, on a path that never reaches it, until this process exits.
    try:
        forward_lock = acquire_forward_lock(latchkey.plugin_data_dir)
    except LatchkeyStoreError as e:
        raise click.ClickException(f"Failed to claim this latchkey directory: {e}") from e
    if forward_lock is None:
        owner = load_forward_owner(latchkey.plugin_data_dir)
        owner_description = "" if owner is None else f" (pid={owner.pid})"
        raise click.ClickException(
            f"Another ``mngr latchkey forward`` already owns this latchkey directory"
            f"{owner_description}; refusing to start a second supervisor.",
        )

    _bring_up_gateway(mngr_ctx, latchkey, device)
    # A baseline for the snapshot create_pyinfra_host logs if pyinfra later loses a connector.
    logger.info(
        "mngr install mode: {}; pyinfra install at startup: {}",
        detect_mngr_install_mode().value.lower(),
        take_pyinfra_install_snapshot(),
    )

    tunnel_manager = SSHTunnelManager()
    tunnel_manager.start_reverse_tunnel_health_check()

    discovery_handler = _build_discovery_handler(mngr_ctx, opts, latchkey, device, tunnel_manager)
    destruction_handler = LatchkeyDestructionHandler(tunnel_manager=tunnel_manager)

    # This forward's `mngr observe --discovery-only` is the single discovery
    # observer for the host dir; it writes the shared default discovery log that
    # minds' `mngr forward --observe-via-file` tails. There is no second observer
    # to isolate from, so it uses the standard event location.
    consumer = DiscoveryStreamConsumer(
        concurrency_group=mngr_ctx.concurrency_group,
        mngr_binary=opts.mngr_binary,
    )
    consumer.add_on_agent_discovered_callback(discovery_handler)
    consumer.add_on_agent_destroyed_callback(destruction_handler)

    shutdown_event = threading.Event()
    bounce_event = threading.Event()
    _install_signal_handlers(shutdown_event, bounce_event)

    consumer.start()
    # Dispatch SIGHUP-driven observe bounces off the signal-handler thread so
    # slow subprocess teardown/respawn never runs in signal context.
    start_mngr_thread(
        concurrency_group=mngr_ctx.concurrency_group,
        target=_run_sighup_bounce_watcher,
        args=(bounce_event, shutdown_event, consumer, discovery_handler.reload_provider_config),
        name="latchkey-forward-sighup-watcher",
        daemon=True,
        is_checked=False,
    )
    logger.info("Waiting for discovery events; send SIGINT or SIGTERM to shut down, SIGHUP to refresh providers.")
    try:
        # Block until shutdown is signalled, meanwhile supervising the shared gateway
        # subprocess: if it dies mid-session (leaving discovery + reverse tunnels up,
        # so minds' discovery-freshness watchdog never notices), respawn it on its
        # original port before agent traffic stays broken. This runs on the main
        # thread, which would otherwise just block on ``shutdown_event``, so it needs
        # no thread of its own; the loop returns as soon as shutdown is signalled.
        _run_gateway_health_check_loop(
            shutdown_event=shutdown_event,
            latchkey=latchkey,
            concurrency_group=mngr_ctx.concurrency_group,
            health_check_interval_seconds=_GATEWAY_HEALTH_CHECK_INTERVAL_SECONDS,
        )
    finally:
        logger.info("Shutting down: terminating mngr observe, reverse tunnels, and shared gateway.")
        # Wake the SIGHUP watcher so it observes ``shutdown_event`` and exits;
        # it blocks on ``bounce_event`` and the concurrency group joins it on
        # teardown, so without this nudge a clean shutdown would hang there.
        bounce_event.set()
        consumer.stop()
        tunnel_manager.cleanup()
        try:
            latchkey.stop_gateway()
        except LatchkeyError as e:
            logger.opt(exception=e).error("Failed to stop shared Latchkey gateway during shutdown.")
        # Released last, so the directory stays claimed until everything this
        # forward owns is torn down and a replacement cannot overlap it.
        forward_lock.release()


def _bring_up_gateway(mngr_ctx: MngrContext, latchkey: Latchkey, device: DesktopDeviceIdentity) -> None:
    """Start the shared gateway, or take the one this forward's caller runs, and publish its port.

    Called with the directory's ownership lock held. A gateway the caller runs
    (``--gateway-port``) is the caller's to prepare for, start and stop: nothing
    is migrated, no plugin is installed, and its port is what is published.

    Raises ``click.ClickException`` when the gateway cannot be started or its
    port cannot be published.
    """
    if latchkey.external_gateway_port is None:
        # Under the lock, so no second forward migrates the same files, and before
        # the gateway starts reading them.
        migrate_hosts_without_a_machine(latchkey, PermissionsMigrationContext(device_id=device.device_id))

        # Before the gateway starts, which is the only time it loads plugins.
        install_service_plugins_before_gateway_start(latchkey, mngr_ctx.concurrency_group)

    # Eagerly ensure the gateway is up so users see startup failures
    # immediately, not on the first agent discovery. The discovery
    # handler will idempotently re-ensure on every fire. The gateway
    # subprocess is owned by ``mngr_ctx.concurrency_group`` and gets
    # terminated when this command's click context exits.
    try:
        gateway_port = latchkey.start_gateway(mngr_ctx.concurrency_group)
    except LatchkeyError as e:
        raise click.ClickException(f"Failed to start shared Latchkey gateway: {e}") from e
    if latchkey.external_gateway_port is None:
        logger.info("Started shared Latchkey gateway at http://{}:{}", latchkey.listen_host, gateway_port)
    else:
        logger.info(
            "Wiring the gateway this forward's caller runs at http://{}:{}", latchkey.listen_host, gateway_port
        )
    try:
        update_forward_owner_gateway_port(latchkey.plugin_data_dir, gateway_port)
    except LatchkeyStoreError as e:
        raise click.ClickException(f"Failed to publish gateway port: {e}") from e


class _ShutdownSignalHandler(FrozenModel):
    """Callable that flips a shutdown :class:`threading.Event` when a signal fires.

    Defined as a module-level class so the per-process ``shutdown_event``
    binding can be supplied as a frozen field, avoiding both closure-style
    inner functions and partial-application helpers that the project
    ratchets forbid.
    """

    # ``threading.Event`` is not pydantic-native; opt in for this one
    # field. Marked frozen so the binding is fixed at construction time.
    model_config = ConfigDict(frozen=True, extra="forbid", arbitrary_types_allowed=True)

    shutdown_event: threading.Event = Field(
        description="Event flipped to indicate the forward command should shut down.",
    )

    def __call__(self, signum: int, frame: object) -> None:
        del frame
        logger.info("Received signal {}; initiating shutdown.", signum)
        self.shutdown_event.set()


class _BounceSignalHandler(FrozenModel):
    """Callable that flips a bounce :class:`threading.Event` when SIGHUP fires.

    Mirrors :class:`_ShutdownSignalHandler` (module-level frozen callable, no
    closures) but requests an observe bounce rather than a shutdown.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", arbitrary_types_allowed=True)

    bounce_event: threading.Event = Field(
        description="Event flipped to request a bounce of the mngr observe child.",
    )

    def __call__(self, signum: int, frame: object) -> None:
        del signum, frame
        self.bounce_event.set()


def _run_sighup_bounce_watcher(
    bounce_event: threading.Event,
    shutdown_event: threading.Event,
    consumer: DiscoveryStreamConsumer,
    reload_provider_config: Callable[[], None],
) -> None:
    """Loop until shutdown: on each SIGHUP, refresh providers off the signal thread.

    A SIGHUP means "the provider set changed", so both halves of this process
    have to pick that up: the ``mngr observe`` child (which re-reads settings
    when respawned, so events for a newly-added provider start arriving) *and*
    this supervisor's own config snapshot, which every gateway-route resolution
    goes through. Refreshing only the child left a workspace on a
    just-registered provider unresolvable, hence silently served by the desktop
    gateway with no VPS gateway provisioned at all until the app restarted.

    The signal handler only flips ``bounce_event``; this watcher consumes it and
    does the actual reload and subprocess teardown/respawn, keeping that work out
    of signal-handler context (which must stay minimal and re-entrant-safe). The
    loop exits once ``shutdown_event`` is set (checked after each wake), so it
    does not outlive the forward command.

    A single bounce failing never tears the watcher down: any error is logged and
    the loop continues, so a later SIGHUP can still refresh providers. A watcher
    that died on one bad bounce would make every subsequent provider toggle a
    silent no-op for this supervisor's life.
    """
    while not shutdown_event.is_set():
        bounce_event.wait()
        bounce_event.clear()
        if shutdown_event.is_set():
            return
        try:
            # Reload first: the respawned child's very next snapshot should land
            # on a handler that can already resolve the new provider.
            reload_provider_config()
            consumer.bounce_observe()
        except Exception as e:
            # This watcher is a long-lived daemon thread: it must outlive any
            # single bounce's failure. ``bounce_observe`` already handles the
            # concurrency-group teardown/respawn errors it expects, but a
            # genuinely unexpected error here must only skip this one bounce --
            # never kill the thread, which would silently turn every later
            # SIGHUP provider refresh into a no-op for this supervisor's life.
            logger.opt(exception=e).error("SIGHUP observe bounce failed; continuing to watch for further bounces")


def _run_gateway_health_check_loop(
    shutdown_event: threading.Event,
    latchkey: Latchkey,
    concurrency_group: ConcurrencyGroup,
    health_check_interval_seconds: float,
) -> None:
    """Loop until shutdown: respawn the shared gateway whenever its subprocess has died.

    ``mngr latchkey forward`` owns the single shared ``latchkey gateway``. If that
    subprocess crashes mid-session, discovery and the reverse tunnels stay up -- so
    minds' discovery-freshness watchdog reads the pipeline as healthy -- while every
    agent's traffic to the gateway silently fails. This loop is the supervisor-side
    counterpart to that watchdog: it polls the gateway's liveness on a fixed cadence
    and respawns it (reusing its previous port, so the reverse tunnels and the
    published ``gateway_port`` stay valid) the moment it finds it dead.

    A single respawn failure never tears the loop down: it is logged and the loop
    keeps polling, so a transient failure is retried on the next tick.
    """
    while not shutdown_event.is_set():
        # Wait first, then check: the gateway was started eagerly just before this
        # loop, so the first liveness check is due one interval later. Returns
        # promptly when shutdown is signalled during the wait.
        if shutdown_event.wait(timeout=health_check_interval_seconds):
            return
        if latchkey.is_gateway_running:
            continue
        logger.info("Shared Latchkey gateway subprocess is not running; respawning it.")
        try:
            gateway_port = latchkey.start_gateway(concurrency_group)
        except LatchkeyError as e:
            logger.opt(exception=e).error("Failed to respawn shared Latchkey gateway; will retry on the next check.")
            continue
        logger.info("Respawned shared Latchkey gateway at http://{}:{}", latchkey.listen_host, gateway_port)
        try:
            update_forward_owner_gateway_port(latchkey.plugin_data_dir, gateway_port)
        except LatchkeyStoreError as e:
            logger.opt(exception=e).error("Failed to publish respawned gateway port.")


def _ignore_sighup_until_handlers_installed() -> None:
    """Ignore SIGHUP for the forward's startup window, before the real bounce handler exists.

    The forward record advertises this pid to embedders -- which may SIGHUP it
    via :meth:`LatchkeyForwardSupervisor.bounce` -- well before
    :func:`_install_signal_handlers` runs at the end of startup, and SIGHUP's
    default disposition would silently terminate the supervisor mid-startup.
    Dropping an early SIGHUP is safe: the ``mngr observe`` child it would bounce
    has not been spawned yet, so startup itself reads the freshest provider
    state. Best-effort for the same reason as ``_install_signal_handlers``
    (``signal.signal`` only works from the main thread).
    """
    try:
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
    except (ValueError, OSError) as e:
        logger.debug("Could not ignore SIGHUP during forward startup: {}", e)


def _install_signal_handlers(shutdown_event: threading.Event, bounce_event: threading.Event) -> None:
    """Wire SIGINT / SIGTERM to shutdown and SIGHUP to an observe bounce.

    SIGINT/SIGTERM trigger the coupled-lifetime shutdown path (terminate the
    gateway and reverse tunnels, exit cleanly). SIGHUP no longer shuts the
    forward down: matching ``mngr forward``, it requests a bounce of only the
    ``mngr observe`` child so an embedder (e.g. the minds desktop client, via
    :meth:`LatchkeyForwardSupervisor.bounce`) can refresh our provider set
    mid-session without dropping the gateway or any reverse tunnels.

    ``signal.signal`` only works from the main thread; in pytest's CliRunner /
    threaded harnesses it can raise, so each install is best-effort and logged.
    """
    shutdown_handler = _ShutdownSignalHandler(shutdown_event=shutdown_event)
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, shutdown_handler)
        except (ValueError, OSError) as e:
            logger.debug("Could not install handler for signal {}: {}", sig, e)
    bounce_handler = _BounceSignalHandler(bounce_event=bounce_event)
    try:
        signal.signal(signal.SIGHUP, bounce_handler)
    except (ValueError, OSError) as e:
        logger.debug("Could not install SIGHUP bounce handler: {}", e)


CommandHelpMetadata(
    key="latchkey.forward",
    one_line_description="Run the shared Latchkey gateway and wire a gateway into every discovered agent",
    synopsis="mngr latchkey forward [OPTIONS]",
    description="""Long-running foreground process that:

1. Initializes the configured ``Latchkey`` (version-checks the binary and
   writes the bundled service registrations into latchkey's ``config.json``),
   and installs the latchkey plugins this build pins into the latchkey
   directory, downloading each one once per pinned commit.
2. Eagerly spawns the shared ``latchkey gateway`` subprocess and
   supervises it: a background health check respawns it (reusing its
   original port) if the subprocess dies mid-session, so a crashed
   gateway does not silently take agent traffic down.
3. Spawns ``mngr observe --discovery-only --quiet`` and exposes exactly
   one gateway at each agent's fixed URL: the desktop gateway,
   reverse-tunneled onto the loopback of a local agent's host, or the VPS
   gateway, which a remote agent's container reaches over its docker bridge as
   ``host.docker.internal`` and which forwards the extension routes Imbue Studio
   owns back to the user's desktops over a VPS-loopback tunnel of each
   desktop's own. Every discovery cycle, this computer announces itself to
   each such machine under its device id (``--device-id``), with the port
   its tunnel holds there; a machine lists the desktops it has heard from on
   the gateway's ``/devices`` route.
4. On agent destruction, drops that agent's reverse tunnel.
5. On SIGINT/SIGTERM, terminates the observe subprocess, all reverse
   tunnels, *and* the shared gateway. The coupled-lifetime semantics
   are intentional: any agents still alive when this process exits
   will lose their gateway endpoint until the next ``mngr latchkey
   forward`` is started.
6. On SIGHUP, bounces only the ``mngr observe`` child (the gateway and
   every reverse tunnel stay up) so a provider-set change made by an
   embedder takes effect without a full restart.

With ``--gateway-port`` the gateway is the caller's, which has prepared the
latchkey directory for it: this command installs no plugin (step 1), spawns
and supervises no gateway (step 2) and terminates none (step 5). It records
the port it was given and wires that gateway into every discovered agent.

With ``--signed-listener-port`` as well, that gateway is a doorway with a
signed listener on the port given. Every agent that reaches the gateway
through a reverse tunnel then gets a second one beside it, from port 1990 of
its own loopback to that port, set up and removed with the first.

No filtering flags: every discovered agent gets its gateway wired. The
plugin emits stderr-only logs; stdout stays empty for the lifetime of
the process.""",
    examples=(
        ("Run with defaults", "mngr latchkey forward"),
        ("Use a bundled latchkey binary", "mngr latchkey forward --latchkey-binary /opt/latchkey/bin/latchkey"),
    ),
).register()

_add_common_latchkey_options(_forward_command)
add_pager_help_option(_forward_command)


# Group


@click.group(name="latchkey")
@click.pass_context
def latchkey(ctx: click.Context) -> None:
    """Latchkey gateway lifecycle and per-agent setup [experimental]."""
    del ctx


# Subcommand: admin-jwt


@click.command(name="admin-jwt")
@add_common_options
@click.pass_context
def _admin_jwt_command(ctx: click.Context, **kwargs: Any) -> None:
    """Print a JWT that grants the bearer wildcard access to the gateway."""
    del kwargs
    mngr_ctx, _output_opts, opts = setup_command_context(
        ctx=ctx,
        command_name="latchkey.admin-jwt",
        command_class=_AdminJwtCliOptions,
        is_format_template_supported=False,
    )

    latchkey = _build_initialized_latchkey(mngr_ctx, opts.latchkey_directory, opts.latchkey_binary)

    try:
        jwt = latchkey.create_admin_permissions_jwt()
    except (LatchkeyError, LatchkeyStoreError) as e:
        raise click.ClickException(f"Failed to mint admin JWT: {e}") from e

    # Emit on stdout via the project-standard helper for user-facing
    # output.
    write_human_line(jwt)


_add_common_latchkey_options(_admin_jwt_command)

CommandHelpMetadata(
    key="latchkey.admin-jwt",
    one_line_description="Mint a wildcard ``permissions-override`` JWT for the shared gateway",
    synopsis="mngr latchkey admin-jwt [OPTIONS]",
    description="""Materializes the admin permissions file at
``<plugin_data_dir>/latchkey_admin_permissions.json`` (idempotent --
an existing file is reused as-is) and mints a JWT signed for that
path via ``latchkey gateway create-jwt --no-validate``. The JWT is
printed on stdout as a single line.

The returned token unlocks every service and every extension
endpoint reachable through the gateway, so treat it like a root
credential and pass it as the
``X-Latchkey-Gateway-Permissions-Override`` header to gateway
requests that need wildcard access (e.g. the Imbue Studio desktop client
streaming pending permission requests from the
``permission-requests`` extension).""",
    examples=(("Capture into a shell variable", "ADMIN_JWT=$(mngr latchkey admin-jwt)"),),
).register()

add_pager_help_option(_admin_jwt_command)


# Subcommand: gateway-info


@click.command(name="gateway-info")
@add_common_options
@click.pass_context
def _gateway_info_command(ctx: click.Context, **kwargs: Any) -> None:
    """Print the running shared gateway's URL + password as a single JSON object."""
    del kwargs
    mngr_ctx, _output_opts, opts = setup_command_context(
        ctx=ctx,
        command_name="latchkey.gateway-info",
        command_class=_GatewayInfoCliOptions,
        is_format_template_supported=False,
    )

    latchkey = _build_initialized_latchkey(mngr_ctx, opts.latchkey_directory, opts.latchkey_binary)

    owner = probe_forward_lock(latchkey.plugin_data_dir)
    if owner is None:
        raise click.ClickException(
            "No ``mngr latchkey forward`` supervisor is running for this latchkey directory; "
            "start one with ``mngr latchkey forward`` before asking for its gateway info.",
        )
    if owner.gateway_port is None:
        raise click.ClickException(
            "The supervisor is running but has not finished binding its gateway port yet; retry in a moment.",
        )

    try:
        password = latchkey.derive_gateway_password()
    except LatchkeyError as e:
        raise click.ClickException(f"Failed to derive gateway password: {e}") from e

    write_json_line(
        {
            "url": f"http://{latchkey.listen_host}:{owner.gateway_port}",
            "password": password,
        },
    )


_add_common_latchkey_options(_gateway_info_command)

CommandHelpMetadata(
    key="latchkey.gateway-info",
    one_line_description="Print the running shared gateway's URL + password as JSON",
    synopsis="mngr latchkey gateway-info [OPTIONS]",
    description="""Reads the supervised ``mngr latchkey forward`` record
to discover the bound gateway port and derives the gateway password
locally (via ``latchkey gateway create-jwt`` against a sentinel path,
the same way :meth:`Latchkey.derive_gateway_password` does in
Python). Emits a single JSON object on stdout:

```
{
  "url": "http://127.0.0.1:32867",
  "password": "<sha256-of-derived-jwt>"
}
```

Fails with a non-zero exit when no supervisor is running for the
active latchkey directory, or when the supervisor has not yet
stamped its bound gateway port onto its on-disk record (i.e. the
supervisor is still in its startup window).

The password is intentionally NOT persisted on disk; this command
is the supported way to retrieve it without writing your own
Python integration.""",
    examples=(
        (
            "Capture into shell variables",
            'eval "$(mngr latchkey gateway-info | jq -r \'@text "GATEWAY_URL=\\(.url); GATEWAY_PASSWORD=\\(.password)"\')"',
        ),
    ),
).register()

add_pager_help_option(_gateway_info_command)


latchkey.add_command(_create_agent_env_command)
latchkey.add_command(_link_permissions_command)
latchkey.add_command(_register_agent_command)
latchkey.add_command(_set_machine_generation_command)
latchkey.add_command(_forward_command)
latchkey.add_command(_admin_jwt_command)
latchkey.add_command(_gateway_info_command)


CommandHelpMetadata(
    key="latchkey",
    one_line_description="Latchkey gateway lifecycle and per-agent setup [experimental]",
    synopsis="mngr latchkey <subcommand> [OPTIONS]",
    description="""Wires the shared Latchkey gateway and per-agent permissions
without requiring the Imbue Studio desktop app. Run ``mngr latchkey forward``
once at startup, then call ``mngr latchkey create-agent-env`` /
``mngr latchkey link-permissions`` per host.

Settings:

- ``[plugins.latchkey].directory`` (default ``~/.mngr/latchkey``)
- ``[plugins.latchkey].latchkey_binary`` (default ``latchkey`` on PATH)

Both are overridable via the matching ``MNGR_LATCHKEY_*`` env vars and
per-invocation ``--latchkey-directory`` / ``--latchkey-binary`` flags.""",
    examples=(
        ("Inspect available subcommands", "mngr latchkey --help"),
        ("Start the supervisor", "mngr latchkey forward"),
    ),
).register()
