"""Editing one workspace's latchkey policy, one rule at a time.

Every edit recomputes the *complete* permission set of the rule it touches from
the host's current permissions file and writes that back through the gateway's
``permissions`` extension (the single owner of on-disk permission writes): the
endpoint always receives the full set, never a diff.

Three families of rule are edited here.

* **A grant for a third-party service**, per ``(scope, account)`` (see
  :mod:`imbue.mngr_latchkey.account_scopes`). The rule is written with
  :func:`build_account_grant`, so the generated per-account schema always
  travels with it, and turning the last permission off deletes the rule. A
  scope's *implicit* permissions (the protocol handshake, see
  :attr:`ServicePermissionInfo.implicit_permission_schemas`) are no choice:
  every write adds them to a non-empty set and drops them with the last chosen
  permission.
* **A permission for a computer's own feature or for the Studio API**, on the
  shared ``latchkey-self`` rule: a shared path, a command grant, a verb on
  other workspaces. The rule also carries the baseline, so a rewrite preserves
  every name this module does not own. Turning one on needs its schema to
  still be in the file: detent fails the entire check when a referenced schema
  is unknown, so a name whose definition is gone cannot be turned back on.
* **A service's route**: which of the user's computers a remote workspace's
  requests to a service leave through (see
  :mod:`imbue.mngr_latchkey.desktop_egress`). The machine's rules file gives
  each service its route; a device-gated grant in the host's permissions file
  is what makes one computer accept the requests of a route, and every write
  of a route rewrites the grants to match, so they are never edited on their
  own. A rules file written before routes says only that a service was turned
  on, and its route is then read off the grants
  (:func:`resolve_desktop_egress_routes`).
"""

from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from pathlib import Path

from loguru import logger
from pydantic import Field
from pydantic import JsonValue

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.pure import pure
from imbue.minds.desktop_client.backend_resolver import BackendResolverInterface
from imbue.minds.desktop_client.latchkey.gateway_client import LatchkeyGatewayClient
from imbue.minds.desktop_client.latchkey.permission_overview import SELF_SCOPE
from imbue.minds.desktop_client.latchkey.permission_overview import WorkspaceHostUnresolvedError
from imbue.minds.desktop_client.latchkey.permission_overview import parse_workspace_permission
from imbue.minds.desktop_client.latchkey.permission_overview import resolve_workspace_host_id
from imbue.mngr.primitives import HostId
from imbue.mngr.utils.file_utils import atomic_write
from imbue.mngr_latchkey.account_scopes import build_account_grant
from imbue.mngr_latchkey.account_scopes import list_account_grants
from imbue.mngr_latchkey.core import Latchkey
from imbue.mngr_latchkey.desktop_egress import DesktopEgressError
from imbue.mngr_latchkey.desktop_egress import DesktopEgressGrant
from imbue.mngr_latchkey.desktop_egress import DesktopEgressRoute
from imbue.mngr_latchkey.desktop_egress import DesktopEgressRules
from imbue.mngr_latchkey.desktop_egress import SELF_ONLY_DESKTOP_EGRESS_ROUTE
from imbue.mngr_latchkey.desktop_egress import build_desktop_egress_grant
from imbue.mngr_latchkey.desktop_egress import desktop_egress_forwarders
from imbue.mngr_latchkey.desktop_egress import desktop_egress_route_from_grants
from imbue.mngr_latchkey.desktop_egress import list_desktop_egress_grants
from imbue.mngr_latchkey.desktop_egress import parse_desktop_egress_rules
from imbue.mngr_latchkey.desktop_egress import serialize_desktop_egress_rules
from imbue.mngr_latchkey.file_sharing import LegacyFileSharingGrant
from imbue.mngr_latchkey.file_sharing import legacy_file_sharing_permission_name
from imbue.mngr_latchkey.file_sharing import parse_file_sharing_permission
from imbue.mngr_latchkey.remote.credentials import has_machine_of_its_own
from imbue.mngr_latchkey.remote.credentials import read_host_desktop_egress_rules
from imbue.mngr_latchkey.remote_execution import parse_remote_execution_permission
from imbue.mngr_latchkey.services_catalog import ServicePermissionInfo
from imbue.mngr_latchkey.services_catalog import ServicesCatalog
from imbue.mngr_latchkey.store import LatchkeyPermissionsConfig
from imbue.mngr_latchkey.store import LatchkeyStoreError
from imbue.mngr_latchkey.store import desktop_egress_rules_path_for_host
from imbue.mngr_latchkey.store import permissions_path_for_host


