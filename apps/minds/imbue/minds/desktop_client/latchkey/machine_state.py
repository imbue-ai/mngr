"""What a machine holds and what its latchkey supports, in the shapes a doorway answers.

The snapshot is a machine's state without any credential: its stored accounts,
its grants for third-party services, the permissions granted for a computer's
own features, and each service's route. The catalog is what the machine's
latchkey and plugins support. A front end builds every page about a machine
from the two, so nothing here words, groups or orders anything for a page.

The JSON of every model is the contract of ``libs/doorway/src/operations/types.ts``:
the field names, the orderings its comments state, and which values may be
null. The cases under ``libs/doorway/tests/vectors/operations`` hold this
module and the doorway to the same answers.
"""

# CLEANUP: delete this module in phase 14 of specs/web-desktop-consolidation/spec.md, once every machine
# runs a doorway that answers its own snapshot and catalog.

import hashlib
import json
from collections.abc import Mapping
from collections.abc import Sequence
from enum import auto
from typing import Final

from pydantic import Field
from pydantic import JsonValue

from imbue.imbue_common.enums import UpperCaseStrEnum
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.pure import pure
from imbue.mngr_latchkey.account_scopes import list_account_grants
from imbue.mngr_latchkey.baseline_permissions import COMPUTER_BASELINE_PERMISSIONS
from imbue.mngr_latchkey.baseline_permissions import SCOPE_LATCHKEY_SELF
from imbue.mngr_latchkey.core import LATCHKEY_AUTH_OPTION_BROWSER
from imbue.mngr_latchkey.core import ServiceAccountCredential
from imbue.mngr_latchkey.credential_commands import CredentialCommandError
from imbue.mngr_latchkey.credential_commands import ParsedCredentialCommand
from imbue.mngr_latchkey.credential_commands import parse_credential_command_example
from imbue.mngr_latchkey.credential_commands import set_credentials_example_for
from imbue.mngr_latchkey.custom_services import LoginFlow
from imbue.mngr_latchkey.custom_services import domain_from_base_api_url
from imbue.mngr_latchkey.custom_services import is_custom_service_name
from imbue.mngr_latchkey.custom_services import is_system_browser_login_flow
from imbue.mngr_latchkey.custom_services import registration_credential_header
from imbue.mngr_latchkey.custom_services import registration_login_url
from imbue.mngr_latchkey.custom_services import scheme_from_base_api_url
from imbue.mngr_latchkey.desktop_egress import DesktopEgressRoute
from imbue.mngr_latchkey.file_sharing import FILE_SHARING_PERMISSION_PREFIX
from imbue.mngr_latchkey.migrations.runner import CURRENT_PERMISSIONS_FORMAT_VERSION
from imbue.mngr_latchkey.primitives import PermissionsFormatVersion
from imbue.mngr_latchkey.remote_execution import REMOTE_EXECUTION_PERMISSION_PREFIX
from imbue.mngr_latchkey.service_plugins import is_known_plugin_service
from imbue.mngr_latchkey.services_catalog import ServicePermissionInfo
from imbue.mngr_latchkey.store import LatchkeyPermissionsConfig

# What the names of the permissions for the Studio API start with: acting on other workspaces, and listing
# the accounts signed in on a computer.
STUDIO_API_PERMISSION_PREFIXES: Final[tuple[str, ...]] = ("minds-workspaces-", "minds-accounts-")

# What latchkey names, among a service's ways of connecting it, for typed credentials.
_SET_AUTH_OPTION: Final[str] = "set"

# The names a permission for a computer's own feature or for the Studio API starts with. A policy
# keeps the definition of one that was turned off, and these are how such a definition is told from
# every other schema the policy holds.
_OWN_PERMISSION_PREFIXES: tuple[str, ...] = (
    FILE_SHARING_PERMISSION_PREFIX,
    REMOTE_EXECUTION_PERMISSION_PREFIX,
    *STUDIO_API_PERMISSION_PREFIXES,
)


