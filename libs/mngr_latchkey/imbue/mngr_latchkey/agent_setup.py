"""High-level helpers for wiring latchkey into a freshly-created agent.

The lifecycle for a new agent has three latchkey-aware steps:

1. *Before* ``mngr create``: allocate an opaque permissions handle,
   materialize it with a deny-by-default baseline, and assemble the env vars
   the agent needs. Desktop-gateway workspaces also receive a
   permissions-override JWT pointing at the handle; VPS-gateway workspaces use
   the remote gateway's synchronized default permissions file instead. See
   :func:`prepare_agent_latchkey`.

2. *After* ``mngr create`` returns the canonical host id: replace the
   opaque handle with a symlink to the canonical host-keyed
   ``latchkey_permissions.json`` so the desktop's permission-grant flow
   writes to the canonical path while the gateway reads through the
   symlink. See :func:`finalize_host_permissions`.

3. (Out of scope here.) When the agent is later discovered, the
   :class:`LatchkeyDiscoveryHandler` wires up the gateway the agent was
   created for: the shared desktop gateway, reverse-tunneled into a
   desktop-gateway agent, or the VPS-resident gateway, provisioned where a
   VPS-gateway agent's container reaches it over its docker bridge.

Both helpers raise on failure (``LatchkeyError`` from the upstream
CLI, ``LatchkeyStoreError`` from on-disk persistence). Callers decide
whether to fail agent creation or just surface a warning -- the helpers
themselves don't make that policy call.

The one place ``prepare_agent_latchkey`` *does* tolerate an absent
dependency is when ``latchkey`` itself is ``None``: that's a degraded
test / no-password-gateway mode where we still produce the constant
agent-side gateway URL but skip the password / JWT / opaque-handle
steps that need a working ``Latchkey``.
"""

import re
from collections.abc import Mapping
from collections.abc import Sequence
from collections.abc import Set as AbstractSet
from enum import auto
from pathlib import Path
from typing import Final
from typing import assert_never

from loguru import logger
from pydantic import Field
from pydantic import JsonValue

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.imbue_common.enums import UpperCaseStrEnum
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.model_update import to_update
from imbue.imbue_common.pure import pure
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import OUTER_HOST_HOSTNAME_IN_CONTAINER
from imbue.mngr_latchkey.baseline_permissions import ADDITIONAL_SERVICE_SCHEMAS
from imbue.mngr_latchkey.baseline_permissions import AGENT_BASELINE_PERMISSIONS
from imbue.mngr_latchkey.baseline_permissions import COMPUTER_BASELINE_PERMISSIONS
from imbue.mngr_latchkey.baseline_permissions import MINDS_API_PROXY_PER_AGENT_PATH_PREFIX
from imbue.mngr_latchkey.baseline_permissions import SCOPE_LATCHKEY_SELF
from imbue.mngr_latchkey.baseline_permissions import SCOPE_MINDS_API_PROXY_PER_AGENT_UNAUTHORIZED
from imbue.mngr_latchkey.baseline_permissions import has_per_agent_gate_rule
from imbue.mngr_latchkey.baseline_permissions import with_per_agent_gate_rule
from imbue.mngr_latchkey.core import AGENT_SIDE_LATCHKEY_PORT
from imbue.mngr_latchkey.core import Latchkey
from imbue.mngr_latchkey.core import LatchkeyError
from imbue.mngr_latchkey.migrations.runner import CURRENT_PERMISSIONS_FORMAT_VERSION
from imbue.mngr_latchkey.remote.credentials import is_host_policy_this_computers_own
from imbue.mngr_latchkey.store import LatchkeyPermissionsConfig
from imbue.mngr_latchkey.store import LatchkeyStoreError
from imbue.mngr_latchkey.store import host_policy_lock
from imbue.mngr_latchkey.store import link_opaque_permissions_to_host
from imbue.mngr_latchkey.store import load_permissions
from imbue.mngr_latchkey.store import new_opaque_permissions_path
from imbue.mngr_latchkey.store import opaque_permissions_dir
from imbue.mngr_latchkey.store import permissions_path_for_host
from imbue.mngr_latchkey.store import point_opaque_handle_at_host
from imbue.mngr_latchkey.store import save_permissions
from imbue.mngr_latchkey.store import write_permissions_format_version

# Env-var names baked into the upstream latchkey CLI's wire contract.
# Kept as constants so callers building ``--env`` flags do not have to repeat them.
ENV_LATCHKEY_GATEWAY: Final[str] = "LATCHKEY_GATEWAY"
ENV_LATCHKEY_GATEWAY_PASSWORD: Final[str] = "LATCHKEY_GATEWAY_PASSWORD"
ENV_LATCHKEY_GATEWAY_PERMISSIONS_OVERRIDE: Final[str] = "LATCHKEY_GATEWAY_PERMISSIONS_OVERRIDE"
# Suppresses the per-host daily ping latchkey emits otherwise; we
# always set it so each agent does not get counted as a separate user.
ENV_LATCHKEY_DISABLE_COUNTING: Final[str] = "LATCHKEY_DISABLE_COUNTING"