class PermissionToggleError(Exception):
    """Raised for caller-facing problems (unknown scope/permission, unresolvable workspace)."""


class WorkspaceHostUnresolvedToggleError(PermissionToggleError, WorkspaceHostUnresolvedError):
    """Raised for a change to a workspace whose machine the app has not located yet."""


class PermissionDefinitionGoneError(PermissionToggleError):
    """Raised for re-enabling a permission whose definition is no longer in the workspace's file."""


class DesktopEgressUnsupportedError(PermissionToggleError):
    """Raised for a route through a desktop on a workspace that can no longer have one; the message says why."""


class MachineStoreUnreadableError(PermissionToggleError):
    """Raised when this computer's copy of a workspace machine's store cannot be opened."""


@pure
def describe_why_desktop_egress_is_unsupported(device_id: str, is_machine_of_its_own: bool) -> str | None:
    """The reason a workspace's desktop egress toggles cannot be offered, or ``None`` when they can."""
    if not device_id:
        return (
            "Imbue Studio does not know this computer's device id, so it cannot send requests through this computer."
        )
    if not is_machine_of_its_own:
        return (
            "This workspace does not run on a machine of its own that Imbue Studio has set up from this computer, "
            "so its requests cannot be sent through this computer."
        )
    return None


class DesktopEgressGrantChanges(FrozenModel):
    """The writes that bring a permissions file's desktop egress grants in line with the routes."""

    grants_to_write: tuple[tuple[str, tuple[str, ...], dict[str, JsonValue]], ...] = Field(
        description="One ``(rule_key, permissions, schemas)`` triple per grant a route needs and the file lacks.",
    )
    rule_keys_to_delete: tuple[str, ...] = Field(
        description="The keys of the grants no route needs any more.",
    )


@pure
def plan_desktop_egress_grant_changes(
    config: LatchkeyPermissionsConfig,
    route_by_service_name: Mapping[str, DesktopEgressRoute],
    infos_by_service_name: Mapping[str, Sequence[ServicePermissionInfo]],
) -> DesktopEgressGrantChanges:
    """Work out which grants to write and which to delete so that ``config`` holds what the routes need.

    A route needs one grant per scope of its service for each desktop it sends
    requests to (:func:`desktop_egress_forwarders`). A grant on a scope of no
    service the catalog here knows is left alone: it may back the route of a
    service that only another of the user's computers has registered.

    Raises :class:`DesktopEgressError` when a needed grant cannot be built.
    """
    needed_grant_by_rule_key: dict[str, tuple[str, tuple[str, ...], dict[str, JsonValue]]] = {}
    for service_name, route in route_by_service_name.items():
        for info in infos_by_service_name.get(service_name, ()):
            for forwarder_device_id in desktop_egress_forwarders(route):
                grant = build_desktop_egress_grant(info.scope, forwarder_device_id, info.scope_schema)
                needed_grant_by_rule_key[grant[0]] = grant
    existing_grants = list_desktop_egress_grants(config)
    existing_rule_keys = frozenset(grant.rule_key for grant in existing_grants)
    catalog_scopes = frozenset(info.scope for infos in infos_by_service_name.values() for info in infos)
    return DesktopEgressGrantChanges(
        grants_to_write=tuple(
            grant for rule_key, grant in needed_grant_by_rule_key.items() if rule_key not in existing_rule_keys
        ),
        rule_keys_to_delete=tuple(
            grant.rule_key
            for grant in existing_grants
            if grant.scope in catalog_scopes and grant.rule_key not in needed_grant_by_rule_key
        ),
    )


