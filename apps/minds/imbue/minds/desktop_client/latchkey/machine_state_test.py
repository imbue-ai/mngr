import json
from collections.abc import Mapping
from collections.abc import Sequence
from pathlib import Path
from typing import Final

import pytest
from pydantic import JsonValue

from imbue.minds.desktop_client.latchkey.machine_state import CatalogRegistrationLogin
from imbue.minds.desktop_client.latchkey.machine_state import CatalogServiceKind
from imbue.minds.desktop_client.latchkey.machine_state import MachineSnapshot
from imbue.minds.desktop_client.latchkey.machine_state import PolicyFormatState
from imbue.minds.desktop_client.latchkey.machine_state import ServiceDescription
from imbue.minds.desktop_client.latchkey.machine_state import build_machine_catalog
from imbue.minds.desktop_client.latchkey.machine_state import build_machine_snapshot
from imbue.minds.desktop_client.latchkey.machine_state import build_own_permissions
from imbue.minds.desktop_client.latchkey.machine_state import compute_catalog_version
from imbue.minds.desktop_client.latchkey.machine_state import describe_sign_in
from imbue.minds.desktop_client.latchkey.machine_state import policy_format_state
from imbue.mngr_latchkey.account_scopes import build_account_grant
from imbue.mngr_latchkey.baseline_permissions import AGENT_BASELINE_PERMISSIONS
from imbue.mngr_latchkey.baseline_permissions import SCOPE_LATCHKEY_SELF
from imbue.mngr_latchkey.core import CredentialStatus
from imbue.mngr_latchkey.core import ServiceAccountCredential
from imbue.mngr_latchkey.custom_services import LoginFlow
from imbue.mngr_latchkey.custom_services import build_custom_service_registration
from imbue.mngr_latchkey.custom_services import custom_service_catalog_payload
from imbue.mngr_latchkey.custom_services import custom_service_name
from imbue.mngr_latchkey.desktop_egress import DesktopEgressRoute
from imbue.mngr_latchkey.migrations.runner import CURRENT_PERMISSIONS_FORMAT_VERSION
from imbue.mngr_latchkey.primitives import PermissionsFormatVersion
from imbue.mngr_latchkey.services_catalog import service_infos_from_catalog_payload
from imbue.mngr_latchkey.store import LatchkeyPermissionsConfig

# What latchkey says of a service and how an account of it is then connected, which the doorway is held to as well.
_SIGN_IN_CASES_PATH: Final[Path] = Path(__file__).resolve().parents[6] / "libs/doorway/tests/vectors/sign_in.json"

_DEVICE_ID = "host-3f9c2a7d5e8b4c1f9a6d0b3e7c5a1f42"
_SHARED_NOTES = f"minds-file-server-read-{_DEVICE_ID}:/home/me/notes"
_SHARED_PROJECTS = f"minds-file-server-write-{_DEVICE_ID}:/home/me/projects"
_BASELINE = tuple(AGENT_BASELINE_PERMISSIONS.rules[-1][SCOPE_LATCHKEY_SELF])

_CATALOG_PAYLOAD: dict[str, object] = {
    "slack": [
        {
            "scope": "slack-api",
            "display_name": "Slack",
            "description": "Any interaction with Slack.",
            "permissions": [
                {"name": "slack-read-all", "description": "All read operations."},
                {"name": "slack-chat-write"},
            ],
        }
    ],
    "notion-mcp": [
        {
            "scope": "notion-mcp-api",
            "display_name": "Notion (MCP)",
            "service_display_name": "Notion",
            "permissions": [
                {"name": "notion-mcp-session", "description": "The handshake.", "is_implicit": True},
                {"name": "notion-mcp-read-all", "description": "Read everything."},
            ],
        }
    ],
}


def _account(name: str, credential_type: str | None = "rawCurl") -> ServiceAccountCredential:
    return ServiceAccountCredential(
        account=name, credential_status=CredentialStatus.UNKNOWN, credential_type=credential_type
    )