# The subset of the latchkey wiring env vars whose values are secrets: the
# gateway listen password and the permissions-override JWT. Callers that render
# a command carrying these as ``--host-env NAME=VALUE`` flags (e.g. minds'
# ``mngr create`` invocation) must mask their values before logging. The gateway
# URLs and the disable-counting flag are not secret and are deliberately absent.
SECRET_LATCHKEY_ENV_VAR_NAMES: Final[frozenset[str]] = frozenset(
    {ENV_LATCHKEY_GATEWAY_PASSWORD, ENV_LATCHKEY_GATEWAY_PERMISSIONS_OVERRIDE}
)


class LatchkeyGatewayLocation(UpperCaseStrEnum):
    """Gateway location selected for an agent before its host is created."""

    DESKTOP = auto()
    VPS = auto()


# The host in the ``LATCHKEY_GATEWAY`` URL of an agent that reaches its gateway
# over a reverse SSH tunnel: the tunnel binds the agent's own loopback.
_REVERSE_TUNNELED_GATEWAY_HOST: Final[str] = "127.0.0.1"


@pure
def _tunneled_gateway_host(gateway_location: LatchkeyGatewayLocation) -> str:
    """The host in a tunneled agent's fixed ``LATCHKEY_GATEWAY`` URL.

    A desktop gateway is reverse-tunneled onto the agent's own loopback; a VPS
    gateway listens on the outer host's docker bridge, which the container
    reaches by docker's name for its host.
    """
    match gateway_location:
        case LatchkeyGatewayLocation.DESKTOP:
            return _REVERSE_TUNNELED_GATEWAY_HOST
        case LatchkeyGatewayLocation.VPS:
            return OUTER_HOST_HOSTNAME_IN_CONTAINER
        case _ as unreachable:
            assert_never(unreachable)


@pure
def _build_tunneled_gateway_url(gateway_host: str) -> str:
    return f"http://{gateway_host}:{AGENT_SIDE_LATCHKEY_PORT}"


# Exact prefix/suffix wrapping each agent id inside an ``anyOf`` entry's
# path pattern. Shared by the build + extract helpers so the two cannot
# drift apart.
_ALLOWED_AGENT_PATTERN_PREFIX: Final[str] = rf"^{MINDS_API_PROXY_PER_AGENT_PATH_PREFIX}"
_ALLOWED_AGENT_PATTERN_SUFFIX: Final[str] = "/(.*)$"

# Characters allowed verbatim in an ``agent_id`` when we embed it into
# a regex pattern body. mngr's ``RandomId`` format -- ``<prefix>-<32
# hex>`` -- only uses ``[a-z0-9-]``, all of which are regex-safe
# outside a character class. We validate explicitly (rather than
# trusting the caller's typing) so a future id-shape change cannot
# silently inject regex metacharacters into the on-disk pattern.
_SAFE_AGENT_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9_-]+$")


def _build_allowed_agent_anyof_entry(agent_id: str) -> dict[str, JsonValue]:
    """Build the ``anyOf`` entry that allows ``agent_id`` past the unauthorized scope."""
    if not _SAFE_AGENT_ID_RE.match(agent_id):
        raise LatchkeyStoreError(f"agent_id contains characters that are not safe to embed in a regex: {agent_id!r}")
    return {"pattern": f"{_ALLOWED_AGENT_PATTERN_PREFIX}{agent_id}{_ALLOWED_AGENT_PATTERN_SUFFIX}"}


def _extract_agent_id_from_anyof_entry(entry: JsonValue) -> str:
    """Recover the agent id encoded into one ``anyOf`` entry."""
    if not isinstance(entry, dict):
        raise LatchkeyStoreError(f"Allowed-agent ``anyOf`` entry must be a JSON object; got: {entry!r}")
    pattern = entry.get("pattern")
    if not isinstance(pattern, str):
        raise LatchkeyStoreError(f"Allowed-agent ``anyOf`` entry is missing or has non-string ``pattern``: {entry!r}")
    if not (pattern.startswith(_ALLOWED_AGENT_PATTERN_PREFIX) and pattern.endswith(_ALLOWED_AGENT_PATTERN_SUFFIX)):
        raise LatchkeyStoreError(
            f"Unrecognized allowed-agent ``anyOf`` entry pattern; refusing to overwrite a "
            f"hand-edited permissions file. Got: {pattern!r}"
        )
    return pattern.removeprefix(_ALLOWED_AGENT_PATTERN_PREFIX).removesuffix(_ALLOWED_AGENT_PATTERN_SUFFIX)


def _baseline_for_host(plugin_data_dir: Path, host_id: HostId) -> LatchkeyPermissionsConfig:
    """The baseline the policy this computer keeps for ``host_id`` carries.

    The agent baseline, and for a host whose machine keeps a policy of its own
    also the route that machine calls on this computer.

    Raises:
        LatchkeyStoreError: when it cannot be told which of the two the host is.
    """
    if is_host_policy_this_computers_own(plugin_data_dir, host_id):
        return COMPUTER_BASELINE_PERMISSIONS
    return AGENT_BASELINE_PERMISSIONS


