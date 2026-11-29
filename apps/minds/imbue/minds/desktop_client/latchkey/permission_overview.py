"""What the desktop does to one workspace's connections, apart from showing them.

The pieces every write about a workspace's third-party services shares: finding
the host a workspace runs on, asking latchkey how a service is signed in to,
clearing one account's stored credential, and removing one account's grants
from the host's policy (through the gateway's bundled ``permissions``
extension, the single owner of on-disk permission writes). Grants are per
*account*: a rule is keyed by a generated schema that gates one scope on one
account (see :mod:`imbue.mngr_latchkey.account_scopes`), and which rules belong
to a (service, account) pair is always read from that structure.

Permissions are stored per host: every agent on a host shares one
``latchkey_permissions.json`` (see :func:`permissions_path_for_host`).
"""

import threading
from collections.abc import Callable
from collections.abc import Sequence
from pathlib import Path
from typing import Final

from loguru import logger

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.minds.desktop_client.backend_resolver import BackendResolverInterface
from imbue.minds.desktop_client.latchkey.gateway_client import LatchkeyGatewayClient
from imbue.minds.desktop_client.latchkey.machine_state import ServiceDescription
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import HostId
from imbue.mngr_latchkey.core import Latchkey
from imbue.mngr_latchkey.core import LatchkeyServiceInfo
from imbue.mngr_latchkey.services_catalog import ServicesCatalog
from imbue.mngr_latchkey.store import permissions_path_for_host
from imbue.mngr_latchkey.workspace_permissions import WORKSPACE_VERBS

# File-sharing *and* cross-workspace-management grants share the domain-only
# ``latchkey-self`` scope with baseline / accounts permissions (the gateway
# unions per-feature permission schemas onto it rather than minting dedicated
# scopes). So the whole ``latchkey-self`` rule must never be deleted; each
# feature is read back by its permission-name prefix and revoked by removing
# only its own permission names from the rule.
SELF_SCOPE = "latchkey-self"

# Cross-workspace-management grants: verb permission schemas named
# ``minds-workspaces-<verb>`` (an all-workspaces grant) or
# ``minds-workspaces-<verb>-<target_agent_id>`` (a grant pinned to one target
# workspace). ``read`` / ``create`` are all-or-nothing; the rest are targeted.
WORKSPACE_PERMISSION_PREFIX = "minds-workspaces-"
_WORKSPACE_VERB_BY_PERMISSION = {verb.permission: verb for verb in WORKSPACE_VERBS}
_TARGETED_WORKSPACE_VERB_PERMISSIONS = tuple(verb.permission for verb in WORKSPACE_VERBS if verb.is_targeted)


class PermissionOverviewError(Exception):
    """Raised for caller-facing programming errors (e.g. revoking an unknown service)."""


class WorkspaceHostUnresolvedError(PermissionOverviewError):
    """Raised when the app has not located the machine a workspace runs on yet, so nothing about it can change."""


# Ceiling on how long the parallel browser-support probes may take to join.
# Must stay above latchkey's own ``services info`` timeout so a stalled probe
# resolves the way it does on its own (degrading to "unknown") instead of
# failing the whole settings page on the join.
_BROWSER_SUPPORT_PROBE_EXIT_TIMEOUT_SECONDS: Final[float] = 30.0


# CLEANUP: delete in phase 14 of specs/web-desktop-consolidation/spec.md with the backend's own
# operations (owner_operations.py).
def probe_services_info(
    latchkey: Latchkey,
    service_names: Sequence[str],
) -> dict[str, LatchkeyServiceInfo]:
    """Read ``latchkey services info`` for several services at once.

    How a service is signed in to (``is_browser_auth_supported``) and what
    credentials it asks for (``set_credentials_example``) are only known from
    this call, and it is one subprocess per service, so the probes run on a
    thread each (they are independent, and each writes its own key) rather than
    adding up in series on a page's critical path. ``--offline`` keeps every
    probe a local lookup. A service whose probe did not report (``None``) is
    absent from the result, so callers decide what an unknown service
    defaults to instead of mistaking a guess for latchkey's answer.
    """
    service_info_by_name: dict[str, LatchkeyServiceInfo] = {}

    def _probe_one_service(service_name: str) -> None:
        info = latchkey.services_info(service_name, is_offline=True)
        if info is not None:
            service_info_by_name[service_name] = info

    concurrency_group = ConcurrencyGroup(
        name="connectors-browser-support",
        exit_timeout_seconds=_BROWSER_SUPPORT_PROBE_EXIT_TIMEOUT_SECONDS,
    )
    with concurrency_group:
        for service_name in service_names:
            concurrency_group.start_new_thread(
                target=_probe_one_service,
                args=(service_name,),
                name=f"browser-support-{service_name}",
            )
    return service_info_by_name


