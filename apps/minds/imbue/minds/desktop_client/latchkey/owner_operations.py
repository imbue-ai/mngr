"""The owner's operations, carried out by this computer for a machine that runs no doorway.

A doorway carries out each operation on the machine it runs on
(specs/web-desktop-consolidation/phase_8_owner_operations.md). For a machine
with none, the desktop's backend carries the same operation out by the path it
has: for a workspace on this computer it edits this computer's own store and
the host's policy file, and for a remote machine it edits this computer's copy
of the machine and pushes the change, the policy on the condition that the
machine still holds the one the copy was read from.

Each function here is one operation. It answers what the doorway's operation
answers, and refuses with :class:`OperationRefusedError`, whose code and status
are the doorway's. A machine that cannot be reached raises what the machine
exchange raises (:class:`MachineOperationError`), which the route answers as
the machine pass-through does.
"""

# CLEANUP: delete the operations of this module in phase 14 of specs/web-desktop-consolidation/spec.md, once
# every machine runs a doorway that carries its own operations out. The browser sign-in (sign_in.py) stays,
# and with it what it takes from here: the context, the refusal and its codes, and the host of a workspace.

from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from enum import auto
from typing import Final
from typing import assert_never

import httpx2
from loguru import logger
from pydantic import ConfigDict
from pydantic import Field
from pydantic import JsonValue

from imbue.imbue_common.enums import UpperCaseStrEnum
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.minds.desktop_client.backend_resolver import BackendResolverInterface
from imbue.minds.desktop_client.latchkey.handlers.recovery import maybe_recover_host_permissions
from imbue.minds.desktop_client.latchkey.latchkey_access import LatchkeyAccess
from imbue.minds.desktop_client.latchkey.machine_latchkey import is_machine_store_of_its_own
from imbue.minds.desktop_client.latchkey.machine_latchkey import machine_latchkey_for_host
from imbue.minds.desktop_client.latchkey.machine_latchkey import services_catalog_for_machine
from imbue.minds.desktop_client.latchkey.machine_operations import MachineOperator
from imbue.minds.desktop_client.latchkey.machine_state import MachineCatalog
from imbue.minds.desktop_client.latchkey.machine_state import MachineSnapshot
from imbue.minds.desktop_client.latchkey.machine_state import PolicyFormatState
from imbue.minds.desktop_client.latchkey.machine_state import ServiceDescription
from imbue.minds.desktop_client.latchkey.machine_state import build_catalog_registration
from imbue.minds.desktop_client.latchkey.machine_state import build_machine_catalog
from imbue.minds.desktop_client.latchkey.machine_state import build_machine_snapshot
from imbue.minds.desktop_client.latchkey.machine_state import describe_sign_in
from imbue.minds.desktop_client.latchkey.machine_state import policy_format_state
from imbue.minds.desktop_client.latchkey.pending_requests import PendingRequestsInterface
from imbue.minds.desktop_client.latchkey.permission_overview import disconnect_account
from imbue.minds.desktop_client.latchkey.permission_overview import probe_service_descriptions
from imbue.minds.desktop_client.latchkey.permission_overview import resolve_workspace_host_id
from imbue.minds.desktop_client.latchkey.permission_overview import revoke_service_account_for_workspace
from imbue.minds.desktop_client.latchkey.permission_toggles import apply_connector_toggle
from imbue.minds.desktop_client.latchkey.permission_toggles import read_workspace_desktop_egress_routes
from imbue.mngr.primitives import HostId
from imbue.mngr_latchkey.account_scopes import build_account_grant
from imbue.mngr_latchkey.account_scopes import list_account_grants
from imbue.mngr_latchkey.core import CredentialStatus
from imbue.mngr_latchkey.core import Latchkey
from imbue.mngr_latchkey.core import read_registered_services
from imbue.mngr_latchkey.credential_commands import CredentialCommandError
from imbue.mngr_latchkey.credential_commands import build_credential_command_argv
from imbue.mngr_latchkey.credential_commands import describe_credential_command_failure
from imbue.mngr_latchkey.custom_services import CustomServiceError
from imbue.mngr_latchkey.custom_services import LoginFlow
from imbue.mngr_latchkey.custom_services import McpParams
from imbue.mngr_latchkey.custom_services import build_custom_service_registration
from imbue.mngr_latchkey.custom_services import custom_service_credential_header
from imbue.mngr_latchkey.custom_services import custom_service_name
from imbue.mngr_latchkey.custom_services import is_custom_service_name
from imbue.mngr_latchkey.custom_services import is_same_custom_service_description
from imbue.mngr_latchkey.custom_services import readable_custom_service_entries
from imbue.mngr_latchkey.custom_services import validate_credential_header
from imbue.mngr_latchkey.custom_services import validate_domain
from imbue.mngr_latchkey.custom_services import validate_login_flow
from imbue.mngr_latchkey.custom_services import validate_mcp_login_on_domain
from imbue.mngr_latchkey.custom_services import validate_scheme
from imbue.mngr_latchkey.mcp_metadata import McpLoginVerdictKind
from imbue.mngr_latchkey.mcp_metadata import describe_published_authorization_servers
from imbue.mngr_latchkey.mcp_metadata import verify_mcp_login
from imbue.mngr_latchkey.remote.credentials import host_policy_path_to_show
from imbue.mngr_latchkey.remote.credentials import read_host_policy_format_version
from imbue.mngr_latchkey.services_catalog import ServicePermissionInfo
from imbue.mngr_latchkey.services_catalog import ServicesCatalog
from imbue.mngr_latchkey.store import permissions_path_for_host