def reconcile_baseline_permissions(
    config: LatchkeyPermissionsConfig,
    # The baseline a policy of ``config``'s kind starts from (see :func:`_baseline_for_host`).
    baseline: LatchkeyPermissionsConfig,
) -> LatchkeyPermissionsConfig:
    """Bring ``config``'s ``latchkey-self`` grants and additional-service schemas up to ``baseline``.

    A baseline is only written when a host's permissions file is first
    created, so a file written by an older build keeps whatever set of
    gateway-self grants that build shipped. Reconciling in place is how a *new*
    baseline permission reaches hosts that already exist, without a per-addition
    migration.

    Only the ``latchkey-self`` rule is reconciled, and only by adding: that scope
    is domain-only, so within it detent allows a request matching any one listed
    permission, and every grant minds mints attaches there. Rules other than
    ``latchkey-self`` are left exactly as found -- notably the ``not.anyOf``
    allowlist, which is per-host state rather than baseline.

    The additional-service schemas are refreshed on *every* path, including the
    one with no grant to add, so this function owns them for both of
    :func:`register_agent_for_host`'s write paths. They are overwritten rather
    than merely filled in: the bundled definitions are the source of truth, so a
    package update to a custom service's schema wins over the stale copy an
    older build inlined.
    """
    baseline_permissions = tuple(
        permission for rule in baseline.rules for permission in rule.get(SCOPE_LATCHKEY_SELF, [])
    )
    granted = {permission for rule in config.rules for permission in rule.get(SCOPE_LATCHKEY_SELF, [])}
    missing = [permission for permission in baseline_permissions if permission not in granted]
    if not missing or not any(SCOPE_LATCHKEY_SELF in rule for rule in config.rules):
        # No gateway-self rule at all means a file predating the baseline entirely
        # (or a hand-written one), where inventing the rule would grant far more
        # than reconciliation is about. The custom-service schemas still need
        # refreshing either way.
        return config.model_copy_update(
            to_update(config.field_ref().schemas, _with_additional_service_schemas(config.schemas))
        )

    rebuilt_rules = tuple(
        {**rule, SCOPE_LATCHKEY_SELF: [*rule[SCOPE_LATCHKEY_SELF], *missing]}
        if SCOPE_LATCHKEY_SELF in rule
        else dict(rule)
        for rule in config.rules
    )
    rebuilt_schemas: dict[str, JsonValue] = dict(config.schemas)
    for permission in missing:
        rebuilt_schemas[permission] = baseline.schemas[permission]
    return config.model_copy_update(
        to_update(config.field_ref().rules, rebuilt_rules),
        to_update(config.field_ref().schemas, _with_additional_service_schemas(rebuilt_schemas)),
    )


def _with_additional_service_schemas(schemas: Mapping[str, JsonValue]) -> dict[str, JsonValue]:
    """Return ``schemas`` with the current additional-service schemas overlaid by name."""
    return {**schemas, **ADDITIONAL_SERVICE_SCHEMAS}


def register_agent_for_host(
    plugin_data_dir: Path,
    host_id: HostId,
    agent_id: AgentId,
    # whether the canonical file was (re)written -- the caller's cue to push it to a
    # host whose gateway enforces its own copy
) -> bool:
    """Register ``agent_id`` for the given host, granting it access to the Minds API proxy.

    Reads the host's ``latchkey_permissions.json`` (writing a fresh
    baseline if it does not yet exist, or if it holds no rules: a rule-less
    file is the deny-all default a machine is seeded with before this computer
    has a policy for it, not a policy, and has no scope schema to list an agent
    under anyway; a file holding rules but no per-agent proxy gate keeps its
    rules and gets the gate back), brings any stale gateway-self grants up to
    the current baseline (:func:`reconcile_baseline_permissions`), extracts the
    current allowed-agent list out of the ``minds-api-proxy-unauthorized`` scope's
    ``not.anyOf`` block, appends a per-agent entry if ``agent_id`` is not already
    there, and writes the updated config back atomically. Idempotent:
    re-registering an already-listed agent writes only if the baseline
    reconciliation found something to add.

    This and :func:`set_registered_agents_for_host` are the only public ways to
    grant a minds agent access to the Minds API proxy: this one for a caller
    that knows one agent (the CLI wrapper ``mngr latchkey register-agent
    --host-id ID --agent-id ID``, a permission request's file repair), the
    other for one that knows every agent the host runs.

    Only this computer's canonical copy is written here. A remote host's
    gateway enforces its own ``permissions.json``, and the baseline this brings
    up to date (``latchkey-self`` grants, additional-service schemas) is checked
    *there*, so a caller that has a way to reach the machine pushes the file
    over when this returns ``True``. The exception is a host whose machine
    keeps a policy of its own
    (:func:`~imbue.mngr_latchkey.remote.credentials.is_host_policy_this_computers_own`):
    the file here is this computer's own, the write is the whole change, and
    nothing is pushed.

    The file is held from the read to the write
    (:func:`~imbue.mngr_latchkey.store.host_policy_lock`), so no other change
    of it on this computer is lost to this one, or this one to it.
    """
    with host_policy_lock(plugin_data_dir, host_id):
        policy = _load_host_policy_for_editing(plugin_data_dir, host_id)
        if str(agent_id) in policy.registered.agent_ids:
            # Agent already allowed, but a baseline that moved still has to be
            # persisted: this is the common path for a host that already exists.
            if policy.is_baseline_changed:
                _save_host_policy(plugin_data_dir, host_id, policy, policy.registered.entries)
            return policy.is_baseline_changed
        _save_host_policy(
            plugin_data_dir,
            host_id,
            policy,
            (*policy.registered.entries, _build_allowed_agent_anyof_entry(str(agent_id))),
        )
        return True


