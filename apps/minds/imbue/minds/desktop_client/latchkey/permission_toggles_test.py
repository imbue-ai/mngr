"""Unit tests for the per-workspace permission-toggle module."""

import json
from collections.abc import Sequence
from pathlib import Path

import pytest
from pydantic import JsonValue
from pydantic import SecretStr

from imbue.minds.desktop_client.latchkey.permission_overview import SELF_SCOPE
from imbue.minds.desktop_client.latchkey.permission_toggles import PermissionToggleError
from imbue.minds.desktop_client.latchkey.permission_toggles import compute_connector_permissions
from imbue.minds.desktop_client.latchkey.permission_toggles import compute_self_permissions
from imbue.minds.desktop_client.latchkey.permission_toggles import describe_why_desktop_egress_is_unsupported
from imbue.minds.desktop_client.latchkey.permission_toggles import describe_why_workspace_desktop_egress_is_unsupported
from imbue.minds.desktop_client.latchkey.permission_toggles import plan_desktop_egress_grant_changes
from imbue.minds.desktop_client.latchkey.permission_toggles import read_workspace_desktop_egress_routes
from imbue.minds.desktop_client.latchkey.permission_toggles import resolve_desktop_egress_routes
from imbue.minds.desktop_client.latchkey.testing import FakeAccountsLatchkey
from imbue.minds.desktop_client.latchkey.testing import build_permissions_test_catalog
from imbue.minds.desktop_client.latchkey.testing import implicit_permissions_test_info
from imbue.mngr.primitives import HostId
from imbue.mngr_latchkey.desktop_egress import DesktopEgressRoute
from imbue.mngr_latchkey.desktop_egress import build_desktop_egress_grant
from imbue.mngr_latchkey.desktop_egress import build_desktop_egress_route
from imbue.mngr_latchkey.desktop_egress import list_desktop_egress_grants
from imbue.mngr_latchkey.desktop_egress import parse_desktop_egress_rules
from imbue.mngr_latchkey.remote._mirror import store_machine_encryption_key
from imbue.mngr_latchkey.services_catalog import ServicePermissionInfo
from imbue.mngr_latchkey.services_catalog import ServicesCatalog
from imbue.mngr_latchkey.store import LatchkeyPermissionsConfig
from imbue.mngr_latchkey.store import desktop_egress_rules_path_for_host
from imbue.mngr_latchkey.testing import permissions_config_holding_grants
from imbue.mngr_latchkey.workspace_permissions import WORKSPACE_VERBS

_ACCOUNT = "alice@example.com"
_DEVICE_ID = "device-7f3a91"
_OTHER_DEVICE_ID = "device-c04e55"

# Slack has one scope and GitHub two.
_DESKTOP_EGRESS_CATALOG_PAYLOAD: dict[str, object] = {
    "slack": [{"scope": "slack-api", "display_name": "Slack", "permissions": [{"name": "slack-read-all"}]}],
    "github": [
        {"scope": "github-rest-api", "display_name": "GitHub", "permissions": [{"name": "github-read-all"}]},
        {"scope": "github-git", "display_name": "GitHub Git", "permissions": [{"name": "github-git-read"}]},
    ],
}


def _desktop_egress_catalog() -> ServicesCatalog:
    return ServicesCatalog.from_catalog_payload(_DESKTOP_EGRESS_CATALOG_PAYLOAD)


def _slack_info() -> ServicePermissionInfo:
    info = build_permissions_test_catalog().get_by_scope("slack-api")
    assert info is not None
    return info


def test_compute_connector_permissions_returns_the_full_set_after_a_flip() -> None:
    info = _slack_info()
    enabled = compute_connector_permissions(info, ("slack-read-all",), "slack-chat-write", True)
    assert enabled == ("slack-read-all", "slack-chat-write")
    disabled = compute_connector_permissions(info, enabled, "slack-read-all", False)
    assert disabled == ("slack-chat-write",)


def test_compute_connector_permissions_keeps_catalog_order_and_unknown_names() -> None:
    """Hand-edited grants outside the catalog survive a flip verbatim, appended after catalog names."""
    info = _slack_info()
    current = ("hand-edited-extra", "slack-chat-read")
    updated = compute_connector_permissions(info, current, "slack-read-all", True)
    assert updated == ("slack-read-all", "slack-chat-read", "hand-edited-extra")


def test_compute_connector_permissions_can_empty_the_set_and_grant_the_wildcard() -> None:
    info = _slack_info()
    assert compute_connector_permissions(info, ("slack-read-all",), "slack-read-all", False) == ()
    assert compute_connector_permissions(info, (), "any", True) == ("any",)


