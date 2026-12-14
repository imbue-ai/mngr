import base64
import json
from pathlib import Path
from typing import Any
from typing import Final

import httpx2
import pytest
from pydantic import Field

from imbue.minds.config.data_types import ClientEnvConfig
from imbue.minds.desktop_client.api_models import SharingGrantList
from imbue.minds.desktop_client.api_models import SharingGrantsDocument
from imbue.minds.desktop_client.backend_resolver import StaticBackendResolver
from imbue.minds.desktop_client.conftest import FAKE_CONNECTOR_URL
from imbue.minds.desktop_client.conftest import FakeImbueCloudCli
from imbue.minds.desktop_client.conftest import SucceedingCreateShareCli
from imbue.minds.desktop_client.conftest import make_fake_imbue_cloud_cli
from imbue.minds.desktop_client.conftest import make_session_store_for_test
from imbue.minds.desktop_client.conftest import make_share_probe_result
from imbue.minds.desktop_client.forward_identity import ForwardHeadersFile
from imbue.minds.desktop_client.forward_identity import ForwardIdentityPublisher
from imbue.minds.desktop_client.identity_records import IdentityCache
from imbue.minds.desktop_client.identity_records import IdentityRecord
from imbue.minds.desktop_client.identity_records import now_utc
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudCli
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudEmailNotVerifiedCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudQuotaExceededCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudSessionExpiredCliError
from imbue.minds.desktop_client.imbue_cloud_cli import InvitationOutcomeCliEntry
from imbue.minds.desktop_client.imbue_cloud_cli import ShareCliInfo
from imbue.minds.desktop_client.imbue_cloud_cli import UserIdentityCliInfo
from imbue.minds.desktop_client.latchkey.machine_operations import MachineOperator
from imbue.minds.desktop_client.latchkey.testing import FakeAccountsLatchkey
from imbue.minds.desktop_client.mock_machine_operator_test import RecordingMachineOperator
from imbue.minds.desktop_client.mock_machine_operator_test import build_recording_machine_operator
from imbue.minds.desktop_client.session_store import MultiAccountSessionStore
from imbue.minds.desktop_client.share_materials_injection import ShareAgentProbe
from imbue.minds.desktop_client.share_materials_injection import ShareGatewayStatusCache
from imbue.minds.desktop_client.share_materials_injection import ShareStateReader
from imbue.minds.desktop_client.share_materials_injection import read_share_state_from_agent
from imbue.minds.desktop_client.share_materials_injection import render_grants_document_toml
from imbue.minds.desktop_client.share_materials_injection import render_grants_toml
from imbue.minds.desktop_client.share_materials_injection import render_share_identities_json
from imbue.minds.desktop_client.share_targets import SharePushTarget
from imbue.minds.desktop_client.share_targets import SharePushTargets
from imbue.minds.desktop_client.sharing_handler import GrantsRefusedError
from imbue.minds.desktop_client.sharing_handler import PublicationUnknownReason
from imbue.minds.desktop_client.sharing_handler import ShareMaterialsWriteError
from imbue.minds.desktop_client.sharing_handler import ShareQuotaExceededError
from imbue.minds.desktop_client.sharing_handler import SharingError
from imbue.minds.desktop_client.sharing_handler import SharingFailureReason
from imbue.minds.desktop_client.sharing_handler import _parse_grants_toml
from imbue.minds.desktop_client.sharing_handler import _publish_workspace_with_cli
from imbue.minds.desktop_client.sharing_handler import _resolve_grant_identities
from imbue.minds.desktop_client.sharing_handler import _save_grants_with_cli
from imbue.minds.desktop_client.sharing_handler import connector_failure_error
from imbue.minds.desktop_client.sharing_handler import describe_connector_failure
from imbue.minds.desktop_client.sharing_handler import get_local_sharing
from imbue.minds.desktop_client.sharing_handler import get_share_gateway_status_cached
from imbue.minds.desktop_client.sharing_handler import get_sharing
from imbue.minds.desktop_client.sharing_handler import migrate_stale_share
from imbue.minds.desktop_client.sharing_handler import pick_lowest_latency_relay_region
from imbue.minds.desktop_client.sharing_handler import probe_share_readiness
from imbue.minds.desktop_client.sharing_handler import resolve_account_email_for_workspace
from imbue.minds.desktop_client.sharing_handler import resolve_agent_for_host
from imbue.minds.desktop_client.sharing_handler import sharing_owner_absence_of
from imbue.minds.desktop_client.sharing_handler import sharing_owner_failure_reason
from imbue.minds.desktop_client.sharing_handler import split_relay_endpoint
from imbue.minds.desktop_client.sharing_handler import unpublish_workspace
from imbue.minds.desktop_client.testing import ForwardHandler
from imbue.minds.desktop_client.testing import WorkspaceDirectoryMngrCaller
from imbue.minds.desktop_client.testing import is_share_env_written_by
from imbue.minds.desktop_client.testing import is_share_grants_written_by
from imbue.minds.desktop_client.testing import make_fake_workspace_routes_client
from imbue.minds.desktop_client.testing import make_share_workspace
from imbue.minds.desktop_client.testing import read_injected_share_env_text
from imbue.minds.desktop_client.testing import routing_workspace_forward
from imbue.minds.desktop_client.testing import too_new_workspace_routes_client
from imbue.minds.desktop_client.testing import workspace_route_requests
from imbue.minds.desktop_client.workspace_routes import NEWER_WORKSPACE_SENTENCE
from imbue.minds.desktop_client.workspace_routes import WorkspaceRoutesClient
from imbue.minds.desktop_client.workspace_routes import bind_workspace_routes
from imbue.minds.errors import WorkspaceSyncError
from imbue.minds.utils.mngr_caller import MngrCallResult
from imbue.minds.utils.mngr_caller import MngrCaller
from imbue.minds.utils.testing import RecordingMngrCaller
from imbue.minds.utils.testing import ScriptedMngrCaller
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import HostId
from imbue.mngr_forward.proxy_pages import PROXY_REASON_HEADER

_DOMAIN = "host-" + "a" * 32 + "." + "b" * 32 + ".us1.shares.example"


def _client_env_config() -> ClientEnvConfig:
    return ClientEnvConfig(connector_url=FAKE_CONNECTOR_URL, litellm_proxy_url=FAKE_CONNECTOR_URL)


def test_probe_share_readiness_true_on_any_http_response() -> None:
    def _handler(request: httpx2.Request) -> httpx2.Response:
        assert str(request.url) == f"https://{_DOMAIN}/"
        return httpx2.Response(302, headers={"location": "https://accounts.example/share/authorize?x=1"})

    client = httpx2.Client(transport=httpx2.MockTransport(_handler), follow_redirects=False)
    assert probe_share_readiness(client, _DOMAIN) is True


def test_probe_share_readiness_true_even_on_403() -> None:
    def _handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(403)

    client = httpx2.Client(transport=httpx2.MockTransport(_handler), follow_redirects=False)
    assert probe_share_readiness(client, _DOMAIN) is True


def test_probe_share_readiness_false_on_transport_error() -> None:
    def _handler(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("relay not reachable")

    client = httpx2.Client(transport=httpx2.MockTransport(_handler), follow_redirects=False)
    assert probe_share_readiness(client, _DOMAIN) is False


def test_split_relay_endpoint_handles_hostnames_and_ipv6_literals() -> None:
    assert split_relay_endpoint("relay-us1.example:7000") == ("relay-us1.example", 7000)
    assert split_relay_endpoint("203.0.113.9:7000") == ("203.0.113.9", 7000)
    # Bracketed IPv6 literals unwrap to the bare address.
    assert split_relay_endpoint("[::1]:7000") == ("::1", 7000)
    assert split_relay_endpoint("[2001:db8::2]:7000") == ("2001:db8::2", 7000)
    # Malformed shapes: no port, empty host, non-numeric port, unbracketed
    # IPv6 (ambiguous port split), empty brackets.
    assert split_relay_endpoint("relay-us1.example") is None
    assert split_relay_endpoint(":7000") is None
    assert split_relay_endpoint("relay-us1.example:web") is None
    assert split_relay_endpoint("2001:db8::2:7000") is None
    assert split_relay_endpoint("[]:7000") is None


def test_pick_lowest_latency_relay_region_prefers_the_fastest_reachable_relay() -> None:
    relays = {"us1": ("relay-us1.example:7000",), "us2": ("relay-us2.example:7000",)}
    seconds_by_endpoint = {"relay-us1.example:7000": 0.120, "relay-us2.example:7000": 0.030}

    picked = pick_lowest_latency_relay_region(relays, lambda endpoint: seconds_by_endpoint[endpoint])

    assert picked == "us2"


def test_pick_lowest_latency_relay_region_skips_unreachable_relays() -> None:
    relays = {"us1": ("relay-us1.example:7000",), "us2": ("relay-us2.example:7000",)}
    seconds_by_endpoint: dict[str, float | None] = {
        "relay-us1.example:7000": None,
        "relay-us2.example:7000": 0.500,
    }

    picked = pick_lowest_latency_relay_region(relays, lambda endpoint: seconds_by_endpoint[endpoint])

    assert picked == "us2"


def test_pick_lowest_latency_relay_region_scores_a_region_by_its_best_endpoint() -> None:
    # us1's second relay is unreachable, but its first answers fastest: the
    # region is scored by its best endpoint, so one dead relay never costs a
    # region the pick.
    relays = {
        "us1": ("relay-us1a.example:7000", "relay-us1b.example:7000"),
        "us2": ("relay-us2.example:7000",),
    }
    seconds_by_endpoint: dict[str, float | None] = {
        "relay-us1a.example:7000": 0.020,
        "relay-us1b.example:7000": None,
        "relay-us2.example:7000": 0.100,
    }

    picked = pick_lowest_latency_relay_region(relays, lambda endpoint: seconds_by_endpoint[endpoint])

    assert picked == "us1"


def test_pick_lowest_latency_relay_region_returns_none_when_nothing_answers() -> None:
    relays = {"us1": ("relay-us1.example:7000",), "us2": ("relay-us2.example:7000",)}

    assert pick_lowest_latency_relay_region(relays, lambda endpoint: None) is None


def test_pick_lowest_latency_relay_region_skips_measurement_for_a_single_region() -> None:
    def _must_not_measure(endpoint: str) -> float | None:
        raise AssertionError(f"unexpected measurement of {endpoint}")

    assert pick_lowest_latency_relay_region({"us1": ("relay-us1.example:7000",)}, _must_not_measure) == "us1"
    assert pick_lowest_latency_relay_region({}, _must_not_measure) is None


def test_grants_toml_roundtrips_through_render_and_parse() -> None:
    # ``users`` must survive the round trip verbatim: the gateway writes user
    # ids into it when it upgrades an invite, and a save that dropped them
    # would revoke access.
    workspace_grants = {"users": ["user-1"], "emails": ["bob@example.com"], "email_domains": ["partner.org"]}
    service_grants = {
        "web": {"users": [], "emails": ["carol@example.com"], "email_domains": []},
        "my-app": {"users": ["user-2", "user-3"], "emails": [], "email_domains": ["viewer.dev"]},
    }

    rendered = render_grants_toml(workspace_grants, service_grants)
    parsed = _parse_grants_toml(rendered)

    assert parsed is not None
    parsed_workspace, parsed_services = parsed
    assert parsed_workspace == workspace_grants
    assert parsed_services == service_grants


def test_parse_grants_toml_reports_malformation_as_none() -> None:
    assert _parse_grants_toml("not toml [[") is None


def test_parse_grants_toml_tolerates_wrong_shapes_as_empty() -> None:
    # The value's meaning is unambiguous, just wrong.
    parsed = _parse_grants_toml("workspace = 'not-a-table'")
    assert parsed is not None
    workspace_grants, service_grants = parsed
    assert workspace_grants == {"users": [], "emails": [], "email_domains": []}
    assert service_grants == {}


def test_parse_grants_toml_reads_a_document_written_before_users_existed() -> None:
    # A grants file from before this change has no ``users`` key; it reads as
    # an empty list rather than as malformed.
    parsed = _parse_grants_toml('[workspace]\nemails = ["a@example.com"]\nemail_domains = []\n')
    assert parsed is not None
    workspace_grants, _service_grants = parsed
    assert workspace_grants == {"users": [], "emails": ["a@example.com"], "email_domains": []}


def test_describe_connector_failure_reports_an_expired_session() -> None:
    # Not "signed out": the account is still in this device's credential list,
    # so the app goes on showing it as signed in.
    exc = ImbueCloudSessionExpiredCliError(
        "shares create failed: Refresh rejected by connector: Session missing in db"
    )
    message = describe_connector_failure(exc)
    assert message == "Your Imbue Cloud session has expired. You may need to log out and log in again."
    assert "signed out" not in message


def test_describe_connector_failure_reports_an_expired_session_wrapped_by_the_caller() -> None:
    cli_error = ImbueCloudSessionExpiredCliError("sync records push: Refresh rejected by connector: UNAUTHORISED")
    wrapped = WorkspaceSyncError(f"could not push the association to the connector: {cli_error}")
    wrapped.__cause__ = cli_error
    assert describe_connector_failure(wrapped) == (
        "Your Imbue Cloud session has expired. You may need to log out and log in again."
    )


def test_describe_connector_failure_reports_a_rejected_access_token_as_an_expired_session() -> None:
    exc = ImbueCloudCliError("shares create failed: Unauthenticated (401): try refresh token")
    exc.stderr = json.dumps(
        {"error": "Unauthenticated (401): try refresh token", "error_class": "ImbueCloudAuthError"}
    )
    assert describe_connector_failure(exc) == (
        "Your Imbue Cloud session has expired. You may need to log out and log in again."
    )


def test_describe_connector_failure_reports_an_unverified_email_relayed_in_a_plain_auth_failure() -> None:
    message = 'Unauthenticated (401): {"detail":"Email not verified"}'
    exc = ImbueCloudCliError(f"sync records push failed: {message}")
    exc.stderr = json.dumps({"error": message, "error_class": "ImbueCloudAuthError"})
    assert describe_connector_failure(exc) == (
        "Imbue Cloud has not verified this account's email address. Verify it, then retry."
    )


def test_describe_connector_failure_reports_an_unverified_email() -> None:
    exc = ImbueCloudCliError('sync records push failed: Unauthenticated (401): {"detail":"Email not verified"}')
    assert describe_connector_failure(exc) == (
        "Imbue Cloud has not verified this account's email address. Verify it, then retry."
    )


def test_describe_connector_failure_reports_the_typed_verification_refusal() -> None:
    exc = ImbueCloudEmailNotVerifiedCliError(
        "shares invite: This action requires a verified email address (x@example.com). "
        "Verify it via the link we email you, then retry."
    )

    assert describe_connector_failure(exc) == (
        "Imbue Cloud has not verified this account's email address. Verify it, then retry."
    )


def test_describe_connector_failure_keeps_an_unrecognized_message() -> None:
    # Better the connector's own wording than a pointer to a log file.
    exc = ImbueCloudCliError("shares create failed: Connector error 500: upstream exploded")
    assert describe_connector_failure(exc) == "shares create failed: Connector error 500: upstream exploded"


def test_resolve_agent_for_host_falls_back_to_the_workspace_record(tmp_path: Path) -> None:
    """A stopped (undiscovered) machine still resolves via its active workspace record.

    Without the fallback, the share panel of a stopped machine read as "not
    shared" and disable returned 502 even while a connector share was active.
    """
    agent_id = AgentId.generate()
    host_id = str(HostId.generate())
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id="user-rec-1", email="rec@example.com")
    store = make_session_store_for_test(tmp_path, cli=cli)
    store.associate_created_workspace(
        user_id="user-rec-1",
        agent_id=str(agent_id),
        host_id=host_id,
        display_name="stopped-machine",
        color=None,
        is_cloud_row=False,
    )
    undiscovered = StaticBackendResolver(url_by_agent_and_service={})

    assert resolve_agent_for_host(undiscovered, host_id, store) == agent_id