def probe_system_browser_login_support(latchkey: Latchkey, service_name: str) -> bool:
    """Whether the service's sign-in can run in the user's own browser, read off an offline ``services info`` probe.

    Latchkey reads the capability off a built-in service's session or, for a
    custom service, off the login flow it was registered with in the probed
    store, so the probe needs no network. A probe that does not answer reads as
    ``False``: a sign-in in the browser latchkey controls works for every
    browser-capable service, whereas latchkey refuses ``--system`` for a
    service that lacks the capability.
    """
    info = latchkey.services_info(service_name, is_offline=True)
    return info is not None and info.is_system_browser_login_supported


# Remembered per service for the life of the process: the probe is one
# subprocess per service, and a catalog describes every service it names. Only
# a probe that reported is stored: one that timed out is retried on the next
# read rather than remembered as a guess about how the service connects.
# CLEANUP: delete this cache and ``clear_service_sign_in_options_cache`` in phase 14 of
# specs/web-desktop-consolidation/spec.md with the backend's own operations (owner_operations.py).
_DESCRIPTION_BY_SERVICE: Final[dict[str, ServiceDescription]] = {}
_DESCRIPTION_LOCK: Final[threading.Lock] = threading.Lock()


def clear_service_sign_in_options_cache() -> None:
    """Forget how services connect, so the next probe asks latchkey again.

    The answers are fixed for a given latchkey binary, so the only things that
    invalidate them are that binary changing under a running process, and a
    test swapping in a different latchkey.
    """
    with _DESCRIPTION_LOCK:
        _DESCRIPTION_BY_SERVICE.clear()


# CLEANUP: delete in phase 14 of specs/web-desktop-consolidation/spec.md with the backend's own
# operations (owner_operations.py).
def probe_service_descriptions(
    latchkey: Latchkey,
    service_names: Sequence[str],
) -> dict[str, ServiceDescription]:
    """How each service connects, probing only the ones not already known.

    A service missing from the result is one whose probe did not report; the
    caller decides what that defaults to.
    """
    with _DESCRIPTION_LOCK:
        unknown = tuple(name for name in service_names if name not in _DESCRIPTION_BY_SERVICE)
    if unknown:
        probed = probe_services_info(latchkey, unknown)
        for service_name in unknown:
            if service_name not in probed:
                logger.debug("No services-info probe for {}; assuming its browser sign-in", service_name)
        with _DESCRIPTION_LOCK:
            for service_name, info in probed.items():
                _DESCRIPTION_BY_SERVICE[service_name] = ServiceDescription(
                    auth_options=info.auth_options,
                    is_system_browser_login_supported=info.is_system_browser_login_supported,
                    set_credentials_example=info.set_credentials_example,
                )
    with _DESCRIPTION_LOCK:
        return {
            service_name: _DESCRIPTION_BY_SERVICE[service_name]
            for service_name in service_names
            if service_name in _DESCRIPTION_BY_SERVICE
        }


# CLEANUP: delete in phase 14 of specs/web-desktop-consolidation/spec.md with the backend's own
# operations (owner_operations.py).
def disconnect_account(latchkey: Latchkey, service_name: str, account: str) -> bool:
    """Clear one account's stored credentials for ``service_name``.

    Runs ``latchkey auth clear <service> --account <account>`` (the default
    account is addressed with the empty string). Returns ``True`` when the
    store is then seen to hold no account of the service at all -- what lets
    the caller deregister a custom service its last account just left.
    Raises :class:`PermissionOverviewError` if the clear command fails.
    """
    is_success, detail = latchkey.auth_clear(service_name, account=account)
    if not is_success:
        raise PermissionOverviewError(f"Could not disconnect account '{account or 'default'}': {detail}")
    remaining_info = latchkey.services_info(service_name, is_offline=True)
    # The clear itself already succeeded, so a follow-up probe that does not
    # answer is not a failed sign-out; it reads as "accounts may remain",
    # because the one thing the answer decides -- dropping the service's
    # registration -- would strand every account the probe could not see.
    return remaining_info is not None and len(remaining_info.accounts) == 0