def test_compute_connector_permissions_rejects_a_permission_outside_the_catalog() -> None:
    with pytest.raises(PermissionToggleError):
        compute_connector_permissions(_slack_info(), (), "slack-users-read", True)


_SHARED_PATH_PERMISSION = f"minds-file-server-read-{_DEVICE_ID}:/Users/me/notes"
_VERB_PERMISSION = WORKSPACE_VERBS[0].permission
_BASELINE_PERMISSION = "minds-api-proxy-call-agent-123"


def _self_config(granted: tuple[str, ...], schemas: dict[str, JsonValue] | None = None) -> LatchkeyPermissionsConfig:
    return LatchkeyPermissionsConfig(rules=({SELF_SCOPE: list(granted)},), schemas=schemas or {})


def test_compute_self_permissions_disable_preserves_unrelated_names() -> None:
    config = _self_config((_BASELINE_PERMISSION, _SHARED_PATH_PERMISSION, _VERB_PERMISSION))
    updated = compute_self_permissions(config, _SHARED_PATH_PERMISSION, False)
    assert updated == (_BASELINE_PERMISSION, _VERB_PERMISSION)


def test_compute_self_permissions_enable_requires_the_schema_definition() -> None:
    config = _self_config((_BASELINE_PERMISSION,), schemas={_SHARED_PATH_PERMISSION: {"type": "object"}})
    updated = compute_self_permissions(config, _SHARED_PATH_PERMISSION, True)
    assert updated == (_BASELINE_PERMISSION, _SHARED_PATH_PERMISSION)
    with pytest.raises(PermissionToggleError):
        compute_self_permissions(_self_config((_BASELINE_PERMISSION,)), _SHARED_PATH_PERMISSION, True)


def test_compute_self_permissions_is_none_for_a_no_op_flip() -> None:
    config = _self_config((_SHARED_PATH_PERMISSION,))
    assert compute_self_permissions(config, _SHARED_PATH_PERMISSION, True) is None
    assert compute_self_permissions(_self_config(()), _SHARED_PATH_PERMISSION, False) is None


def test_compute_self_permissions_rejects_non_toggleable_names() -> None:
    """Baseline / accounts names on the shared rule must not be reachable from the toggle routes."""
    with pytest.raises(PermissionToggleError):
        compute_self_permissions(_self_config((_BASELINE_PERMISSION,)), _BASELINE_PERMISSION, False)


# CLEANUP: drop the tests of grants from before devices below with the code they cover, once no
# policy carries a device-less file-sharing grant.
_LEGACY_SHARED_PATH_PERMISSION = "minds-file-server-read-/Users/me/notes"


def test_compute_self_permissions_revokes_the_grant_from_before_devices_with_its_twin() -> None:
    """Otherwise the path stays reachable at the device-less URL after the user stopped sharing it."""
    other_legacy_permission = "minds-file-server-write-/Users/me/notes"
    config = _self_config(
        (_BASELINE_PERMISSION, _LEGACY_SHARED_PATH_PERMISSION, _SHARED_PATH_PERMISSION, other_legacy_permission)
    )

    assert compute_self_permissions(config, _SHARED_PATH_PERMISSION, False) == (
        _BASELINE_PERMISSION,
        other_legacy_permission,
    )


def test_compute_self_permissions_revokes_a_grant_from_before_devices_that_has_no_twin() -> None:
    """On a desktop other than the one that migrated the policy, the old grant is all there is for the path."""
    config = _self_config((_BASELINE_PERMISSION, _LEGACY_SHARED_PATH_PERMISSION))

    assert compute_self_permissions(config, _SHARED_PATH_PERMISSION, False) == (_BASELINE_PERMISSION,)


def test_compute_self_permissions_refuses_a_name_from_before_devices() -> None:
    """Nothing grants such a name any more, including turning back on one whose schema is still in the file."""
    config = _self_config((_BASELINE_PERMISSION,), schemas={_LEGACY_SHARED_PATH_PERMISSION: {"type": "object"}})

    with pytest.raises(PermissionToggleError, match="not toggleable"):
        compute_self_permissions(config, _LEGACY_SHARED_PATH_PERMISSION, True)