def test_resolve_agent_for_host_raises_when_neither_discovery_nor_records_know_the_host(tmp_path: Path) -> None:
    store = make_session_store_for_test(tmp_path, cli=make_fake_imbue_cloud_cli())
    undiscovered = StaticBackendResolver(url_by_agent_and_service={})

    with pytest.raises(SharingError, match="No workspace is known"):
        resolve_agent_for_host(undiscovered, str(HostId.generate()), store)


def _unpublished_workspace_for_test(tmp_path: Path, caller: MngrCaller) -> tuple[str, StaticBackendResolver, Any]:
    """A machine with no connector share whose workspace answers execs through ``caller``."""
    agent_id = AgentId.generate()
    host_id = str(HostId.generate())
    cli = FakeImbueCloudCli(connector_url=FAKE_CONNECTOR_URL, mngr_caller=caller)
    cli.add_account(user_id="user-unpublished-1", email="owner@example.com")
    store = make_session_store_for_test(tmp_path, cli=cli)
    store.associate_created_workspace(
        user_id="user-unpublished-1",
        agent_id=str(agent_id),
        host_id=host_id,
        display_name="unpublished-machine",
        color=None,
        is_cloud_row=False,
    )
    return host_id, StaticBackendResolver(url_by_agent_and_service={}), (cli, store)


def test_get_sharing_reports_the_grants_of_an_unpublished_workspace(tmp_path: Path) -> None:
    grants_toml = render_grants_toml(
        {"users": [], "emails": ["friend@example.com"], "email_domains": ["partner.org"]}, {}
    )
    caller = RecordingMngrCaller(result=make_share_probe_result(grants_toml_text=grants_toml))
    host_id, resolver, (cli, store) = _unpublished_workspace_for_test(tmp_path, caller)

    document = get_sharing(host_id, resolver, cli, store, None, None, None, None, None, ShareStateReader(), None)

    assert document["enabled"] is False
    assert document["url"] is None
    assert document["grants"]["workspace"] == {
        "users": [],
        "emails": ["friend@example.com"],
        "email_domains": ["partner.org"],
    }
    assert document["grants_synced"] is None
    assert document["invitation_outcomes"] is None
    # Unpublished: the one exec, then the status read, and nothing pushed.
    assert len([call for call in caller.calls if call and call[0] == "exec"]) == 1
    assert cli.pushed_grants_documents == []


def test_get_sharing_reports_an_empty_document_for_a_workspace_that_has_never_been_published(
    tmp_path: Path,
) -> None:
    caller = RecordingMngrCaller(result=make_share_probe_result())
    host_id, resolver, (cli, store) = _unpublished_workspace_for_test(tmp_path, caller)

    document = get_sharing(host_id, resolver, cli, store, None, None, None, None, None, ShareStateReader(), None)

    assert document["enabled"] is False
    assert document["grants"] == {"workspace": {"users": [], "emails": [], "email_domains": []}, "services": {}}


def test_get_sharing_reports_unknown_grants_when_an_unpublished_workspace_cannot_be_read(tmp_path: Path) -> None:
    # Unreadable must stay distinguishable from empty even while off.
    caller = RecordingMngrCaller(result=MngrCallResult(returncode=1, stderr="agent offline"))
    host_id, resolver, (cli, store) = _unpublished_workspace_for_test(tmp_path, caller)

    document = get_sharing(host_id, resolver, cli, store, None, None, None, None, None, ShareStateReader(), None)

    assert document["enabled"] is False
    assert document["grants"] is None


def test_get_sharing_does_not_draw_a_share_it_could_not_read_as_off(tmp_path: Path) -> None:
    caller = RecordingMngrCaller(result=make_share_probe_result())
    host_id, resolver, (cli, store) = _unpublished_workspace_for_test(tmp_path, caller)
    cli.is_share_lookup_failing = True

    document = get_sharing(host_id, resolver, cli, store, None, None, None, None, None, ShareStateReader(), None)

    assert document["enabled"] is False
    assert document["publication_unknown_reason"] == PublicationUnknownReason.UNREADABLE


def test_get_sharing_says_the_owner_is_signed_out_rather_than_that_the_workspace_is_unshared(tmp_path: Path) -> None:
    caller = RecordingMngrCaller(result=make_share_probe_result())
    host_id, resolver, (cli, store) = _unpublished_workspace_for_test(tmp_path, caller)
    cli.auth_signout(account="owner@example.com")
    store.invalidate_identity_cache()

    document = get_sharing(host_id, resolver, cli, store, None, None, None, None, None, ShareStateReader(), None)

    assert document["publication_unknown_reason"] == PublicationUnknownReason.OWNER_SIGNED_OUT


def test_get_sharing_reads_an_unshared_workspace_as_known(tmp_path: Path) -> None:
    caller = RecordingMngrCaller(result=make_share_probe_result())
    host_id, resolver, (cli, store) = _unpublished_workspace_for_test(tmp_path, caller)

    document = get_sharing(host_id, resolver, cli, store, None, None, None, None, None, ShareStateReader(), None)

    assert document["enabled"] is False
    assert document["publication_unknown_reason"] is None


def test_get_sharing_of_a_published_workspace_pushes_once_and_carries_what_the_push_answered(tmp_path: Path) -> None:
    # One exec and one connector call: the push answers the share, the outcomes,
    # and the grantees' records, which the cache keeps for the reads that push nothing.
    grants_toml = render_grants_toml({"users": ["user-2"], "emails": ["friend@example.com"], "email_domains": []}, {})
    caller = RecordingMngrCaller(
        result=make_share_probe_result(is_share_env_present=True, grants_toml_text=grants_toml)
    )
    host_id, resolver, (cli, store) = _unpublished_workspace_for_test(tmp_path, caller)
    cli.add_share("owner@example.com", host_id)
    cli.invitation_outcomes_to_return = [
        InvitationOutcomeCliEntry(kind="email", value="friend@example.com", app="system_interface", outcome="invited")
    ]
    cli.identities_to_return = [UserIdentityCliInfo(user_id="user-2", email="carol@example.com", display_name="Carol")]
    cache = IdentityCache(path=tmp_path / "identity_cache.json")

    document = get_sharing(host_id, resolver, cli, store, cache, None, None, None, None, ShareStateReader(), None)

    assert document["enabled"] is True
    assert document["grants_synced"] is True
    assert [(entry["value"], entry["outcome"]) for entry in document["invitation_outcomes"]] == [
        ("friend@example.com", "invited")
    ]
    assert document["identities"]["user-2"]["display_name"] == "Carol"
    cached = cache.get("user-2")
    assert cached is not None and cached.record.email == "carol@example.com"
    assert len([call for call in caller.calls if call and call[0] == "exec"]) == 1
    assert len(cli.pushed_grants_documents) == 1


def test_get_sharing_reads_the_status_when_the_push_fails(tmp_path: Path) -> None:
    grants_toml = render_grants_toml({"users": [], "emails": ["friend@example.com"], "email_domains": []}, {})
    caller = RecordingMngrCaller(
        result=make_share_probe_result(is_share_env_present=True, grants_toml_text=grants_toml)
    )
    host_id, resolver, (cli, store) = _unpublished_workspace_for_test(tmp_path, caller)
    cli.add_share("owner@example.com", host_id)
    cli.is_grants_push_failing = True

    document = get_sharing(host_id, resolver, cli, store, None, None, None, None, None, ShareStateReader(), None)

    # The switch stays on (the status read says so); the document is marked as
    # not synced, so the panel sends it again, and reads the outcomes itself.
    assert document["enabled"] is True
    assert document["grants_synced"] is False
    assert document["invitation_outcomes"] is None
    assert document["grants"]["workspace"]["emails"] == ["friend@example.com"]


def test_get_sharing_reports_a_share_the_connector_no_longer_holds_as_unpublished(tmp_path: Path) -> None:
    # Materials still in the workspace, but the share was unpublished elsewhere:
    # the push is refused as not_published, and that is the answer.
    caller = RecordingMngrCaller(result=make_share_probe_result(is_share_env_present=True))
    host_id, resolver, (cli, store) = _unpublished_workspace_for_test(tmp_path, caller)

    document = get_sharing(host_id, resolver, cli, store, None, None, None, None, None, ShareStateReader(), None)

    assert document["enabled"] is False
    assert document["grants_synced"] is None
    assert cli.pushed_grants_documents == []


def _account_refusal_reason(store: Any, agent_id: AgentId) -> SharingFailureReason:
    with pytest.raises(SharingError) as exc_info:
        resolve_account_email_for_workspace(store, agent_id)
    return exc_info.value.reason