def _has_machine_of_its_own(data_dir: Path, host_id: HostId) -> bool:
    try:
        return has_machine_of_its_own(data_dir, host_id)
    except LatchkeyStoreError as e:
        raise MachineStoreUnreadableError(f"Could not open the machine store of host '{host_id}': {e}") from e


@pure
def resolve_desktop_egress_routes(
    rules: DesktopEgressRules,
    # Every desktop egress grant in the host's permissions file, in file order.
    grants: Sequence[DesktopEgressGrant],
    infos_by_service_name: Mapping[str, Sequence[ServicePermissionInfo]],
) -> dict[str, DesktopEgressRoute]:
    """The route of every service a rules file sends anywhere but the machine.

    A service a file written before routes turned on has no route in the file;
    its route follows from the grants. One the catalog here does not know has
    no scopes to look grants up by, so it is left at the machine itself.
    """
    route_by_service_name = dict(rules.route_by_service_name)
    # CLEANUP: drop this loop with ``DesktopEgressRules.legacy_enabled_service_names``, once no machine
    # holds a rules file written before routes.
    for service_name in rules.legacy_enabled_service_names:
        infos = infos_by_service_name.get(service_name, ())
        if not infos:
            continue
        route = desktop_egress_route_from_grants(tuple(info.scope for info in infos), grants)
        if route != SELF_ONLY_DESKTOP_EGRESS_ROUTE:
            route_by_service_name[service_name] = route
    return route_by_service_name


def _load_desktop_egress_rules_copy(
    data_dir: Path,
    host_id: HostId,
    # The host's permissions file.
    config: LatchkeyPermissionsConfig,
    infos_by_service_name: Mapping[str, Sequence[ServicePermissionInfo]],
) -> dict[str, DesktopEgressRoute]:
    """The routes this computer's copy of the machine's rules file gives, none when it has no copy.

    Raises :class:`PermissionToggleError` for a copy that cannot be read or is not a rules file.
    """
    try:
        rules_json = read_host_desktop_egress_rules(data_dir, host_id)
    except LatchkeyStoreError as e:
        raise PermissionToggleError(f"Could not read the desktop egress rules of host '{host_id}': {e}") from e
    if rules_json is None:
        return {}
    try:
        rules = parse_desktop_egress_rules(rules_json)
    except DesktopEgressError as e:
        raise PermissionToggleError(f"Could not parse the desktop egress rules of host '{host_id}': {e}") from e
    return resolve_desktop_egress_routes(rules, list_desktop_egress_grants(config), infos_by_service_name)


# CLEANUP: delete in phase 14 of specs/web-desktop-consolidation/spec.md with the backend's own
# operations (owner_operations.py).
def read_workspace_desktop_egress_routes(
    data_dir: Path,
    host_id: HostId,
    # The host's permissions file.
    config: LatchkeyPermissionsConfig,
    infos_by_service_name: Mapping[str, Sequence[ServicePermissionInfo]],
) -> dict[str, DesktopEgressRoute]:
    """The routes this computer's copy of the machine's rules file gives, none when it has no copy or cannot use it."""
    try:
        return _load_desktop_egress_rules_copy(data_dir, host_id, config, infos_by_service_name)
    except PermissionToggleError as e:
        logger.warning("{}; treating nothing as routed", e)
        return {}


def describe_why_workspace_desktop_egress_is_unsupported(
    data_dir: Path, host_id: HostId, device_id: str
) -> str | None:
    """Why no route but the machine itself can be set for this host's services, or ``None`` when one can.

    Raises :class:`PermissionToggleError` when the host's machine store cannot be opened.
    """
    return describe_why_desktop_egress_is_unsupported(device_id, _has_machine_of_its_own(data_dir, host_id))