class OperationErrorCode(UpperCaseStrEnum):
    """Why an operation was refused. A client acts on the code and words its own sentence from it."""

    BAD_REQUEST = auto()
    NOT_FOUND = auto()
    UNKNOWN_SERVICE = auto()
    UNKNOWN_REQUEST = auto()
    ACCOUNT_NOT_STORED = auto()
    SERVICE_EXISTS = auto()
    SERVICE_IN_USE = auto()
    POLICY_FORMAT_OLD = auto()
    POLICY_FORMAT_NEWER = auto()
    NOT_THIS_MACHINE = auto()
    CREDENTIALS_REFUSED = auto()
    CREDENTIALS_UNUSABLE = auto()
    LOGIN_MISMATCH = auto()
    INVALID_DOMAIN = auto()
    INVALID_ROUTE = auto()
    BUNDLE_UNREADABLE = auto()
    INTERNAL_ERROR = auto()
    STORE_UNAVAILABLE = auto()
    SIGN_IN_CANCELLED = auto()
    SIGN_IN_FAILED = auto()
    SIGN_IN_ACCOUNT_UNKNOWN = auto()
    OPERATION_OWNED_BY_MACHINE = auto()
    PERMISSION_SERVICE_NOT_RUNNING = auto()


OPERATION_ERROR_STATUS: Final[Mapping[OperationErrorCode, int]] = {
    OperationErrorCode.BAD_REQUEST: 400,
    OperationErrorCode.NOT_FOUND: 404,
    OperationErrorCode.UNKNOWN_SERVICE: 404,
    OperationErrorCode.UNKNOWN_REQUEST: 404,
    OperationErrorCode.ACCOUNT_NOT_STORED: 409,
    OperationErrorCode.SERVICE_EXISTS: 409,
    OperationErrorCode.SERVICE_IN_USE: 409,
    OperationErrorCode.POLICY_FORMAT_OLD: 409,
    OperationErrorCode.POLICY_FORMAT_NEWER: 409,
    OperationErrorCode.NOT_THIS_MACHINE: 409,
    OperationErrorCode.SIGN_IN_CANCELLED: 409,
    OperationErrorCode.OPERATION_OWNED_BY_MACHINE: 409,
    OperationErrorCode.CREDENTIALS_REFUSED: 422,
    OperationErrorCode.CREDENTIALS_UNUSABLE: 422,
    OperationErrorCode.LOGIN_MISMATCH: 422,
    OperationErrorCode.INVALID_DOMAIN: 422,
    OperationErrorCode.INVALID_ROUTE: 422,
    OperationErrorCode.BUNDLE_UNREADABLE: 422,
    OperationErrorCode.SIGN_IN_FAILED: 422,
    OperationErrorCode.SIGN_IN_ACCOUNT_UNKNOWN: 422,
    OperationErrorCode.INTERNAL_ERROR: 500,
    OperationErrorCode.STORE_UNAVAILABLE: 503,
    OperationErrorCode.PERMISSION_SERVICE_NOT_RUNNING: 503,
}