def test_resolve_account_email_tells_apart_why_no_account_owns_the_workspace(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = make_session_store_for_test(tmp_path, cli=cli)
    unlinked = AgentId.generate()

    # Nobody signed in: signing in is the remedy.
    assert _account_refusal_reason(store, unlinked) == SharingFailureReason.NOT_SIGNED_IN

    # Someone signed in, but the workspace is linked to nobody.
    cli.add_account(user_id="user-linker-1", email="linker@example.com")
    store.invalidate_identity_cache()
    assert _account_refusal_reason(store, unlinked) == SharingFailureReason.NOT_LINKED

    # The list of accounts could not be read: nothing can be said about the link.
    cli.is_auth_list_failing = True
    store.invalidate_identity_cache()
    assert _account_refusal_reason(store, unlinked) == SharingFailureReason.ACCOUNTS_UNREADABLE


def test_resolve_account_email_names_a_signed_out_owner(tmp_path: Path) -> None:
    caller = RecordingMngrCaller(result=make_share_probe_result())
    host_id, resolver, (cli, store) = _unpublished_workspace_for_test(tmp_path, caller)
    agent_id = resolve_agent_for_host(resolver, host_id, store)
    assert resolve_account_email_for_workspace(store, agent_id) == "owner@example.com"

    cli.auth_signout(account="owner@example.com")
    store.invalidate_identity_cache()

    assert _account_refusal_reason(store, agent_id) == SharingFailureReason.OWNER_SIGNED_OUT


def test_sharing_owner_absence_is_none_with_an_account_and_names_a_signed_out_owner_as_unknown(
    tmp_path: Path,
) -> None:
    caller = RecordingMngrCaller(result=make_share_probe_result())
    host_id, resolver, (cli, store) = _unpublished_workspace_for_test(tmp_path, caller)
    agent_id = resolve_agent_for_host(resolver, host_id, store)
    assert sharing_owner_absence_of(sharing_owner_failure_reason(store, agent_id)) is None

    cli.auth_signout(account="owner@example.com")
    store.invalidate_identity_cache()

    assert (
        sharing_owner_absence_of(sharing_owner_failure_reason(store, agent_id))
        is PublicationUnknownReason.OWNER_SIGNED_OUT
    )


def test_sharing_owner_absence_is_none_for_a_workspace_no_account_ever_shared(tmp_path: Path) -> None:
    # Nobody here could have shared it, so it reads as unshared and not as unknown.
    caller = RecordingMngrCaller(result=make_share_probe_result())
    _, _, (_, store) = _unpublished_workspace_for_test(tmp_path, caller)
    never_shared = AgentId("agent-" + "9" * 32)

    assert sharing_owner_absence_of(sharing_owner_failure_reason(store, never_shared)) is None


def test_sharing_owner_failure_reason_names_why_no_account_can_share_the_workspace(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = make_session_store_for_test(tmp_path, cli=cli)
    unlinked = AgentId.generate()

    assert sharing_owner_failure_reason(None, unlinked) is SharingFailureReason.UNAVAILABLE
    assert sharing_owner_failure_reason(store, unlinked) is SharingFailureReason.NOT_SIGNED_IN
    # Told apart from nobody signed in, which the publication reading takes as the same thing.
    assert sharing_owner_absence_of(SharingFailureReason.NOT_SIGNED_IN) is None

    cli.add_account(user_id="user-linker-1", email="linker@example.com")
    store.invalidate_identity_cache()
    assert sharing_owner_failure_reason(store, unlinked) is SharingFailureReason.NOT_LINKED
    assert sharing_owner_absence_of(SharingFailureReason.NOT_SIGNED_IN) is None

    cli.is_auth_list_failing = True
    store.invalidate_identity_cache()
    assert sharing_owner_failure_reason(store, unlinked) is SharingFailureReason.ACCOUNTS_UNREADABLE


def test_sharing_owner_failure_reason_is_none_with_an_account_and_names_a_signed_out_owner(tmp_path: Path) -> None:
    caller = RecordingMngrCaller(result=make_share_probe_result())
    host_id, resolver, (cli, store) = _unpublished_workspace_for_test(tmp_path, caller)
    agent_id = resolve_agent_for_host(resolver, host_id, store)
    assert sharing_owner_failure_reason(store, agent_id) is None

    cli.auth_signout(account="owner@example.com")
    store.invalidate_identity_cache()

    assert sharing_owner_failure_reason(store, agent_id) is SharingFailureReason.OWNER_SIGNED_OUT


def _quota_refusal(limit: float | None, current: float | None) -> ImbueCloudQuotaExceededCliError:
    refusal = ImbueCloudQuotaExceededCliError("shares create: refused")
    refusal.limit = limit
    refusal.current = current
    return refusal


def test_connector_failure_error_reads_a_plan_refusal_as_the_guest_refusal_or_the_share_limit() -> None:
    guest_refusal = connector_failure_error("Could not publish this workspace", _quota_refusal(0, 0))
    capped = connector_failure_error("Could not publish this workspace", _quota_refusal(3, 3))
    # A refusal whose body carried no numbers is not a zero cap: the panel words it without them.
    uncounted = connector_failure_error("Could not publish this workspace", _quota_refusal(None, None))

    assert guest_refusal.reason == SharingFailureReason.WAITLISTED
    # Freeing a slot does nothing for a guest, so it is not the quota refusal the routes link from.
    assert not isinstance(guest_refusal, ShareQuotaExceededError)
    assert isinstance(uncounted, ShareQuotaExceededError)
    assert (uncounted.reason, uncounted.limit, uncounted.current) == (
        SharingFailureReason.SHARE_LIMIT_REACHED,
        None,
        None,
    )
    assert isinstance(capped, ShareQuotaExceededError)
    assert (capped.limit, capped.current) == (3, 3)
    # The connector's own words stay in the message, for the details.
    assert "shares create: refused" in str(capped)


def test_connector_failure_error_reads_an_expired_session_as_a_sign_in_to_renew() -> None:
    failure = connector_failure_error(
        "Could not publish this workspace",
        ImbueCloudSessionExpiredCliError("Refresh rejected by connector: Session missing in db or has expired"),
    )

    assert failure.reason == SharingFailureReason.SIGN_IN_EXPIRED


def test_unpublish_workspace_drops_the_forward_identity_entry_and_requests_a_sync(tmp_path: Path) -> None:
    agent_id = AgentId.generate()
    host_id = str(HostId.generate())
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id="user-rec-1", email="rec@example.com")
    store = make_session_store_for_test(tmp_path, cli=cli)
    store.associate_created_workspace(
        user_id="user-rec-1",
        agent_id=str(agent_id),
        host_id=host_id,
        display_name="shared-machine",
        color=None,
        is_cloud_row=False,
    )
    resolver = StaticBackendResolver(url_by_agent_and_service={})
    headers_file = ForwardHeadersFile(path=tmp_path / "forward_headers.json")
    sync_requests: list[str] = []
    forward_identity = ForwardIdentityPublisher(
        session_store=store,
        headers_file=headers_file,
        on_shared_workspaces_changed=lambda: sync_requests.append("kick"),
    )
    forward_identity.mark_shared(str(agent_id), "user-rec-1")
    assert str(agent_id) in json.loads(headers_file.path.read_text())
    assert sync_requests == ["kick"]

    unpublish_workspace(host_id, resolver, cli, store, forward_identity, None, None, ShareStateReader())

    assert list(json.loads(headers_file.path.read_text())) == ["*"]
    # A sync is requested only once the connector agrees the share is gone, so
    # the pass it runs cannot re-add the entry from a stale listing.
    assert sync_requests == ["kick", "kick"]


class _UserShowingCli(FakeImbueCloudCli):
    """Fake CLI answering `users show` from a canned map (an absent id is a miss)."""

    identity_by_user_id: dict[str, UserIdentityCliInfo] = Field(default_factory=dict)
    is_show_failing: bool = Field(default=False)
    shown_user_ids: list[str] = Field(default_factory=list, description="Every id `users show` was asked for")

    def show_user(self, *, account: str, user_id: str) -> UserIdentityCliInfo | None:
        self.shown_user_ids.append(user_id)
        if self.is_show_failing:
            raise ImbueCloudCliError("connector down")
        return self.identity_by_user_id.get(user_id)


def test_resolve_grant_identities_serves_fresh_cache_entries_and_fetches_the_rest(tmp_path: Path) -> None:
    cli = _UserShowingCli(
        connector_url=FAKE_CONNECTOR_URL,
        identity_by_user_id={
            "user-fetched": UserIdentityCliInfo(user_id="user-fetched", email="f@example.com", display_name="Fetched")
        },
    )
    cache = IdentityCache(path=tmp_path / "identity_cache.json")
    cache.put(IdentityRecord(user_id="user-cached", email="c@example.com"), now_utc())

    identities = _resolve_grant_identities(
        ["user-cached", "user-fetched", "user-unknown"], cache, cli, "owner@example.com"
    )

    # The unknown id is simply absent: the share panel renders the bare id.
    assert sorted(identities) == ["user-cached", "user-fetched"]
    assert identities["user-fetched"].display_name == "Fetched"
    # A fresh cache entry never costs a lookup, and a fetched record is
    # cached so the next render of the document costs none either.
    assert cli.shown_user_ids == ["user-fetched", "user-unknown"]
    cached = cache.get("user-fetched")
    assert cached is not None and cached.record.email == "f@example.com"


def test_resolve_grant_identities_omits_ids_it_cannot_look_up(tmp_path: Path) -> None:
    cli = _UserShowingCli(connector_url=FAKE_CONNECTOR_URL, is_show_failing=True)
    cache = IdentityCache(path=tmp_path / "identity_cache.json")

    # A failed lookup with nothing cached drops the id rather than failing the document.
    assert _resolve_grant_identities(["user-1"], cache, cli, "owner@example.com") == {}
    assert cli.shown_user_ids == ["user-1"]
    # Without a signed-in account there is nothing to look up with, so no lookup is attempted.
    assert _resolve_grant_identities(["user-1"], cache, cli, None) == {}
    assert cli.shown_user_ids == ["user-1"]
    # An app running without an identity cache resolves nothing.
    assert _resolve_grant_identities(["user-1"], None, cli, "owner@example.com") == {}


def _publish_for_test(
    host_id: str,
    agent_id: AgentId,
    cli: ImbueCloudCli,
    *,
    is_cloud_row: bool,
    grants: SharingGrantsDocument | None = None,
    machine_operator: MachineOperator | None = None,
) -> dict[str, Any]:
    """Publish ``host_id`` as its owner, with no service labels known yet."""
    return _publish_workspace_with_cli(
        host_id,
        agent_id,
        str(agent_id),
        cli,
        "owner@example.com",
        _client_env_config(),
        is_cloud_row=is_cloud_row,
        service_labels={},
        identity_cache=None,
        forward_identity=None,
        owner_account=None,
        machine_operator=machine_operator,
        grants=grants,
        push_targets=None,
        workspace_routes=None,
        share_state_reader=ShareStateReader(),
    )


_STALE_DOMAIN = "host-" + "d" * 32 + ".owner1234.us1.retired.example"
_MOVED_DOMAIN = "f" * 32 + ".owner1234.us1.shares.example"


def _stale_share(host_id: str) -> ShareCliInfo:
    return ShareCliInfo(
        host_id=host_id, workspace_domain=_STALE_DOMAIN, region="us1", state="active", needs_reshare=True
    )


def _migrate_for_test(
    host_id: str, agent_id: AgentId, cli: ImbueCloudCli, machine_operator: MachineOperator | None = None
) -> dict[str, Any]:
    caller = cli.mngr_caller
    assert isinstance(caller, RecordingMngrCaller)
    return migrate_stale_share(
        host_id,
        agent_id,
        str(agent_id),
        _stale_share(host_id),
        read_share_state_from_agent(str(agent_id), caller),
        cli,
        "owner@example.com",
        _client_env_config(),
        {"system_interface": "shell-r4nd"},
        None,
        None,
        None,
        machine_operator,
        None,
        ShareStateReader(),
    )


def test_migrate_stale_share_reshares_and_rewrites_only_share_env() -> None:
    cli = SucceedingCreateShareCli(connector_url=FAKE_CONNECTOR_URL, created_workspace_domain_to_return=_MOVED_DOMAIN)
    caller = cli.mngr_caller
    assert isinstance(caller, RecordingMngrCaller)
    grants_toml = render_grants_toml({"users": ["user-9"], "emails": ["friend@example.com"], "email_domains": []}, {})
    caller.result = make_share_probe_result(
        is_gateway_present=True, is_share_env_present=True, grants_toml_text=grants_toml
    )
    agent_id = AgentId("agent-" + "c" * 32)
    host_id = "host-" + "d" * 32

    document = _migrate_for_test(host_id, agent_id, cli)

    # The re-share keys the workspace, names the shell's label, and never
    # steers the region: the connector keeps the share's own.
    assert cli.create_share_calls == [("owner@example.com", host_id, "shell-r4nd", None, str(agent_id))]
    exec_calls = [call for call in caller.calls if call and call[0] == "exec"]
    assert len(exec_calls) == 2
    assert "MNGR_SHARE_GATEWAY" in exec_calls[0][2]
    write_command = exec_calls[1][2]
    assert "data/.secrets/share.env" in write_command
    assert "share_grants.toml" not in write_command
    assert f"SHARE_WORKSPACE_DOMAIN={_MOVED_DOMAIN}" in read_injected_share_env_text(cli)
    assert document["migrated_domain_from"] == _STALE_DOMAIN
    assert document["workspace_domain"] == _MOVED_DOMAIN
    assert document["enabled"] is True
    # The grants the workspace holds ride the document unchanged.
    assert document["grants"]["workspace"] == {
        "users": ["user-9"],
        "emails": ["friend@example.com"],
        "email_domains": [],
    }


def test_migrate_stale_share_moves_a_share_whose_grants_document_cannot_be_parsed() -> None:
    # The move rewrites share.env alone and leaves the document untouched, so
    # one that cannot be parsed costs it nothing.
    cli = SucceedingCreateShareCli(connector_url=FAKE_CONNECTOR_URL, created_workspace_domain_to_return=_MOVED_DOMAIN)
    caller = cli.mngr_caller
    assert isinstance(caller, RecordingMngrCaller)
    caller.result = make_share_probe_result(
        is_gateway_present=True, is_share_env_present=True, grants_toml_text="[workspace\nemails = ["
    )

    document = _migrate_for_test("host-" + "d" * 32, AgentId("agent-" + "c" * 32), cli)

    assert document["workspace_domain"] == _MOVED_DOMAIN
    write_command = [call for call in caller.calls if call and call[0] == "exec"][1][2]
    assert "share_grants.toml" not in write_command


def test_migrate_stale_share_refuses_a_pre_share_gateway_workspace() -> None:
    cli = SucceedingCreateShareCli(connector_url=FAKE_CONNECTOR_URL)
    caller = cli.mngr_caller
    assert isinstance(caller, RecordingMngrCaller)
    caller.result = make_share_probe_result(is_gateway_present=False, is_share_env_present=True)

    with pytest.raises(SharingError) as exc_info:
        _migrate_for_test("host-" + "d" * 32, AgentId("agent-" + "c" * 32), cli)

    assert exc_info.value.reason == SharingFailureReason.WORKSPACE_TOO_OLD

    assert cli.create_share_calls == []


def test_migrate_stale_share_names_the_recovery_when_the_write_fails_after_the_share_moved() -> None:
    # The connector create moves the share before the materials write, and
    # the panel's retry is a read that will not inject again: the failure has
    # to say that only turning publishing off and on again brings the links back.
    caller = ScriptedMngrCaller(
        results=(
            make_share_probe_result(is_gateway_present=True, is_share_env_present=True),
            MngrCallResult(returncode=1, stderr="exec died"),
        )
    )
    cli = SucceedingCreateShareCli(
        connector_url=FAKE_CONNECTOR_URL, created_workspace_domain_to_return=_MOVED_DOMAIN, mngr_caller=caller
    )

    with pytest.raises(SharingError, match="turned off and on again") as exc_info:
        _migrate_for_test("host-" + "d" * 32, AgentId("agent-" + "c" * 32), cli)

    assert len(cli.create_share_calls) == 1
    assert exc_info.value.reason == SharingFailureReason.ADDRESS_MOVE_FAILED
    assert "exec died" in str(exc_info.value)


def test_publish_workspace_cloud_row_uses_the_client_side_share_create() -> None:
    # An unpublished imbue_cloud row provisions exactly like a local one:
    # connector ``shares create`` plus materials injection over the user's own
    # SSH. (The connector's server-side primitive is web-create-only.)
    cli = SucceedingCreateShareCli(connector_url=FAKE_CONNECTOR_URL)
    caller = cli.mngr_caller
    assert isinstance(caller, RecordingMngrCaller)
    caller.result = make_share_probe_result(is_gateway_present=True, is_share_env_present=False)
    agent_id = AgentId("agent-" + "c" * 32)
    host_id = "host-" + "d" * 32

    document = _publish_for_test(host_id, agent_id, cli, is_cloud_row=True)

    assert cli.create_share_calls == [("owner@example.com", host_id, None, None, str(agent_id))]
    # Exactly TWO execs touch the workspace: the one-shot state probe and the
    # combined write of the seeded grants document + share.env. Each exec pays
    # a full mngr process + SSH round trip on a remote host, so the count is
    # the contract.
    exec_calls = [call for call in caller.calls if call and call[0] == "exec"]
    assert len(exec_calls) == 2
    probe_command, write_command = exec_calls[0][2], exec_calls[1][2]
    assert "system/services/share_gateway" in probe_command
    assert "share_grants.toml" in write_command
    assert "data/.secrets/share.env" in write_command
    # The owner's identity rides requests, never a file in the workspace.
    assert "owner_email" not in write_command
    assert document["enabled"] is True
    # Publishing grants nobody: the gateway admits the owner on its own, so
    # nothing is seeded on their behalf.
    assert document["grants"] == {"workspace": {"users": [], "emails": [], "email_domains": []}, "services": {}}


def test_publish_workspace_replaces_a_document_nothing_can_parse() -> None:
    # An unparseable document must never wedge a workspace: publishing treats
    # it as no document at all and seeds the empty one the gateway needs.
    cli = SucceedingCreateShareCli(connector_url=FAKE_CONNECTOR_URL)
    caller = cli.mngr_caller
    assert isinstance(caller, RecordingMngrCaller)
    caller.result = make_share_probe_result(
        is_gateway_present=True, is_share_env_present=False, grants_toml_text="[workspace\nemails = ["
    )
    agent_id = AgentId("agent-" + "c" * 32)
    host_id = "host-" + "d" * 32

    document = _publish_for_test(host_id, agent_id, cli, is_cloud_row=False)

    assert document["enabled"] is True
    assert document["grants"] == {"workspace": {"users": [], "emails": [], "email_domains": []}, "services": {}}
    write_command = [call for call in caller.calls if call and call[0] == "exec"][1][2]
    assert "share_grants.toml" in write_command


def test_publish_workspace_seeds_a_document_an_already_published_workspace_cannot_parse() -> None:
    # The seed does not ride only the create: a workspace whose share is
    # already active but whose document cannot be read gets one written too,
    # or the gateway would go on refusing everyone with nothing to fix.
    cli = SucceedingCreateShareCli(connector_url=FAKE_CONNECTOR_URL)
    caller = cli.mngr_caller
    assert isinstance(caller, RecordingMngrCaller)
    caller.result = make_share_probe_result(
        is_gateway_present=True, is_share_env_present=True, grants_toml_text="[workspace\nemails = ["
    )
    host_id = "host-" + "d" * 32
    cli.add_share("owner@example.com", host_id)

    document = _publish_for_test(host_id, AgentId("agent-" + "c" * 32), cli, is_cloud_row=False)

    assert document["grants"] == {"workspace": {"users": [], "emails": [], "email_domains": []}, "services": {}}
    assert cli.create_share_calls == []
    write_commands = [call[2] for call in caller.calls if call and call[0] == "exec"][1:]
    assert len(write_commands) == 1
    assert "share_grants.toml" in write_commands[0]
    assert "data/.secrets/share.env" not in write_commands[0]


def test_publish_workspace_stores_a_document_it_is_given_in_the_same_write_as_share_env() -> None:
    # The compat route publishes and saves in one operation: the document it
    # carries is checked, normalized, and lands with share.env in one exec.
    cli = SucceedingCreateShareCli(connector_url=FAKE_CONNECTOR_URL)
    caller = cli.mngr_caller
    assert isinstance(caller, RecordingMngrCaller)
    caller.result = make_share_probe_result(is_gateway_present=True, is_share_env_present=False)
    given = SharingGrantsDocument(workspace=SharingGrantList(emails=(" Friend@Example.com ",)))

    document = _publish_for_test(
        "host-" + "d" * 32, AgentId("agent-" + "c" * 32), cli, is_cloud_row=False, grants=given
    )

    assert document["grants"]["workspace"]["emails"] == ["friend@example.com"]
    write_commands = [call[2] for call in caller.calls if call and call[0] == "exec"][1:]
    assert len(write_commands) == 1
    assert "share_grants.toml" in write_commands[0]
    assert "data/.secrets/share.env" in write_commands[0]
    # The identities land before the grants they belong to, and share.env after both.
    assert write_commands[0].index('mv "$tmp_identities"') < write_commands[0].index('mv "$tmp_grants"')
    assert write_commands[0].index('mv "$tmp_grants"') < write_commands[0].index('mv "$tmp_env"')


def test_publish_workspace_refuses_a_document_it_is_given_before_creating_a_share() -> None:
    cli = SucceedingCreateShareCli(connector_url=FAKE_CONNECTOR_URL)
    caller = cli.mngr_caller
    assert isinstance(caller, RecordingMngrCaller)
    caller.result = make_share_probe_result(is_gateway_present=True, is_share_env_present=False)
    refusable = SharingGrantsDocument(workspace=SharingGrantList(email_domains=("gmail.com",)))

    with pytest.raises(GrantsRefusedError):
        _publish_for_test("host-" + "d" * 32, AgentId("agent-" + "c" * 32), cli, is_cloud_row=False, grants=refusable)

    assert cli.create_share_calls == []
    assert len([call for call in caller.calls if call and call[0] == "exec"]) == 1


def test_publish_workspace_stamps_the_connector_reported_chrome_origin_into_share_env() -> None:
    # On tiers whose web chrome lives on a custom domain (deploy.toml
    # [origins].chrome_origin), the connector reports that origin on the share
    # create; stamping anything else (e.g. the bare connector URL) locks the
    # real /web chrome out of the workspace's frame-ancestors CSP.
    cli = SucceedingCreateShareCli(
        connector_url=FAKE_CONNECTOR_URL, chrome_origin_to_return="https://minds.shares.example"
    )
    caller = cli.mngr_caller
    assert isinstance(caller, RecordingMngrCaller)
    caller.result = make_share_probe_result(is_gateway_present=True, is_share_env_present=False)
    agent_id = AgentId("agent-" + "c" * 32)
    host_id = "host-" + "d" * 32

    _publish_for_test(host_id, agent_id, cli, is_cloud_row=False)

    share_env_text = read_injected_share_env_text(cli)
    assert "export SHARE_CHROME_ORIGIN=https://minds.shares.example\n" in share_env_text
    connector_url = str(FAKE_CONNECTOR_URL).rstrip("/")
    assert f"SHARE_CHROME_ORIGIN={connector_url}" not in share_env_text


def test_publish_workspace_falls_back_to_the_connector_origin_without_a_reported_chrome_origin() -> None:
    # An old connector (or a tier with no hosted chrome configured) reports no
    # chrome origin; the pre-field behavior -- the bare connector origin, where
    # dev tiers path-serve the chrome -- must be preserved exactly.
    cli = SucceedingCreateShareCli(connector_url=FAKE_CONNECTOR_URL)
    caller = cli.mngr_caller
    assert isinstance(caller, RecordingMngrCaller)
    caller.result = make_share_probe_result(is_gateway_present=True, is_share_env_present=False)
    agent_id = AgentId("agent-" + "c" * 32)
    host_id = "host-" + "d" * 32

    _publish_for_test(host_id, agent_id, cli, is_cloud_row=False)

    connector_url = str(FAKE_CONNECTOR_URL).rstrip("/")
    assert f"export SHARE_CHROME_ORIGIN={connector_url}\n" in read_injected_share_env_text(cli)


@pytest.mark.parametrize("is_cloud_row", [True, False])
def test_publish_workspace_refuses_a_pre_share_gateway_workspace(is_cloud_row: bool) -> None:
    # A workspace created from a template older than the share gateway has
    # nothing watching share.env: the publish is refused up front as too old
    # instead of provisioning a share that can never come up.
    cli = make_fake_imbue_cloud_cli()
    caller = cli.mngr_caller
    assert isinstance(caller, RecordingMngrCaller)
    caller.result = make_share_probe_result(is_gateway_present=False, is_share_env_present=False)
    agent_id = AgentId("agent-" + "c" * 32)
    host_id = "host-" + "d" * 32

    with pytest.raises(SharingError) as exc_info:
        _publish_for_test(host_id, agent_id, cli, is_cloud_row=is_cloud_row)

    assert exc_info.value.reason == SharingFailureReason.WORKSPACE_TOO_OLD
    assert cli.shares_by_account == {}
    assert len([call for call in caller.calls if call and call[0] == "exec"]) == 1


def test_publish_workspace_refuses_a_workspace_it_cannot_reach_as_unreachable_not_too_old() -> None:
    # The probe does not start the workspace, so a stopped one never answers
    # it. That is a workspace to start, not one to update.
    cli = make_fake_imbue_cloud_cli()
    caller = cli.mngr_caller
    assert isinstance(caller, RecordingMngrCaller)
    caller.result = MngrCallResult(returncode=1, stderr="agent is stopped")

    with pytest.raises(SharingError) as exc_info:
        _publish_for_test("host-" + "d" * 32, AgentId("agent-" + "c" * 32), cli, is_cloud_row=False)

    assert exc_info.value.reason == SharingFailureReason.WORKSPACE_UNREACHABLE
    assert "agent is stopped" in str(exc_info.value)
    # Nothing was provisioned: no connector share, no injection past the probe.
    assert cli.shares_by_account == {}
    exec_calls = [call for call in caller.calls if call and call[0] == "exec"]
    assert len(exec_calls) == 1
    assert "system/services/share_gateway" in exec_calls[0][2]
    assert exec_calls[0][-3:] == ["--no-start", "--format", "json"]


class _PreferredRegionRecordingCli(FakeImbueCloudCli):
    """Records ``create_share``'s ``preferred_region``, then fails so the flow stops at the create.

    Same seam-pinning pattern as ``_RecordingCreateShareCli`` in
    ``workspace_create_web_access_test.py``: the raise keeps the test at the
    call under test instead of continuing into materials injection.
    """

    recorded_preferred_regions: list[str | None] = Field(
        default_factory=list, description="preferred_region for every create_share call, in order"
    )
    relay_list_call_count: int = Field(default=0, description="How many times list_share_relays was consulted")

    def list_share_relays(self, *, account: str) -> dict[str, tuple[str, ...]]:
        self.relay_list_call_count += 1
        return super().list_share_relays(account=account)

    def create_share(
        self,
        *,
        account: str,
        host_id: str,
        entry_label: str | None = None,
        preferred_region: str | None = None,
        workspace_id: str | None = None,
    ) -> ShareCliInfo:
        self.recorded_preferred_regions.append(preferred_region)
        raise ImbueCloudCliError("recorded; stopping the bring-up here")


def test_publish_workspace_first_time_local_share_passes_the_measured_preferred_region() -> None:
    # A first-time local share (no existing share record) steers the relay by
    # measured latency. A single configured region short-circuits the
    # measurement (no sockets are opened), but the picked region must still be
    # forwarded to the connector's create.
    cli = _PreferredRegionRecordingCli(connector_url=FAKE_CONNECTOR_URL)
    caller = cli.mngr_caller
    assert isinstance(caller, RecordingMngrCaller)
    caller.result = make_share_probe_result(is_gateway_present=True, is_share_env_present=False)
    cli.relays_to_return = {"us9": ("relay-us9.example:7000",)}
    agent_id = AgentId("agent-" + "c" * 32)
    host_id = "host-" + "d" * 32

    with pytest.raises(SharingError):
        _publish_for_test(host_id, agent_id, cli, is_cloud_row=False)

    assert cli.recorded_preferred_regions == ["us9"]
    assert cli.relay_list_call_count == 1


def test_publish_workspace_re_share_still_measures_but_the_preference_is_advisory() -> None:
    # A local publish with no materials in the workspace measures relay latency
    # and passes the result as preferred_region. The connector honors the
    # preference only for hosts it has no region record of, so an existing share
    # keeps its region -- and the common publish path never has to consult the
    # connector's status first to tell the two apart.
    cli = _PreferredRegionRecordingCli(connector_url=FAKE_CONNECTOR_URL)
    caller = cli.mngr_caller
    assert isinstance(caller, RecordingMngrCaller)
    caller.result = make_share_probe_result(is_gateway_present=True, is_share_env_present=False)
    cli.relays_to_return = {"us9": ("relay-us9.example:7000",)}
    agent_id = AgentId("agent-" + "c" * 32)
    host_id = "host-" + "d" * 32
    cli.shares_by_account.setdefault("owner@example.com", {})[host_id] = "inactive"

    with pytest.raises(SharingError):
        _publish_for_test(host_id, agent_id, cli, is_cloud_row=False)

    assert cli.recorded_preferred_regions == ["us9"]
    assert cli.relay_list_call_count == 1


def test_publish_workspace_with_stale_materials_reprovisions_without_measuring() -> None:
    # Materials present but the connector says the share is inactive (disabled
    # from another device): the flow consults the status (the one path that
    # still needs it), then falls through to a full re-provisioning create --
    # with no latency measurement, since the workspace side is already placed.
    cli = _PreferredRegionRecordingCli(connector_url=FAKE_CONNECTOR_URL)
    caller = cli.mngr_caller
    assert isinstance(caller, RecordingMngrCaller)
    caller.result = make_share_probe_result(is_gateway_present=True, is_share_env_present=True)
    cli.relays_to_return = {"us9": ("relay-us9.example:7000",)}
    agent_id = AgentId("agent-" + "c" * 32)
    host_id = "host-" + "d" * 32
    cli.shares_by_account.setdefault("owner@example.com", {})[host_id] = "inactive"

    with pytest.raises(SharingError):
        _publish_for_test(host_id, agent_id, cli, is_cloud_row=False)

    assert cli.recorded_preferred_regions == [None]
    assert cli.relay_list_call_count == 0


def test_publish_workspace_cloud_row_skips_the_relay_latency_measurement() -> None:
    # A cloud row's workspace runs on a pool host, so the desktop's own relay
    # latency says nothing about it: no relays are probed and no preference is
    # sent (the connector applies its default region). The raise from the
    # recording create also proves a connector refusal surfaces as SharingError.
    cli = _PreferredRegionRecordingCli(connector_url=FAKE_CONNECTOR_URL)
    caller = cli.mngr_caller
    assert isinstance(caller, RecordingMngrCaller)
    caller.result = make_share_probe_result(is_gateway_present=True, is_share_env_present=False)
    cli.relays_to_return = {"us1": ("relay-us1.example:7000",), "us2": ("relay-us2.example:7000",)}
    agent_id = AgentId("agent-" + "c" * 32)
    host_id = "host-" + "d" * 32

    with pytest.raises(SharingError):
        _publish_for_test(host_id, agent_id, cli, is_cloud_row=True)

    assert cli.recorded_preferred_regions == [None]
    assert cli.relay_list_call_count == 0


def _save_grants_for_test(
    host_id: str, agent_id: AgentId, grants: SharingGrantsDocument, cli: ImbueCloudCli
) -> dict[str, Any]:
    """Save ``grants`` onto ``host_id`` as its owner, with no service labels known yet."""
    return _save_grants_with_cli(
        host_id,
        str(agent_id),
        grants,
        cli,
        "owner@example.com",
        service_labels={},
        identity_cache=None,
        push_targets=None,
        routes=None,
        share_state_reader=ShareStateReader(),
    )


def test_save_grants_refuses_a_pre_share_gateway_workspace() -> None:
    # Nothing in such a workspace reads the document, so writing one would only
    # look like it worked.
    cli = SucceedingCreateShareCli(connector_url=FAKE_CONNECTOR_URL)
    caller = cli.mngr_caller
    assert isinstance(caller, RecordingMngrCaller)
    caller.result = make_share_probe_result(is_gateway_present=False, is_share_env_present=False)

    with pytest.raises(SharingError) as exc_info:
        _save_grants_for_test("host-" + "d" * 32, AgentId("agent-" + "c" * 32), SharingGrantsDocument(), cli)

    assert exc_info.value.reason == SharingFailureReason.WORKSPACE_TOO_OLD

    assert len([call for call in caller.calls if call and call[0] == "exec"]) == 1


def test_save_grants_overwrites_a_document_nothing_can_parse() -> None:
    # An unparseable document grandfathers nothing and is replaced, so a
    # corrupted file cannot lock the list.
    cli = SucceedingCreateShareCli(connector_url=FAKE_CONNECTOR_URL)
    caller = cli.mngr_caller
    assert isinstance(caller, RecordingMngrCaller)
    caller.result = make_share_probe_result(
        is_gateway_present=True, is_share_env_present=False, grants_toml_text="[workspace\nemails = ["
    )
    grants = SharingGrantsDocument(workspace=SharingGrantList(emails=("friend@example.com",)))

    document = _save_grants_for_test("host-" + "d" * 32, AgentId("agent-" + "c" * 32), grants, cli)

    assert document["grants"]["workspace"]["emails"] == ["friend@example.com"]
    write_command = [call for call in caller.calls if call and call[0] == "exec"][1][2]
    assert "share_grants.toml" in write_command


def test_save_grants_writes_what_it_knows_of_the_grantees_beside_the_document(tmp_path: Path) -> None:
    # The document carries ids alone: the shell names a grantee who has not arrived yet from this.
    cli = _UserShowingCli(
        connector_url=FAKE_CONNECTOR_URL,
        identity_by_user_id={
            "user-gleb": UserIdentityCliInfo(user_id="user-gleb", email="gleb@example.com", display_name=None)
        },
    )
    caller = cli.mngr_caller
    assert isinstance(caller, RecordingMngrCaller)
    caller.result = make_share_probe_result(is_gateway_present=True, is_share_env_present=False)
    grants = SharingGrantsDocument(workspace=SharingGrantList(users=("user-gleb",), emails=("friend@example.com",)))

    document = _save_grants_with_cli(
        "host-" + "d" * 32,
        "agent-" + "c" * 32,
        grants,
        cli,
        "owner@example.com",
        service_labels={},
        identity_cache=IdentityCache(path=tmp_path / "identity_cache.json"),
        push_targets=None,
        routes=None,
        share_state_reader=ShareStateReader(),
    )

    write_command = [call for call in caller.calls if call and call[0] == "exec"][1][2]
    expected = render_share_identities_json(
        {"user-gleb": IdentityRecord(user_id="user-gleb", email="gleb@example.com", display_name=None)}
    )
    assert base64.b64encode(expected.encode()).decode("ascii") in write_command
    assert write_command.index('mv "$tmp_identities"') < write_command.index('mv "$tmp_grants"')
    assert document["identities"] == {
        "user-gleb": {
            "user_id": "user-gleb",
            "email": "gleb@example.com",
            "display_name": None,
            "profile_picture_url": None,
        }
    }


class _StatusCountingCli(SucceedingCreateShareCli):
    """Counts the status reads, which the push is meant to make unnecessary."""

    status_read_count: int = Field(default=0)

    def get_share_status(self, *, account: str, host_id: str) -> ShareCliInfo | None:
        self.status_read_count += 1
        return super().get_share_status(account=account, host_id=host_id)

    def share_as_the_connector_holds_it(self, *, account: str, host_id: str) -> ShareCliInfo | None:
        return super().get_share_status(account=account, host_id=host_id)


def test_save_grants_learns_the_share_from_the_push_and_reads_no_status() -> None:
    # One connector call per save: the push after the write answers the share.
    host_id = "host-" + "d" * 32
    cli = _StatusCountingCli(connector_url=FAKE_CONNECTOR_URL)
    caller = cli.mngr_caller
    assert isinstance(caller, RecordingMngrCaller)
    caller.result = make_share_probe_result(is_gateway_present=True, is_share_env_present=True)
    cli.add_share("owner@example.com", host_id)
    cli.invitation_outcomes_to_return = [
        InvitationOutcomeCliEntry(kind="email", value="friend@example.com", app="system_interface", outcome=None)
    ]
    grants = SharingGrantsDocument(workspace=SharingGrantList(emails=("friend@example.com",)))

    document = _save_grants_for_test(host_id, AgentId("agent-" + "c" * 32), grants, cli)

    assert document["enabled"] is True
    assert document["grants_synced"] is True
    assert [entry["value"] for entry in document["invitation_outcomes"]] == ["friend@example.com"]
    assert cli.status_read_count == 0
    assert len(cli.pushed_grants_documents) == 1
    # The probe, then the write: the document lands before the connector hears of it.
    assert len([call for call in caller.calls if call and call[0] == "exec"]) == 2


def test_save_grants_falls_back_to_a_status_read_when_the_push_fails() -> None:
    host_id = "host-" + "d" * 32
    cli = _StatusCountingCli(connector_url=FAKE_CONNECTOR_URL)
    caller = cli.mngr_caller
    assert isinstance(caller, RecordingMngrCaller)
    caller.result = make_share_probe_result(is_gateway_present=True, is_share_env_present=True)
    cli.add_share("owner@example.com", host_id)
    cli.is_grants_push_failing = True
    grants = SharingGrantsDocument(workspace=SharingGrantList(emails=("friend@example.com",)))

    document = _save_grants_for_test(host_id, AgentId("agent-" + "c" * 32), grants, cli)

    assert document["enabled"] is True
    assert document["grants_synced"] is False
    assert document["invitation_outcomes"] is None
    assert cli.status_read_count == 1


def test_save_grants_reports_a_connector_that_refuses_the_push_as_unpublished() -> None:
    # Materials in the workspace, but the share is inactive at the connector.
    host_id = "host-" + "d" * 32
    cli = _StatusCountingCli(connector_url=FAKE_CONNECTOR_URL)
    caller = cli.mngr_caller
    assert isinstance(caller, RecordingMngrCaller)
    caller.result = make_share_probe_result(is_gateway_present=True, is_share_env_present=True)
    cli.shares_by_account.setdefault("owner@example.com", {})[host_id] = "inactive"
    grants = SharingGrantsDocument(workspace=SharingGrantList(emails=("friend@example.com",)))

    document = _save_grants_for_test(host_id, AgentId("agent-" + "c" * 32), grants, cli)

    assert document["enabled"] is False
    assert document["grants_synced"] is None
    assert cli.status_read_count == 0
    assert cli.pushed_grants_documents == []


def test_save_grants_reports_the_identities_the_push_answered_and_caches_them(tmp_path: Path) -> None:
    # Before the write the sidecar carries what this desktop knows (one lookup
    # per unknown id); after the push the connector's records win and are
    # cached, so the next save costs no lookup.
    host_id = "host-" + "d" * 32
    cli = _UserShowingCli(
        connector_url=FAKE_CONNECTOR_URL,
        identity_by_user_id={"user-gleb": UserIdentityCliInfo(user_id="user-gleb", email="gleb@example.com")},
        identities_to_return=[UserIdentityCliInfo(user_id="user-gleb", email="gleb@example.com", display_name="Gleb")],
    )
    caller = cli.mngr_caller
    assert isinstance(caller, RecordingMngrCaller)
    caller.result = make_share_probe_result(is_gateway_present=True, is_share_env_present=True)
    cli.add_share("owner@example.com", host_id)
    cache = IdentityCache(path=tmp_path / "identity_cache.json")
    grants = SharingGrantsDocument(workspace=SharingGrantList(users=("user-gleb",)))

    first = _save_grants_with_cli(
        host_id,
        "agent-" + "c" * 32,
        grants,
        cli,
        "owner@example.com",
        service_labels={},
        identity_cache=cache,
        push_targets=None,
        routes=None,
        share_state_reader=ShareStateReader(),
    )
    second = _save_grants_with_cli(
        host_id,
        "agent-" + "c" * 32,
        grants,
        cli,
        "owner@example.com",
        service_labels={},
        identity_cache=cache,
        push_targets=None,
        routes=None,
        share_state_reader=ShareStateReader(),
    )

    assert first["identities"]["user-gleb"]["display_name"] == "Gleb"
    assert second["identities"]["user-gleb"]["display_name"] == "Gleb"
    assert cli.shown_user_ids == ["user-gleb"]


# The grants push behind every save while published (specs/inviting-granted-visitors/spec.md, P7)


def test_publish_pushes_the_document_as_its_last_step(tmp_path: Path) -> None:
    workspace = make_share_workspace(
        tmp_path / "workspace",
        is_gateway_present=True,
        grants_toml_text='[workspace]\nemails = ["friend@example.com"]\n',
        share_env_text=None,
    )
    cli = SucceedingCreateShareCli(connector_url=FAKE_CONNECTOR_URL, mngr_caller=workspace)
    host_id = "host-" + "d" * 32

    document = _publish_workspace_with_cli(
        host_id,
        AgentId("agent-" + "c" * 32),
        "agent-address",
        cli,
        "owner@example.com",
        _client_env_config(),
        is_cloud_row=True,
        service_labels={},
        identity_cache=None,
        forward_identity=None,
        owner_account=None,
        machine_operator=None,
        grants=None,
        push_targets=None,
        workspace_routes=None,
        share_state_reader=ShareStateReader(),
    )

    assert document["grants_synced"] is True
    assert document["invitation_outcomes"] == []
    ((account, pushed_host_id, pushed),) = cli.pushed_grants_documents
    assert (account, pushed_host_id) == ("owner@example.com", host_id)
    assert pushed["workspace"]["emails"] == ["friend@example.com"]
    # The connector mirrors the grantees from the push: no launch of its own for them.
    assert not any("set-grantees" in argv or "contacts" in argv for argv in workspace.calls)
    # The document the workspace held is left as it was: publishing grants nobody new.
    assert (workspace.work_dir / "data/.secrets/share_grants.toml").read_text() == (
        '[workspace]\nemails = ["friend@example.com"]\n'
    )


def test_save_while_published_pushes_the_saved_document_and_reports_a_failed_push() -> None:
    host_id = "host-" + "d" * 32
    cli = SucceedingCreateShareCli(connector_url=FAKE_CONNECTOR_URL)
    caller = cli.mngr_caller
    assert isinstance(caller, RecordingMngrCaller)
    caller.result = make_share_probe_result(is_gateway_present=True, is_share_env_present=True)
    cli.add_share("owner@example.com", host_id)
    grants = SharingGrantsDocument(workspace=SharingGrantList(emails=("friend@example.com",)))

    synced = _save_grants_for_test(host_id, AgentId("agent-" + "c" * 32), grants, cli)
    cli.is_grants_push_failing = True
    unsynced = _save_grants_for_test(host_id, AgentId("agent-" + "c" * 32), grants, cli)

    assert synced["grants_synced"] is True
    assert unsynced["grants_synced"] is False
    assert unsynced["grants"]["workspace"]["emails"] == ["friend@example.com"]
    assert [pushed["workspace"]["emails"] for _account, _host, pushed in cli.pushed_grants_documents] == [
        ["friend@example.com"]
    ]


def test_save_while_unpublished_pushes_nothing() -> None:
    cli = SucceedingCreateShareCli(connector_url=FAKE_CONNECTOR_URL)
    caller = cli.mngr_caller
    assert isinstance(caller, RecordingMngrCaller)
    caller.result = make_share_probe_result(is_gateway_present=True, is_share_env_present=False)
    grants = SharingGrantsDocument(workspace=SharingGrantList(emails=("friend@example.com",)))

    document = _save_grants_for_test("host-" + "d" * 32, AgentId("agent-" + "c" * 32), grants, cli)

    assert document["grants_synced"] is None
    assert cli.pushed_grants_documents == []


def test_pushes_carry_the_targets_and_workspace_name_a_recipients_listing_needs() -> None:
    # The recipient's listing renders links and names from what the owner's
    # client pushed, so the publish and every save ride the labels along.
    host_id = "host-" + "d" * 32
    cli = SucceedingCreateShareCli(connector_url=FAKE_CONNECTOR_URL)
    caller = cli.mngr_caller
    assert isinstance(caller, RecordingMngrCaller)
    caller.result = make_share_probe_result(is_gateway_present=True, is_share_env_present=False)
    push_targets = SharePushTargets(
        targets={"system_interface": SharePushTarget(label="shell-r4nd", display_name="alpha")},
        workspace_name="alpha",
    )

    _publish_workspace_with_cli(
        host_id,
        AgentId("agent-" + "c" * 32),
        "agent-address",
        cli,
        "owner@example.com",
        _client_env_config(),
        is_cloud_row=True,
        service_labels={"system_interface": "shell-r4nd"},
        identity_cache=None,
        forward_identity=None,
        owner_account=None,
        machine_operator=None,
        grants=None,
        push_targets=push_targets,
        workspace_routes=None,
        share_state_reader=ShareStateReader(),
    )
    caller.result = make_share_probe_result(is_gateway_present=True, is_share_env_present=True)
    _save_grants_with_cli(
        host_id,
        "agent-address",
        SharingGrantsDocument(workspace=SharingGrantList(emails=("friend@example.com",))),
        cli,
        "owner@example.com",
        service_labels={"system_interface": "shell-r4nd"},
        identity_cache=None,
        push_targets=push_targets,
        routes=None,
        share_state_reader=ShareStateReader(),
    )

    pushed_documents = [pushed for _account, _host, pushed in cli.pushed_grants_documents]
    assert len(pushed_documents) == 2
    for pushed in pushed_documents:
        assert pushed["targets"] == {"system_interface": {"label": "shell-r4nd", "display_name": "alpha"}}
        assert pushed["workspace_name"] == "alpha"
    assert pushed_documents[1]["workspace"]["emails"] == ["friend@example.com"]


def test_a_push_without_targets_leaves_them_out_of_the_document() -> None:
    cli = SucceedingCreateShareCli(connector_url=FAKE_CONNECTOR_URL)
    caller = cli.mngr_caller
    assert isinstance(caller, RecordingMngrCaller)
    caller.result = make_share_probe_result(is_gateway_present=True, is_share_env_present=False)

    _publish_for_test("host-" + "d" * 32, AgentId("agent-" + "c" * 32), cli, is_cloud_row=True)

    ((_account, _host, pushed),) = cli.pushed_grants_documents
    assert "targets" not in pushed and "workspace_name" not in pushed


def test_save_grants_raises_the_connectors_refusal_as_the_desktops_own(tmp_path: Path) -> None:
    # The connector applies the domain rules too (for pushes made any other
    # way); a refusal it answers reaches the panel exactly as a local one does.
    host_id = "host-" + "d" * 32
    cli = FakeImbueCloudCli(connector_url=FAKE_CONNECTOR_URL)
    caller = cli.mngr_caller
    assert isinstance(caller, RecordingMngrCaller)
    caller.result = make_share_probe_result(is_gateway_present=True, is_share_env_present=True)
    cli.add_share("owner@example.com", host_id)
    cli.grants_push_refusals = [
        {"scope": "notes", "kind": "email_domain", "value": "acme.example", "message": "acme.example is not yours."}
    ]
    grants = SharingGrantsDocument(services={"notes": SharingGrantList(email_domains=("acme.example",))})

    with pytest.raises(GrantsRefusedError) as refused:
        _save_grants_with_cli(
            host_id,
            "agent-" + "c" * 32,
            grants,
            cli,
            "owner@acme.example",
            service_labels={},
            identity_cache=IdentityCache(path=tmp_path / "identity_cache.json"),
            push_targets=None,
            routes=None,
            share_state_reader=ShareStateReader(),
        )

    assert [(entry.scope, entry.kind, entry.value) for entry in refused.value.refusals] == [
        ("notes", "email_domain", "acme.example")
    ]


# The workspace's own routes

_SHARING_ROUTE = ("GET", "/api/workspace/sharing")
_GRANTS_ROUTE = ("PUT", "/api/workspace/sharing/grants")
_ROUTED_HOST_ID = "host-" + "d" * 32
_ROUTED_AGENT_ID = AgentId("agent-" + "c" * 32)


def _grants_stored_answer() -> httpx2.Response:
    return httpx2.Response(200, json={"grants": {"workspace": {"users": [], "emails": [], "email_domains": []}}})


def _routed_cli() -> tuple[SucceedingCreateShareCli, RecordingMngrCaller]:
    cli = SucceedingCreateShareCli(connector_url=FAKE_CONNECTOR_URL)
    caller = cli.mngr_caller
    assert isinstance(caller, RecordingMngrCaller)
    caller.result = MngrCallResult(returncode=0)
    return cli, caller


_GRANTEE_ONLY_THE_ROUTE_NAMES = "named-by-the-route@example.com"


def _workspace_serving_the_sharing_routes() -> tuple[list[httpx2.Request], WorkspaceRoutesClient]:
    """A workspace that serves both sharing routes, and what it was sent.

    Its sharing route names a grantee that no command's answer does, so a document says which of the two was read.
    """
    grants = {
        "workspace": {"users": [], "emails": [_GRANTEE_ONLY_THE_ROUTE_NAMES], "email_domains": []},
        "services": {},
    }
    requests, handler = routing_workspace_forward(
        {
            _SHARING_ROUTE: httpx2.Response(200, json={"is_shared": False, "grants": grants, "grants_error": ""}),
            _GRANTS_ROUTE: _grants_stored_answer(),
        }
    )
    return requests, make_fake_workspace_routes_client(handler)


def test_a_save_runs_the_probe_and_the_write_commands_and_calls_no_route_of_the_workspace() -> None:
    cli, caller = _routed_cli()
    caller.result = make_share_probe_result(is_gateway_present=True, is_share_env_present=False)
    grants = SharingGrantsDocument(workspace=SharingGrantList(emails=("friend@example.com",)))
    requests, routes = _workspace_serving_the_sharing_routes()

    _save_grants_with_cli(
        _ROUTED_HOST_ID,
        str(_ROUTED_AGENT_ID),
        grants,
        cli,
        "owner@example.com",
        service_labels={},
        identity_cache=None,
        push_targets=None,
        routes=bind_workspace_routes(routes, _ROUTED_AGENT_ID),
        share_state_reader=ShareStateReader(),
    )

    assert workspace_route_requests(requests) == []
    exec_commands = [call[2] for call in caller.calls if call and call[0] == "exec"]
    assert len(exec_commands) == 2
    assert "MNGR_SHARE_GATEWAY=" in exec_commands[0]
    assert "share_grants.toml" in exec_commands[1]


def _probe_naming_a_friend() -> RecordingMngrCaller:
    """A workspace's command that answers the grants of one friend."""
    grants_toml = render_grants_toml({"users": [], "emails": ["friend@example.com"], "email_domains": []}, {})
    return RecordingMngrCaller(result=make_share_probe_result(grants_toml_text=grants_toml))


def test_get_sharing_reads_the_grants_by_the_command_and_calls_no_route_of_the_workspace(tmp_path: Path) -> None:
    caller = _probe_naming_a_friend()
    host_id, resolver, (cli, store) = _unpublished_workspace_for_test(tmp_path, caller)
    requests, routes = _workspace_serving_the_sharing_routes()

    document = get_sharing(host_id, resolver, cli, store, None, None, None, None, routes, ShareStateReader(), None)

    assert document["grants"]["workspace"]["emails"] == ["friend@example.com"]
    assert workspace_route_requests(requests) == []
    assert len([call for call in caller.calls if call and call[0] == "exec"]) == 1


def test_get_local_sharing_reads_the_grants_by_the_command_and_calls_no_route_of_the_workspace(
    tmp_path: Path,
) -> None:
    caller = _probe_naming_a_friend()
    host_id, resolver, (cli, store) = _unpublished_workspace_for_test(tmp_path, caller)
    requests, routes = _workspace_serving_the_sharing_routes()

    document = get_local_sharing(host_id, resolver, cli, store, None, routes, ShareStateReader())

    assert document["grants"]["workspace"]["emails"] == ["friend@example.com"]
    assert workspace_route_requests(requests) == []
    assert len([call for call in caller.calls if call and call[0] == "exec"]) == 1


_UNSHARED_WITH_NO_GRANTS: Final[httpx2.Response] = httpx2.Response(
    200, json={"is_shared": False, "grants": None, "grants_error": ""}
)


def _publish_routed_workspace(cli: ImbueCloudCli, handler: ForwardHandler) -> dict[str, Any]:
    """Publish the routed workspace, whose shell ``handler`` stands in for, with whatever grants it holds."""
    return _publish_workspace_with_cli(
        _ROUTED_HOST_ID,
        _ROUTED_AGENT_ID,
        str(_ROUTED_AGENT_ID),
        cli,
        "owner@example.com",
        _client_env_config(),
        is_cloud_row=True,
        service_labels={},
        identity_cache=None,
        forward_identity=None,
        owner_account=None,
        machine_operator=None,
        grants=None,
        push_targets=None,
        workspace_routes=make_fake_workspace_routes_client(handler),
        share_state_reader=ShareStateReader(),
    )


def test_a_publish_writes_the_grants_through_the_route_and_share_env_alone_through_the_command() -> None:
    cli, caller = _routed_cli()
    requests, handler = routing_workspace_forward(
        {_SHARING_ROUTE: _UNSHARED_WITH_NO_GRANTS, _GRANTS_ROUTE: _grants_stored_answer()}
    )

    document = _publish_routed_workspace(cli, handler)

    assert document["enabled"] is True
    assert workspace_route_requests(requests) == [_SHARING_ROUTE, _GRANTS_ROUTE]
    (write_command,) = [call[2] for call in caller.calls if call and call[0] == "exec"]
    assert "share.env" in write_command
    assert "share_grants.toml" not in write_command
    assert "share_identities.json" not in write_command


@pytest.mark.parametrize(
    "sharing_answer",
    [
        # A stopped workspace: the forward answers for itself, and nothing starts the workspace.
        httpx2.Response(502, headers={PROXY_REASON_HEADER: "UNREACHABLE"}),
        httpx2.ConnectError("refused"),
        httpx2.Response(500, json={"detail": "The sharing state could not be read", "code": "READ_FAILED"}),
        httpx2.Response(403, json={"detail": "Only the owner may read this", "code": "NOT_THE_OWNER"}),
    ],
    ids=["forward-unreachable", "no-answer", "route-failed", "route-refused"],
)
def test_a_publish_whose_read_of_the_share_state_does_not_land_is_refused_as_unreachable_and_creates_no_share(
    sharing_answer: httpx2.Response | Exception,
) -> None:
    cli, caller = _routed_cli()
    requests, handler = routing_workspace_forward({_SHARING_ROUTE: sharing_answer})

    with pytest.raises(SharingError) as raised:
        _publish_routed_workspace(cli, handler)

    assert raised.value.reason is SharingFailureReason.WORKSPACE_UNREACHABLE
    assert workspace_route_requests(requests) == [_SHARING_ROUTE]
    assert cli.create_share_calls == []
    # The command is for a workspace on a template from before the route, which this one is not.
    assert caller.calls == []


def test_a_publish_of_a_workspace_that_cannot_read_its_grants_file_says_so_and_creates_no_share() -> None:
    cli, caller = _routed_cli()
    unreadable = httpx2.Response(200, json={"is_shared": True, "grants": None, "grants_error": "UNREADABLE"})
    requests, handler = routing_workspace_forward({_SHARING_ROUTE: unreadable})

    with pytest.raises(SharingError) as raised:
        _publish_routed_workspace(cli, handler)

    assert raised.value.reason is SharingFailureReason.GRANTS_UNREADABLE
    assert workspace_route_requests(requests) == [_SHARING_ROUTE]
    assert cli.create_share_calls == []
    assert caller.calls == []


@pytest.mark.parametrize(
    ("grants_answer", "said"),
    [
        (
            httpx2.Response(
                500, json={"detail": "The grants could not be written: disk full", "code": "WRITE_FAILED"}
            ),
            "disk full",
        ),
        (
            httpx2.Response(422, json={"detail": "No such scope.", "code": "INVALID_GRANTS"}),
            "refused the grants document: No such scope.",
        ),
        (httpx2.Response(502, headers={PROXY_REASON_HEADER: "UNREACHABLE"}), "the forward answered UNREACHABLE"),
    ],
    ids=["route-failed", "route-refused", "forward-unreachable"],
)
def test_a_publish_whose_grants_route_does_not_store_the_grants_fails_and_share_env_is_not_written(
    grants_answer: httpx2.Response, said: str
) -> None:
    cli, caller = _routed_cli()
    requests, handler = routing_workspace_forward(
        {_SHARING_ROUTE: _UNSHARED_WITH_NO_GRANTS, _GRANTS_ROUTE: grants_answer}
    )

    with pytest.raises(ShareMaterialsWriteError) as raised:
        _publish_routed_workspace(cli, handler)

    assert raised.value.reason is SharingFailureReason.WRITE_FAILED
    assert said in str(raised.value)
    assert workspace_route_requests(requests) == [_SHARING_ROUTE, _GRANTS_ROUTE]
    # share.env is what brings the share's stack up, and it must not land without the grants.
    assert [call for call in caller.calls if call and call[0] == "exec"] == []


def _assert_refused_as_too_new(raised: pytest.ExceptionInfo[SharingError]) -> None:
    assert raised.value.reason is SharingFailureReason.NEWER_WORKSPACE
    assert str(raised.value) == NEWER_WORKSPACE_SENTENCE


def test_get_sharing_refuses_a_workspace_that_is_too_new_and_reads_nothing_from_it(tmp_path: Path) -> None:
    caller = RecordingMngrCaller(result=make_share_probe_result())
    host_id, resolver, (cli, store) = _unpublished_workspace_for_test(tmp_path, caller)
    requests, routes = too_new_workspace_routes_client()

    with pytest.raises(SharingError) as raised:
        get_sharing(host_id, resolver, cli, store, None, None, None, None, routes, ShareStateReader(), None)

    _assert_refused_as_too_new(raised)
    assert workspace_route_requests(requests) == []
    assert caller.calls == []
    assert cli.pushed_grants_documents == []


def test_get_local_sharing_refuses_a_workspace_that_is_too_new_and_reads_nothing_from_it(tmp_path: Path) -> None:
    caller = RecordingMngrCaller(result=make_share_probe_result())
    host_id, resolver, (cli, store) = _unpublished_workspace_for_test(tmp_path, caller)
    requests, routes = too_new_workspace_routes_client()

    with pytest.raises(SharingError) as raised:
        get_local_sharing(host_id, resolver, cli, store, None, routes, ShareStateReader())

    _assert_refused_as_too_new(raised)
    assert workspace_route_requests(requests) == []
    assert caller.calls == []


def test_publish_workspace_refuses_a_workspace_that_is_too_new_before_creating_a_share() -> None:
    cli = SucceedingCreateShareCli(connector_url=FAKE_CONNECTOR_URL)
    caller = cli.mngr_caller
    assert isinstance(caller, RecordingMngrCaller)
    caller.result = make_share_probe_result()
    agent_id = AgentId.generate()
    requests, routes = too_new_workspace_routes_client()

    with pytest.raises(SharingError) as raised:
        _publish_workspace_with_cli(
            str(HostId.generate()),
            agent_id,
            str(agent_id),
            cli,
            "owner@example.com",
            _client_env_config(),
            is_cloud_row=False,
            service_labels={},
            identity_cache=None,
            forward_identity=None,
            owner_account=None,
            machine_operator=None,
            grants=None,
            push_targets=None,
            workspace_routes=routes,
            share_state_reader=ShareStateReader(),
        )

    _assert_refused_as_too_new(raised)
    assert cli.create_share_calls == []
    assert workspace_route_requests(requests) == []
    assert caller.calls == []


def test_save_grants_refuses_a_workspace_that_is_too_new_and_writes_nothing() -> None:
    cli = SucceedingCreateShareCli(connector_url=FAKE_CONNECTOR_URL)
    caller = cli.mngr_caller
    assert isinstance(caller, RecordingMngrCaller)
    caller.result = make_share_probe_result()
    agent_id = AgentId.generate()
    requests, routes = too_new_workspace_routes_client()

    with pytest.raises(SharingError) as raised:
        _save_grants_with_cli(
            str(HostId.generate()),
            str(agent_id),
            SharingGrantsDocument(workspace=SharingGrantList(emails=("friend@example.com",))),
            cli,
            "owner@example.com",
            service_labels={},
            identity_cache=None,
            push_targets=None,
            routes=bind_workspace_routes(routes, agent_id),
            share_state_reader=ShareStateReader(),
        )

    _assert_refused_as_too_new(raised)
    assert workspace_route_requests(requests) == []
    assert caller.calls == []
    assert cli.pushed_grants_documents == []


def test_unpublish_workspace_refuses_a_workspace_that_is_too_new_and_leaves_its_share_on_both_sides(
    tmp_path: Path,
) -> None:
    caller = RecordingMngrCaller()
    host_id, resolver, (cli, store) = _unpublished_workspace_for_test(tmp_path, caller)
    cli.shares_by_account["owner@example.com"] = {host_id: "active"}
    requests, routes = too_new_workspace_routes_client()

    with pytest.raises(SharingError) as raised:
        unpublish_workspace(host_id, resolver, cli, store, None, None, routes, ShareStateReader())

    _assert_refused_as_too_new(raised)
    assert caller.calls == []
    assert cli.deleted_share_host_ids == []
    assert workspace_route_requests(requests) == []


def test_the_gateway_status_of_a_workspace_that_is_too_new_is_not_read(tmp_path: Path) -> None:
    caller = RecordingMngrCaller()
    host_id, resolver, (cli, store) = _unpublished_workspace_for_test(tmp_path, caller)
    requests, routes = too_new_workspace_routes_client()

    status = get_share_gateway_status_cached(host_id, resolver, cli, store, ShareGatewayStatusCache(), routes)

    assert status is None
    assert caller.calls == []
    assert workspace_route_requests(requests) == []


# Web access at the workspace's doorway (specs/web-desktop-consolidation/phase_9_signed_path.md, 4.5)

_WEB_ACCESS_AGENT_ID = AgentId("agent-" + "c" * 32)
_WEB_ACCESS_HOST_ID = "host-" + "d" * 32


def _recording_operator(tmp_path: Path) -> RecordingMachineOperator:
    return build_recording_machine_operator(
        FakeAccountsLatchkey(latchkey_directory=tmp_path, latchkey_binary="/nonexistent")
    )


def _cli_of_a_workspace_that_can_be_published(is_share_env_present: bool) -> SucceedingCreateShareCli:
    cli = SucceedingCreateShareCli(connector_url=FAKE_CONNECTOR_URL)
    caller = cli.mngr_caller
    assert isinstance(caller, RecordingMngrCaller)
    caller.result = make_share_probe_result(is_gateway_present=True, is_share_env_present=is_share_env_present)
    return cli


def test_a_first_publish_opens_the_signed_listener_once_the_share_materials_are_written(tmp_path: Path) -> None:
    cli = _cli_of_a_workspace_that_can_be_published(is_share_env_present=False)
    operator = _recording_operator(tmp_path)
    materials_written_by_then: list[str] = []
    pushes_made_by_then: list[int] = []

    def note_what_had_happened() -> None:
        materials_written_by_then.append(read_injected_share_env_text(cli))
        pushes_made_by_then.append(len(cli.pushed_grants_documents))

    operator.on_web_access = note_what_had_happened

    document = _publish_for_test(
        _WEB_ACCESS_HOST_ID, _WEB_ACCESS_AGENT_ID, cli, is_cloud_row=False, machine_operator=operator
    )

    assert document["enabled"] is True
    assert operator.web_access_calls == [(str(_WEB_ACCESS_AGENT_ID), True)]
    (share_env_text,) = materials_written_by_then
    assert "SHARE_WORKSPACE_DOMAIN=" in share_env_text
    # The grants push is the publish's last step, after the listener is open.
    assert pushes_made_by_then == [0]
    assert len(cli.pushed_grants_documents) == 1


def test_publishing_a_workspace_that_is_already_published_opens_the_signed_listener_too(tmp_path: Path) -> None:
    """A workspace published before the listener existed is opened by the first publish that finds it so."""
    cli = _cli_of_a_workspace_that_can_be_published(is_share_env_present=True)
    cli.add_share("owner@example.com", _WEB_ACCESS_HOST_ID)
    operator = _recording_operator(tmp_path)

    document = _publish_for_test(
        _WEB_ACCESS_HOST_ID, _WEB_ACCESS_AGENT_ID, cli, is_cloud_row=False, machine_operator=operator
    )

    assert document["enabled"] is True
    assert cli.create_share_calls == []
    assert operator.web_access_calls == [(str(_WEB_ACCESS_AGENT_ID), True)]


def test_a_publish_whose_signed_listener_cannot_be_opened_is_still_a_publish(tmp_path: Path) -> None:
    cli = _cli_of_a_workspace_that_can_be_published(is_share_env_present=False)
    operator = _recording_operator(tmp_path)
    operator.web_access_refusal = "the machine could not be reached"

    document = _publish_for_test(
        _WEB_ACCESS_HOST_ID, _WEB_ACCESS_AGENT_ID, cli, is_cloud_row=True, machine_operator=operator
    )

    assert document["enabled"] is True
    assert document["grants_synced"] is True
    assert operator.web_access_calls == [(str(_WEB_ACCESS_AGENT_ID), True)]
    assert "SHARE_WORKSPACE_DOMAIN=" in read_injected_share_env_text(cli)


def test_a_publish_that_is_refused_opens_no_signed_listener(tmp_path: Path) -> None:
    cli = SucceedingCreateShareCli(connector_url=FAKE_CONNECTOR_URL)
    caller = cli.mngr_caller
    assert isinstance(caller, RecordingMngrCaller)
    caller.result = make_share_probe_result(is_gateway_present=False, is_share_env_present=False)
    operator = _recording_operator(tmp_path)

    with pytest.raises(SharingError):
        _publish_for_test(
            _WEB_ACCESS_HOST_ID, _WEB_ACCESS_AGENT_ID, cli, is_cloud_row=False, machine_operator=operator
        )

    assert operator.web_access_calls == []


def test_moving_a_share_to_a_new_address_asserts_the_signed_listener_open(tmp_path: Path) -> None:
    cli = SucceedingCreateShareCli(connector_url=FAKE_CONNECTOR_URL, created_workspace_domain_to_return=_MOVED_DOMAIN)
    caller = cli.mngr_caller
    assert isinstance(caller, RecordingMngrCaller)
    caller.result = make_share_probe_result(is_gateway_present=True, is_share_env_present=True)
    operator = _recording_operator(tmp_path)

    document = _migrate_for_test(_WEB_ACCESS_HOST_ID, _WEB_ACCESS_AGENT_ID, cli, operator)

    assert document["workspace_domain"] == _MOVED_DOMAIN
    assert operator.web_access_calls == [(str(_WEB_ACCESS_AGENT_ID), True)]


def _published_workspace_to_unpublish(
    tmp_path: Path,
) -> tuple[FakeImbueCloudCli, MultiAccountSessionStore, StaticBackendResolver, str, str]:
    """A session store that knows one published workspace, with the CLI, a resolver, its host id and its agent id."""
    agent_id = AgentId.generate()
    host_id = str(HostId.generate())
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id="user-rec-1", email="rec@example.com")
    store = make_session_store_for_test(tmp_path / "sessions", cli=cli)
    store.associate_created_workspace(
        user_id="user-rec-1",
        agent_id=str(agent_id),
        host_id=host_id,
        display_name="shared-machine",
        color=None,
        is_cloud_row=False,
    )
    cli.add_share("rec@example.com", host_id)
    return cli, store, StaticBackendResolver(url_by_agent_and_service={}), host_id, str(agent_id)