class PolicyFormatState(UpperCaseStrEnum):
    """How the format a machine's policy is written in compares with the one this build writes."""

    CURRENT = auto()
    OLD = auto()
    NEWER = auto()


class SnapshotAccount(FrozenModel):
    """One stored account."""

    service: str = Field(description="The latchkey service the account is of")
    account: str = Field(description="The account's name; the unnamed default account is the empty string")
    credential_type: str = Field(description="The kind of credential latchkey holds for it")


class SnapshotGrant(FrozenModel):
    """One grant for a third-party service: what one account may do within one scope."""

    scope: str = Field(description="The scope the grant is for, as the catalog names it")
    account: str = Field(description="The account the grant is gated on")
    permissions: tuple[str, ...] = Field(description="Every permission the rule holds, in the policy's order")


class SnapshotLimitedGrant(FrozenModel):
    """One grant for a third-party service that holds for a number of requests."""

    scope: str = Field(description="The scope the grant is for, as the catalog names it")
    account: str = Field(description="The account the grant is gated on")
    permissions: tuple[str, ...] = Field(description="The permissions that were chosen")
    remaining_uses: int = Field(description="How many more requests the grant lets through")


class SnapshotOwnPermission(FrozenModel):
    """One permission for a computer's own feature or for the Studio API."""

    name: str = Field(description="The permission's name, as the policy holds it")
    is_granted: bool = Field(description="Whether the rule for the gateway's own routes holds it")
    is_defined: bool = Field(description="Whether the policy still defines it, so it can be turned on again")


class SnapshotRoute(FrozenModel):
    """Where one service's requests leave from."""

    service: str = Field(description="The latchkey service the route is of")
    route: tuple[str, ...] = Field(description="Device ids in order, with 'self' last when the machine is on it")


class MachineSnapshot(FrozenModel):
    """What a machine holds, without any credential."""

    catalog_version: str = Field(description="The version of the catalog the machine answers now")
    is_store_shared: bool = Field(description="Whether the credential store is one for several policies")
    policy_format: PolicyFormatState = Field(description="How the policy's format compares with this build's")
    accounts: tuple[SnapshotAccount, ...] = Field(description="Every stored account, by service and then account")
    grants: tuple[SnapshotGrant, ...] = Field(description="Every third-party grant, in the policy's order")
    limited_grants: tuple[SnapshotLimitedGrant, ...] = Field(
        description="The grants that hold for a number of requests; always empty here, since only a doorway keeps any"
    )
    own_permissions: tuple[SnapshotOwnPermission, ...] = Field(
        description="The granted ones in the rule's order, then the ones only defined, by name"
    )
    routes: tuple[SnapshotRoute, ...] = Field(description="Each route that is not the machine alone, by service")
    grants_before_split: dict[str, JsonValue] | None = Field(
        description=(
            "What a machine's policy held for the user's computers before those grants became each computer's "
            "own; always null here, since only a doorway moves them"
        )
    )


class CatalogServiceKind(UpperCaseStrEnum):
    """Where a service comes from."""

    BUILT_IN = auto()
    PLUGIN = auto()
    REGISTERED = auto()


class CatalogPermission(FrozenModel):
    """One permission of a scope."""

    name: str = Field(description="The permission's name")
    description: str | None = Field(description="A sentence about it, when the catalog has one")
    is_implicit: bool = Field(description="Whether every grant under the scope carries it without a choice")


class CatalogScope(FrozenModel):
    """One scope of a service."""

    scope: str = Field(description="The scope's name, which a grant names")
    display_name: str = Field(description="The scope's label")
    description: str | None = Field(description="A sentence about it, when the catalog has one")
    permissions: tuple[CatalogPermission, ...] = Field(description="Its permissions, without the one for everything")