def set_registered_agents_for_host(
    plugin_data_dir: Path,
    host_id: HostId,
    agent_ids: AbstractSet[AgentId],
    # whether the canonical file was (re)written -- the caller's cue to push it to a
    # host whose gateway enforces its own copy
) -> bool:
    """Make ``agent_ids`` exactly the agents registered for the host (see :func:`register_agent_for_host`).

    One write for however many agents join or leave: the registered agents
    outside ``agent_ids`` are dropped, the ones in it that were not registered
    are added (after the ones kept, in id order), and a file whose list already
    is ``agent_ids`` is rewritten only when the baseline reconciliation found
    something to add. A host with no file, or one holding no policy, is given a
    fresh baseline listing ``agent_ids``, and a file without the per-agent gate
    gets the gate back listing them, as a registration would.

    This is how an embedder that watches a host keeps the list equal to the
    agents the host runs (Imbue Studio pins it from its discovery stream), and
    so the only way an agent is ever unregistered: nothing in this package drops
    one on its own. Left to registrations alone, a host's list only grows, and a
    long-lived host ends up with a policy too large for the one remote command
    that carries it to the host's machine. A dropped agent's Minds API calls are
    rejected until it is registered again.

    Only this computer's canonical copy is written here, as in
    :func:`register_agent_for_host`: a caller that has a way to reach the host's
    machine pushes the file over when this returns ``True``.

    The file is held from the read to the write, as in
    :func:`register_agent_for_host`.

    Raises:
        LatchkeyStoreError: when the file cannot be read, does not carry the
            registered-agent list in the shape this plugin writes, or is
            still being changed by something else when the wait runs out.
        OSError: when the file cannot be written back.
    """
    with host_policy_lock(plugin_data_dir, host_id):
        policy = _load_host_policy_for_editing(plugin_data_dir, host_id)
        target_ids = {str(agent_id) for agent_id in agent_ids}
        kept_entries = tuple(
            entry
            for entry, registered_id in zip(policy.registered.entries, policy.registered.agent_ids, strict=True)
            if registered_id in target_ids
        )
        added_ids = sorted(target_ids.difference(policy.registered.agent_ids))
        is_list_changed = len(kept_entries) != len(policy.registered.entries) or bool(added_ids)
        if not is_list_changed and not policy.is_baseline_changed and not policy.is_host_file_fresh:
            return False
        _save_host_policy(
            plugin_data_dir,
            host_id,
            policy,
            (*kept_entries, *(_build_allowed_agent_anyof_entry(agent_id) for agent_id in added_ids)),
        )
        if is_list_changed:
            logger.debug(
                "Registered {} and unregistered {} agent(s) for host {}; {} registered now",
                len(added_ids),
                len(policy.registered.entries) - len(kept_entries),
                host_id,
                len(kept_entries) + len(added_ids),
            )
        return True


def list_registered_agent_ids_for_host(plugin_data_dir: Path, host_id: HostId) -> frozenset[AgentId]:
    """The agents registered for the host; none for a host with no permissions file or no policy in it.

    A file holding rules but no per-agent proxy gate also registers none:
    the next registration or :func:`set_registered_agents_for_host` restores
    the gate.

    Raises:
        LatchkeyStoreError: when the file cannot be read, does not carry the
            registered-agent list in the shape this plugin writes, or lists an
            id that is not an agent id.
    """
    path = permissions_path_for_host(plugin_data_dir, host_id)
    config = load_permissions(path) if path.is_file() else None
    if config is None or not config.rules or SCOPE_MINDS_API_PROXY_PER_AGENT_UNAUTHORIZED not in config.schemas:
        return frozenset()
    registered_ids = _read_registered_agents(config, path).agent_ids
    try:
        return frozenset(AgentId(registered_id) for registered_id in registered_ids)
    except ValueError as e:
        raise LatchkeyStoreError(f"Permissions file {path} registers an id that is not an agent id: {e}") from e


class _RegisteredAgents(FrozenModel):
    """The registered-agent list of a host's policy, with the schema objects that enclose it."""

    scope_schema: dict[str, JsonValue] = Field(description="The unauthorized scope's schema, which holds the list.")
    properties: dict[str, JsonValue] = Field(description="Its ``properties`` object.")
    path_schema: dict[str, JsonValue] = Field(description="Its ``properties.path`` schema.")
    not_block: dict[str, JsonValue] = Field(
        description="The ``not`` block of that schema, whose ``anyOf`` is the list."
    )
    entries: tuple[JsonValue, ...] = Field(description="The list's entries as found, one per registered agent.")
    agent_ids: tuple[str, ...] = Field(description="The agent id each entry registers, in the same order.")


