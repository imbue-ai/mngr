"""Tests for the create form's "enable web access" post-create hook."""

import base64
import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import Field

from imbue.imbue_common.secret_wrapping import decrypt_secrets
from imbue.minds.config.data_types import ClientEnvConfig
from imbue.minds.desktop_client.backend_resolver import StaticBackendResolver
from imbue.minds.desktop_client.conftest import FAKE_CONNECTOR_URL
from imbue.minds.desktop_client.conftest import FakeImbueCloudCli
from imbue.minds.desktop_client.conftest import SucceedingCreateShareCli
from imbue.minds.desktop_client.conftest import make_fake_imbue_cloud_cli
from imbue.minds.desktop_client.conftest import make_session_store_for_test
from imbue.minds.desktop_client.conftest import make_share_probe_result
from imbue.minds.desktop_client.conftest import protect_account_for_test
from imbue.minds.desktop_client.dek_store import load_dek
from imbue.minds.desktop_client.imbue_cloud_cli import ActiveShareCache
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudQuotaExceededCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ShareCliInfo
from imbue.minds.desktop_client.latchkey.testing import FakeAccountsLatchkey
from imbue.minds.desktop_client.latchkey.testing import FixedHostBackendResolver
from imbue.minds.desktop_client.mock_machine_operator_test import build_recording_machine_operator
from imbue.minds.desktop_client.session_store import MultiAccountSessionStore
from imbue.minds.desktop_client.share_materials_injection import ShareStateReader
from imbue.minds.desktop_client.share_materials_injection import render_grants_toml
from imbue.minds.desktop_client.sharing_handler import SharingError
from imbue.minds.desktop_client.sharing_handler import enable_web_access_for_workspace
from imbue.minds.desktop_client.testing import generate_test_ssh_public_key_line
from imbue.minds.desktop_client.testing import make_notification_feed_for_test
from imbue.minds.desktop_client.testing import read_injected_share_env_text
from imbue.minds.desktop_client.ui_models import NotificationKind
from imbue.minds.desktop_client.ui_models import UiNotificationEntry
from imbue.minds.desktop_client.workspace_create import WebAccessEnabler
from imbue.minds.primitives import ServiceName
from imbue.minds.utils.testing import RecordingMngrCaller
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import HostId

_AGENT_ID = AgentId("agent-" + "a" * 32)
_HOST_ID = "host-" + "b" * 32
_SHARING_SETTINGS_ROUTE = f"/settings?workspace={_AGENT_ID}&tab=workspace&group=sharing"


def _client_env_config() -> ClientEnvConfig:
    return ClientEnvConfig(connector_url=FAKE_CONNECTOR_URL, litellm_proxy_url=FAKE_CONNECTOR_URL)


def _empty_resolver() -> StaticBackendResolver:
    return StaticBackendResolver(url_by_agent_and_service={})


class _LabelledResolver(StaticBackendResolver):
    """Static resolver carrying the service origin labels the entry-label resolution reads."""

    labels_by_agent_id: dict[str, dict[str, str]] = Field(default_factory=dict, frozen=True)

    def list_service_labels_for_agent(self, agent_id: AgentId) -> dict[ServiceName, str]:
        labels = self.labels_by_agent_id.get(str(agent_id), {})
        return {ServiceName(name): label for name, label in labels.items()}


class _RecordingCreateShareCli(FakeImbueCloudCli):
    """Records ``create_share`` calls, then fails so the flow stops before materials injection.

    The raise keeps each test at the seam under test -- what the connector
    create was asked -- instead of continuing into share-env rendering and
    injection, which the ``SucceedingCreateShareCli`` tests cover.
    """

    create_share_calls: list[tuple[str, str, str | None]] = Field(
        default_factory=list, description="(account email, host id, entry label) for every create_share call, in order"
    )

    def create_share(
        self,
        *,
        account: str,
        host_id: str,
        entry_label: str | None = None,
        preferred_region: str | None = None,
        workspace_id: str | None = None,
    ) -> ShareCliInfo:
        self.create_share_calls.append((account, host_id, entry_label))
        raise ImbueCloudCliError("recorded; stopping the bring-up here.")