def test_compute_self_permissions_enabling_a_shared_path_leaves_the_name_from_before_devices_off() -> None:
    schemas: dict[str, JsonValue] = {
        _SHARED_PATH_PERMISSION: {"type": "object"},
        _LEGACY_SHARED_PATH_PERMISSION: {"type": "object"},
    }

    updated = compute_self_permissions(_self_config((_BASELINE_PERMISSION,), schemas), _SHARED_PATH_PERMISSION, True)

    assert updated == (_BASELINE_PERMISSION, _SHARED_PATH_PERMISSION)


def _egress_config(scopes_and_device_ids: Sequence[tuple[str, str]]) -> LatchkeyPermissionsConfig:
    """A permissions file holding one desktop egress grant per ``(scope, device_id)``, in order."""
    return permissions_config_holding_grants(
        *(build_desktop_egress_grant(scope, device_id, None) for scope, device_id in scopes_and_device_ids)
    )


def _egress_rule_keys(scopes_and_device_ids: Sequence[tuple[str, str]]) -> list[str]:
    return sorted(build_desktop_egress_grant(scope, device_id, None)[0] for scope, device_id in scopes_and_device_ids)


@pytest.mark.parametrize(
    "device_id,is_machine_of_its_own,expected_fragment",
    [
        ("", True, "device id"),
        (_DEVICE_ID, False, "machine of its own"),
    ],
)
def test_describe_why_desktop_egress_is_unsupported_names_the_condition_that_is_not_met(
    device_id: str,
    is_machine_of_its_own: bool,
    expected_fragment: str,
) -> None:
    reason = describe_why_desktop_egress_is_unsupported(device_id, is_machine_of_its_own)
    assert reason is not None
    assert expected_fragment in reason


def test_describe_why_desktop_egress_is_unsupported_is_none_when_every_condition_is_met() -> None:
    assert describe_why_desktop_egress_is_unsupported(_DEVICE_ID, True) is None


def test_plan_desktop_egress_grant_changes_writes_the_whole_grant_of_every_scope_of_the_service() -> None:
    catalog = _desktop_egress_catalog()

    changes = plan_desktop_egress_grant_changes(
        LatchkeyPermissionsConfig(), {"github": build_desktop_egress_route((_DEVICE_ID,))}, catalog.as_mapping()
    )

    assert changes.grants_to_write == tuple(
        build_desktop_egress_grant(info.scope, _DEVICE_ID, info.scope_schema) for info in catalog.get("github")
    )
    assert len(changes.grants_to_write) == 2
    assert changes.rule_keys_to_delete == ()


_GITHUB_SCOPES = ("github-rest-api", "github-git")


@pytest.mark.parametrize(
    "existing,hops_by_service_name,expected_written,expected_deleted",
    [
        pytest.param(
            (),
            {"github": (_DEVICE_ID, _OTHER_DEVICE_ID, "self")},
            tuple((scope, device_id) for scope in _GITHUB_SCOPES for device_id in (_DEVICE_ID, _OTHER_DEVICE_ID)),
            (),
            id="two_desktops_need_a_grant_per_desktop_per_scope",
        ),
        pytest.param(
            (("github-rest-api", _DEVICE_ID),),
            {"github": (_DEVICE_ID,)},
            (("github-git", _DEVICE_ID),),
            (),
            id="a_grant_already_present_is_not_written_again",
        ),
        pytest.param(
            (("slack-api", _DEVICE_ID), ("github-git", _DEVICE_ID), ("github-git", _OTHER_DEVICE_ID)),
            {"github": (_OTHER_DEVICE_ID,)},
            (("github-rest-api", _OTHER_DEVICE_ID),),
            (("slack-api", _DEVICE_ID), ("github-git", _DEVICE_ID)),
            id="grants_no_route_needs_are_deleted",
        ),
        pytest.param(
            (("linear-api", _DEVICE_ID), ("linear-api", _OTHER_DEVICE_ID), ("slack-api", _DEVICE_ID)),
            {},
            (),
            (("slack-api", _DEVICE_ID),),
            id="a_grant_on_a_scope_outside_the_catalog_is_left_alone",
        ),
        pytest.param(
            (("slack-api", _DEVICE_ID),),
            {"slack": ("self",), "github": ("self",)},
            (),
            (("slack-api", _DEVICE_ID),),
            id="a_self_only_route_needs_none",
        ),
    ],
)
def test_plan_desktop_egress_grant_changes_brings_the_grants_in_line_with_the_routes(
    existing: tuple[tuple[str, str], ...],
    hops_by_service_name: dict[str, tuple[str, ...]],
    expected_written: tuple[tuple[str, str], ...],
    expected_deleted: tuple[tuple[str, str], ...],
) -> None:
    config = _egress_config(existing)
    # Every seeded grant has to read as a desktop egress grant, or a "left alone" case would pass vacuously.
    assert len(list_desktop_egress_grants(config)) == len(existing)

    changes = plan_desktop_egress_grant_changes(
        config,
        {name: build_desktop_egress_route(hops) for name, hops in hops_by_service_name.items()},
        _desktop_egress_catalog().as_mapping(),
    )

    assert sorted(rule_key for rule_key, _, _ in changes.grants_to_write) == _egress_rule_keys(expected_written)
    assert sorted(changes.rule_keys_to_delete) == _egress_rule_keys(expected_deleted)