def test_unpublish_closes_the_signed_listener_before_it_asks_the_connector_for_anything(tmp_path: Path) -> None:
    cli, store, resolver, host_id, agent_id = _published_workspace_to_unpublish(tmp_path)
    operator = _recording_operator(tmp_path / "latchkey")
    shares_held_by_then: list[dict[str, str]] = []
    operator.on_web_access = lambda: shares_held_by_then.append(dict(cli.shares_by_account["rec@example.com"]))

    unpublish_workspace(host_id, resolver, cli, store, None, operator, None, ShareStateReader())

    assert operator.web_access_calls == [(agent_id, False)]
    assert shares_held_by_then == [{host_id: "active"}]
    assert cli.deleted_share_host_ids == [host_id]


def test_an_unpublish_the_connector_fails_still_leaves_the_signed_listener_closed(tmp_path: Path) -> None:
    cli, store, resolver, host_id, agent_id = _published_workspace_to_unpublish(tmp_path)
    cli.is_share_lookup_failing = True
    operator = _recording_operator(tmp_path / "latchkey")

    with pytest.raises(SharingError):
        unpublish_workspace(host_id, resolver, cli, store, None, operator, None, ShareStateReader())

    assert operator.web_access_calls == [(agent_id, False)]
    assert cli.deleted_share_host_ids == []


