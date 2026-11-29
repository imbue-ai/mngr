"""The policy a computer keeps of its own for a host whose machine keeps a policy of its own.

A machine that changes its state through its doorway's operations holds grants
for third-party services, and nothing else. What a workspace may use of one of
the user's computers is that computer's to decide and to keep: sharing a path
of it, running a command on it, sending a service's requests out through it,
and calling the API an embedder serves from it. The computer's gateway checks
every request the machine forwards against a file of the computer's own, the
host's ``latchkey_permissions.json`` here, which is never read from the machine
and never sent to it
(:func:`~imbue.mngr_latchkey.remote.credentials.is_host_policy_this_computers_own`).

A machine that held such grants in its own policy before they became each
computer's answers them once more, as a fragment of a policy. Each computer
takes its own part of the fragment into its file the first time it meets the
machine, and records that it did (:func:`take_over_computer_policy`). The file
it had until then was a copy of the machine's whole policy, so the same step
drops from it everything that is not this computer's: the grants for
third-party services, and the grants that name another computer.
"""

from collections.abc import Sequence
from pathlib import Path

from loguru import logger

from imbue.imbue_common.pure import pure
from imbue.mngr.primitives import HostId
from imbue.mngr.utils.file_utils import atomic_write
from imbue.mngr_latchkey.baseline_permissions import COMPUTER_BASELINE_PERMISSIONS
from imbue.mngr_latchkey.baseline_permissions import SCOPE_LATCHKEY_SELF
from imbue.mngr_latchkey.baseline_permissions import SCOPE_MINDS_API_PROXY_PER_AGENT_UNAUTHORIZED
from imbue.mngr_latchkey.desktop_egress import list_desktop_egress_grants
from imbue.mngr_latchkey.devices import DesktopDeviceId
from imbue.mngr_latchkey.file_sharing import parse_file_sharing_permission
from imbue.mngr_latchkey.migrations.runner import CURRENT_PERMISSIONS_FORMAT_VERSION
from imbue.mngr_latchkey.remote.credentials import POLICY_ROUTE_OPERATION
from imbue.mngr_latchkey.remote.credentials import operations_named_by_machine
from imbue.mngr_latchkey.remote_execution import parse_remote_execution_permission
from imbue.mngr_latchkey.store import LatchkeyPermissionsConfig
from imbue.mngr_latchkey.store import LatchkeyStoreError
from imbue.mngr_latchkey.store import computer_policy_record_path
from imbue.mngr_latchkey.store import host_policy_lock
from imbue.mngr_latchkey.store import load_permissions
from imbue.mngr_latchkey.store import permissions_path_for_host
from imbue.mngr_latchkey.store import save_permissions
from imbue.mngr_latchkey.store import write_permissions_format_version


class HostPolicyNotComputersOwnError(LatchkeyStoreError):
    """Raised when a host's policy is to be made this computer's own though its machine keeps no policy of its own.

    The file such a host has here is the only copy of its policy, or a copy
    of the whole policy its machine takes from a computer: rewriting it as
    this computer's own would delete the grants it holds for everything else.
    """

    def __init__(self, host_id: HostId) -> None:
        self.host_id = host_id
        super().__init__(
            f"The policy this computer keeps for host {host_id} was not made its own: the host's machine was not "
            f"found to name the operation {POLICY_ROUTE_OPERATION}, so the file is not this computer's alone"
        )


@pure
def is_computer_own_permission(
    permission_name: str,
    device_id: DesktopDeviceId,
    # What the names of the permissions for the embedder's own API start with. They name no computer, and each
    # computer keeps its own.
    embedder_api_permission_prefixes: tuple[str, ...],
) -> bool:
    """Whether a permission of the rule for the gateway's own routes is ``device_id``'s to keep.

    A grant for a path of that computer or for commands on it, and any grant
    for an embedder's own API. A grant that names another computer is that
    computer's, and a baseline permission is nobody's grant.
    """
    file_sharing_grant = parse_file_sharing_permission(permission_name)
    if file_sharing_grant is not None:
        return file_sharing_grant.device_id == device_id
    remote_execution_grant = parse_remote_execution_permission(permission_name)
    if remote_execution_grant is not None:
        return remote_execution_grant.device_id == device_id
    return permission_name.startswith(embedder_api_permission_prefixes)