@pytest.mark.parametrize(
    "rules,granted,expected_hops_by_service_name",
    [
        pytest.param(
            {"github": True},
            tuple((scope, _DEVICE_ID) for scope in _GITHUB_SCOPES),
            {"github": (_DEVICE_ID,)},
            id="a_legacy_service_goes_through_the_desktop_holding_its_grants",
        ),
        pytest.param(
            {"github": True},
            (
                ("github-rest-api", _OTHER_DEVICE_ID),
                *((scope, _DEVICE_ID) for scope in _GITHUB_SCOPES),
                ("github-git", _OTHER_DEVICE_ID),
            ),
            {"github": (_OTHER_DEVICE_ID, _DEVICE_ID)},
            id="every_desktop_holding_them_is_a_hop_in_file_order",
        ),
        pytest.param(
            {"github": True},
            (*((scope, _DEVICE_ID) for scope in _GITHUB_SCOPES), ("github-rest-api", _OTHER_DEVICE_ID)),
            {"github": (_DEVICE_ID,)},
            id="a_desktop_missing_one_scope_is_not_a_hop",
        ),
        pytest.param(
            {"github": True},
            (("github-rest-api", _DEVICE_ID), ("github-git", _OTHER_DEVICE_ID)),
            {},
            id="a_legacy_service_no_desktop_holds_every_scope_of_is_dropped",
        ),
        pytest.param(
            {"linear": True},
            (("linear-api", _DEVICE_ID),),
            {},
            id="a_legacy_service_the_catalog_does_not_know_is_dropped",
        ),
        pytest.param(
            {"slack": [_OTHER_DEVICE_ID, "self"], "github": True},
            tuple((scope, _DEVICE_ID) for scope in _GITHUB_SCOPES),
            {"slack": (_OTHER_DEVICE_ID, "self"), "github": (_DEVICE_ID,)},
            id="a_route_the_file_gives_is_kept_whatever_the_grants",
        ),
    ],
)
def test_resolve_desktop_egress_routes_reads_a_legacy_services_route_off_the_grants(
    rules: dict[str, JsonValue],
    granted: tuple[tuple[str, str], ...],
    expected_hops_by_service_name: dict[str, tuple[str, ...]],
) -> None:
    grants = list_desktop_egress_grants(_egress_config(granted))
    assert len(grants) == len(granted)

    route_by_service_name = resolve_desktop_egress_routes(
        parse_desktop_egress_rules(json.dumps(rules)), grants, _desktop_egress_catalog().as_mapping()
    )

    assert route_by_service_name == {
        name: DesktopEgressRoute(hops=hops) for name, hops in expected_hops_by_service_name.items()
    }


def _desktop_egress_latchkey(
    tmp_path: Path,
    accounts_by_service: dict[str, list[str]] | None = None,
) -> FakeAccountsLatchkey:
    return FakeAccountsLatchkey(
        latchkey_directory=tmp_path,
        latchkey_binary="/nonexistent",
        accounts_by_service=accounts_by_service if accounts_by_service is not None else {"slack": [_ACCOUNT]},
    )


def _give_host_a_machine_of_its_own(latchkey: FakeAccountsLatchkey, host: HostId) -> None:
    store_machine_encryption_key(latchkey.plugin_data_dir, host, SecretStr("machine-key-5820"))


def _write_desktop_egress_rules_copy(latchkey: FakeAccountsLatchkey, host: HostId, rules_json: str) -> None:
    rules_path = desktop_egress_rules_path_for_host(latchkey.plugin_data_dir, host)
    rules_path.parent.mkdir(parents=True, exist_ok=True)
    rules_path.write_text(rules_json)