@pure
def _read_registered_agents(config: LatchkeyPermissionsConfig, path: Path) -> _RegisteredAgents:
    """Find the registered-agent list in ``config``; ``path`` names the file in the error for a malformed one.

    Raises:
        LatchkeyStoreError: when the list is missing or not in the shape this
            plugin writes.
    """
    scope_schema = config.schemas.get(SCOPE_MINDS_API_PROXY_PER_AGENT_UNAUTHORIZED)
    # Use ``dict`` (concrete type) rather than ``Mapping`` because
    # ``JsonValue``'s mapping arm is ``dict[str, JsonValue]``
    # specifically; ``isinstance(x, Mapping)`` lets the type checker
    # narrow to ``Mapping[Unknown, Unknown]`` which then can't be
    # subscripted with a ``str`` key.
    if not isinstance(scope_schema, dict):
        raise LatchkeyStoreError(
            f"Permissions file {path} is missing the "
            f"{SCOPE_MINDS_API_PROXY_PER_AGENT_UNAUTHORIZED!r} scope schema; cannot edit the allowed-agent list."
        )
    properties = scope_schema.get("properties")
    if not isinstance(properties, dict):
        raise LatchkeyStoreError(
            f"Permissions file {path}'s {SCOPE_MINDS_API_PROXY_PER_AGENT_UNAUTHORIZED!r} schema is malformed: "
            f"missing or non-object ``properties``."
        )
    path_schema = properties.get("path")
    if not isinstance(path_schema, dict):
        raise LatchkeyStoreError(
            f"Permissions file {path}'s {SCOPE_MINDS_API_PROXY_PER_AGENT_UNAUTHORIZED!r} schema is malformed: "
            f"missing or non-object ``properties.path``."
        )
    not_block = path_schema.get("not")
    if not isinstance(not_block, dict):
        raise LatchkeyStoreError(
            f"Permissions file {path}'s {SCOPE_MINDS_API_PROXY_PER_AGENT_UNAUTHORIZED!r} schema is malformed: "
            f"missing or non-object ``properties.path.not``."
        )
    any_of = not_block.get("anyOf")
    if not isinstance(any_of, list):
        raise LatchkeyStoreError(
            f"Permissions file {path}'s {SCOPE_MINDS_API_PROXY_PER_AGENT_UNAUTHORIZED!r} schema is malformed: "
            f"missing or non-list ``properties.path.not.anyOf``."
        )
    return _RegisteredAgents(
        scope_schema=scope_schema,
        properties=properties,
        path_schema=path_schema,
        not_block=not_block,
        entries=tuple(any_of),
        agent_ids=tuple(_extract_agent_id_from_anyof_entry(entry) for entry in any_of),
    )


@pure
def _with_registered_agents(
    config: LatchkeyPermissionsConfig, registered: _RegisteredAgents, entries: Sequence[JsonValue]
) -> LatchkeyPermissionsConfig:
    """``config`` with ``entries`` as its registered-agent list, everything around the list kept as found."""
    any_of: list[JsonValue] = list(entries)
    schemas: dict[str, JsonValue] = {
        **config.schemas,
        SCOPE_MINDS_API_PROXY_PER_AGENT_UNAUTHORIZED: {
            **registered.scope_schema,
            "properties": {
                **registered.properties,
                "path": {
                    **registered.path_schema,
                    "not": {
                        **registered.not_block,
                        "anyOf": any_of,
                    },
                },
            },
        },
    }
    # Copy-with-update rather than reconstructing from ``rules``/``schemas``:
    # rebuilding by hand silently drops every other field.
    return config.model_copy_update(to_update(config.field_ref().schemas, schemas))


class _EditableHostPolicy(FrozenModel):
    """A host's policy as read for an edit of its registered agents: the baseline reconciled, the list located."""

    path: Path = Field(description="The canonical file the policy was read from and is written back to.")
    config: LatchkeyPermissionsConfig = Field(description="The policy, with the baseline reconciled.")
    registered: _RegisteredAgents = Field(description="The registered-agent list found in the policy.")
    is_host_file_fresh: bool = Field(
        description="Whether the policy is a fresh baseline rather than the file as found; a write then stamps it."
    )
    is_baseline_changed: bool = Field(
        description=(
            "Whether restoring a missing per-agent gate or reconciling the baseline changed the policy, "
            "which alone is reason to write it back."
        )
    )


def _load_host_policy_for_editing(plugin_data_dir: Path, host_id: HostId) -> _EditableHostPolicy:
    """Read the host's policy for an edit of its registered agents.

    A host with no file, or a file holding no rules (the deny-all default a
    machine is seeded with before this computer has a policy for it: not a
    policy, and without the scope schema to list an agent under), starts from
    the baseline, so the gateway-self rules and the Minds API proxy gate are
    present.

    A file holding rules but no per-agent proxy gate gets the gate back
    (:func:`_with_per_agent_gate_restored`), with its own rules kept.

    Raises:
        LatchkeyStoreError: when the file cannot be read, or does not carry the
            registered-agent list in the shape this plugin writes.
    """
    path = permissions_path_for_host(plugin_data_dir, host_id)
    existing_config = load_permissions(path) if path.is_file() else None
    baseline = _baseline_for_host(plugin_data_dir, host_id)
    if existing_config is None or not existing_config.rules:
        is_host_file_fresh = True
        config = baseline
    else:
        is_host_file_fresh = False
        config = existing_config
    reconciled = reconcile_baseline_permissions(_with_per_agent_gate_restored(config, host_id), baseline)
    return _EditableHostPolicy(
        path=path,
        config=reconciled,
        registered=_read_registered_agents(reconciled, path),
        is_host_file_fresh=is_host_file_fresh,
        is_baseline_changed=reconciled != config,
    )