@pure
def select_computer_grants(
    config: LatchkeyPermissionsConfig, device_id: DesktopDeviceId, embedder_api_permission_prefixes: tuple[str, ...]
) -> LatchkeyPermissionsConfig:
    """The part of ``config`` that is ``device_id``'s own, as rules and the schemas they name.

    Its permissions of the rule for the gateway's own routes
    (:func:`is_computer_own_permission`), with the definition of each and of
    every such permission the policy still defines and no longer grants, which
    is what lets one be turned on again. And the rules that let it send a
    service's requests out, each with the definition of the scope it composes
    when the policy holds one.
    """
    own_permissions = tuple(
        dict.fromkeys(
            permission
            for rule in config.rules
            for permission in rule.get(SCOPE_LATCHKEY_SELF, [])
            if is_computer_own_permission(permission, device_id, embedder_api_permission_prefixes)
        )
    )
    own_egress_grants = tuple(
        grant for grant in list_desktop_egress_grants(config) if grant.device_id == str(device_id)
    )
    schema_names = (
        *(
            name
            for name in config.schemas
            if is_computer_own_permission(name, device_id, embedder_api_permission_prefixes)
        ),
        *(grant.rule_key for grant in own_egress_grants),
        *(grant.scope for grant in own_egress_grants),
    )
    rules: list[dict[str, list[str]]] = [{SCOPE_LATCHKEY_SELF: list(own_permissions)}] if own_permissions else []
    for grant in own_egress_grants:
        rules.extend({grant.rule_key: list(rule[grant.rule_key])} for rule in config.rules if grant.rule_key in rule)
    return LatchkeyPermissionsConfig(
        rules=tuple(rules),
        schemas={name: config.schemas[name] for name in dict.fromkeys(schema_names) if name in config.schemas},
    )


@pure
def build_computer_policy(
    # The file the computer keeps for the host as it stands, or ``None`` when it has none.
    existing: LatchkeyPermissionsConfig | None,
    # Policies to take this computer's own part from, in the order their grants are kept.
    # CLEANUP: take that part from ``existing`` alone, and drop this parameter with the merge of several sources
    # below, in phase 14 of specs/web-desktop-consolidation/spec.md, once no machine answers the grants it held
    # before the split (see :func:`take_over_computer_policy`). The baseline, the host's agents and the
    # selection of this computer's own grants (:func:`select_computer_grants`) stay.
    grant_sources: Sequence[LatchkeyPermissionsConfig],
    device_id: DesktopDeviceId,
    embedder_api_permission_prefixes: tuple[str, ...],
) -> LatchkeyPermissionsConfig:
    """The policy ``device_id`` keeps of its own: the baseline, the host's agents, and its own grants.

    The list of the host's agents is kept from ``existing`` as it is found
    there; every other part of ``existing`` is kept only as far as it is this
    computer's own, since until now the file was a copy of the machine's.
    """
    selected = tuple(
        select_computer_grants(source, device_id, embedder_api_permission_prefixes) for source in grant_sources
    )
    own_permissions = tuple(
        dict.fromkeys(
            permission
            for fragment in selected
            for rule in fragment.rules
            for permission in rule.get(SCOPE_LATCHKEY_SELF, [])
        )
    )
    egress_rules: dict[str, list[str]] = {}
    for fragment in selected:
        for rule in fragment.rules:
            for rule_key, permissions in rule.items():
                if rule_key != SCOPE_LATCHKEY_SELF:
                    egress_rules.setdefault(rule_key, list(permissions))
    schemas = dict(COMPUTER_BASELINE_PERMISSIONS.schemas)
    agents_schema = None if existing is None else existing.schemas.get(SCOPE_MINDS_API_PROXY_PER_AGENT_UNAUTHORIZED)
    if agents_schema is not None:
        schemas[SCOPE_MINDS_API_PROXY_PER_AGENT_UNAUTHORIZED] = agents_schema
    for fragment in selected:
        for name, schema in fragment.schemas.items():
            schemas.setdefault(name, schema)
    return LatchkeyPermissionsConfig(
        rules=(
            *(
                {**rule, SCOPE_LATCHKEY_SELF: [*rule[SCOPE_LATCHKEY_SELF], *own_permissions]}
                if SCOPE_LATCHKEY_SELF in rule
                else rule
                for rule in COMPUTER_BASELINE_PERMISSIONS.rules
            ),
            *({rule_key: permissions} for rule_key, permissions in egress_rules.items()),
        ),
        schemas=schemas,
    )