class CatalogSignIn(FrozenModel):
    """How an account of a service is connected."""

    is_browser_supported: bool = Field(description="Whether latchkey signs the service in through a browser")
    is_system_browser_supported: bool = Field(description="Whether that sign-in can run in the user's own browser")
    credential_fields: tuple[str, ...] = Field(description="The values to type, as latchkey's command names them")


class CatalogRegistrationLogin(FrozenModel):
    """The browser sign-in a registered service was described with."""

    url: str = Field(description="The page the sign-in opens")
    flow: str = Field(description="The flow latchkey runs there")
    flow_params: dict[str, JsonValue] = Field(description="The flow's own parameters, keyed as latchkey keys them")


class CatalogRegistration(FrozenModel):
    """How a service the machine registered itself was described."""

    origin: str = Field(description="The scheme and the domain the service covers")
    login: CatalogRegistrationLogin | None = Field(description="Its browser sign-in, or null when it has none")
    credential_header: str | None = Field(description="The header a typed value is sent under, or null")


class CatalogService(FrozenModel):
    """One service a machine's latchkey supports."""

    name: str = Field(description="The latchkey service name")
    display_name: str = Field(description="The service's label")
    kind: CatalogServiceKind = Field(description="Where the service comes from")
    scopes: tuple[CatalogScope, ...] = Field(description="The scopes a grant can name")
    sign_in: CatalogSignIn = Field(description="How an account of it is connected")
    registration: CatalogRegistration | None = Field(description="Its registration, for a registered service")


class MachineCatalog(FrozenModel):
    """What a machine's latchkey and plugins support."""

    version: str = Field(description="A SHA-256 over the services, as lowercase hex")
    services: tuple[CatalogService, ...] = Field(
        description="The bundled catalog's services in its order, then plugins' and registered ones by name"
    )


class ServiceDescription(FrozenModel):
    """What latchkey says of how one service is signed in to."""

    auth_options: frozenset[str] = Field(
        description="The ways latchkey names of connecting the service, such as 'browser' and 'set'; empty for none"
    )
    is_system_browser_login_supported: bool = Field(
        description="Whether that sign-in can run in the user's own browser"
    )
    set_credentials_example: str | None = Field(
        description="The command latchkey suggests for typed credentials, when it suggests one"
    )


@pure
def policy_format_state(version: PermissionsFormatVersion) -> PolicyFormatState:
    """How a policy stamped ``version`` compares with the format this build writes."""
    if version == CURRENT_PERMISSIONS_FORMAT_VERSION:
        return PolicyFormatState.CURRENT
    elif version < CURRENT_PERMISSIONS_FORMAT_VERSION:
        return PolicyFormatState.OLD
    else:
        return PolicyFormatState.NEWER


@pure
def _self_rule_permissions(config: LatchkeyPermissionsConfig) -> tuple[str, ...]:
    """Every permission of the rule for the gateway's own routes, in the policy's order."""
    return tuple(
        dict.fromkeys(permission for rule in config.rules for permission in rule.get(SCOPE_LATCHKEY_SELF, []))
    )


@pure
def _baseline_permissions() -> frozenset[str]:
    return frozenset(_self_rule_permissions(COMPUTER_BASELINE_PERMISSIONS))


@pure
def build_own_permissions(config: LatchkeyPermissionsConfig) -> tuple[SnapshotOwnPermission, ...]:
    """The permissions for a computer's own features and for the Studio API that a policy grants or still defines."""
    baseline = _baseline_permissions()
    granted = tuple(name for name in _self_rule_permissions(config) if name not in baseline)
    defined_only = sorted(
        name
        for name in config.schemas
        if name not in granted and name not in baseline and name.startswith(_OWN_PERMISSION_PREFIXES)
    )
    return tuple(
        SnapshotOwnPermission(name=name, is_granted=True, is_defined=name in config.schemas) for name in granted
    ) + tuple(SnapshotOwnPermission(name=name, is_granted=False, is_defined=True) for name in defined_only)