def test_an_unpublish_whose_signed_listener_cannot_be_closed_is_still_an_unpublish(tmp_path: Path) -> None:
    cli, store, resolver, host_id, agent_id = _published_workspace_to_unpublish(tmp_path)
    operator = _recording_operator(tmp_path / "latchkey")
    operator.web_access_refusal = "the machine could not be reached"

    unpublish_workspace(host_id, resolver, cli, store, None, operator, None, ShareStateReader())

    assert operator.web_access_calls == [(agent_id, False)]
    assert cli.deleted_share_host_ids == [host_id]


# Saving and publishing over the share state this app last knew the workspace in

_KNOWN_HOST_ID = "host-" + "e" * 32
_KNOWN_AGENT_ADDRESS = "agent-" + "f" * 32
_FRIEND_TOML = render_grants_toml({"users": [], "emails": ["friend-4401@example.com"], "email_domains": []}, {})
_FRIEND_AND_GRANTEE = SharingGrantsDocument(
    workspace=SharingGrantList(emails=("friend-4401@example.com", "grantee-5510@example.com"))
)


def _workspace_and_cli(
    tmp_path: Path, *, grants_toml_text: str | None, is_share_env_present: bool
) -> tuple[WorkspaceDirectoryMngrCaller, SucceedingCreateShareCli]:
    workspace = make_share_workspace(
        tmp_path / "workspace",
        is_gateway_present=True,
        grants_toml_text=grants_toml_text,
        share_env_text="export SHARE_WORKSPACE_DOMAIN=x\n" if is_share_env_present else None,
    )
    cli = SucceedingCreateShareCli(connector_url=FAKE_CONNECTOR_URL, mngr_caller=workspace)
    if is_share_env_present:
        cli.add_share("owner@example.com", _KNOWN_HOST_ID)
    return workspace, cli