class OperationRefusedError(Exception):
    """Raised when an operation is refused; carries what the answer's body holds."""

    def __init__(
        self,
        code: OperationErrorCode,
        message: str,
        # What latchkey itself said, when it said anything.
        detail: str | None = None,
        # What this refusal's body carries beside the fields every refusal has.
        extra: Mapping[str, JsonValue] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.detail = detail
        self.extra: Mapping[str, JsonValue] = {} if extra is None else extra


class WorkspaceUnknownError(Exception):
    """Raised when an operation names a workspace whose host this app has not located."""


class OperationContext(FrozenModel):
    """Everything an operation reaches this computer and a workspace's machine through."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    access: LatchkeyAccess = Field(description="This computer's latchkey and its gateway's client")
    backend_resolver: BackendResolverInterface = Field(description="Maps a workspace to the host it runs on")
    machine_operator: MachineOperator | None = Field(
        description="Reads and pushes to a remote workspace's machine; None in an app that can reach no machine"
    )
    device_id: str = Field(description="This computer's device id; empty when the app was built without one")
    pending_requests: PendingRequestsInterface | None = Field(
        description=(
            "Lists the pending requests, whose opaque targets a host's missing policy file is put back from; "
            "None in an app that holds none"
        )
    )


class CredentialCheck(FrozenModel):
    """Whether one stored account still works."""

    account: str = Field(description="The account's name")
    status: str = Field(description="VALID, INVALID or UNKNOWN")


class ServiceLoginRequest(FrozenModel):
    """A browser sign-in, as a request to register a service names one."""

    url: str = Field(description="The page the sign-in opens")
    flow: LoginFlow = Field(description="The flow latchkey runs there")
    flow_params: dict[str, JsonValue] = Field(description="The flow's own parameters, keyed as latchkey keys them")


def require_host_id(context: OperationContext, workspace_agent_id: str) -> HostId:
    """The host a workspace runs on.

    Raises:
        WorkspaceUnknownError: when the app has not located it.
    """
    host_id = resolve_workspace_host_id(context.backend_resolver, workspace_agent_id)
    if host_id is None:
        raise WorkspaceUnknownError(f"Could not resolve the host of workspace '{workspace_agent_id}'.")
    return host_id


def _machine_catalog(context: OperationContext, machine_latchkey: Latchkey) -> ServicesCatalog:
    return services_catalog_for_machine(context.access.services_catalog, machine_latchkey)


def _build_catalog(context: OperationContext, machine_latchkey: Latchkey) -> MachineCatalog:
    infos_by_service_name = _machine_catalog(context, machine_latchkey).as_mapping()
    # A registered service is described by its own registration, which only the machine's store holds.
    described_service_names = tuple(
        name for name, infos in infos_by_service_name.items() if infos and not is_custom_service_name(name)
    )
    return build_machine_catalog(
        infos_by_service_name=infos_by_service_name,
        registered_services=read_registered_services(machine_latchkey.latchkey_directory),
        description_by_service_name=probe_service_descriptions(context.access.latchkey, described_service_names),
    )


def build_snapshot_from_copies(context: OperationContext, host_id: HostId) -> MachineSnapshot:
    """The snapshot of a host as this computer's copies of it stand."""
    latchkey = context.access.latchkey
    data_dir = latchkey.plugin_data_dir
    machine_latchkey = machine_latchkey_for_host(latchkey, host_id)
    config = context.access.gateway_client.get_permissions_config(host_policy_path_to_show(data_dir, host_id))
    return build_machine_snapshot(
        config=config,
        permissions_format_version=read_host_policy_format_version(data_dir, host_id),
        accounts_by_service=machine_latchkey.auth_list(is_offline=True),
        route_by_service_name=read_workspace_desktop_egress_routes(
            data_dir, host_id, config, _machine_catalog(context, machine_latchkey).as_mapping()
        ),
        is_store_shared=not is_machine_store_of_its_own(latchkey, machine_latchkey),
        catalog_version=_build_catalog(context, machine_latchkey).version,
    )


# CLEANUP: delete with the routes of ui_api_machine.py, in phase 14 of specs/web-desktop-consolidation/spec.md.
def _refuse_a_machine_that_keeps_its_own_policy(context: OperationContext, workspace_agent_id: str) -> None:
    """Refuse an operation on a workspace whose machine keeps a policy of its own.

    The file this computer keeps for such a machine holds this computer's own
    grants and nothing of the machine's, so an operation answered or carried
    out from it would show and change the wrong policy. The page chose this
    backend by a status of the doorway read before the machine named its
    operations, and the code tells it to read the status again.
    """
    operator = context.machine_operator
    if operator is not None and operator.host_with_own_policy(workspace_agent_id) is not None:
        raise OperationRefusedError(
            OperationErrorCode.OPERATION_OWNED_BY_MACHINE,
            "The machine keeps its own policy, and its doorway carries this operation out.",
        )


def _read_machine(context: OperationContext, workspace_agent_id: str) -> None:
    if context.machine_operator is not None:
        context.machine_operator.read(workspace_agent_id)
    # After the read, which may be the first to find that the machine keeps a policy of its own.
    _refuse_a_machine_that_keeps_its_own_policy(context, workspace_agent_id)


def read_snapshot(context: OperationContext, workspace_agent_id: str) -> MachineSnapshot:
    """``snapshot``: what the workspace's machine holds, read from it now."""
    host_id = require_host_id(context, workspace_agent_id)
    _read_machine(context, workspace_agent_id)
    return build_snapshot_from_copies(context, host_id)


def read_catalog(context: OperationContext, workspace_agent_id: str) -> MachineCatalog:
    """``catalog``: what the latchkey of the workspace's machine supports, from this computer's copy of it."""
    host_id = require_host_id(context, workspace_agent_id)
    return _build_catalog(context, machine_latchkey_for_host(context.access.latchkey, host_id))


def _refuse_unless_policy_is_current(context: OperationContext, host_id: HostId) -> None:
    state = policy_format_state(read_host_policy_format_version(context.access.latchkey.plugin_data_dir, host_id))
    match state:
        case PolicyFormatState.CURRENT:
            return
        case PolicyFormatState.OLD:
            raise OperationRefusedError(
                OperationErrorCode.POLICY_FORMAT_OLD,
                "The machine's policy is in an older format, which has to be brought up to date first.",
            )
        case PolicyFormatState.NEWER:
            raise OperationRefusedError(
                OperationErrorCode.POLICY_FORMAT_NEWER,
                "The machine's policy is in a newer format than this app writes.",
            )
        case _ as unreachable:
            assert_never(unreachable)


def _carry_policy_edit(
    context: OperationContext,
    workspace_agent_id: str,
    host_id: HostId,
    # Edits this computer's copy of the policy and pushes it with the function it is handed.
    edit: Callable[[Callable[[str], None]], None],
) -> None:
    """Make one edit of a workspace's policy and carry it to its machine, refusing a policy this build does not write."""
    operator = context.machine_operator
    if operator is None:
        _refuse_unless_policy_is_current(context, host_id)
        edit(lambda agent_id: None)
        return
    operator.read_unless_copies_are_current(workspace_agent_id)
    _refuse_a_machine_that_keeps_its_own_policy(context, workspace_agent_id)
    _refuse_unless_policy_is_current(context, host_id)
    operator.carry_policy_edit(workspace_agent_id, lambda: edit(operator.push_permissions))


def _stored_accounts(machine_latchkey: Latchkey, service_name: str) -> frozenset[str]:
    """The accounts stored for a service.

    Raises:
        LatchkeyAuthListError: when they cannot be listed. An operation that
            took that for none stored would remove a service that is in use.
    """
    return frozenset(entry.account for entry in machine_latchkey.read_auth_list(is_offline=True).get(service_name, ()))


def _require_known_service(catalog: ServicesCatalog, service_name: str) -> None:
    if not catalog.get(service_name):
        raise OperationRefusedError(OperationErrorCode.UNKNOWN_SERVICE, f"No service is named '{service_name}'.")


def add_credentials(
    context: OperationContext,
    workspace_agent_id: str,
    service_name: str,
    account: str,
    values: Mapping[str, JsonValue],
) -> MachineSnapshot:
    """``credentials/add`` with typed values: store them as one account of one service, and check that it works.

    The values are the user's credentials: neither they nor the command they
    fill are logged.
    """
    host_id = require_host_id(context, workspace_agent_id)
    _read_machine(context, workspace_agent_id)
    machine_latchkey = machine_latchkey_for_host(context.access.latchkey, host_id)
    _require_known_service(_machine_catalog(context, machine_latchkey), service_name)
    service_info = machine_latchkey.services_info(service_name, is_offline=True)
    if service_info is None:
        # An account can be stored for a service latchkey serves, and not only for one the catalog describes.
        raise OperationRefusedError(OperationErrorCode.UNKNOWN_SERVICE, f"Latchkey does not serve '{service_name}'.")
    _sign_in, parsed_command = describe_sign_in(
        service_name,
        ServiceDescription(
            auth_options=service_info.auth_options,
            is_system_browser_login_supported=service_info.is_system_browser_login_supported,
            set_credentials_example=service_info.set_credentials_example,
        ),
        custom_service_credential_header(read_registered_services(machine_latchkey.latchkey_directory), service_name),
    )
    if parsed_command is None:
        raise OperationRefusedError(OperationErrorCode.BAD_REQUEST, f"'{service_name}' takes no typed credentials.")
    not_taken = sorted(set(values) - {parameter.name for parameter in parsed_command.parameters})
    if not_taken:
        raise OperationRefusedError(
            OperationErrorCode.BAD_REQUEST, f"The service takes no value named: {', '.join(not_taken)}."
        )
    text_by_name: dict[str, str] = {}
    for name, value in values.items():
        if not isinstance(value, str):
            raise OperationRefusedError(OperationErrorCode.BAD_REQUEST, f"The value of {name} must be a string.")
        text_by_name[name] = value
    try:
        argv = build_credential_command_argv(parsed_command, text_by_name, account)
    except CredentialCommandError as e:
        raise OperationRefusedError(
            OperationErrorCode.BAD_REQUEST, f"The values do not fill the credentials of '{service_name}': {e}"
        ) from e
    is_stored, refusal = machine_latchkey.auth_set_credentials(service_name, argv)
    if not is_stored:
        raise OperationRefusedError(
            OperationErrorCode.CREDENTIALS_REFUSED,
            f"Latchkey refused the credentials of '{service_name}'.",
            detail=describe_credential_command_failure(refusal) or None,
        )
    if context.machine_operator is not None:
        context.machine_operator.connect_service(workspace_agent_id, service_name, account)
    checked = machine_latchkey.services_info(service_name)
    status_by_account = (
        {} if checked is None else {entry.account: entry.credential_status for entry in checked.accounts}
    )
    # A check that gave no word on the account is refused as a doorway refuses it: the page then says
    # the credentials are stored and could not be seen to work.
    status = status_by_account.get(account)
    if status is None or status in (CredentialStatus.MISSING, CredentialStatus.INVALID):
        raise OperationRefusedError(
            OperationErrorCode.CREDENTIALS_UNUSABLE,
            f"'{service_name}' did not accept the credentials, or could not be reached to check them. "
            "They stay stored.",
        )
    return build_snapshot_from_copies(context, host_id)


def _remove_grants_under_unlisted_scope(context: OperationContext, host_id: HostId, scope: str, account: str) -> bool:
    """Remove what one account holds under a scope the catalog does not list, and say whether it held anything.

    The grants are found by the structure of the rules: a service the machine
    no longer has (a registration removed, a plugin set aside) has one scope,
    named after it.
    """
    gateway_client = context.access.gateway_client
    permissions_path = permissions_path_for_host(context.access.latchkey.plugin_data_dir, host_id)
    rule_keys = tuple(
        grant.rule_key
        for grant in list_account_grants(gateway_client.get_permissions_config(permissions_path))
        if grant.scope == scope and grant.account == account
    )
    for rule_key in rule_keys:
        gateway_client.delete_permission_rule(permissions_path, rule_key)
    return bool(rule_keys)


def _remove_grants_of_removed_service(
    context: OperationContext, workspace_agent_id: str, host_id: HostId, service_name: str, account: str
) -> None:
    """Remove what one account still holds under the scope of a registered service the machine no longer has."""
    is_policy_changed = _remove_grants_under_unlisted_scope(context, host_id, service_name, account)
    if is_policy_changed and context.machine_operator is not None:
        context.machine_operator.push_permissions(workspace_agent_id)


def clear_credentials(
    context: OperationContext, workspace_agent_id: str, service_name: str, account: str
) -> MachineSnapshot:
    """``credentials/clear``: sign one account out, remove its grants, and remove a registered service with its last account."""
    host_id = require_host_id(context, workspace_agent_id)
    _read_machine(context, workspace_agent_id)
    latchkey = context.access.latchkey
    machine_latchkey = machine_latchkey_for_host(latchkey, host_id)
    catalog = _machine_catalog(context, machine_latchkey)
    if not catalog.get(service_name):
        # A registered service leaves the catalog with its last account, so the second delivery of the
        # clear that removed it finds no such service, and has only its grants left to remove.
        if not is_custom_service_name(service_name):
            _require_known_service(catalog, service_name)
        _refuse_unless_policy_is_current(context, host_id)
        _remove_grants_of_removed_service(context, workspace_agent_id, host_id, service_name, account)
        return build_snapshot_from_copies(context, host_id)
    _refuse_unless_policy_is_current(context, host_id)
    is_last_account = disconnect_account(machine_latchkey, service_name, account)
    is_service_deregistered = is_last_account and is_custom_service_name(service_name)
    operator = context.machine_operator
    if operator is not None and is_machine_store_of_its_own(latchkey, machine_latchkey):
        operator.disconnect_account(workspace_agent_id, service_name, account, is_service_deregistered)
    # The grants go before the registration: finding them needs the catalog to still name the service.
    revoke_service_account_for_workspace(
        backend_resolver=context.backend_resolver,
        gateway_client=context.access.gateway_client,
        services_catalog=catalog,
        latchkey=latchkey,
        workspace_agent_id=workspace_agent_id,
        service_name=service_name,
        account=account,
        push_permissions_to_machine=(lambda agent_id: None) if operator is None else operator.push_permissions,
    )
    if is_service_deregistered:
        latchkey.deregister_custom_service(machine_latchkey.latchkey_directory, service_name)
    return build_snapshot_from_copies(context, host_id)


def _check_status(status: CredentialStatus) -> str:
    match status:
        case CredentialStatus.VALID:
            return "VALID"
        case CredentialStatus.INVALID | CredentialStatus.MISSING:
            return "INVALID"
        case CredentialStatus.UNKNOWN:
            return "UNKNOWN"
        case _ as unreachable:
            assert_never(unreachable)


def check_credentials(
    context: OperationContext, workspace_agent_id: str, service_name: str
) -> tuple[CredentialCheck, ...]:
    """``credentials/check``: ask latchkey, over the network, whether each stored account of one service still works."""
    host_id = require_host_id(context, workspace_agent_id)
    # The copy of the store here is as old as this computer's last read of such a machine, which checks its own.
    _refuse_a_machine_that_keeps_its_own_policy(context, workspace_agent_id)
    machine_latchkey = machine_latchkey_for_host(context.access.latchkey, host_id)
    _require_known_service(_machine_catalog(context, machine_latchkey), service_name)
    checked = machine_latchkey.services_info(service_name)
    if checked is None:
        # Latchkey gave no answer, so nothing is known of any account it stores.
        return tuple(
            CredentialCheck(account=account, status="UNKNOWN")
            for account in sorted(_stored_accounts(machine_latchkey, service_name))
        )
    return tuple(
        CredentialCheck(account=entry.account, status=_check_status(entry.credential_status))
        for entry in sorted(checked.accounts, key=lambda entry: entry.account)
    )


def _mismatched_mcp_login(
    context: OperationContext, domain: str, login: ServiceLoginRequest
) -> OperationRefusedError | None:
    """Why an MCP server's sign-in is not registered as the request names it, or None when it is.

    The endpoints are checked against the metadata the MCP endpoint's origin
    publishes. A server that publishes none is held to the domain instead: the
    token endpoint receives the authorization code, so it must not be one the
    agent chose.
    """
    params = McpParams.model_validate(login.flow_params)
    verdict = verify_mcp_login(
        params.mcp_endpoint,
        login.url,
        params.token_endpoint,
        params.registration_endpoint,
        context.access.fetch_well_known_json,
    )
    match verdict.kind:
        case McpLoginVerdictKind.VERIFIED:
            return None
        case McpLoginVerdictKind.MISMATCH:
            return OperationRefusedError(
                OperationErrorCode.LOGIN_MISMATCH,
                f"{params.mcp_endpoint} publishes other sign-in endpoints than the request names.",
                detail=describe_published_authorization_servers(verdict.published),
                extra={
                    "published": [
                        {
                            "issuer": server.issuer,
                            "authorization_endpoint": server.authorization_endpoint,
                            "token_endpoint": server.token_endpoint,
                            "registration_endpoint": server.registration_endpoint,
                        }
                        for server in verdict.published
                    ]
                },
            )
        case McpLoginVerdictKind.UNPUBLISHED:
            try:
                validate_mcp_login_on_domain(domain, login.url, params)
            except CustomServiceError as e:
                return OperationRefusedError(
                    OperationErrorCode.LOGIN_MISMATCH,
                    f"{params.mcp_endpoint} publishes no sign-in metadata, so its endpoints have to stay with {domain}.",
                    detail=str(e),
                    extra={"published": []},
                )
            return None
        case _ as unreachable:
            assert_never(unreachable)


def register_service(
    context: OperationContext,
    workspace_agent_id: str,
    raw_domain: str,
    raw_scheme: str,
    login: ServiceLoginRequest | None,
    header: str | None,
) -> tuple[MachineSnapshot, str]:
    """``services/register``: register a service the catalog does not ship, and answer the name it has."""
    if login is not None and header is not None:
        raise OperationRefusedError(
            OperationErrorCode.BAD_REQUEST, "A service takes a browser sign-in or a header, not both."
        )
    try:
        domain = validate_domain(raw_domain)
    except CustomServiceError as e:
        raise OperationRefusedError(OperationErrorCode.INVALID_DOMAIN, str(e)) from e
    try:
        scheme = validate_scheme(raw_scheme)
        if header is not None:
            validate_credential_header(header, "header")
        validate_login_flow(
            domain,
            scheme,
            None if login is None else login.url,
            None if login is None else login.flow,
            None if login is None else login.flow_params,
        )
        registration = build_custom_service_registration(
            domain,
            scheme=scheme,
            login_url=None if login is None else login.url,
            login_flow=None if login is None else login.flow,
            login_flow_params=None if login is None else login.flow_params,
            credential_header=header,
        )
    except CustomServiceError as e:
        raise OperationRefusedError(OperationErrorCode.BAD_REQUEST, str(e)) from e
    service_name = custom_service_name(domain, scheme)

    host_id = require_host_id(context, workspace_agent_id)
    _read_machine(context, workspace_agent_id)
    latchkey = context.access.latchkey
    machine_latchkey = machine_latchkey_for_host(latchkey, host_id)
    # A registration that cannot be read as a service is none the machine has: it is written over.
    existing = readable_custom_service_entries(read_registered_services(machine_latchkey.latchkey_directory)).get(
        service_name
    )
    if isinstance(existing, dict):
        if not is_same_custom_service_description(existing, registration):
            raise OperationRefusedError(
                OperationErrorCode.SERVICE_EXISTS,
                f"'{service_name}' is registered with another description.",
                extra={
                    "service": service_name,
                    "registration": build_catalog_registration(existing).model_dump(mode="json"),
                },
            )
    else:
        if login is not None and login.flow is LoginFlow.MCP:
            mismatch = _mismatched_mcp_login(context, domain, login)
            if mismatch is not None:
                raise mismatch
        latchkey.register_custom_service(machine_latchkey.latchkey_directory, service_name, registration)
    # Sent again for a service the copy already has, so a registration whose first delivery was lost lands.
    if context.machine_operator is not None:
        context.machine_operator.register_service(workspace_agent_id, service_name)
    return build_snapshot_from_copies(context, host_id), service_name


def remove_service(context: OperationContext, workspace_agent_id: str, service_name: str) -> MachineSnapshot:
    """``services/remove``: remove a registered service that no account is stored for."""
    if not is_custom_service_name(service_name):
        raise OperationRefusedError(
            OperationErrorCode.UNKNOWN_SERVICE, f"'{service_name}' is not a service a machine registers."
        )
    host_id = require_host_id(context, workspace_agent_id)
    _read_machine(context, workspace_agent_id)
    latchkey = context.access.latchkey
    machine_latchkey = machine_latchkey_for_host(latchkey, host_id)
    if _stored_accounts(machine_latchkey, service_name):
        raise OperationRefusedError(OperationErrorCode.SERVICE_IN_USE, f"An account is stored for '{service_name}'.")
    if service_name in read_registered_services(machine_latchkey.latchkey_directory):
        if context.machine_operator is not None:
            context.machine_operator.deregister_service(workspace_agent_id, service_name)
        latchkey.deregister_custom_service(machine_latchkey.latchkey_directory, service_name)
    return build_snapshot_from_copies(context, host_id)


def _recover_missing_policy_file(context: OperationContext, host_id: HostId) -> None:
    """Put back a host's policy file that was never created, from the handle of a request one of its agents filed."""
    if context.pending_requests is None:
        return
    for pending_request in context.pending_requests.list_pending():
        if resolve_workspace_host_id(context.backend_resolver, pending_request.agent_id) == host_id:
            maybe_recover_host_permissions(context.access.latchkey, context.backend_resolver, pending_request)


def _write_account_grant(
    context: OperationContext,
    workspace_agent_id: str,
    host_id: HostId,
    machine_latchkey: Latchkey,
    service_name: str,
    account: str,
    # The rule's key, the permissions it grants and the schemas they need, as ``build_account_grant`` answers them.
    grant: tuple[str, tuple[str, ...], dict[str, JsonValue]],
    push_permissions_to_machine: Callable[[str], None],
) -> None:
    if account not in _stored_accounts(machine_latchkey, service_name):
        raise OperationRefusedError(OperationErrorCode.ACCOUNT_NOT_STORED, "No credential is stored for that account.")
    rule_key, granted_permissions, schemas = grant
    context.access.gateway_client.set_permission_rule(
        permissions_file_path=permissions_path_for_host(context.access.latchkey.plugin_data_dir, host_id),
        rule_key=rule_key,
        granted_permissions=granted_permissions,
        schemas=schemas,
    )
    push_permissions_to_machine(workspace_agent_id)


def grant_permissions(
    context: OperationContext,
    workspace_agent_id: str,
    scope: str,
    account: str,
    permissions: Sequence[str],
) -> MachineSnapshot:
    """``policy/grant``: set what one account may do within one scope."""
    host_id = require_host_id(context, workspace_agent_id)
    if not permissions:
        raise OperationRefusedError(
            OperationErrorCode.BAD_REQUEST, "A grant names at least one permission; revoking is its own operation."
        )
    # The copy of the catalog here is as old as this computer's last read of such a machine, which may list the scope.
    _refuse_a_machine_that_keeps_its_own_policy(context, workspace_agent_id)
    latchkey = context.access.latchkey
    machine_latchkey = machine_latchkey_for_host(latchkey, host_id)
    info = _machine_catalog(context, machine_latchkey).get_by_scope(scope)
    if info is None:
        raise OperationRefusedError(OperationErrorCode.UNKNOWN_SERVICE, f"No service has the scope '{scope}'.")
    not_grantable = [permission for permission in permissions if permission not in info.permission_schemas]
    if not_grantable:
        raise OperationRefusedError(
            OperationErrorCode.BAD_REQUEST, f"The scope '{scope}' has no permission named {not_grantable}."
        )
    _recover_missing_policy_file(context, host_id)
    grant = build_account_grant(scope, account, info.with_implicit_permissions(permissions), info.scope_schema)
    _carry_policy_edit(
        context,
        workspace_agent_id,
        host_id,
        lambda push_permissions_to_machine: _write_account_grant(
            context,
            workspace_agent_id,
            host_id,
            machine_latchkey,
            info.name,
            account,
            grant,
            push_permissions_to_machine,
        ),
    )
    return build_snapshot_from_copies(context, host_id)


def _toggle_permission_in_policy(
    context: OperationContext,
    workspace_agent_id: str,
    catalog: ServicesCatalog,
    info: ServicePermissionInfo,
    account: str,
    permission: str,
    is_enabled: bool,
    push_permissions_to_machine: Callable[[str], None],
) -> None:
    """Turn one permission of a scope on or off in this computer's copy of a policy, and push it."""
    # Refused here and not before the edit, so that a policy this build does not write is refused first.
    if permission not in info.permission_schemas:
        raise OperationRefusedError(
            OperationErrorCode.BAD_REQUEST, f"The scope '{info.scope}' has no permission named '{permission}'."
        )
    apply_connector_toggle(
        backend_resolver=context.backend_resolver,
        gateway_client=context.access.gateway_client,
        services_catalog=catalog,
        latchkey=context.access.latchkey,
        workspace_agent_id=workspace_agent_id,
        scope=info.scope,
        account=account,
        permission=permission,
        enabled=is_enabled,
        push_permissions_to_machine=push_permissions_to_machine,
    )


def _turn_off_permission_under_unlisted_scope(
    context: OperationContext,
    workspace_agent_id: str,
    host_id: HostId,
    scope: str,
    account: str,
    permission: str,
    push_permissions_to_machine: Callable[[str], None],
) -> None:
    """Take one permission out of what one account holds under a scope the catalog does not list, and push.

    The rules are found by their structure, and one left with no permission is removed.
    """
    gateway_client = context.access.gateway_client
    permissions_path = permissions_path_for_host(context.access.latchkey.plugin_data_dir, host_id)
    is_policy_changed = False
    for grant in list_account_grants(gateway_client.get_permissions_config(permissions_path)):
        if grant.scope != scope or grant.account != account or permission not in grant.permissions:
            continue
        kept = tuple(name for name in grant.permissions if name != permission)
        if kept:
            gateway_client.set_permission_rule(permissions_path, grant.rule_key, kept)
        else:
            gateway_client.delete_permission_rule(permissions_path, grant.rule_key)
        is_policy_changed = True
    if is_policy_changed:
        push_permissions_to_machine(workspace_agent_id)


def _revoke_under_unlisted_scope(
    context: OperationContext,
    workspace_agent_id: str,
    host_id: HostId,
    scope: str,
    account: str,
    push_permissions_to_machine: Callable[[str], None],
) -> None:
    if _remove_grants_under_unlisted_scope(context, host_id, scope, account):
        push_permissions_to_machine(workspace_agent_id)


def toggle_permission(
    context: OperationContext,
    workspace_agent_id: str,
    scope: str,
    account: str,
    permission: str,
    is_enabled: bool,
) -> MachineSnapshot:
    """``policy/toggle``: turn one permission of one account on or off, from the set the policy holds."""
    host_id = require_host_id(context, workspace_agent_id)
    # The copy of the catalog here is as old as this computer's last read of such a machine, which may list the scope.
    _refuse_a_machine_that_keeps_its_own_policy(context, workspace_agent_id)
    catalog = _machine_catalog(context, machine_latchkey_for_host(context.access.latchkey, host_id))
    info = catalog.get_by_scope(scope)
    if info is None and not is_enabled:
        # A permission is turned off whatever the catalog lists: a grant under the scope of a service the
        # machine no longer has is one a snapshot shows, and so one a client can take away.
        _carry_policy_edit(
            context,
            workspace_agent_id,
            host_id,
            lambda push_permissions_to_machine: _turn_off_permission_under_unlisted_scope(
                context, workspace_agent_id, host_id, scope, account, permission, push_permissions_to_machine
            ),
        )
        return build_snapshot_from_copies(context, host_id)
    if info is None:
        raise OperationRefusedError(OperationErrorCode.UNKNOWN_SERVICE, f"No service has the scope '{scope}'.")
    _carry_policy_edit(
        context,
        workspace_agent_id,
        host_id,
        lambda push_permissions_to_machine: _toggle_permission_in_policy(
            context, workspace_agent_id, catalog, info, account, permission, is_enabled, push_permissions_to_machine
        ),
    )
    return build_snapshot_from_copies(context, host_id)


def revoke_permissions(
    context: OperationContext, workspace_agent_id: str, service_name: str, account: str
) -> MachineSnapshot:
    """``policy/revoke``: remove every grant of one account of one service, and leave the account stored."""
    host_id = require_host_id(context, workspace_agent_id)
    latchkey = context.access.latchkey
    catalog = _machine_catalog(context, machine_latchkey_for_host(latchkey, host_id))
    if not catalog.get(service_name):
        # A service the catalog does not list may still have grants, which a snapshot shows. They are
        # under the one scope such a service has, which is named after it.
        _carry_policy_edit(
            context,
            workspace_agent_id,
            host_id,
            lambda push_permissions_to_machine: _revoke_under_unlisted_scope(
                context, workspace_agent_id, host_id, service_name, account, push_permissions_to_machine
            ),
        )
        return build_snapshot_from_copies(context, host_id)
    _carry_policy_edit(
        context,
        workspace_agent_id,
        host_id,
        lambda push_permissions_to_machine: revoke_service_account_for_workspace(
            backend_resolver=context.backend_resolver,
            gateway_client=context.access.gateway_client,
            services_catalog=catalog,
            latchkey=latchkey,
            workspace_agent_id=workspace_agent_id,
            service_name=service_name,
            account=account,
            push_permissions_to_machine=push_permissions_to_machine,
        ),
    )
    return build_snapshot_from_copies(context, host_id)


# How long one well-known document may take. Two or three are read for one registration.
_WELL_KNOWN_TIMEOUT_SECONDS: Final[float] = 5.0


def fetch_well_known_json(url: str) -> JsonValue | None:
    """Read a well-known metadata document, or ``None`` if there is none to read.

    Redirects are followed: the origin that publishes the document chose where
    it redirects to, so the destination is as much its word as the document.
    Anything but a JSON body with a 200 behind it is "no document", which is
    what the metadata walk treats every failure as.
    """
    try:
        response = httpx2.get(
            url,
            timeout=_WELL_KNOWN_TIMEOUT_SECONDS,
            headers={"Accept": "application/json"},
            follow_redirects=True,
        )
    except httpx2.HTTPError as e:
        logger.info("Could not read {}: {}", url, e)
        return None
    if response.status_code != 200:
        return None
    try:
        return response.json()
    except ValueError:
        logger.info("{} did not return JSON", url)
        return None