@pure
def _self_rule_permissions(config: LatchkeyPermissionsConfig) -> tuple[str, ...]:
    """Every permission name on the ``latchkey-self`` rule, in file order (duplicate keys unioned)."""
    merged: list[str] = []
    for rule in config.rules:
        for permission in rule.get(SELF_SCOPE, []):
            if permission not in merged:
                merged.append(permission)
    return tuple(merged)


# CLEANUP: delete in phase 14 of specs/web-desktop-consolidation/spec.md with the backend's own
# operations (owner_operations.py).
@pure
def compute_connector_permissions(
    info: ServicePermissionInfo,
    current: Sequence[str],
    permission: str,
    enabled: bool,
) -> tuple[str, ...]:
    """Recompute the full permission set for one connector rule after a toggle flip.

    The result is complete (never a diff): catalog permissions in catalog
    order with the toggled one added or removed, followed by any names in the
    current grant that the catalog does not know (hand-edited entries are
    preserved verbatim rather than silently dropped), followed by the scope's
    implicit permissions whenever anything else is left -- so a rule written
    before the handshake was implied gets it on its first flip, and the rule
    empties, and is deleted, once the last chosen permission goes. Raises
    :class:`PermissionToggleError` for a permission outside the scope's
    catalog surface -- defence-in-depth against a crafted request.
    """
    if permission not in info.permission_schemas:
        raise PermissionToggleError(
            f"Permission '{permission}' is not grantable for scope '{info.scope}'.",
        )
    membership = set(current) - set(info.implicit_permission_schemas)
    if enabled:
        membership.add(permission)
    else:
        membership.discard(permission)
    known = [name for name in info.permission_schemas if name in membership]
    unknown = [name for name in current if name not in info.permission_schemas and name in membership]
    return info.with_implicit_permissions(known + unknown)


# CLEANUP: delete in phase 14 of specs/web-desktop-consolidation/spec.md with the backend's own
# operations (owner_operations.py).
def apply_connector_toggle(
    backend_resolver: BackendResolverInterface,
    gateway_client: LatchkeyGatewayClient,
    services_catalog: ServicesCatalog,
    latchkey: Latchkey,
    workspace_agent_id: str,
    scope: str,
    account: str,
    permission: str,
    enabled: bool,
    push_permissions_to_machine: Callable[[str], None],
) -> None:
    """Flip one connector permission for ``(scope, account)`` on the workspace's host.

    Reads the host file, recomputes the affected rule's complete permission
    set from the flip, and writes it back with the generated per-account
    schema (:func:`build_account_grant`). Turning the last permission off
    deletes the rule instead of leaving an empty one behind, matching the
    revoke paths. The edited policy is then pushed to the workspace's own
    machine, and this does not return until it lands there. Raises
    :class:`PermissionToggleError` for unknown scopes / permissions /
    unresolvable workspaces; gateway failures propagate as
    :class:`LatchkeyGatewayClientError` and a machine that would not take the
    policy as :class:`MachineOperationError`.
    """
    info = services_catalog.get_by_scope(scope)
    if info is None:
        raise PermissionToggleError(f"Unknown scope '{scope}'.")
    host_id = resolve_workspace_host_id(backend_resolver, workspace_agent_id)
    if host_id is None:
        raise WorkspaceHostUnresolvedToggleError(
            f"Could not resolve host for workspace '{workspace_agent_id}'; cannot change permissions.",
        )
    path = permissions_path_for_host(latchkey.plugin_data_dir, host_id)
    config = gateway_client.get_permissions_config(path)
    current: tuple[str, ...] = ()
    current_rule_key: str | None = None
    for grant in list_account_grants(config):
        if grant.scope == scope and grant.account == account:
            current = current + tuple(name for name in grant.permissions if name not in current)
            current_rule_key = grant.rule_key
    updated = compute_connector_permissions(info, current, permission, enabled)
    if tuple(updated) == current:
        return
    rule_key, granted_permissions, schemas = build_account_grant(scope, account, updated, info.scope_schema)
    if not updated:
        gateway_client.delete_permission_rule(path, current_rule_key or rule_key)
    else:
        gateway_client.set_permission_rule(path, rule_key, granted_permissions, schemas)
    push_permissions_to_machine(workspace_agent_id)