def _save_over_known_state(
    cli: ImbueCloudCli, grants: SharingGrantsDocument, share_state_reader: ShareStateReader
) -> dict[str, Any]:
    return _save_grants_with_cli(
        _KNOWN_HOST_ID,
        _KNOWN_AGENT_ADDRESS,
        grants,
        cli,
        "owner@example.com",
        service_labels={},
        identity_cache=None,
        push_targets=None,
        routes=None,
        share_state_reader=share_state_reader,
    )


def _grants_file_text(workspace: WorkspaceDirectoryMngrCaller) -> str:
    return (workspace.work_dir / "data" / ".secrets" / "share_grants.toml").read_text()


def test_a_save_over_the_document_this_app_last_read_is_one_exec(tmp_path: Path) -> None:
    workspace, cli = _workspace_and_cli(tmp_path, grants_toml_text=_FRIEND_TOML, is_share_env_present=True)
    reader = ShareStateReader()
    reader.read(_KNOWN_AGENT_ADDRESS, workspace)
    execs_before = len(workspace.exec_commands)

    document = _save_over_known_state(cli, _FRIEND_AND_GRANTEE, reader)

    assert len(workspace.exec_commands) - execs_before == 1
    assert _grants_file_text(workspace) == render_grants_document_toml(_FRIEND_AND_GRANTEE)
    assert document["grants"]["workspace"]["emails"] == ["friend-4401@example.com", "grantee-5510@example.com"]
    assert document["enabled"] is True
    assert len(cli.pushed_grants_documents) == 1