@pytest.mark.parametrize(
    "rules_json,expected_hops_by_service_name",
    [
        (None, {}),
        (
            json.dumps({"slack": [_OTHER_DEVICE_ID, _DEVICE_ID, "self"], "github": ["self"]}),
            {"slack": (_OTHER_DEVICE_ID, _DEVICE_ID, "self")},
        ),
        (json.dumps({"slack": True, "github": True}), {"slack": (_DEVICE_ID,)}),
        ("[not rules", {}),
    ],
)
def test_read_workspace_desktop_egress_routes_reads_every_route_off_the_rules_copy(
    tmp_path: Path,
    rules_json: str | None,
    expected_hops_by_service_name: dict[str, tuple[str, ...]],
) -> None:
    host = HostId()
    latchkey = _desktop_egress_latchkey(tmp_path)
    if rules_json is not None:
        _write_desktop_egress_rules_copy(latchkey, host, rules_json)

    route_by_service_name = read_workspace_desktop_egress_routes(
        latchkey.plugin_data_dir,
        host,
        _egress_config((("slack-api", _DEVICE_ID),)),
        _desktop_egress_catalog().as_mapping(),
    )

    assert route_by_service_name == {
        name: DesktopEgressRoute(hops=hops) for name, hops in expected_hops_by_service_name.items()
    }


def test_describe_why_workspace_desktop_egress_is_unsupported_checks_the_hosts_machine_store(tmp_path: Path) -> None:
    host = HostId()
    latchkey = _desktop_egress_latchkey(tmp_path)
    data_dir = latchkey.plugin_data_dir

    without_machine = describe_why_workspace_desktop_egress_is_unsupported(data_dir, host, _DEVICE_ID)
    assert without_machine is not None
    assert "machine of its own" in without_machine

    _give_host_a_machine_of_its_own(latchkey, host)
    assert describe_why_workspace_desktop_egress_is_unsupported(data_dir, host, _DEVICE_ID) is None
    without_device_id = describe_why_workspace_desktop_egress_is_unsupported(data_dir, host, "")
    assert without_device_id is not None
    assert "device id" in without_device_id


_THIS_DESKTOP_REMOTE_EXECUTION = f"remote-execution-{_DEVICE_ID}"


@pytest.mark.witnesses(
    "remote-execution.grant-is-its-own-kind",
    partial="only that the permissions screen cannot mint one; the catalog, verb-file and baseline checks are mngr_latchkey's permission_requests_test",
)
def test_compute_self_permissions_revokes_a_remote_execution_grant_but_never_grants_one() -> None:
    config = LatchkeyPermissionsConfig(
        rules=({SELF_SCOPE: [_BASELINE_PERMISSION, _THIS_DESKTOP_REMOTE_EXECUTION]},),
        schemas={_THIS_DESKTOP_REMOTE_EXECUTION: {"type": "object"}},
    )

    assert compute_self_permissions(config, _THIS_DESKTOP_REMOTE_EXECUTION, enabled=False) == (_BASELINE_PERMISSION,)
    revoked = LatchkeyPermissionsConfig(rules=({SELF_SCOPE: [_BASELINE_PERMISSION]},), schemas=config.schemas)
    with pytest.raises(PermissionToggleError, match="asks for it from inside the workspace"):
        compute_self_permissions(revoked, _THIS_DESKTOP_REMOTE_EXECUTION, enabled=True)


# Implicit permissions: the handshake every grant carries


def test_compute_connector_permissions_adds_the_handshake_to_whatever_is_chosen() -> None:
    enabled = compute_connector_permissions(implicit_permissions_test_info(), (), "notion-mcp-search", True)
    assert enabled == ("notion-mcp-search", "notion-mcp-session")


def test_compute_connector_permissions_drops_the_handshake_with_the_last_chosen_permission() -> None:
    """Nothing chosen means nothing granted: a rule holding the handshake alone would be useless and misleading."""
    current = ("notion-mcp-search", "notion-mcp-session")
    assert compute_connector_permissions(implicit_permissions_test_info(), current, "notion-mcp-search", False) == ()


def test_compute_connector_permissions_repairs_a_grant_written_without_its_handshake() -> None:
    """A rule from before the handshake was implied picks it up on its first flip."""
    updated = compute_connector_permissions(
        implicit_permissions_test_info(), ("notion-mcp-search",), "notion-mcp-read-all", True
    )
    assert updated == ("notion-mcp-read-all", "notion-mcp-search", "notion-mcp-session")


def test_compute_connector_permissions_refuses_to_flip_the_handshake_itself() -> None:
    with pytest.raises(PermissionToggleError):
        compute_connector_permissions(
            implicit_permissions_test_info(), ("notion-mcp-search", "notion-mcp-session"), "notion-mcp-session", False
        )