def has_taken_over_computer_policy(data_dir: Path, host_id: HostId) -> bool:
    """Whether this computer has made the policy it keeps for ``host_id`` its own."""
    return computer_policy_record_path(data_dir, host_id).is_file()


def take_over_computer_policy(
    data_dir: Path,
    host_id: HostId,
    device_id: DesktopDeviceId,
    # What the machine's policy held for the user's computers before those grants became each computer's own, or
    # ``None`` for a machine that never held any.
    # CLEANUP: drop this parameter, and the second source of grants it makes in the function below, in phase 14
    # of specs/web-desktop-consolidation/spec.md, which deletes the file a machine answers it from
    # (``device_grants_before_split.json``). The takeover of the file this computer had stays, and so does the
    # record that it was done (:func:`has_taken_over_computer_policy`).
    grants_before_split: LatchkeyPermissionsConfig | None,
    embedder_api_permission_prefixes: tuple[str, ...],
) -> None:
    """Make the policy this computer keeps for ``host_id`` its own, once.

    The file becomes the baseline a computer's policy has, the host's agents
    as the file listed them, and this computer's own grants: the ones the file
    held, and the ones ``grants_before_split`` holds. A record beside it says
    this was done, so a later call changes nothing and a grant turned off
    since is not brought back from the machine's fragment.

    Only for a host whose machine named the operation that says it keeps a
    policy of its own, at this computer's last read of it. The record of the
    takeover is not what is asked: it says the same of every host once it is
    written.

    The file is held from the look at the record to the write of it
    (:func:`~imbue.mngr_latchkey.store.host_policy_lock`): a writer of the
    host's agents that read the file before this rewrote it would otherwise
    write the machine's whole policy back, with the record already saying the
    file is this computer's own.

    Raises:
        HostPolicyNotComputersOwnError: when the host's machine did not name
            that operation. Nothing was written.
        LatchkeyStoreError: when the file or the record of what the machine
            named cannot be read, the file or the record of the takeover
            cannot be written, or the file is still being changed by
            something else when the wait runs out.
    """
    with host_policy_lock(data_dir, host_id):
        _take_over_computer_policy_holding_the_file(
            data_dir, host_id, device_id, grants_before_split, embedder_api_permission_prefixes
        )


def _take_over_computer_policy_holding_the_file(
    data_dir: Path,
    host_id: HostId,
    device_id: DesktopDeviceId,
    grants_before_split: LatchkeyPermissionsConfig | None,
    embedder_api_permission_prefixes: tuple[str, ...],
) -> None:
    """:func:`take_over_computer_policy`, for a caller that holds the host's file."""
    if has_taken_over_computer_policy(data_dir, host_id):
        return
    if POLICY_ROUTE_OPERATION not in operations_named_by_machine(data_dir, host_id):
        raise HostPolicyNotComputersOwnError(host_id)
    path = permissions_path_for_host(data_dir, host_id)
    existing = load_permissions(path) if path.is_file() else None
    grant_sources = tuple(source for source in (existing, grants_before_split) if source is not None)
    policy = build_computer_policy(existing, grant_sources, device_id, embedder_api_permission_prefixes)
    try:
        save_permissions(path, policy)
    except OSError as e:
        raise LatchkeyStoreError(f"Failed to write this computer's policy for host {host_id} at {path}: {e}") from e
    write_permissions_format_version(data_dir, host_id, CURRENT_PERMISSIONS_FORMAT_VERSION)
    try:
        atomic_write(computer_policy_record_path(data_dir, host_id), "")
    except OSError as e:
        raise LatchkeyStoreError(f"Failed to record this computer's policy for host {host_id} as its own: {e}") from e
    logger.info("Made the policy this computer keeps for host {} its own", host_id)