def test_a_save_after_the_workspace_changed_its_document_checks_and_writes_against_the_new_one(
    tmp_path: Path,
) -> None:
    workspace, cli = _workspace_and_cli(tmp_path, grants_toml_text=_FRIEND_TOML, is_share_env_present=False)
    reader = ShareStateReader()
    reader.read(_KNOWN_AGENT_ADDRESS, workspace)
    # The gateway upgrades the invite on the friend's first visit, after the page read the document.
    upgraded_toml = render_grants_toml({"users": ["user-4401"], "emails": [], "email_domains": []}, {})
    (workspace.work_dir / "data" / ".secrets" / "share_grants.toml").write_text(upgraded_toml)
    execs_before = len(workspace.exec_commands)

    document = _save_over_known_state(cli, _FRIEND_AND_GRANTEE, reader)

    # The first exec found the document changed and wrote nothing; the second wrote what the page asked for.
    assert len(workspace.exec_commands) - execs_before == 2
    assert _grants_file_text(workspace) == render_grants_document_toml(_FRIEND_AND_GRANTEE)
    assert document["grants"]["workspace"]["emails"] == ["friend-4401@example.com", "grantee-5510@example.com"]
    known = reader.known_state(_KNOWN_AGENT_ADDRESS)
    assert known is not None and known.state.grants_toml_text == render_grants_document_toml(_FRIEND_AND_GRANTEE)