def _snapshot(
    config: LatchkeyPermissionsConfig,
    permissions_format_version: PermissionsFormatVersion = CURRENT_PERMISSIONS_FORMAT_VERSION,
    accounts_by_service: Mapping[str, Sequence[ServiceAccountCredential]] | None = None,
    route_by_service_name: Mapping[str, DesktopEgressRoute] | None = None,
    is_store_shared: bool = False,
) -> MachineSnapshot:
    return build_machine_snapshot(
        config=config,
        permissions_format_version=permissions_format_version,
        accounts_by_service={} if accounts_by_service is None else accounts_by_service,
        route_by_service_name={} if route_by_service_name is None else route_by_service_name,
        is_store_shared=is_store_shared,
        catalog_version="version-1",
    )


def test_policy_format_state_compares_a_stamp_with_the_format_this_build_writes() -> None:
    assert policy_format_state(CURRENT_PERMISSIONS_FORMAT_VERSION) == PolicyFormatState.CURRENT
    assert policy_format_state(PermissionsFormatVersion(0)) == PolicyFormatState.OLD
    assert (
        policy_format_state(PermissionsFormatVersion(CURRENT_PERMISSIONS_FORMAT_VERSION + 1))
        == PolicyFormatState.NEWER
    )


def test_snapshot_lists_accounts_by_service_and_then_by_name() -> None:
    snapshot = _snapshot(
        LatchkeyPermissionsConfig(),
        accounts_by_service={"slack": (_account("zoe"), _account("")), "github": (_account("octocat", None),)},
    )

    assert [(account.service, account.account, account.credential_type) for account in snapshot.accounts] == [
        ("github", "octocat", ""),
        ("slack", "", "rawCurl"),
        ("slack", "zoe", "rawCurl"),
    ]


def test_snapshot_reads_grants_from_the_structure_of_the_policy_in_its_order() -> None:
    slack_key, slack_permissions, slack_schemas = build_account_grant(
        "slack-api", "a@example.com", ("slack-read-all",)
    )
    github_key, github_permissions, github_schemas = build_account_grant("github-rest-api", "", ("any",))
    config = LatchkeyPermissionsConfig(
        rules=(
            {SCOPE_LATCHKEY_SELF: list(_BASELINE)},
            {github_key: list(github_permissions)},
            {"hand-written-rule": ["any"]},
            {slack_key: list(slack_permissions)},
        ),
        schemas={**slack_schemas, **github_schemas},
    )

    snapshot = _snapshot(config)

    assert [(grant.scope, grant.account, grant.permissions) for grant in snapshot.grants] == [
        ("github-rest-api", "", ("any",)),
        ("slack-api", "a@example.com", ("slack-read-all",)),
    ]


def test_own_permissions_leave_the_baseline_out_and_list_the_granted_before_the_ones_only_defined() -> None:
    config = LatchkeyPermissionsConfig(
        rules=({SCOPE_LATCHKEY_SELF: [*_BASELINE, _SHARED_PROJECTS, "minds-workspaces-read"]},),
        schemas={
            _SHARED_PROJECTS: {"type": "object"},
            _SHARED_NOTES: {"type": "object"},
            "minds-accounts-read": {"type": "object"},
            f"remote-execution-{_DEVICE_ID}": {"type": "object"},
            # Neither a permission for a computer's own feature nor granted: a scope a grant once named.
            "custom_https_api_example_com": {"type": "object"},
        },
    )

    own_permissions = build_own_permissions(config)

    assert [(own.name, own.is_granted, own.is_defined) for own in own_permissions] == [
        (_SHARED_PROJECTS, True, True),
        ("minds-workspaces-read", True, False),
        ("minds-accounts-read", False, True),
        (_SHARED_NOTES, False, True),
        (f"remote-execution-{_DEVICE_ID}", False, True),
    ]