def _write_desktop_egress_rules_copy(
    data_dir: Path, host_id: HostId, route_by_service_name: Mapping[str, DesktopEgressRoute]
) -> None:
    rules_path = desktop_egress_rules_path_for_host(data_dir, host_id)
    try:
        atomic_write(rules_path, serialize_desktop_egress_rules(route_by_service_name))
    except OSError as e:
        raise PermissionToggleError(f"Could not store the desktop egress rules at {rules_path}: {e}") from e


def apply_desktop_egress_route(
    backend_resolver: BackendResolverInterface,
    gateway_client: LatchkeyGatewayClient,
    services_catalog: ServicesCatalog,
    latchkey: Latchkey,
    workspace_agent_id: str,
    service_name: str,
    route: DesktopEgressRoute,
    # This install's device id; empty when the app was built without one.
    device_id: str,
    push_permissions_and_desktop_egress_rules_to_machine: Callable[[str], None],
) -> None:
    """Set where one service's requests from the workspace leave from.

    The route takes the place of the service's rule among the routes this
    computer's copy of the machine's rules file gives. The desktop egress
    grants in the host's permissions file are first brought in line with every
    one of those routes (:func:`plan_desktop_egress_grant_changes`), so each
    desktop a route names accepts its requests and no other does; the copy is
    written after them, whole and as routes, so a copy from before routes
    stops being one. Both files are then pushed to the machine together, and
    this does not return until they land there.

    Raises :class:`PermissionToggleError` for an unknown service, an
    unresolvable workspace, a route through a desktop where that is not
    supported, and a copy of the rules file that cannot be used; gateway
    failures propagate as :class:`LatchkeyGatewayClientError` and a machine
    that would not take the change as :class:`MachineOperationError`.
    """
    infos = services_catalog.get(service_name)
    if not infos:
        raise PermissionToggleError(f"Unknown service '{service_name}'.")
    host_id = resolve_workspace_host_id(backend_resolver, workspace_agent_id)
    if host_id is None:
        raise WorkspaceHostUnresolvedToggleError(
            f"Could not resolve host for workspace '{workspace_agent_id}'; cannot change permissions.",
        )
    data_dir = latchkey.plugin_data_dir
    path = permissions_path_for_host(data_dir, host_id)
    if route != SELF_ONLY_DESKTOP_EGRESS_ROUTE:
        unsupported_reason = describe_why_workspace_desktop_egress_is_unsupported(data_dir, host_id, device_id)
        if unsupported_reason is not None:
            raise DesktopEgressUnsupportedError(unsupported_reason)

    config = gateway_client.get_permissions_config(path)
    infos_by_service_name = services_catalog.as_mapping()
    # Every other service's route is rebuilt from the copy, so one that cannot be used must not read as empty.
    route_by_service_name = {
        **_load_desktop_egress_rules_copy(data_dir, host_id, config, infos_by_service_name),
        service_name: route,
    }
    try:
        changes = plan_desktop_egress_grant_changes(config, route_by_service_name, infos_by_service_name)
    except DesktopEgressError as e:
        raise PermissionToggleError(f"Could not build the grants this workspace's routes need: {e}") from e
    for rule_key, permissions, schemas in changes.grants_to_write:
        gateway_client.set_permission_rule(path, rule_key, permissions, schemas)
    for rule_key in changes.rule_keys_to_delete:
        gateway_client.delete_permission_rule(path, rule_key)
    _write_desktop_egress_rules_copy(data_dir, host_id, route_by_service_name)
    push_permissions_and_desktop_egress_rules_to_machine(workspace_agent_id)