def _with_per_agent_gate_restored(config: LatchkeyPermissionsConfig, host_id: HostId) -> LatchkeyPermissionsConfig:
    """``config`` with the per-agent proxy gate added back when its scope schema is missing.

    A host file can hold grants and nothing else: the gateway's rule-write
    endpoint, granting into a host file that is missing or holds no rules,
    writes just the granted rule and its schemas.

    The gate comes back as the baseline seeds it, listing no agent, and placed
    as :func:`with_per_agent_gate_rule` places it; every rule and schema the
    file already holds is kept as found. The gate grants nothing, so restoring
    it only narrows what the file allows: an agent the caller does not then
    register is refused on the per-agent routes.
    """
    if SCOPE_MINDS_API_PROXY_PER_AGENT_UNAUTHORIZED in config.schemas:
        return config
    logger.warning(
        "Permissions file of host {} holds {} rule(s) but no per-agent proxy gate; restoring the gate",
        host_id,
        len(config.rules),
    )
    schemas: dict[str, JsonValue] = {
        **config.schemas,
        SCOPE_MINDS_API_PROXY_PER_AGENT_UNAUTHORIZED: AGENT_BASELINE_PERMISSIONS.schemas[
            SCOPE_MINDS_API_PROXY_PER_AGENT_UNAUTHORIZED
        ],
    }
    with_schema = config.model_copy_update(to_update(config.field_ref().schemas, schemas))
    if has_per_agent_gate_rule(config):
        return with_schema
    return with_per_agent_gate_rule(with_schema)


def _save_host_policy(
    plugin_data_dir: Path, host_id: HostId, policy: _EditableHostPolicy, entries: Sequence[JsonValue]
) -> None:
    """Write ``policy`` back with ``entries`` as its registered-agent list, stamping a fresh file as this build's."""
    save_permissions(policy.path, _with_registered_agents(policy.config, policy.registered, entries))
    if policy.is_host_file_fresh:
        _stamp_fresh_permissions(plugin_data_dir, host_id)


def _stamp_fresh_permissions(plugin_data_dir: Path, host_id: HostId) -> None:
    """Stamp a policy this build has just created as written in the format this build writes.

    Every path that creates a host's permissions file from scratch calls this,
    so a migration never runs on a policy that was never in an older shape. A file
    adopted from a host's machine carries the machine's stamp instead, and a
    file from before stamps existed reads as version 0, which is what makes
    every migration run on it.

    Raises:
        LatchkeyStoreError: when the stamp cannot be written.
    """
    write_permissions_format_version(plugin_data_dir, host_id, CURRENT_PERMISSIONS_FORMAT_VERSION)


class AgentLatchkeySetup(FrozenModel):
    """Outputs of :func:`prepare_agent_latchkey`.

    The caller is expected to:

    * Inject every ``env`` entry into the agent's *host* environment
      (typically via ``mngr create --host-env KEY=VALUE`` flags so every
      agent that ever runs on the host inherits the same wiring).
    * Pass ``opaque_permissions_path`` back to
      :func:`finalize_host_permissions` once the canonical host id is
      known (skipped when ``opaque_permissions_path`` is ``None``, which
      happens only in the no-``Latchkey`` degraded mode).
    """

    env: Mapping[str, str] = Field(
        description=(
            "Environment variables to inject into the agent. Contains "
            f"``{ENV_LATCHKEY_GATEWAY}`` and ``{ENV_LATCHKEY_DISABLE_COUNTING}`` "
            "whenever a gateway URL is available, plus "
            f"``{ENV_LATCHKEY_GATEWAY_PASSWORD}`` whenever a real ``Latchkey`` is supplied. "
            f"Desktop-gateway hosts also contain ``{ENV_LATCHKEY_GATEWAY_PERMISSIONS_OVERRIDE}``; "
            "VPS-gateway hosts rely on the gateway's synchronized default permissions file. "
            "Empty only in the on-host degraded "
            "mode (``latchkey=None`` with ``is_tunneled=False``) where no "
            "live gateway port is knowable."
        ),
    )
    opaque_permissions_path: Path | None = Field(
        default=None,
        description=(
            "Path to the freshly-allocated opaque permissions handle "
            "(``<plugin_data_dir>/permissions/<uuid>.json``), materialized "
            "with deny-all baseline rules. Pass to "
            ":func:`finalize_host_permissions` once the canonical host id "
            "is known. ``None`` when no ``Latchkey`` was supplied; otherwise "
            "always set on a successful return."
        ),
    )