class _UnexpectedCreateShareFailure(Exception):
    """A failure the share flow knows nothing about, so nothing wraps it into a ``SharingError``."""


class _UnexpectedlyFailingCreateShareCli(FakeImbueCloudCli):
    """Fails ``create_share`` with an error of no kind the share flow handles."""

    def create_share(
        self,
        *,
        account: str,
        host_id: str,
        entry_label: str | None = None,
        preferred_region: str | None = None,
        workspace_id: str | None = None,
    ) -> ShareCliInfo:
        raise _UnexpectedCreateShareFailure("a secret the card must not show")


def _store_with_associated_workspace(
    tmp_path: Path,
    cli: FakeImbueCloudCli | None = None,
    is_cloud_row: bool = True,
    # The provider the workspace was created on; None is the one its row kind implies.
    provider_kind: str | None = None,
    # Whether the account has a master password, without which a record has no encrypted part.
    is_master_password_set: bool = False,
) -> tuple[MultiAccountSessionStore, FakeImbueCloudCli]:
    effective_cli = cli if cli is not None else make_fake_imbue_cloud_cli()
    # The enable flow's first step is the one-exec workspace state probe; a
    # healthy answer (gateway present, nothing shared yet) lets each test reach
    # the step it actually exercises.
    caller = effective_cli.mngr_caller
    assert isinstance(caller, RecordingMngrCaller)
    caller.result = make_share_probe_result(is_gateway_present=True, is_share_env_present=False)
    effective_cli.add_account(user_id="user-1", email="owner@example.com", display_name=None)
    store = make_session_store_for_test(tmp_path, cli=effective_cli)
    if is_master_password_set:
        assert store.record_store is not None
        protect_account_for_test(effective_cli, store.record_store.paths, "user-1", "owner@example.com")
    store.associate_created_workspace(
        user_id="user-1",
        agent_id=str(_AGENT_ID),
        host_id=_HOST_ID,
        display_name="ws",
        color=None,
        is_cloud_row=is_cloud_row,
        provider_kind=provider_kind,
    )
    return store, effective_cli


def _sharing_failure_card(tmp_path: Path, failing_cli: FakeImbueCloudCli) -> UiNotificationEntry:
    """The one card the feed holds once the enabler has run a bring-up that ``failing_cli`` fails."""
    store, cli = _store_with_associated_workspace(tmp_path, cli=failing_cli, is_cloud_row=True)
    feed = make_notification_feed_for_test(dispatcher=None, is_main_window_focused=False)
    enabler = WebAccessEnabler(
        cli=cli,
        session_store=store,
        is_cloud_row=True,
        backend_resolver=_empty_resolver(),
        client_env_config=_client_env_config(),
        notification_feed=feed,
        active_share_cache=ActiveShareCache(),
        share_state_reader=ShareStateReader(),
    )

    enabler(_AGENT_ID, HostId(_HOST_ID))

    (entry,) = [e for e in feed.reconcile((), {}).entries if e.kind == NotificationKind.SYSTEM_EVENT]
    return entry


def _secrets_in_record(store: MultiAccountSessionStore, cli: FakeImbueCloudCli) -> dict[str, Any]:
    """The encrypted part of the associated workspace's record, as the connector holds it."""
    record_store = store.record_store
    assert record_store is not None
    dek = load_dek(record_store.paths, "user-1")
    assert dek is not None
    encrypted_secrets = cli.sync_records_by_email["owner@example.com"][str(_AGENT_ID)]["encrypted_secrets"]
    assert isinstance(encrypted_secrets, str)
    return json.loads(decrypt_secrets(dek, base64.b64decode(encrypted_secrets)))