def test_a_save_the_rules_refuse_against_the_known_document_is_refused_against_a_fresh_read(
    tmp_path: Path,
) -> None:
    workspace, cli = _workspace_and_cli(tmp_path, grants_toml_text=_FRIEND_TOML, is_share_env_present=False)
    reader = ShareStateReader()
    reader.read(_KNOWN_AGENT_ADDRESS, workspace)
    execs_before = len(workspace.exec_commands)

    with pytest.raises(GrantsRefusedError) as refused:
        _save_over_known_state(
            cli, SharingGrantsDocument(workspace=SharingGrantList(email_domains=("gmail.com",))), reader
        )

    assert [refusal.value for refusal in refused.value.refusals] == ["gmail.com"]
    # The refusal stands on a read of the workspace as it is now.
    assert len(workspace.exec_commands) - execs_before == 1
    assert not any(is_share_grants_written_by(command) for command in workspace.exec_commands)
    assert _grants_file_text(workspace) == _FRIEND_TOML


def test_a_save_to_a_workspace_stopped_since_it_was_read_is_refused_as_unreachable_and_starts_nothing(
    tmp_path: Path,
) -> None:
    workspace, cli = _workspace_and_cli(tmp_path, grants_toml_text=_FRIEND_TOML, is_share_env_present=False)
    reader = ShareStateReader()
    reader.read(_KNOWN_AGENT_ADDRESS, workspace)
    workspace.is_stopped = True

    with pytest.raises(SharingError) as raised:
        _save_over_known_state(cli, _FRIEND_AND_GRANTEE, reader)

    assert raised.value.reason is SharingFailureReason.WORKSPACE_UNREACHABLE
    assert workspace.is_stopped is True
    assert _grants_file_text(workspace) == _FRIEND_TOML


def _publish_over_known_state(cli: ImbueCloudCli, share_state_reader: ShareStateReader) -> dict[str, Any]:
    return _publish_workspace_with_cli(
        _KNOWN_HOST_ID,
        AgentId(_KNOWN_AGENT_ADDRESS),
        _KNOWN_AGENT_ADDRESS,
        cli,
        "owner@example.com",
        _client_env_config(),
        is_cloud_row=True,
        service_labels={},
        identity_cache=None,
        forward_identity=None,
        owner_account=None,
        machine_operator=None,
        grants=None,
        push_targets=None,
        workspace_routes=None,
        share_state_reader=share_state_reader,
    )


@pytest.mark.parametrize(
    ("grants_toml_text", "expected_grants_toml"),
    [(None, render_grants_toml({}, {})), (_FRIEND_TOML, _FRIEND_TOML)],
    ids=["seeds-an-empty-document", "keeps-the-one-there"],
)
def test_a_publish_right_after_the_page_read_the_workspace_writes_it_once_and_reads_nothing_first(
    tmp_path: Path, grants_toml_text: str | None, expected_grants_toml: str
) -> None:
    workspace, cli = _workspace_and_cli(tmp_path, grants_toml_text=grants_toml_text, is_share_env_present=False)
    reader = ShareStateReader()
    reader.read(_KNOWN_AGENT_ADDRESS, workspace)
    execs_before = len(workspace.exec_commands)

    document = _publish_over_known_state(cli, reader)

    assert len(workspace.exec_commands) - execs_before == 1
    assert is_share_env_written_by(workspace.exec_commands[-1])
    assert (
        "export SHARE_RELAY_TOKEN=relay-token-xyz\n"
        in (workspace.work_dir / "data" / ".secrets" / "share.env").read_text()
    )
    assert _grants_file_text(workspace) == expected_grants_toml
    assert document["enabled"] is True
    [(_account, _host_id, pushed)] = cli.pushed_grants_documents
    assert pushed["workspace"] == document["grants"]["workspace"]
    known = reader.known_state(_KNOWN_AGENT_ADDRESS)
    assert known is not None and known.state.has_share_env is True


def test_a_publish_keeps_a_document_that_appeared_after_the_page_read_the_workspace(tmp_path: Path) -> None:
    workspace, cli = _workspace_and_cli(tmp_path, grants_toml_text=None, is_share_env_present=False)
    reader = ShareStateReader()
    reader.read(_KNOWN_AGENT_ADDRESS, workspace)
    (workspace.work_dir / "data" / ".secrets" / "share_grants.toml").write_text(_FRIEND_TOML)

    document = _publish_over_known_state(cli, reader)

    assert _grants_file_text(workspace) == _FRIEND_TOML
    assert document["grants"]["workspace"]["emails"] == ["friend-4401@example.com"]


def test_a_publish_reads_the_workspace_first_once_what_this_app_knows_of_it_is_a_minute_old(tmp_path: Path) -> None:
    workspace, cli = _workspace_and_cli(tmp_path, grants_toml_text=None, is_share_env_present=False)
    now = [1000.0]
    reader = ShareStateReader(clock=lambda: now[0])
    reader.read(_KNOWN_AGENT_ADDRESS, workspace)
    now[0] = 1061.0
    execs_before = len(workspace.exec_commands)

    _publish_over_known_state(cli, reader)

    commands = workspace.exec_commands[execs_before:]
    assert len(commands) == 2
    assert not is_share_env_written_by(commands[0])
    assert is_share_env_written_by(commands[1])


def test_an_unpublish_clears_and_reads_the_workspace_back_in_one_exec(tmp_path: Path) -> None:
    workspace = make_share_workspace(
        tmp_path / "workspace",
        is_gateway_present=True,
        grants_toml_text=_FRIEND_TOML,
        share_env_text="export SHARE_WORKSPACE_DOMAIN=x\n",
    )
    host_id, resolver, (cli, store) = _unpublished_workspace_for_test(tmp_path, workspace)
    cli.add_share("owner@example.com", host_id)

    state_after_clear = unpublish_workspace(host_id, resolver, cli, store, None, None, None, ShareStateReader())

    assert len(workspace.exec_commands) == 1
    assert state_after_clear == ShareAgentProbe(has_gateway=True, has_share_env=False, grants_toml_text=_FRIEND_TOML)
    assert not (workspace.work_dir / "data" / ".secrets" / "share.env").exists()
    assert cli.deleted_share_host_ids == [host_id]


def test_an_unpublish_of_a_workspace_that_cannot_be_reached_reports_nothing_read_back(tmp_path: Path) -> None:
    workspace = make_share_workspace(
        tmp_path / "workspace", is_gateway_present=True, grants_toml_text=_FRIEND_TOML, share_env_text="export X=1\n"
    )
    workspace.is_stopped = True
    host_id, resolver, (cli, store) = _unpublished_workspace_for_test(tmp_path, workspace)
    cli.add_share("owner@example.com", host_id)

    state_after_clear = unpublish_workspace(host_id, resolver, cli, store, None, None, None, ShareStateReader())

    # The share is still deleted at the connector.
    assert state_after_clear is None
    assert cli.deleted_share_host_ids == [host_id]