def prepare_agent_latchkey(
    latchkey: Latchkey | None,
    *,
    is_tunneled: bool,
    gateway_location: LatchkeyGatewayLocation = LatchkeyGatewayLocation.DESKTOP,
    concurrency_group: ConcurrencyGroup | None = None,
) -> AgentLatchkeySetup:
    """Pre-create env vars + opaque permissions handle for a new agent.

    ``is_tunneled`` selects how the agent reaches the gateway:

    * ``True`` (containers, VMs, VPS, leased hosts): the agent's
      ``LATCHKEY_GATEWAY`` is a constant URL on ``AGENT_SIDE_LATCHKEY_PORT``.
      A desktop-gateway agent gets it on its own loopback
      (``http://127.0.0.1:<port>``), which a reverse SSH tunnel set up at
      agent-discovery time bridges to the gateway's dynamic host port. A
      VPS-gateway agent gets it on its outer host
      (``http://host.docker.internal:<port>``), where the VPS-resident
      gateway listens on the docker bridge; the container resolves that
      name because the VPS provider creates it with the matching
      ``--add-host`` mapping. The gateway is
      *not* started here -- the discovery handler does that on its own when
      the agent shows up. (Starting the gateway eagerly would force every
      ``mngr create`` to spawn a gateway even for tests that never exercise
      latchkey.)
      ``concurrency_group`` is ignored in this mode.
    * ``False`` (DEV / on-bare-host agents): the agent runs on the same
      host as the gateway and reaches it directly. We have to start the
      gateway *now* to learn its dynamic port and bake it into
      ``LATCHKEY_GATEWAY``. ``concurrency_group`` becomes the owner of
      the spawned gateway subprocess; it must be supplied whenever
      ``latchkey is not None``.

    ``gateway_location`` controls per-request authorization. Desktop-gateway
    hosts receive a permissions-override JWT targeting their desktop-side
    host permissions file. VPS-gateway hosts omit it and use the remote
    gateway's synchronized default ``permissions.json``; its forwarding
    extension adds a separate desktop-target JWT only on the desktop hop.

    ``latchkey=None`` is a degraded mode for tests / no-password-gateway
    setups: we still inject the constant agent-side gateway URL when
    ``is_tunneled=True`` (the URL alone is meaningful) but skip the
    password and JWT entirely. For ``is_tunneled=False`` with
    ``latchkey=None`` there is no live port to inject either, so we
    return empty env.

    Raises:
        LatchkeyError: when ``ensure_gateway_started`` /
            ``derive_gateway_password`` / ``create_permissions_override_jwt``
            fails on the supplied ``Latchkey``. Callers that want graceful
            degradation should catch and fall back to an empty
            :class:`AgentLatchkeySetup` themselves -- this function does
            not make that policy call.
        LatchkeyStoreError: when materializing the opaque permissions
            file fails.
        LatchkeyError: when ``is_tunneled=False`` with a real ``Latchkey``
            but no ``concurrency_group`` is supplied (we need one to
            own the spawned gateway subprocess).
    """
    if not is_tunneled and gateway_location is LatchkeyGatewayLocation.VPS:
        raise LatchkeyError("A VPS latchkey gateway requires a tunneled host")
    if is_tunneled:
        gateway_url = _build_tunneled_gateway_url(_tunneled_gateway_host(gateway_location))
    elif latchkey is None:
        # No live port to inject and no Latchkey to ask -- caller asked
        # for the empty case.
        return AgentLatchkeySetup(env={}, opaque_permissions_path=None)
    elif concurrency_group is None:
        raise LatchkeyError(
            "prepare_agent_latchkey(is_tunneled=False) needs a concurrency_group to own the spawned gateway subprocess"
        )
    else:
        gateway_port = latchkey.start_gateway(concurrency_group)
        gateway_url = f"http://{latchkey.listen_host}:{gateway_port}"

    env: dict[str, str] = {ENV_LATCHKEY_GATEWAY: gateway_url}
    opaque_path: Path | None = None

    if latchkey is not None:
        env[ENV_LATCHKEY_GATEWAY_PASSWORD] = latchkey.derive_gateway_password()
        opaque_path = new_opaque_permissions_path(latchkey.plugin_data_dir)
        save_permissions(opaque_path, AGENT_BASELINE_PERMISSIONS)
        if gateway_location is LatchkeyGatewayLocation.DESKTOP:
            env[ENV_LATCHKEY_GATEWAY_PERMISSIONS_OVERRIDE] = latchkey.create_permissions_override_jwt(opaque_path)

    # Always set the disable-counting flag whenever we're injecting a
    # gateway URL, so each agent doesn't get counted as a separate user
    # against the latchkey usage cap.
    env[ENV_LATCHKEY_DISABLE_COUNTING] = "1"

    return AgentLatchkeySetup(env=env, opaque_permissions_path=opaque_path)