@pure
def build_machine_snapshot(
    config: LatchkeyPermissionsConfig,
    permissions_format_version: PermissionsFormatVersion,
    accounts_by_service: Mapping[str, Sequence[ServiceAccountCredential]],
    route_by_service_name: Mapping[str, DesktopEgressRoute],
    is_store_shared: bool,
    catalog_version: str,
) -> MachineSnapshot:
    """The snapshot of a machine whose policy, stored accounts and routes are the ones given."""
    accounts = sorted(
        (
            SnapshotAccount(service=service, account=entry.account, credential_type=entry.credential_type or "")
            for service, entries in accounts_by_service.items()
            for entry in entries
        ),
        key=lambda account: (account.service, account.account),
    )
    return MachineSnapshot(
        catalog_version=catalog_version,
        is_store_shared=is_store_shared,
        policy_format=policy_format_state(permissions_format_version),
        accounts=tuple(accounts),
        grants=tuple(
            SnapshotGrant(scope=grant.scope, account=grant.account, permissions=grant.permissions)
            for grant in list_account_grants(config)
        ),
        limited_grants=(),
        own_permissions=build_own_permissions(config),
        routes=tuple(
            SnapshotRoute(service=service, route=route_by_service_name[service].hops)
            for service in sorted(route_by_service_name)
        ),
        grants_before_split=None,
    )


@pure
def _fields_of_credential_command(command_example: str) -> tuple[str, ...]:
    """The values a credential command takes, in its order; none when it is not a command that can be filled in."""
    try:
        parsed = parse_credential_command_example(command_example)
    except CredentialCommandError:
        return ()
    return tuple(parameter.name for parameter in parsed.parameters)


@pure
def describe_sign_in(
    service_name: str,
    # What latchkey says of the service, or None when it said nothing.
    description: ServiceDescription | None,
    # The header the service's registration sends a typed value under, or None when it names none.
    credential_header: str | None,
    # how an account of it is connected, and the command its typed credentials are stored with, or None for none
) -> tuple[CatalogSignIn, ParsedCredentialCommand | None]:
    """How an account of a service is connected, as a doorway works it out from what latchkey says.

    A service latchkey names no way to sign in to is offered its browser
    sign-in. Beside a browser sign-in a form is offered only where latchkey
    says the service takes typed credentials: the command falls back to a
    bearer token for a service that suggests none, which is no offer to make
    of a service that never said it takes one.
    """
    is_browser_supported = (
        description is None or not description.auth_options or LATCHKEY_AUTH_OPTION_BROWSER in description.auth_options
    )
    credential_command: ParsedCredentialCommand | None = None
    if description is not None and (not is_browser_supported or _SET_AUTH_OPTION in description.auth_options):
        try:
            credential_command = parse_credential_command_example(
                set_credentials_example_for(service_name, description.set_credentials_example, credential_header)
            )
        except CredentialCommandError:
            credential_command = None
    sign_in = CatalogSignIn(
        is_browser_supported=is_browser_supported,
        is_system_browser_supported=description is not None and description.is_system_browser_login_supported,
        credential_fields=(
            () if credential_command is None else tuple(parameter.name for parameter in credential_command.parameters)
        ),
    )
    return sign_in, credential_command


@pure
def build_catalog_registration(registration: Mapping[str, JsonValue]) -> CatalogRegistration:
    """A registered service's description, from its entry in a latchkey config."""
    login_url = registration_login_url(registration)
    login_flow = registration.get("loginFlow")
    flow_name = login_flow.get("name") if isinstance(login_flow, dict) else None
    flow_params = login_flow.get("params") if isinstance(login_flow, dict) else None
    base_api_url = registration.get("baseApiUrl")
    scheme = scheme_from_base_api_url(base_api_url) if isinstance(base_api_url, str) else None
    domain = domain_from_base_api_url(base_api_url) if isinstance(base_api_url, str) else None
    return CatalogRegistration(
        origin="" if scheme is None or domain is None else f"{scheme}://{domain}",
        login=(
            CatalogRegistrationLogin(
                url=login_url, flow=flow_name, flow_params=flow_params if isinstance(flow_params, dict) else {}
            )
            if login_url is not None and isinstance(flow_name, str)
            else None
        ),
        credential_header=registration_credential_header(registration),
    )