@pure
def compute_self_permissions(
    config: LatchkeyPermissionsConfig,
    permission: str,
    enabled: bool,
) -> tuple[str, ...] | None:
    """Recompute the full ``latchkey-self`` permission list after a toggle flip.

    Only the ``minds-file-server-*`` / ``minds-workspaces-*`` names this screen
    owns may be flipped, and the ``remote-execution-*`` names turned off;
    everything else on the rule (baseline, accounts) is preserved verbatim,
    which is why the full list is recomputed here rather than trusted from the
    client. Returns ``None`` when the flip is a no-op.

    Turning a shared path off also drops the grant for the same path and access
    from before grants named a desktop, which would otherwise keep the path
    reachable at the device-less URL. Such a name is not itself toggleable, so
    nothing turns one on.

    Raises :class:`PermissionToggleError` for a name outside the toggleable
    families, and for enabling a name whose schema definition is no longer in
    the file (detent would fail the entire permission check on an unresolvable
    reference, taking every ``latchkey-self`` grant down with it).
    """
    file_sharing_grant = parse_file_sharing_permission(permission)
    is_remote_execution_grant = parse_remote_execution_permission(permission) is not None
    if file_sharing_grant is None and parse_workspace_permission(permission) is None and not is_remote_execution_grant:
        raise PermissionToggleError(f"Permission '{permission}' is not toggleable from the permissions screen.")
    current = _self_rule_permissions(config)
    if enabled:
        if permission in current:
            return None
        # Running commands on a desktop is granted only through the request
        # dialog, which carries the warning; this screen may only take it away.
        if is_remote_execution_grant:
            raise PermissionToggleError(
                "Running commands on a computer cannot be turned on here: an agent asks for it from inside the "
                "workspace, and you approve it there."
            )
        if permission not in config.schemas:
            raise PermissionDefinitionGoneError(
                f"Permission '{permission}' cannot be re-enabled because its definition is gone; "
                "ask the agent to request it again.",
            )
        return current + (permission,)
    revoked = {permission}
    # CLEANUP: revoke ``permission`` alone once no policy carries a device-less file-sharing grant, i.e.
    # once a permissions migration has deleted them.
    if file_sharing_grant is not None:
        revoked.add(
            legacy_file_sharing_permission_name(
                LegacyFileSharingGrant(access=file_sharing_grant.access, path=file_sharing_grant.path)
            )
        )
    if revoked.isdisjoint(current):
        return None
    return tuple(name for name in current if name not in revoked)


def apply_self_toggle(
    backend_resolver: BackendResolverInterface,
    gateway_client: LatchkeyGatewayClient,
    latchkey: Latchkey,
    workspace_agent_id: str,
    permission: str,
    enabled: bool,
    push_permissions_to_machine: Callable[[str], None],
) -> None:
    """Flip one ``latchkey-self`` toggle (shared path / cross-workspace verb) on the workspace's host.

    Rewrites the whole ``latchkey-self`` rule with the recomputed full list
    (unrelated names preserved); a no-op flip writes nothing. The edited policy
    is then pushed to the workspace's own machine, and this does not return
    until it lands there. Raises :class:`PermissionToggleError` per
    :func:`compute_self_permissions`; gateway failures propagate as
    :class:`LatchkeyGatewayClientError` and a machine that would not take the
    policy as :class:`MachineOperationError`.
    """
    host_id = resolve_workspace_host_id(backend_resolver, workspace_agent_id)
    if host_id is None:
        raise WorkspaceHostUnresolvedToggleError(
            f"Could not resolve host for workspace '{workspace_agent_id}'; cannot change permissions.",
        )
    path = permissions_path_for_host(latchkey.plugin_data_dir, host_id)
    updated = compute_self_permissions(gateway_client.get_permissions_config(path), permission, enabled)
    if updated is None:
        return
    gateway_client.set_permission_rule(path, SELF_SCOPE, updated)
    push_permissions_to_machine(workspace_agent_id)