def finalize_host_permissions(
    latchkey: Latchkey,
    opaque_permissions_path: Path | None,
    host_id: HostId,
) -> None:
    """Replace the opaque permissions handle with a symlink to the canonical host path.

    No-op when ``opaque_permissions_path`` is ``None`` -- that's the
    sentinel :func:`prepare_agent_latchkey` returns in the
    no-``Latchkey`` degraded mode, in which case there is nothing to
    finalize.

    Raises :class:`LatchkeyStoreError` if the linking fails. Callers
    decide whether to surface the failure or carry on: if the link
    isn't established, the agent's gateway requests still evaluate
    against the deny-all baseline file the JWT references directly
    (the opaque file itself, which already exists), but subsequent
    UI-driven permission grants will not take effect because the UI
    writes to the canonical host-keyed path that this function would
    have linked.

    Deliberately does **not** push the result to the host's machine,
    unlike every other writer of the canonical file (see
    :func:`~imbue.mngr_latchkey.remote.credentials.read_host_permissions`).
    What it promotes is a deny-all baseline, never a grant, so pushing it
    would overwrite whatever policy the machine is already enforcing --
    including grants another of the user's computers made. Seeding a
    machine that has no policy of its own is provisioning's job
    (:func:`~imbue.mngr_latchkey.remote.provisioning.provision_remote_gateway`).

    A file promoted here is fresh, so it is stamped with the format this
    build writes (:func:`_stamp_fresh_permissions`); a file kept from an earlier
    agent on the same host keeps the stamp it has.
    """
    if opaque_permissions_path is None:
        return
    is_created = link_opaque_permissions_to_host(latchkey.plugin_data_dir, opaque_permissions_path, host_id)
    if is_created:
        _stamp_fresh_permissions(latchkey.plugin_data_dir, host_id)


def maybe_recover_host_permissions_for_agent(
    latchkey: Latchkey,
    host_id: HostId,
    agent_id: AgentId,
    opaque_permissions_path: Path,
) -> bool:
    """Repair a host's permissions file (and re-register ``agent_id``) when needed.

    Cheap in the common case: when the canonical file already exists this
    only re-registers the agent (an idempotent read, usually a no-op),
    which is why the name carries the ``maybe_`` hedge -- the expensive
    link / write paths run only on the rare missing-file case.

    A best-effort safety net for the rare case where an agent is live and
    able to file permission requests (its gateway JWT resolves to the
    opaque handle ``opaque_permissions_path``) but the canonical
    host-keyed permissions file was never materialized -- e.g. agent
    creation's :func:`finalize_host_permissions` step was skipped or
    failed. In that state a UI-driven grant would write to a non-existent
    ``hosts/<host_id>/`` directory, and even once that directory exists
    the agent would not see grants written there because its JWT still
    points at the standalone opaque handle.

    Two repairs happen here:

    1. If the canonical permissions file is missing, it is materialized
       from the opaque handle (moving the deny-all baseline into the
       canonical path and swinging the handle to a symlink pointing at
       it, via :func:`finalize_host_permissions`).
    2. ``agent_id`` is (idempotently) registered for the host via
       :func:`register_agent_for_host`. This always runs -- even when the
       file already existed -- because the discovery-time auto-register
       only ever *waits* for a host file to appear, never creates one: an
       agent on a host whose file was never materialized is left out of
       the ``minds-api-proxy`` allowlist until something repairs the file,
       and repair 1 above is that something.

    ``opaque_permissions_path`` is the path the agent's
    permissions-override JWT resolves to; minds reads it from the
    gateway-streamed permission request's ``target`` field. It must live
    under the plugin's opaque permissions directory (the only place this
    function is willing to move from / symlink), otherwise
    :class:`LatchkeyStoreError` is raised.

    Returns ``True`` if the canonical file had to be materialized,
    ``False`` if it already existed (the common case -- a cheap check on
    the hot path). The return value reflects only the file repair;
    registration is idempotent and runs in both cases.

    Raises:
        LatchkeyStoreError: if ``opaque_permissions_path`` is outside the
            opaque permissions directory, or the underlying link / write /
            registration fails.
    """
    plugin_data_dir = latchkey.plugin_data_dir
    host_path = permissions_path_for_host(plugin_data_dir, host_id)
    # ``is_file`` follows symlinks, so a finalized opaque->host symlink whose
    # target exists also counts as "already present" and needs no file repair.
    did_repair = False
    if not host_path.is_file():
        opaque_root = opaque_permissions_dir(plugin_data_dir)
        if opaque_permissions_path.parent != opaque_root:
            raise LatchkeyStoreError(
                f"Refusing to recover host {host_id} permissions from {opaque_permissions_path}: "
                f"it is not under the opaque permissions directory {opaque_root}."
            )
        is_standalone_handle = opaque_permissions_path.is_file() and not opaque_permissions_path.is_symlink()
        if is_standalone_handle:
            # The common recovery: the opaque handle is the deny-all baseline
            # written at agent-creation time. ``finalize_host_permissions`` moves
            # those baseline rules to the canonical host path and swings the
            # opaque handle to a symlink pointing at it, so subsequent grants the
            # UI writes to the canonical path are visible to the agent.
            finalize_host_permissions(latchkey, opaque_permissions_path, host_id)
        else:
            # The opaque handle is missing or is a (dangling) symlink -- both are
            # unexpected for a request the gateway just accepted. Materialize
            # the baseline at the canonical path and (re)point the opaque
            # handle at it, so the agent's JWT (which resolves to the handle)
            # starts working again and later grants are visible to it.
            save_permissions(host_path, AGENT_BASELINE_PERMISSIONS)
            _stamp_fresh_permissions(plugin_data_dir, host_id)
            point_opaque_handle_at_host(plugin_data_dir, opaque_permissions_path, host_id)
        did_repair = True

    # Always ensure the requesting agent is in the host's allowlist. This is a
    # no-op when it already is, and covers the agents the discovery-time
    # auto-register left waiting on a host file that was never materialized.
    register_agent_for_host(plugin_data_dir, host_id, agent_id)
    return did_repair