@pure
def _describe_registered_service(service_name: str, registration: Mapping[str, JsonValue]) -> CatalogSignIn:
    """How latchkey connects a service registered with ``registration``: by its sign-in when it has one, and by a typed value."""
    described = build_catalog_registration(registration)
    is_system_browser_supported = described.login is not None and any(
        described.login.flow == flow and is_system_browser_login_flow(flow) for flow in LoginFlow
    )
    return CatalogSignIn(
        is_browser_supported=described.login is not None,
        is_system_browser_supported=is_system_browser_supported,
        credential_fields=_fields_of_credential_command(
            set_credentials_example_for(service_name, None, described.credential_header)
        ),
    )


@pure
def _catalog_scope(info: ServicePermissionInfo) -> CatalogScope:
    return CatalogScope(
        scope=info.scope,
        display_name=info.display_name,
        description=info.description or None,
        permissions=tuple(
            CatalogPermission(
                name=name,
                description=info.description_by_permission_name.get(name) or None,
                is_implicit=name in info.implicit_permission_schemas,
            )
            for name in info.permission_names_in_catalog_order
        ),
    )


@pure
def _catalog_service_kind(service_name: str) -> CatalogServiceKind:
    if is_custom_service_name(service_name):
        return CatalogServiceKind.REGISTERED
    elif is_known_plugin_service(service_name):
        return CatalogServiceKind.PLUGIN
    else:
        return CatalogServiceKind.BUILT_IN


@pure
def compute_catalog_version(services: Sequence[CatalogService]) -> str:
    """The SHA-256 of ``services`` written as JSON with sorted keys and no whitespace."""
    body = json.dumps([service.model_dump(mode="json") for service in services], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


@pure
def build_machine_catalog(
    # Every service the machine can reach, in the order its catalog lists them.
    infos_by_service_name: Mapping[str, Sequence[ServicePermissionInfo]],
    # The ``registeredServices`` of the machine's latchkey config.
    registered_services: Mapping[str, JsonValue],
    # What latchkey says of each service that is not a registered one; a service it did not answer for is absent.
    description_by_service_name: Mapping[str, ServiceDescription],
) -> MachineCatalog:
    """The catalog of a machine that can reach ``infos_by_service_name``."""
    services_by_kind: dict[CatalogServiceKind, list[CatalogService]] = {kind: [] for kind in CatalogServiceKind}
    for service_name, infos in infos_by_service_name.items():
        if not infos:
            continue
        kind = _catalog_service_kind(service_name)
        registration = registered_services.get(service_name)
        if kind == CatalogServiceKind.REGISTERED and isinstance(registration, dict):
            sign_in = _describe_registered_service(service_name, registration)
            catalog_registration = build_catalog_registration(registration)
        else:
            sign_in, _credential_command = describe_sign_in(
                service_name, description_by_service_name.get(service_name), None
            )
            catalog_registration = None
        services_by_kind[kind].append(
            CatalogService(
                name=service_name,
                display_name=infos[0].service_display_name,
                kind=kind,
                scopes=tuple(_catalog_scope(info) for info in infos),
                sign_in=sign_in,
                registration=catalog_registration,
            )
        )
    services = (
        *services_by_kind[CatalogServiceKind.BUILT_IN],
        *sorted(services_by_kind[CatalogServiceKind.PLUGIN], key=lambda service: service.name),
        *sorted(services_by_kind[CatalogServiceKind.REGISTERED], key=lambda service: service.name),
    )
    return MachineCatalog(version=compute_catalog_version(services), services=services)