def test_snapshot_lists_routes_by_service_and_says_how_the_policy_is_stamped() -> None:
    snapshot = _snapshot(
        LatchkeyPermissionsConfig(),
        permissions_format_version=PermissionsFormatVersion(0),
        route_by_service_name={
            "slack": DesktopEgressRoute(hops=(_DEVICE_ID, "self")),
            "linear": DesktopEgressRoute(hops=(_DEVICE_ID,)),
        },
        is_store_shared=True,
    )

    assert [(route.service, route.route) for route in snapshot.routes] == [
        ("linear", (_DEVICE_ID,)),
        ("slack", (_DEVICE_ID, "self")),
    ]
    assert snapshot.policy_format == PolicyFormatState.OLD
    assert snapshot.is_store_shared is True
    assert snapshot.catalog_version == "version-1"


def test_snapshot_is_written_with_the_field_names_of_the_contract() -> None:
    snapshot = _snapshot(LatchkeyPermissionsConfig())

    assert list(json.loads(snapshot.model_dump_json())) == [
        "catalog_version",
        "is_store_shared",
        "policy_format",
        "accounts",
        "grants",
        "limited_grants",
        "own_permissions",
        "routes",
        "grants_before_split",
    ]
    assert snapshot.limited_grants == ()
    assert snapshot.grants_before_split is None


def _catalog_with_registered_services() -> dict:
    registered = {
        custom_service_name("api.example.com", "https"): build_custom_service_registration(
            "api.example.com", scheme="https"
        ),
        custom_service_name("hdr.example.com", "https"): build_custom_service_registration(
            "hdr.example.com", scheme="https", credential_header="X-Api-Key: {token}"
        ),
    }
    infos = {
        **service_infos_from_catalog_payload(_CATALOG_PAYLOAD),
        **service_infos_from_catalog_payload(custom_service_catalog_payload(registered, frozenset(_CATALOG_PAYLOAD))),
    }
    return {"infos": infos, "registered": registered}


def test_catalog_lists_a_scopes_permissions_without_the_one_for_everything_and_marks_the_handshake() -> None:
    catalog = build_machine_catalog(service_infos_from_catalog_payload(_CATALOG_PAYLOAD), {}, {})

    slack, notion = catalog.services
    assert (slack.name, slack.display_name, slack.kind) == ("slack", "Slack", CatalogServiceKind.BUILT_IN)
    assert [(p.name, p.description, p.is_implicit) for p in slack.scopes[0].permissions] == [
        ("slack-read-all", "All read operations.", False),
        ("slack-chat-write", None, False),
    ]
    assert slack.scopes[0].description == "Any interaction with Slack."
    assert notion.display_name == "Notion"
    assert notion.scopes[0].description is None
    assert [(p.name, p.is_implicit) for p in notion.scopes[0].permissions] == [
        ("notion-mcp-session", True),
        ("notion-mcp-read-all", False),
    ]


def test_catalog_describes_how_a_service_is_signed_in_to_from_what_latchkey_says() -> None:
    catalog = build_machine_catalog(
        service_infos_from_catalog_payload(_CATALOG_PAYLOAD),
        {},
        {
            "slack": ServiceDescription(
                auth_options=frozenset({"set"}),
                is_system_browser_login_supported=False,
                set_credentials_example="latchkey auth set-nocurl slack <key-id> <secret-key>",
            )
        },
    )

    slack, notion = catalog.services
    assert slack.sign_in.is_browser_supported is False
    assert slack.sign_in.credential_fields == ("key-id", "secret-key")
    # Latchkey did not answer for it, so its browser sign-in is offered and nothing is asked for.
    assert notion.sign_in.is_browser_supported is True
    assert notion.sign_in.credential_fields == ()
    assert slack.registration is None


def _sign_in_case_names() -> list[str]:
    return [case["name"] for case in json.loads(_SIGN_IN_CASES_PATH.read_text())["cases"]]