def parse_workspace_permission(permission_name: str) -> tuple[str, str | None] | None:
    """Split a ``minds-workspaces-*`` permission into ``(verb_permission, target)``.

    ``target`` is ``None`` for an all-workspaces grant (a broad verb name) and the
    target workspace agent id for a per-target grant. Returns ``None`` for any name
    that is not a well-formed workspace verb, so unrelated ``latchkey-self``
    permissions (baseline / accounts / file-sharing) are ignored. Matching is by
    the known verb names (not naive ``-`` splitting) because verb names such as
    ``minds-workspaces-backups-export`` themselves contain hyphens.
    """
    if not permission_name.startswith(WORKSPACE_PERMISSION_PREFIX):
        return None
    if permission_name in _WORKSPACE_VERB_BY_PERMISSION:
        return permission_name, None
    for verb_permission in _TARGETED_WORKSPACE_VERB_PERMISSIONS:
        prefix = f"{verb_permission}-"
        if permission_name.startswith(prefix):
            target = permission_name[len(prefix) :]
            if target:
                return verb_permission, target
    return None


def resolve_workspace_host_id(
    backend_resolver: BackendResolverInterface,
    workspace_agent_id: str,
) -> HostId | None:
    """Resolve a workspace agent id to its :class:`HostId`, or ``None`` if unknown."""
    try:
        parsed = AgentId(workspace_agent_id)
    except ValueError:
        return None
    info = backend_resolver.get_agent_display_info(parsed)
    if info is None:
        return None
    try:
        return HostId(info.host_id)
    except ValueError:
        return None


# CLEANUP: delete in phase 14 of specs/web-desktop-consolidation/spec.md with the backend's own
# operations (owner_operations.py).
def _revoke_service_account_at_path(
    gateway_client: LatchkeyGatewayClient,
    services_catalog: ServicesCatalog,
    permissions_file_path: Path,
    service_name: str,
    account: str,
    # whether any rule was there to delete
) -> bool:
    """Delete every rule of ``permissions_file_path`` that grants ``account`` of ``service_name``.

    The rules to delete are the ones :meth:`ServicesCatalog.list_service_account_grants`
    resolves to this (service, account) pair, so the keys come from the file
    itself instead of being reconstructed from a naming convention. Other
    accounts of the same service, and every other rule, are untouched. The
    generated schema behind each deleted key is left in the file: it is inert
    once unreferenced, and a later re-grant overwrites it by name.
    """
    config = gateway_client.get_permissions_config(permissions_file_path)
    rule_keys = tuple(
        grant.rule_key
        for grant in services_catalog.list_service_account_grants(config)
        if grant.service_name == service_name and grant.account == account
    )
    for rule_key in rule_keys:
        gateway_client.delete_permission_rule(permissions_file_path, rule_key)
    return bool(rule_keys)


# CLEANUP: delete in phase 14 of specs/web-desktop-consolidation/spec.md with the backend's own
# operations (owner_operations.py).
def revoke_service_account_for_workspace(
    backend_resolver: BackendResolverInterface,
    gateway_client: LatchkeyGatewayClient,
    services_catalog: ServicesCatalog,
    latchkey: Latchkey,
    workspace_agent_id: str,
    service_name: str,
    account: str,
    push_permissions_to_machine: Callable[[str], None],
) -> None:
    """Remove one account's grants for ``service_name`` from the given workspace's host file.

    When any grant was there, the edited policy is then pushed to the
    workspace's own machine, and this does not return until it lands there. An
    account that holds nothing leaves the file as it is and pushes nothing.

    Raises :class:`PermissionOverviewError` for an unknown service or an
    unresolvable workspace, and :class:`MachineOperationError` when the machine
    would not take the policy.
    """
    if not services_catalog.get(service_name):
        raise PermissionOverviewError(f"Unknown service '{service_name}'.")
    host_id = resolve_workspace_host_id(backend_resolver, workspace_agent_id)
    if host_id is None:
        raise WorkspaceHostUnresolvedError(
            f"Could not resolve host for workspace '{workspace_agent_id}'; cannot revoke.",
        )
    is_policy_changed = _revoke_service_account_at_path(
        gateway_client,
        services_catalog,
        permissions_path_for_host(latchkey.plugin_data_dir, host_id),
        service_name,
        account,
    )
    if is_policy_changed:
        push_permissions_to_machine(workspace_agent_id)