def test_enable_web_access_cloud_rows_use_the_client_side_share_create(tmp_path: Path) -> None:
    # Cloud rows take the same client-side path as local ones: connector
    # ``shares create``, no server-side primitive, and no relay preference (the
    # desktop's latency says nothing about the pool host's). The raise from the
    # recording create also proves a connector failure surfaces as SharingError.
    recording_cli = _RecordingCreateShareCli(connector_url=FAKE_CONNECTOR_URL)
    store, cli = _store_with_associated_workspace(tmp_path, cli=recording_cli, is_cloud_row=True)
    assert isinstance(cli, _RecordingCreateShareCli)

    with pytest.raises(SharingError):
        enable_web_access_for_workspace(
            agent_id=_AGENT_ID,
            host_id=_HOST_ID,
            is_cloud_row=True,
            cli=cli,
            session_store=store,
            backend_resolver=_empty_resolver(),
            client_env_config=_client_env_config(),
            identity_cache=None,
            forward_identity=None,
            machine_operator=None,
            workspace_routes=None,
            share_state_reader=ShareStateReader(),
        )

    assert cli.create_share_calls == [("owner@example.com", _HOST_ID, None)]


def test_enable_web_access_raises_for_a_workspace_with_no_account(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    store = make_session_store_for_test(tmp_path, cli=cli)

    with pytest.raises(SharingError):
        enable_web_access_for_workspace(
            agent_id=_AGENT_ID,
            host_id=_HOST_ID,
            is_cloud_row=True,
            cli=cli,
            session_store=store,
            backend_resolver=_empty_resolver(),
            client_env_config=_client_env_config(),
            identity_cache=None,
            forward_identity=None,
            machine_operator=None,
            workspace_routes=None,
            share_state_reader=ShareStateReader(),
        )
    assert cli.shares_by_account == {}


def test_enable_web_access_local_rows_record_the_shell_label(tmp_path: Path) -> None:
    # Local docker/lima rows go through the client-side share create; the
    # shell service's origin label must ride along, because the chrome can
    # only enter the workspace at <label>.<domain> (the bare domain is
    # unrouted on the relay).
    recording_cli = _RecordingCreateShareCli(connector_url=FAKE_CONNECTOR_URL)
    store, cli = _store_with_associated_workspace(tmp_path, cli=recording_cli, is_cloud_row=False)
    assert isinstance(cli, _RecordingCreateShareCli)
    resolver = _LabelledResolver(
        url_by_agent_and_service={},
        labels_by_agent_id={str(_AGENT_ID): {"system_interface": "system_interface-abc123"}},
    )

    with pytest.raises(SharingError):
        enable_web_access_for_workspace(
            agent_id=_AGENT_ID,
            host_id=_HOST_ID,
            is_cloud_row=False,
            cli=cli,
            session_store=store,
            backend_resolver=resolver,
            client_env_config=_client_env_config(),
            identity_cache=None,
            forward_identity=None,
            machine_operator=None,
            workspace_routes=None,
            share_state_reader=ShareStateReader(),
        )

    assert cli.create_share_calls == [("owner@example.com", _HOST_ID, "system_interface-abc123")]


def test_enable_web_access_local_row_resolves_urls_without_an_app_context(tmp_path: Path) -> None:
    # Regression: the post-create enabler runs in a worker thread with no Flask
    # app context, so the connector/broker URLs must come from the threaded
    # ClientEnvConfig, NOT get_state()/current_app. This test drives the local
    # bring-up to completion with no app context pushed; before the fix it
    # raised "RuntimeError: Working outside of application context" at the
    # share-env rendering step (so the container never got share.env at all).
    cli = SucceedingCreateShareCli(connector_url=FAKE_CONNECTOR_URL)
    store, cli = _store_with_associated_workspace(tmp_path, cli=cli, is_cloud_row=False)
    resolver = _LabelledResolver(
        url_by_agent_and_service={},
        labels_by_agent_id={str(_AGENT_ID): {"system_interface": "system_interface-abc123"}},
    )

    enable_web_access_for_workspace(
        agent_id=_AGENT_ID,
        host_id=_HOST_ID,
        is_cloud_row=False,
        cli=cli,
        session_store=store,
        backend_resolver=resolver,
        client_env_config=_client_env_config(),
        identity_cache=None,
        forward_identity=None,
        machine_operator=None,
        workspace_routes=None,
        share_state_reader=ShareStateReader(),
    )

    # The share.env actually reached the agent, carrying the connector URL
    # from the threaded config (proving the URL resolution ran off-context).
    share_env_text = read_injected_share_env_text(cli)
    connector_url = str(FAKE_CONNECTOR_URL).rstrip("/")
    assert f"SHARE_CONNECTOR_URL={connector_url}" in share_env_text
    assert f"SHARE_CHROME_ORIGIN={connector_url}" in share_env_text
    # The document written alongside it grants nobody: the gateway admits the
    # owning account on its own, so nothing is granted on the owner's behalf.
    caller = cli.mngr_caller
    assert isinstance(caller, RecordingMngrCaller)
    write_command = next(call[2] for call in caller.calls if call and call[0] == "exec" and "printf" in call[2])
    empty_toml = render_grants_toml({"users": [], "emails": [], "email_domains": []}, {})
    assert base64.b64encode(empty_toml.encode()).decode("ascii") in write_command


def test_web_access_enabler_swallows_sharing_failures_and_tells_the_user(tmp_path: Path) -> None:
    # A share bring-up hiccup must never flip an already-successful create:
    # the agent creator marks the whole create FAILED on any raised exception.
    # The creating page has moved on by then, so the failure lands in the
    # notification feed instead, naming the workspace and the way back.
    recording_cli = _RecordingCreateShareCli(connector_url=FAKE_CONNECTOR_URL)

    entry = _sharing_failure_card(tmp_path, recording_cli)

    # The bring-up was attempted (and failed inside create_share) without the
    # failure escaping the enabler.
    assert recording_cli.create_share_calls == [("owner@example.com", _HOST_ID, None)]
    assert recording_cli.shares_by_account == {}
    assert entry.title == "Sharing was not enabled"
    # The provider's message keeps its own full stop; the card does not add a second one.
    assert entry.body == (
        "Could not publish this workspace: recorded; stopping the bring-up here. "
        "Turn sharing on from the workspace's Sharing settings to try again."
    )
    assert entry.workspace_agent_id == str(_AGENT_ID)
    # The card opens where its remedy points: this workspace's Sharing, in Settings floated over it.
    assert entry.link_path == _SHARING_SETTINGS_ROUTE


def test_web_access_enabler_points_an_unexpected_failure_at_the_workspaces_sharing_settings(tmp_path: Path) -> None:
    # A failure the share flow did not wrap is retried from the same place as one it did.
    failing_cli = _UnexpectedlyFailingCreateShareCli(connector_url=FAKE_CONNECTOR_URL)

    entry = _sharing_failure_card(tmp_path, failing_cli)

    assert entry.title == "Sharing was not enabled"
    # The card keeps the failure's own text out: it may hold anything, and the log has it.
    assert entry.body == (
        "an unexpected error; see the logs. Turn sharing on from the workspace's Sharing settings to try again."
    )
    assert entry.workspace_agent_id == str(_AGENT_ID)
    assert entry.link_path == _SHARING_SETTINGS_ROUTE


def test_web_access_enabler_points_a_quota_refusal_at_the_shared_workspaces_page(tmp_path: Path) -> None:
    # A full share quota is fixed on the shared-workspaces page (a leaked share
    # holds the slot), so that card's gesture lands there, not on the workspace's Sharing.
    quota_refusing_cli = FakeImbueCloudCli(
        connector_url=FAKE_CONNECTOR_URL,
        create_share_error_to_raise=ImbueCloudQuotaExceededCliError(
            "shares create: Shared workspace limit reached (50 of 50)."
        ),
    )

    entry = _sharing_failure_card(tmp_path, quota_refusing_cli)

    assert entry.title == "Sharing was not enabled"
    assert entry.link_path == "/workspaces/shared"
    assert "Review your shared workspaces to free a slot" in entry.body
    assert "Shared workspace limit reached (50 of 50)" in entry.body


def test_web_access_enabler_enables_sharing_for_cloud_rows(tmp_path: Path) -> None:
    # The full cloud-row bring-up runs client-side: the connector share is
    # created and the share.env materials land in the agent via mngr exec.
    succeeding_cli = SucceedingCreateShareCli(connector_url=FAKE_CONNECTOR_URL)
    store, cli = _store_with_associated_workspace(tmp_path, cli=succeeding_cli, is_cloud_row=True)
    enabler = WebAccessEnabler(
        cli=cli,
        session_store=store,
        is_cloud_row=True,
        backend_resolver=_empty_resolver(),
        client_env_config=_client_env_config(),
        active_share_cache=ActiveShareCache(),
        share_state_reader=ShareStateReader(),
    )

    enabler(_AGENT_ID, HostId(_HOST_ID))

    assert cli.shares_by_account.get("owner@example.com", {}).get(_HOST_ID) == "active"
    share_env_text = read_injected_share_env_text(cli)
    connector_url = str(FAKE_CONNECTOR_URL).rstrip("/")
    assert f"SHARE_CONNECTOR_URL={connector_url}" in share_env_text


def test_web_access_enabler_invalidates_the_readiness_polls_share_cache(tmp_path: Path) -> None:
    # A readiness poll racing the post-create worker can cache a "not shared"
    # lookup just before the enable lands; the enabler must drop that entry
    # (like the sharing PUT handler does) so the poll observes the new share
    # immediately rather than at cache-TTL expiry.
    succeeding_cli = SucceedingCreateShareCli(connector_url=FAKE_CONNECTOR_URL)
    store, cli = _store_with_associated_workspace(tmp_path, cli=succeeding_cli, is_cloud_row=True)
    cache = ActiveShareCache()
    cache.put(_HOST_ID, None)
    enabler = WebAccessEnabler(
        cli=cli,
        session_store=store,
        is_cloud_row=True,
        backend_resolver=_empty_resolver(),
        client_env_config=_client_env_config(),
        active_share_cache=cache,
        share_state_reader=ShareStateReader(),
    )

    enabler(_AGENT_ID, HostId(_HOST_ID))

    assert cache.get(_HOST_ID) is None


def test_web_access_enabler_opens_the_signed_listener_of_the_workspace_it_just_published(tmp_path: Path) -> None:
    cli = SucceedingCreateShareCli(connector_url=FAKE_CONNECTOR_URL)
    store, cli = _store_with_associated_workspace(tmp_path, cli=cli, is_cloud_row=False)
    latchkey_directory = tmp_path / "latchkey"
    latchkey_directory.mkdir()
    operator = build_recording_machine_operator(
        FakeAccountsLatchkey(latchkey_directory=latchkey_directory, latchkey_binary="/nonexistent")
    )
    enabler = WebAccessEnabler(
        cli=cli,
        session_store=store,
        is_cloud_row=False,
        backend_resolver=_empty_resolver(),
        client_env_config=_client_env_config(),
        notification_feed=make_notification_feed_for_test(dispatcher=None, is_main_window_focused=False),
        active_share_cache=ActiveShareCache(),
        share_state_reader=ShareStateReader(),
        machine_operator=operator,
    )

    enabler(_AGENT_ID, HostId(_HOST_ID))

    assert "SHARE_WORKSPACE_DOMAIN=" in read_injected_share_env_text(cli)
    assert operator.web_access_calls == [(str(_AGENT_ID), True)]


def test_web_access_enabler_tells_the_record_the_key_of_the_doorway_that_serves_the_workspace(tmp_path: Path) -> None:
    cli = SucceedingCreateShareCli(connector_url=FAKE_CONNECTOR_URL)
    store, cli = _store_with_associated_workspace(
        tmp_path, cli=cli, is_cloud_row=False, provider_kind="docker", is_master_password_set=True
    )
    record_store = store.record_store
    assert record_store is not None
    doorway_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIDoorwayAnswerKeyOfThisComputer"
    record_store.local_doorway_answer_key_for = lambda agent_id: doorway_key if agent_id == str(_AGENT_ID) else None
    enabler = WebAccessEnabler(
        cli=cli,
        session_store=store,
        is_cloud_row=False,
        backend_resolver=_empty_resolver(),
        client_env_config=_client_env_config(),
        active_share_cache=ActiveShareCache(),
        share_state_reader=ShareStateReader(),
    )

    enabler(_AGENT_ID, HostId(_HOST_ID))

    assert _secrets_in_record(store, cli)["doorway_answer_key"] == doorway_key


def test_web_access_enabler_tells_the_record_the_key_the_machines_doorway_reported_as_it_took_the_open(
    tmp_path: Path,
) -> None:
    """A machine's doorway reports its key in its answer to the open, and the record is made to name it then."""
    cli = SucceedingCreateShareCli(connector_url=FAKE_CONNECTOR_URL)
    store, cli = _store_with_associated_workspace(tmp_path, cli=cli, is_cloud_row=True, is_master_password_set=True)
    latchkey_directory = tmp_path / "latchkey"
    latchkey_directory.mkdir()
    resolver = FixedHostBackendResolver(
        url_by_agent_and_service={}, fixed_host_id=HostId(_HOST_ID), known_agent_ids=(_AGENT_ID,)
    )
    operator = build_recording_machine_operator(
        FakeAccountsLatchkey(latchkey_directory=latchkey_directory, latchkey_binary="/nonexistent"),
        backend_resolver=resolver,
    )
    machine_key = generate_test_ssh_public_key_line()
    operator.machine_answer_key = machine_key
    operator.record_machine_answer_key = store.set_reported_doorway_answer_key_in_record
    enabler = WebAccessEnabler(
        cli=cli,
        session_store=store,
        is_cloud_row=True,
        backend_resolver=resolver,
        client_env_config=_client_env_config(),
        active_share_cache=ActiveShareCache(),
        share_state_reader=ShareStateReader(),
        machine_operator=operator,
    )

    enabler(_AGENT_ID, HostId(_HOST_ID))

    assert operator.web_access_calls == [(str(_AGENT_ID), True)]
    assert _secrets_in_record(store, cli)["doorway_answer_key"] == machine_key
    assert operator.is_web_access_asserted(HostId(_HOST_ID))


def test_web_access_enabler_writes_no_key_for_a_workspace_whose_doorways_key_is_not_known(tmp_path: Path) -> None:
    cli = SucceedingCreateShareCli(connector_url=FAKE_CONNECTOR_URL)
    store, cli = _store_with_associated_workspace(
        tmp_path, cli=cli, is_cloud_row=False, provider_kind=f"modal_{'c' * 32}", is_master_password_set=True
    )
    record_store = store.record_store
    assert record_store is not None
    record_store.local_doorway_answer_key_for = lambda _agent_id: None
    revision_before = cli.sync_records_by_email["owner@example.com"][str(_AGENT_ID)]["revision"]
    enabler = WebAccessEnabler(
        cli=cli,
        session_store=store,
        is_cloud_row=False,
        backend_resolver=_empty_resolver(),
        client_env_config=_client_env_config(),
        active_share_cache=ActiveShareCache(),
        share_state_reader=ShareStateReader(),
    )

    enabler(_AGENT_ID, HostId(_HOST_ID))

    record = cli.sync_records_by_email["owner@example.com"][str(_AGENT_ID)]
    assert record["revision"] == revision_before
    assert record["encrypted_secrets"] is None