@pytest.mark.parametrize("case_name", _sign_in_case_names())
def test_a_service_is_connected_as_a_doorway_connects_it_from_what_latchkey_says(case_name: str) -> None:
    """The cases of ``sign_in.json``, which the doorway's own rule is run against too."""
    (case,) = [case for case in json.loads(_SIGN_IN_CASES_PATH.read_text())["cases"] if case["name"] == case_name]
    described = case["description"]
    description = (
        None
        if described is None
        else ServiceDescription(
            auth_options=frozenset(described["auth_options"]),
            is_system_browser_login_supported=described["is_system_browser_login_supported"],
            set_credentials_example=described["set_credentials_example"],
        )
    )

    sign_in, credential_command = describe_sign_in(case["service"], description, case["credential_header"])

    assert sign_in.model_dump(mode="json") == case["sign_in"]
    assert (None if credential_command is None else list(credential_command.argv_template)) == case["command"]


def test_catalog_lists_a_scopes_permissions_in_the_catalog_files_order_wherever_the_handshake_is() -> None:
    payload: dict[str, object] = {
        "notion-mcp": [
            {
                "scope": "notion-mcp",
                "display_name": "Notion",
                "permissions": [
                    {"name": "notion-mcp-read-all"},
                    {"name": "notion-mcp-session", "is_implicit": True},
                    {"name": "notion-mcp-write-all"},
                ],
            }
        ]
    }

    (notion,) = build_machine_catalog(service_infos_from_catalog_payload(payload), {}, {}).services

    assert [(p.name, p.is_implicit) for p in notion.scopes[0].permissions] == [
        ("notion-mcp-read-all", False),
        ("notion-mcp-session", True),
        ("notion-mcp-write-all", False),
    ]


def test_catalog_lists_registered_services_last_by_name_and_describes_each_from_its_registration() -> None:
    arranged = _catalog_with_registered_services()

    catalog = build_machine_catalog(arranged["infos"], arranged["registered"], {})

    assert [service.name for service in catalog.services] == [
        "slack",
        "notion-mcp",
        "custom_https_api_example_com",
        "custom_https_hdr_example_com",
    ]
    plain, with_header = catalog.services[2:]
    assert plain.kind == CatalogServiceKind.REGISTERED
    assert plain.registration is not None
    assert (plain.registration.origin, plain.registration.login, plain.registration.credential_header) == (
        "https://api.example.com",
        None,
        None,
    )
    assert plain.sign_in.is_browser_supported is False
    assert plain.sign_in.credential_fields == ("token",)
    assert with_header.registration is not None
    assert with_header.registration.credential_header == "X-Api-Key: {token}"
    assert with_header.sign_in.credential_fields == ("token",)


def test_a_registered_service_with_a_sign_in_is_described_by_the_page_the_flow_and_its_parameters() -> None:
    service_name = custom_service_name("mcp.example.com", "https")
    flow_params: dict[str, JsonValue] = {
        "mcpEndpoint": "https://mcp.example.com/mcp",
        "tokenEndpoint": "https://auth.example.com/token",
        "registrationEndpoint": "https://auth.example.com/register",
    }
    registered = {
        service_name: build_custom_service_registration(
            "mcp.example.com",
            scheme="https",
            login_url="https://auth.example.com/authorize",
            login_flow=LoginFlow.MCP,
            login_flow_params=flow_params,
        )
    }
    infos = service_infos_from_catalog_payload(custom_service_catalog_payload(registered, frozenset()))

    (service,) = build_machine_catalog(infos, registered, {}).services

    assert service.registration is not None
    assert service.registration.login is not None
    assert service.registration.login == CatalogRegistrationLogin(
        url="https://auth.example.com/authorize", flow="mcp", flow_params=flow_params
    )
    # An MCP server's sign-in runs in the user's own browser, and a typed token is still taken.
    assert service.sign_in.is_browser_supported is True
    assert service.sign_in.is_system_browser_supported is True
    assert service.sign_in.credential_fields == ("token",)


def test_catalog_version_changes_with_a_service_and_not_with_anything_else() -> None:
    arranged = _catalog_with_registered_services()
    without_registered = build_machine_catalog(service_infos_from_catalog_payload(_CATALOG_PAYLOAD), {}, {})
    with_registered = build_machine_catalog(arranged["infos"], arranged["registered"], {})

    assert without_registered.version != with_registered.version
    assert without_registered.version == compute_catalog_version(without_registered.services)
    assert len(without_registered.version) == 64
