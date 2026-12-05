import base64
import json
from pathlib import Path

import pytest
from pydantic import AnyUrl

from imbue.imbue_common.profiling import drain_events
from imbue.minds.desktop_client.conftest import make_fake_imbue_cloud_cli
from imbue.minds.desktop_client.imbue_cloud_cli import AuthRefreshOutcome
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudAuthFailedCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudCli
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudDefaultKeyUnavailableCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudEmailNotVerifiedCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudKeyBundleChangedCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudKeyNotCurrentCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudLeaseActiveCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudMasterPasswordRequiredCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudQuotaExceededCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudRecordFormatTooNewCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudSealedBlobsChangedCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudSealedBlobsRefusedCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudSessionExpiredCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudShareRefusedCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudSyncConflictCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudWebLoginIncompleteCliError
from imbue.minds.desktop_client.imbue_cloud_cli import WEB_LOGIN_LISTEN_SECONDS
from imbue.minds.desktop_client.imbue_cloud_cli import WEB_LOGIN_SUBPROCESS_TIMEOUT_SECONDS
from imbue.minds.desktop_client.imbue_cloud_cli import WebLoginIncompleteReason
from imbue.minds.desktop_client.imbue_cloud_cli import _ACCOUNTS_URL_SUBPROCESS_ENV
from imbue.minds.desktop_client.imbue_cloud_cli import _CONNECTOR_URL_SUBPROCESS_ENV
from imbue.minds.desktop_client.imbue_cloud_cli import _parse_stderr_error_message
from imbue.minds.desktop_client.imbue_cloud_cli import classify_incomplete_web_login
from imbue.minds.desktop_client.imbue_cloud_cli import is_plugin_auth_failure
from imbue.minds.desktop_client.supertokens_routes import _WEB_LOGIN_FLOW_TTL_SECONDS
from imbue.minds.utils.mngr_caller import MngrCallResult
from imbue.minds.utils.testing import RecordingMngrCaller
from imbue.minds.utils.testing import ScriptedMngrCaller
from imbue.mngr_imbue_cloud.connector.client import KEY_OP_TIMEOUT_SECONDS


def test_expect_success_keeps_traceback_out_of_message_but_on_stderr() -> None:
    """A failing ``mngr imbue_cloud`` subprocess must not leak its stderr traceback
    into the exception *message* (routes surface ``str(exc)`` to API callers); the
    full output is preserved on ``.stderr`` for server-side logging/debugging."""
    cli = make_fake_imbue_cloud_cli()
    traceback_stderr = (
        "Traceback (most recent call last):\n"
        '  File "/x/httpx/_transports/default.py", line 101, in map_httpcore_exceptions\n'
        "httpx.ConnectError: [Errno -2] Name or service not known\n"
    )
    result = MngrCallResult(
        returncode=1,
        stdout="",
        stderr=traceback_stderr,
    )
    with pytest.raises(ImbueCloudCliError) as exc_info:
        cli._expect_success(result, "shares list")

    message = str(exc_info.value)
    assert "Traceback" not in message
    assert "httpx.ConnectError" not in message
    assert "shares list" in message
    # The full subprocess output is still available for server-side logging.
    assert "httpx.ConnectError" in exc_info.value.stderr


def test_expect_success_raises_typed_quota_error_with_server_message() -> None:
    """A structured quota refusal surfaces as the typed (terminal) error carrying the server's message."""
    cli = make_fake_imbue_cloud_cli()
    body = json.dumps(
        {
            "error": "Quota exceeded: this account allows 5 buckets and 5 are already in use.",
            "error_class": "ImbueCloudQuotaExceededError",
            "code": "quota_exceeded",
            "limit": 5,
            "current": 5,
        },
        indent=2,
    )
    result = MngrCallResult(returncode=1, stdout="", stderr="some log line\n" + body + "\n")
    with pytest.raises(ImbueCloudQuotaExceededCliError) as exc_info:
        cli._expect_success(result, "bucket create")
    assert "allows 5 buckets" in str(exc_info.value)
    assert "bucket create" in str(exc_info.value)
    # The cap and its use ride the error, so a caller can say them in its own words.
    assert (exc_info.value.limit, exc_info.value.current) == (5.0, 5.0)


def test_expect_success_raises_typed_auth_error_carrying_the_connector_status() -> None:
    """A rejected sign-in keeps the connector's verdict instead of collapsing to the exit-code message.

    ``mngr imbue_cloud auth signin`` exits 1 for a rejection, writing the
    connector's status + message as its JSON error body. The sign-in page shows
    real copy (and its "create one" sign-up path) only when that status
    survives, so it must not fall through to the generic branch.
    """
    cli = make_fake_imbue_cloud_cli()
    body = json.dumps(
        {
            "error": "Incorrect email or password",
            "error_class": "AuthFailed",
            "status": "WRONG_CREDENTIALS",
        },
        indent=2,
    )
    result = MngrCallResult(returncode=1, stdout="", stderr="a log line first\n" + body + "\n")

    with pytest.raises(ImbueCloudAuthFailedCliError) as exc_info:
        cli._expect_success(result, "auth signin")

    assert exc_info.value.auth_status == "WRONG_CREDENTIALS"
    assert exc_info.value.auth_message == "Incorrect email or password"


def test_expect_success_auth_body_without_a_status_stays_a_plain_error() -> None:
    """The plugin's own malformed-response guard emits no status; it is not a connector verdict."""
    cli = make_fake_imbue_cloud_cli()
    body = json.dumps({"error": "Auth response missing required fields", "error_class": "AuthFailed"}, indent=2)
    result = MngrCallResult(returncode=1, stdout="", stderr=body + "\n")

    with pytest.raises(ImbueCloudAuthFailedCliError) as exc_info:
        cli._expect_success(result, "auth signin")

    assert exc_info.value.auth_status == "ERROR"
    assert exc_info.value.auth_message == "Auth response missing required fields"


def test_expect_success_unstructured_failure_is_not_reported_as_an_auth_verdict() -> None:
    """A crash / unreachable connector must not masquerade as a credential verdict."""
    cli = make_fake_imbue_cloud_cli()
    result = MngrCallResult(returncode=1, stdout="", stderr="httpx.ConnectError: Name or service not known\n")

    with pytest.raises(ImbueCloudCliError) as exc_info:
        cli._expect_success(result, "auth signin")

    assert not isinstance(exc_info.value, ImbueCloudAuthFailedCliError)


def test_web_login_timeouts_stay_coherent_and_cover_a_slow_browser_leg() -> None:
    """The three coupled web-login deadlines must stay ordered, with a listen window a slow sign-in fits in.

    The subprocess-kill deadline must exceed the listen window, so the plugin's own
    timeout message surfaces instead of a kill; the flow-status TTL must cover the
    whole subprocess lifetime, so the polling frontend never reports the flow
    expired while a sign-in is still in progress.
    """
    assert WEB_LOGIN_LISTEN_SECONDS >= 30 * 60
    assert WEB_LOGIN_SUBPROCESS_TIMEOUT_SECONDS > WEB_LOGIN_LISTEN_SECONDS
    assert _WEB_LOGIN_FLOW_TTL_SECONDS >= WEB_LOGIN_SUBPROCESS_TIMEOUT_SECONDS


def test_auth_login_asks_the_plugin_to_listen_for_the_whole_window() -> None:
    body = json.dumps({"user_id": "u-1", "email": "a@b.com"})
    caller = RecordingMngrCaller(result=MngrCallResult(returncode=0, stdout=body))
    cli = ImbueCloudCli(mngr_caller=caller, connector_url=AnyUrl("https://connector.example/"))

    cli.auth_login()

    argv = caller.calls[0]
    assert argv[argv.index("--listen-timeout") + 1] == str(WEB_LOGIN_LISTEN_SECONDS)
    assert caller.recorded_calls[0].timeout == WEB_LOGIN_SUBPROCESS_TIMEOUT_SECONDS


@pytest.mark.parametrize(
    ("plugin_output_extra", "expected_count"),
    [
        ({"active_workspace_count": 0}, 0),
        ({"active_workspace_count": 3}, 3),
        ({"active_workspace_count": None}, None),
        # A plugin older than the field says nothing.
        ({}, None),
        # The count only routes the sign-in, so a value that is not one reads as not given.
        ({"active_workspace_count": -1}, None),
        ({"active_workspace_count": "3"}, None),
        ({"active_workspace_count": 2.0}, None),
        ({"active_workspace_count": True}, None),
    ],
)
def test_auth_login_carries_the_accounts_active_workspace_count(
    plugin_output_extra: dict[str, object], expected_count: int | None
) -> None:
    body = json.dumps({"user_id": "u-1", "email": "a@b.com", **plugin_output_extra})
    caller = RecordingMngrCaller(result=MngrCallResult(returncode=0, stdout=body))
    cli = ImbueCloudCli(mngr_caller=caller, connector_url=AnyUrl("https://connector.example/"))

    session = cli.auth_login()

    assert session.active_workspace_count == expected_count
    assert (session.user_id, session.email) == ("u-1", "a@b.com")


@pytest.mark.parametrize("email", ["a@b.com", None], ids=["address-known", "address-unknown"])
def test_auth_login_that_ends_on_an_unverified_email_raises_the_typed_error_with_the_address(
    email: str | None,
) -> None:
    """The plugin saves no session for an unverified account and fails with the refusal the connector's own has."""
    body = json.dumps(
        {
            "error": "Verify your email to finish signing in",
            "error_class": "ImbueCloudEmailNotVerifiedError",
            "code": "email_not_verified",
            "email": email,
        },
        indent=2,
    )
    caller = RecordingMngrCaller(result=MngrCallResult(returncode=1, stderr="a log line first\n" + body + "\n"))
    cli = ImbueCloudCli(mngr_caller=caller, connector_url=AnyUrl("https://connector.example/"))

    with pytest.raises(ImbueCloudEmailNotVerifiedCliError) as exc_info:
        cli.auth_login()

    assert exc_info.value.email == email
    assert str(exc_info.value) == "auth login: Verify your email to finish signing in"


def test_parse_stderr_error_message_survives_surrounding_log_lines() -> None:
    body = json.dumps({"error": "the message", "error_class": "SomeError"}, indent=2)
    stderr = "2026-07-12 10:00:00 | WARNING | noisy {braced} log line\n" + body + "\ntrailing\n"
    assert _parse_stderr_error_message(stderr) == "the message"
    assert _parse_stderr_error_message("no json here\n") is None


def test_sync_record_delete_raises_the_typed_lease_active_error_on_the_connectors_refusal() -> None:
    """The connector's tombstone-first 409 (``code: lease_active``) surfaces as its own error type."""
    body = json.dumps(
        {
            "error": (
                'Connector error 409: {"detail":{"code":"lease_active","message":"workspace record agent-1 '
                'still holds a cloud lease; destroy the workspace instead of removing its record"}}'
            ),
            "error_class": "ImbueCloudConnectorError",
        },
        indent=2,
    )
    caller = RecordingMngrCaller(result=MngrCallResult(returncode=1, stdout="", stderr="a log line\n" + body + "\n"))
    cli = ImbueCloudCli(mngr_caller=caller, connector_url=AnyUrl("https://connector.example/"))

    with pytest.raises(ImbueCloudLeaseActiveCliError) as exc_info:
        cli.sync_record_delete("owner@example.com", "agent-1")

    assert "destroy it instead" in str(exc_info.value)
    assert "lease_active" in exc_info.value.stderr


def test_run_routes_through_mngr_caller_with_home_cwd_and_connector_env() -> None:
    """``ImbueCloudCli`` hands each subcommand to its ``MngrCaller`` prefixed with
    ``imbue_cloud``, runs it from ``$HOME``, and layers the connector URL onto the
    env so the plugin reaches the right backend."""
    caller = RecordingMngrCaller(result=MngrCallResult(returncode=0, stdout=json.dumps({"state": "none"})))
    cli = ImbueCloudCli(mngr_caller=caller, connector_url=AnyUrl("https://connector.example/"))

    cli.get_share_status(account="owner@example.com", host_id="host-abc")

    assert len(caller.recorded_calls) == 1
    recorded = caller.recorded_calls[0]
    assert recorded.argv == ("imbue_cloud", "shares", "status", "host-abc", "--account", "owner@example.com")
    assert recorded.cwd == Path.home()
    # The trailing slash is stripped so the plugin builds clean URLs.
    assert recorded.env_overrides == {_CONNECTOR_URL_SUBPROCESS_ENV: "https://connector.example"}


def test_run_passes_the_accounts_origin_env_when_configured() -> None:
    """The accounts origin rides into the subprocess env so ``auth login`` opens
    the hosted page on the origin where Google OAuth and session cookies work
    (a flow started on the connector host strands the nonce cookie and fails)."""
    caller = RecordingMngrCaller(result=MngrCallResult(returncode=0, stdout=json.dumps({"state": "none"})))
    cli = ImbueCloudCli(
        mngr_caller=caller,
        connector_url=AnyUrl("https://connector.example/"),
        accounts_base_url=AnyUrl("https://accounts.example.com/"),
    )

    cli.get_share_status(account="owner@example.com", host_id="host-abc")

    recorded = caller.recorded_calls[0]
    assert recorded.env_overrides == {
        _CONNECTOR_URL_SUBPROCESS_ENV: "https://connector.example",
        _ACCOUNTS_URL_SUBPROCESS_ENV: "https://accounts.example.com",
    }


def test_get_share_status_parses_the_per_relay_login_stamps() -> None:
    # `shares status` output carries per-relay login stamps (an ops signal);
    # ShareCliInfo forbids unknown keys, so it must model the field explicitly.
    body = {
        "host_id": "host-abc",
        "workspace_domain": "host-abc.owner1234.us1.shares.example",
        "region": "us1",
        "state": "active",
        "relay_endpoints": [{"relay_id": "relay-" + "1" * 16, "endpoint": "relay-us1.shares.example:7000"}],
        "relays": [{"relay_id": "relay-" + "1" * 16, "last_login_at": "2026-07-29 01:02:03+00:00"}],
        "last_tunnel_login_at": "2026-07-29 01:02:03+00:00",
        "cert_not_after": None,
    }
    caller = RecordingMngrCaller(result=MngrCallResult(returncode=0, stdout=json.dumps(body)))
    cli = ImbueCloudCli(mngr_caller=caller, connector_url=AnyUrl("https://connector.example/"))

    info = cli.get_share_status(account="owner@example.com", host_id="host-abc")

    assert info is not None
    assert [(entry.relay_id, entry.last_login_at) for entry in info.relays] == [
        ("relay-" + "1" * 16, "2026-07-29 01:02:03+00:00")
    ]


_KNOWN_SHARE_BODY: dict[str, object] = {
    "host_id": "host-abc",
    "workspace_domain": "host-abc.owner1234.us1.shares.example",
    "region": "us1",
    "state": "active",
}


def test_a_share_status_read_remembers_the_domain_the_connector_named() -> None:
    cli, _caller = _cli_with_result(MngrCallResult(returncode=0, stdout=json.dumps(_KNOWN_SHARE_BODY)))
    assert cli.known_share_domains.lookup("host-abc") is None

    cli.get_share_status(account="owner@example.com", host_id="host-abc")

    remembered = cli.known_share_domains.lookup("host-abc")
    assert remembered is not None
    assert remembered.value == "host-abc.owner1234.us1.shares.example"


@pytest.mark.parametrize("body", [{"state": "none"}, {**_KNOWN_SHARE_BODY, "state": "revoked"}])
def test_a_share_status_read_remembers_that_there_is_no_active_share(body: dict[str, object]) -> None:
    cli, _caller = _cli_with_result(MngrCallResult(returncode=0, stdout=json.dumps(body)))

    cli.get_share_status(account="owner@example.com", host_id="host-abc")

    remembered = cli.known_share_domains.lookup("host-abc")
    assert remembered is not None
    assert remembered.value is None


def test_creating_a_share_remembers_its_domain_and_deleting_it_forgets_the_domain() -> None:
    cli, caller = _cli_with_result(
        MngrCallResult(returncode=0, stdout=json.dumps({**_KNOWN_SHARE_BODY, "relay_token": "token-1"}))
    )

    cli.create_share(account="owner@example.com", host_id="host-abc")
    created = cli.known_share_domains.lookup("host-abc")
    caller.result = MngrCallResult(returncode=0, stdout=json.dumps({"deleted": True}))
    cli.delete_share(account="owner@example.com", host_id="host-abc")
    deleted = cli.known_share_domains.lookup("host-abc")

    assert created is not None and created.value == "host-abc.owner1234.us1.shares.example"
    assert deleted is not None and deleted.value is None


def test_a_grants_push_remembers_the_share_it_answered_with_and_nothing_when_it_answered_none() -> None:
    cli, caller = _cli_with_result(
        MngrCallResult(returncode=0, stdout=json.dumps({"appended": 0, "share": _KNOWN_SHARE_BODY}))
    )

    cli.push_share_grants(account="owner@example.com", host_id="host-abc", document={})
    caller.result = MngrCallResult(returncode=0, stdout=json.dumps({"appended": 0}))
    cli.push_share_grants(account="owner@example.com", host_id="host-other", document={})

    remembered = cli.known_share_domains.lookup("host-abc")
    assert remembered is not None and remembered.value == "host-abc.owner1234.us1.shares.example"
    # A connector that answers no share with the push has said nothing about it.
    assert cli.known_share_domains.lookup("host-other") is None


def test_create_share_malformed_output_error_omits_the_relay_token() -> None:
    """A malformed shares-create payload (a body with a relay token but no
    workspace_domain) must not leak the relay token into the exception
    message -- it reaches the sharing UI's error body and the logs."""
    body = {"host_id": "host-abc", "relay_token": "SECRET-RELAY-TOKEN"}
    caller = RecordingMngrCaller(result=MngrCallResult(returncode=0, stdout=json.dumps(body)))
    cli = ImbueCloudCli(mngr_caller=caller, connector_url=AnyUrl("https://connector.example/"))

    with pytest.raises(ImbueCloudCliError) as exc_info:
        cli.create_share(account="owner@example.com", host_id="host-abc")

    message = str(exc_info.value)
    assert "SECRET-RELAY-TOKEN" not in message
    # The shape (keys) stays in the message so the failure is still debuggable.
    assert "relay_token" in message
    assert "host_id" in message


def test_list_share_relays_parses_the_relay_map() -> None:
    body = {
        "relays": {"us1": ["relay-us1.example:7000", "relay-us1b.example:7000"], "us2": ["relay-us2.example:7000"]}
    }
    caller = RecordingMngrCaller(result=MngrCallResult(returncode=0, stdout=json.dumps(body)))
    cli = ImbueCloudCli(mngr_caller=caller, connector_url=AnyUrl("https://connector.example/"))

    relays = cli.list_share_relays(account="owner@example.com")

    assert relays == {"us1": ("relay-us1.example:7000", "relay-us1b.example:7000"), "us2": ("relay-us2.example:7000",)}
    assert caller.recorded_calls[0].argv == ("imbue_cloud", "shares", "relays", "--account", "owner@example.com")


@pytest.mark.parametrize(
    "malformed_body",
    [
        {"unexpected": True},
        # The old region -> single-endpoint shape: a non-list per-region value.
        {"relays": {"us1": "relay-us1.example:7000"}},
    ],
)
def test_list_share_relays_raises_on_malformed_output(malformed_body: dict[str, object]) -> None:
    """A body without a relays map (or without an endpoint list per region) is a broken plugin contract."""
    caller = RecordingMngrCaller(result=MngrCallResult(returncode=0, stdout=json.dumps(malformed_body)))
    cli = ImbueCloudCli(mngr_caller=caller, connector_url=AnyUrl("https://connector.example/"))

    with pytest.raises(ImbueCloudCliError, match="Malformed shares relays output"):
        cli.list_share_relays(account="owner@example.com")


def test_expect_success_raises_typed_email_not_verified_error_with_the_email() -> None:
    """A structured verification refusal surfaces typed, carrying the address the link goes to."""
    cli = make_fake_imbue_cloud_cli()
    body = json.dumps(
        {
            "error": "This action requires a verified email address (alice@example.com).",
            "error_class": "ImbueCloudEmailNotVerifiedError",
            "code": "email_not_verified",
            "email": "alice@example.com",
        },
        indent=2,
    )
    result = MngrCallResult(returncode=1, stdout="", stderr="a log line first\n" + body + "\n")

    with pytest.raises(ImbueCloudEmailNotVerifiedCliError) as exc_info:
        cli._expect_success(result, "account set-plan")

    assert exc_info.value.email == "alice@example.com"
    assert "verified email" in str(exc_info.value)


def test_show_machine_parses_the_sizes_payload_and_records_the_argv() -> None:
    payload = {
        "host_db_id": "row-1",
        "host_id": "host-" + "a" * 32,
        "host_name": "sunny",
        "status": "stopped",
        "memory_units": 8,
        "target_memory_units": 16,
        "disk_gb": 28,
        "target_disk_gb": None,
        "is_restart_needed_to_apply": True,
    }
    caller = RecordingMngrCaller(result=MngrCallResult(returncode=0, stdout=json.dumps(payload)))
    cli = ImbueCloudCli(connector_url=AnyUrl("https://connector.example"), mngr_caller=caller)

    machine = cli.show_machine("owner@example.com", "host-" + "a" * 32)

    assert machine is not None
    assert machine.memory_units == 8
    assert machine.target_memory_units == 16
    assert machine.disk_gb == 28
    assert machine.is_restart_needed_to_apply is True
    assert caller.calls[0][:3] == ["imbue_cloud", "machines", "show"]


def test_list_machines_parses_the_account_listing_with_its_stop_kinds() -> None:
    payload = [
        {"host_db_id": "row-1", "host_id": "host-" + "a" * 32, "host_name": "sunny", "status": "stopped"},
        {
            "host_db_id": "row-2",
            "host_id": "host-" + "b" * 32,
            "host_name": "held",
            "status": "stopped",
            "stop_kind": "maintenance",
        },
    ]
    caller = RecordingMngrCaller(result=MngrCallResult(returncode=0, stdout=json.dumps(payload)))
    cli = ImbueCloudCli(connector_url=AnyUrl("https://connector.example"), mngr_caller=caller)

    machines = cli.list_machines("owner@example.com")

    assert [(machine.host_id, machine.stop_kind) for machine in machines] == [
        ("host-" + "a" * 32, None),
        ("host-" + "b" * 32, "maintenance"),
    ]
    assert caller.calls[0][:4] == ["imbue_cloud", "machines", "show", "--account"]


@pytest.mark.parametrize(
    ("payload", "expected_detail"),
    [
        ({"machines": []}, "listing: Input should be a valid list"),
        (
            [
                {"host_db_id": "row-1", "host_id": "host-" + "a" * 32, "host_name": "sunny", "status": "stopped"},
                "held",
            ],
            "1: Input should be a valid dictionary",
        ),
        ([{"host_db_id": "row-1", "host_id": "host-" + "a" * 32, "status": "stopped"}], "0.host_name: Field required"),
    ],
)
def test_list_machines_raises_rather_than_reading_an_unexpected_shape_as_an_empty_account(
    payload: object, expected_detail: str
) -> None:
    # The stop-kind tracker keeps a hold it could not re-read only when the
    # listing raises; an empty (or shortened) list would clear it.
    caller = RecordingMngrCaller(result=MngrCallResult(returncode=0, stdout=json.dumps(payload)))
    cli = ImbueCloudCli(connector_url=AnyUrl("https://connector.example"), mngr_caller=caller)

    with pytest.raises(ImbueCloudCliError, match=expected_detail):
        cli.list_machines("owner@example.com")


def test_show_machine_returns_none_when_the_invocation_fails() -> None:
    caller = RecordingMngrCaller(result=MngrCallResult(returncode=1, stdout="", stderr="NotFound"))
    cli = ImbueCloudCli(connector_url=AnyUrl("https://connector.example"), mngr_caller=caller)

    assert cli.show_machine("owner@example.com", "host-" + "b" * 32) is None


def test_sync_records_pull_reads_the_records_and_shared_agent_ids_object() -> None:
    agent_id = "agent-" + "a" * 32
    payload = {"records": [{"agent_id": agent_id, "revision": 1}, "not-a-record"], "shared_agent_ids": [agent_id, 7]}
    caller = RecordingMngrCaller(result=MngrCallResult(returncode=0, stdout=json.dumps(payload)))
    cli = ImbueCloudCli(connector_url=AnyUrl("https://connector.example"), mngr_caller=caller)

    pulled = cli.sync_records_pull("owner@example.com")

    assert pulled.records == ({"agent_id": agent_id, "revision": 1},)
    assert pulled.shared_agent_ids == (agent_id,)
    assert caller.calls[0][:4] == ["imbue_cloud", "sync", "records", "pull"]


def test_sync_records_pull_reads_a_listing_without_the_shared_marker_as_nothing_shared() -> None:
    """The records object of a CLI too old to report shared_agent_ids still parses."""
    caller = RecordingMngrCaller(
        result=MngrCallResult(returncode=0, stdout=json.dumps({"records": [{"agent_id": "x"}]}))
    )
    cli = ImbueCloudCli(connector_url=AnyUrl("https://connector.example"), mngr_caller=caller)

    pulled = cli.sync_records_pull("owner@example.com")

    assert pulled.records == ({"agent_id": "x"},)
    assert pulled.shared_agent_ids == ()


def test_sync_records_pull_raises_on_an_unexpected_shape() -> None:
    caller = RecordingMngrCaller(result=MngrCallResult(returncode=0, stdout=json.dumps([{"agent_id": "x"}])))
    cli = ImbueCloudCli(connector_url=AnyUrl("https://connector.example"), mngr_caller=caller)

    with pytest.raises(ImbueCloudCliError, match="sync records pull"):
        cli.sync_records_pull("owner@example.com")


@pytest.mark.parametrize(
    "stdout",
    [
        json.dumps([{"doc_id": "x"}]),
        json.dumps({"documents": "x"}),
        json.dumps({"documents": [{"doc_id": "x"}, "not-a-document"]}),
    ],
)
def test_sync_documents_pull_raises_on_an_unexpected_shape(stdout: str) -> None:
    """A malformed listing (or entry) must not read as a smaller server set, which would wipe local rows."""
    caller = RecordingMngrCaller(result=MngrCallResult(returncode=0, stdout=stdout))
    cli = ImbueCloudCli(connector_url=AnyUrl("https://connector.example"), mngr_caller=caller)

    with pytest.raises(ImbueCloudCliError, match="sync documents pull"):
        cli.sync_documents_pull("owner@example.com", "connection")


def _plugin_failure(error_class: str) -> MngrCallResult:
    body = json.dumps({"error": f"plugin said {error_class}", "error_class": error_class}, indent=2)
    return MngrCallResult(returncode=1, stdout="", stderr="Open this URL in your browser\n" + body + "\n")


@pytest.mark.parametrize(
    ("result", "expected_reason"),
    [
        (_plugin_failure("LoginTimeout"), WebLoginIncompleteReason.TIMED_OUT),
        (
            MngrCallResult(returncode=-1, is_timed_out=True, stderr="timed out after 630s"),
            WebLoginIncompleteReason.TIMED_OUT,
        ),
        (_plugin_failure("LoginStateMismatch"), WebLoginIncompleteReason.CALLBACK_REJECTED),
        (_plugin_failure("LoginCallbackMissingCode"), WebLoginIncompleteReason.CALLBACK_REJECTED),
        (_plugin_failure("ImbueCloudDeviceCodeRefusedError"), WebLoginIncompleteReason.CODE_REFUSED),
        # An unreachable connector is a real connection problem, not an incomplete sign-in.
        (_plugin_failure("ImbueCloudAuthError"), None),
        (MngrCallResult(returncode=1, stdout="", stderr="Traceback (most recent call last):\n"), None),
        (MngrCallResult(returncode=0, stdout=json.dumps({"email": "a@b.com"}), stderr=""), None),
    ],
)
def test_classify_incomplete_web_login(
    result: MngrCallResult, expected_reason: WebLoginIncompleteReason | None
) -> None:
    assert classify_incomplete_web_login(result) == expected_reason


def test_auth_login_raises_the_typed_incomplete_error_for_a_refused_code() -> None:
    caller = RecordingMngrCaller(result=_plugin_failure("ImbueCloudDeviceCodeRefusedError"))
    cli = ImbueCloudCli(mngr_caller=caller, connector_url=AnyUrl("https://connector.example/"))

    with pytest.raises(ImbueCloudWebLoginIncompleteCliError) as exc_info:
        cli.auth_login()

    assert exc_info.value.reason == WebLoginIncompleteReason.CODE_REFUSED
    assert "plugin said ImbueCloudDeviceCodeRefusedError" in str(exc_info.value)


# The invitation surface (specs/inviting-granted-visitors/spec.md)


def _refusal_result(code: str) -> MngrCallResult:
    body = json.dumps(
        {"error": f"refused: {code}", "error_class": "ImbueCloudShareRefusedError", "code": code}, indent=2
    )
    return MngrCallResult(returncode=1, stdout="", stderr=body)


def test_push_share_grants_hands_the_document_over_a_temp_file_and_reads_what_the_connector_answered(
    tmp_path: Path,
) -> None:
    stdout = json.dumps(
        {
            "host_id": "host-1",
            "appended": 3,
            "share": {
                "host_id": "host-1",
                "workspace_domain": "host-1.owner.us1.shares.example",
                "region": "us1",
                "state": "active",
                "relay_endpoints": [{"relay_id": "relay-1", "endpoint": "relay-us1.example:7000"}],
                "relays": [],
                "cert_not_after": "2026-12-30T00:00:00+00:00",
                "needs_reshare": False,
            },
            "outcomes": [
                {"kind": "email", "value": "bob@example.com", "app": "system_interface", "outcome": "invited"}
            ],
            "identities": [{"user_id": "u-2", "email": "carol@example.com", "display_name": "Carol"}],
        }
    )
    caller = RecordingMngrCaller(result=MngrCallResult(returncode=0, stdout=stdout))
    cli = ImbueCloudCli(connector_url=AnyUrl("https://connector.example"), mngr_caller=caller)
    document = {"workspace": {"users": [], "emails": ["bob@example.com"], "email_domains": []}, "services": {}}

    result = cli.push_share_grants(account="owner@example.com", host_id="host-1", document=document)

    assert result.appended == 3
    assert result.share is not None
    assert result.share.workspace_domain == "host-1.owner.us1.shares.example"
    assert result.share.state == "active"
    assert result.share.cert_not_after == "2026-12-30T00:00:00+00:00"
    assert result.outcomes is not None
    assert [(entry.value, entry.outcome) for entry in result.outcomes] == [("bob@example.com", "invited")]
    assert result.identities is not None
    assert [(record.user_id, record.email, record.display_name) for record in result.identities] == [
        ("u-2", "carol@example.com", "Carol")
    ]
    (argv,) = caller.calls
    assert argv[:4] == ["imbue_cloud", "shares", "push-grants", "host-1"]
    document_path = Path(argv[argv.index("--document-file") + 1])
    assert not document_path.exists()


def test_push_share_grants_leaves_what_an_older_connector_did_not_say_unset() -> None:
    # A connector that answers only the count says nothing about the share, the
    # outcomes, or the identities, and None (not an empty answer) is how the
    # flow learns to read them the old way.
    caller = RecordingMngrCaller(
        result=MngrCallResult(
            returncode=0,
            stdout=json.dumps(
                {"host_id": "host-1", "appended": 0, "share": None, "outcomes": None, "identities": None}
            ),
        )
    )
    cli = ImbueCloudCli(connector_url=AnyUrl("https://connector.example"), mngr_caller=caller)

    result = cli.push_share_grants(account="owner@example.com", host_id="host-1", document={})

    assert result.appended == 0
    assert result.share is None
    assert result.outcomes is None
    assert result.identities is None


def test_push_share_grants_relays_the_refused_entries_of_a_grants_refused_body() -> None:
    refused_entry = {"scope": "system_interface", "kind": "domain", "value": "gmail.com", "message": "public provider"}
    body = json.dumps(
        {
            "error": "refused: grants_refused",
            "error_class": "ImbueCloudShareRefusedError",
            "code": "grants_refused",
            "refusals": [refused_entry, "not an entry"],
        }
    )
    caller = RecordingMngrCaller(result=MngrCallResult(returncode=1, stdout="", stderr=body))
    cli = ImbueCloudCli(connector_url=AnyUrl("https://connector.example"), mngr_caller=caller)

    with pytest.raises(ImbueCloudShareRefusedCliError) as exc_info:
        cli.push_share_grants(account="owner@example.com", host_id="host-1", document={})

    assert exc_info.value.code == "grants_refused"
    assert exc_info.value.refusals == (refused_entry,)


def test_push_share_grants_and_invite_raise_the_typed_refusal_with_its_code() -> None:
    caller = RecordingMngrCaller(result=_refusal_result("grants_out_of_date"))
    cli = ImbueCloudCli(connector_url=AnyUrl("https://connector.example"), mngr_caller=caller)

    with pytest.raises(ImbueCloudShareRefusedCliError) as invite_exc:
        cli.invite_grantee(
            account="owner@example.com",
            host_id="host-1",
            user_id=None,
            email="bob@example.com",
            app="notes",
            link="https://notes-x.host-1.owner.us1.shares.example/",
            workspace_name="alpha",
            app_display_name="Notes",
        )
    with pytest.raises(ImbueCloudShareRefusedCliError) as push_exc:
        cli.push_share_grants(account="owner@example.com", host_id="host-1", document={})

    assert invite_exc.value.code == "grants_out_of_date"
    assert push_exc.value.code == "grants_out_of_date"
    assert push_exc.value.refusals == ()
    invite_argv = caller.calls[0]
    assert invite_argv[:4] == ["imbue_cloud", "shares", "invite", "host-1"]
    assert (
        "--email" in invite_argv
        and "--app" in invite_argv
        and "--link" in invite_argv
        and "--workspace-name" in invite_argv
        and invite_argv[invite_argv.index("--app-display-name") + 1] == "Notes"
    )
    assert "--user-id" not in invite_argv


def test_invite_parses_the_outcome_and_outcomes_parse_each_entry() -> None:
    caller = ScriptedMngrCaller(
        results=(
            MngrCallResult(
                returncode=0, stdout=json.dumps({"outcome": "invited", "invited_at": "2026-09-30T12:00:00+00:00"})
            ),
            MngrCallResult(
                returncode=0,
                stdout=json.dumps(
                    [
                        {"kind": "email", "value": "bob@example.com", "app": "system_interface", "outcome": "invited"},
                        {"kind": "user", "value": "u-2", "app": "notes", "outcome": None, "joined_at": None},
                    ]
                ),
            ),
        )
    )
    cli = ImbueCloudCli(connector_url=AnyUrl("https://connector.example"), mngr_caller=caller)

    result = cli.invite_grantee(
        account="owner@example.com",
        host_id="host-1",
        user_id="u-2",
        email=None,
        app=None,
        link=None,
        workspace_name=None,
        app_display_name=None,
    )
    outcomes = cli.list_invitation_outcomes(account="owner@example.com", host_id="host-1")

    assert result.outcome == "invited"
    assert result.invited_at == "2026-09-30T12:00:00+00:00"
    assert [entry.outcome for entry in outcomes] == ["invited", None]
    assert caller.calls[1][:4] == ["imbue_cloud", "shares", "invitation-outcomes", "host-1"]


def test_send_mobile_access_link_names_the_app_only_when_asked_for_one() -> None:
    app_link = "https://notes-x.host-1.owner.us1.shares.example/"
    caller = RecordingMngrCaller(
        result=MngrCallResult(
            returncode=0,
            stdout=json.dumps(
                {"outcome": "sent", "recipient_email": "owner@example.com", "sent_at": "2026-09-30T12:00:00+00:00"}
            ),
        )
    )
    cli = ImbueCloudCli(connector_url=AnyUrl("https://connector.example"), mngr_caller=caller)

    for_app = cli.send_mobile_access_link(
        account="owner@example.com", host_id="host-1", link=app_link, workspace_name="alpha", app_name="Notes"
    )
    cli.send_mobile_access_link(
        account="owner@example.com", host_id="host-1", link=None, workspace_name=None, app_name=None
    )

    assert for_app.outcome == "sent"
    assert for_app.recipient_email == "owner@example.com"
    command = ["imbue_cloud", "shares", "mobile-access-link", "host-1", "--account", "owner@example.com"]
    assert caller.calls == [
        [*command, "--link", app_link, "--workspace-name", "alpha", "--app-name", "Notes"],
        command,
    ]


def _cli_with_result(result: MngrCallResult) -> tuple[ImbueCloudCli, RecordingMngrCaller]:
    caller = RecordingMngrCaller(result=result)
    return ImbueCloudCli(mngr_caller=caller, connector_url=AnyUrl("https://connector.example/")), caller


def test_a_repository_create_answered_with_no_credentials_is_a_cli_error_that_quotes_none_of_the_answer() -> None:
    answer = {"workspace_id": "agent-1", "repository_url": "rest:https://store.example/a/", "rest_password": "t0ken"}
    cli, _caller = _cli_with_result(MngrCallResult(returncode=0, stdout=json.dumps(answer)))

    with pytest.raises(ImbueCloudCliError) as raised:
        cli.create_backup_repository(account="alice@example.com", workspace_id="agent-1")

    assert not isinstance(raised.value, ImbueCloudQuotaExceededCliError)
    assert "rest_username" in str(raised.value)
    assert "t0ken" not in str(raised.value)
    assert raised.value.__cause__ is None


def test_auth_refresh_outcome_reports_a_refreshed_session() -> None:
    cli, _caller = _cli_with_result(MngrCallResult(returncode=0, stdout=json.dumps({"refreshed": True})))
    assert cli.auth_refresh_outcome("alice@example.com") is AuthRefreshOutcome.REFRESHED


def test_auth_refresh_outcome_reports_a_dead_session_only_on_the_plugins_session_expired_error_class() -> None:
    """Only the plugin's session-expired error proves the session dead; every other failure is transient."""
    dead_body = json.dumps(
        {
            "error": "Refresh rejected by connector: UNAUTHORISED",
            "error_class": "ImbueCloudSessionExpiredError",
            "code": "session_expired",
            "account": "alice@example.com",
        }
    )
    dead_cli, _ = _cli_with_result(MngrCallResult(returncode=1, stdout="", stderr=f"some log line\n{dead_body}\n"))
    assert dead_cli.auth_refresh_outcome("alice@example.com") is AuthRefreshOutcome.SESSION_DEAD

    malformed_body = json.dumps(
        {"error": "Refresh response missing access_token", "error_class": "ImbueCloudAuthError"}
    )
    malformed_cli, _ = _cli_with_result(MngrCallResult(returncode=1, stdout="", stderr=malformed_body))
    assert malformed_cli.auth_refresh_outcome("alice@example.com") is AuthRefreshOutcome.TRANSIENT_FAILURE

    unreachable_body = json.dumps(
        {
            "error": "could not reach the imbue_cloud connector at https://c/auth/session/refresh after 1 attempt(s)",
            "error_class": "ImbueCloudUnreachableError",
        }
    )
    unreachable_cli, _ = _cli_with_result(MngrCallResult(returncode=1, stdout="", stderr=unreachable_body))
    assert unreachable_cli.auth_refresh_outcome("alice@example.com") is AuthRefreshOutcome.TRANSIENT_FAILURE

    server_error_body = json.dumps(
        {"error": "Connector error 502: bad gateway", "error_class": "ImbueCloudConnectorError"}
    )
    server_error_cli, _ = _cli_with_result(MngrCallResult(returncode=1, stdout="", stderr=server_error_body))
    assert server_error_cli.auth_refresh_outcome("alice@example.com") is AuthRefreshOutcome.TRANSIENT_FAILURE

    crashed_cli, _ = _cli_with_result(
        MngrCallResult(returncode=1, stdout="", stderr="Traceback (most recent call last)")
    )
    assert crashed_cli.auth_refresh_outcome("alice@example.com") is AuthRefreshOutcome.TRANSIENT_FAILURE


def test_auth_refresh_identity_reads_the_identity_and_whether_it_changed() -> None:
    answer = {
        "user_id": "user-1",
        "email": "alice@example.com",
        "display_name": "Alice Liddell",
        "profile_picture_url": "https://connector.example/users/user-1/profile-picture/abc",
        "is_changed": True,
    }
    cli, caller = _cli_with_result(MngrCallResult(returncode=0, stdout=json.dumps(answer)))

    refreshed = cli.auth_refresh_identity("alice@example.com")

    assert refreshed.model_dump() == answer
    assert caller.calls == [["imbue_cloud", "auth", "refresh-identity", "--account", "alice@example.com"]]


def test_auth_refresh_identity_reads_an_account_with_neither_a_name_nor_a_picture() -> None:
    answer = {
        "user_id": "user-1",
        "email": "alice@example.com",
        "display_name": None,
        "profile_picture_url": None,
        "is_changed": False,
    }
    cli, _caller = _cli_with_result(MngrCallResult(returncode=0, stdout=json.dumps(answer)))

    refreshed = cli.auth_refresh_identity("alice@example.com")

    assert (refreshed.display_name, refreshed.profile_picture_url, refreshed.is_changed) == (None, None, False)


def test_auth_refresh_identity_fails_with_the_plugins_sentence() -> None:
    body = json.dumps(
        {
            "error": "could not reach the imbue_cloud connector at https://c/users/user-1 after 1 attempt(s)",
            "error_class": "ImbueCloudUnreachableError",
        }
    )
    cli, _caller = _cli_with_result(MngrCallResult(returncode=1, stdout="", stderr=f"some log line\n{body}\n"))

    with pytest.raises(ImbueCloudCliError) as raised:
        cli.auth_refresh_identity("alice@example.com")

    assert str(raised.value) == (
        "auth refresh-identity failed: could not reach the imbue_cloud connector at "
        "https://c/users/user-1 after 1 attempt(s)"
    )


def test_auth_refresh_identity_refuses_an_answer_that_does_not_say_whether_anything_changed() -> None:
    cli, _caller = _cli_with_result(
        MngrCallResult(returncode=0, stdout=json.dumps({"user_id": "user-1", "email": "alice@example.com"}))
    )

    with pytest.raises(ImbueCloudCliError, match="Malformed auth refresh-identity output: is_changed"):
        cli.auth_refresh_identity("alice@example.com")


def test_sync_documents_pull_passes_the_kind_and_returns_the_documents() -> None:
    documents = [{"kind": "connection", "doc_id": "conn-1", "metadata": {}, "state": "active", "revision": 1}]
    cli, caller = _cli_with_result(MngrCallResult(returncode=0, stdout=json.dumps({"documents": documents})))

    assert cli.sync_documents_pull("alice@example.com", "connection") == documents
    assert caller.recorded_calls[0].argv == (
        "imbue_cloud",
        "sync",
        "documents",
        "pull",
        "--kind",
        "connection",
        "--account",
        "alice@example.com",
    )


def test_sync_document_push_raises_the_typed_conflict_with_the_stored_row() -> None:
    stored = {"kind": "connection", "doc_id": "conn-1", "revision": 3, "state": "active", "metadata": {}}
    body = json.dumps({"error": "revision conflict", "error_class": "ImbueCloudSyncConflictError", "stored": stored})
    cli, caller = _cli_with_result(MngrCallResult(returncode=1, stdout="", stderr=f"log\n{body}\n"))

    with pytest.raises(ImbueCloudSyncConflictCliError) as exc_info:
        cli.sync_document_push("alice@example.com", {"kind": "connection", "doc_id": "conn-1", "revision": 1})

    assert exc_info.value.stored_record == stored
    argv = caller.recorded_calls[0].argv
    assert argv[:5] == ("imbue_cloud", "sync", "documents", "push", "--account")
    assert "--input-file" in argv


def test_resize_machine_passes_the_targets_and_parses_the_recorded_sizes() -> None:
    payload = {
        "host_db_id": "row-1",
        "host_id": "host-" + "a" * 32,
        "host_name": "sunny",
        "status": "running",
        "memory_units": 8,
        "target_memory_units": 16,
        "disk_gb": 28,
        "target_disk_gb": 56,
        "is_restart_needed_to_apply": True,
        "note": "The new size applies at the machine's next restart (stop it and start it again).",
    }
    caller = RecordingMngrCaller(result=MngrCallResult(returncode=0, stdout=json.dumps(payload)))
    cli = ImbueCloudCli(connector_url=AnyUrl("https://connector.example"), mngr_caller=caller)

    recorded = cli.resize_machine("owner@example.com", "host-" + "a" * 32, target_memory_units=16, target_disk_gb=56)

    assert recorded.target_memory_units == 16
    assert recorded.target_disk_gb == 56
    assert recorded.is_restart_needed_to_apply is True
    assert caller.calls[0] == [
        "imbue_cloud",
        "machines",
        "resize",
        "host-" + "a" * 32,
        "--units",
        "16",
        "--disk-gb",
        "56",
        "--account",
        "owner@example.com",
    ]


def test_resize_machine_sends_only_the_dimension_asked_for() -> None:
    payload = {"host_db_id": "row-1", "host_id": "host-" + "a" * 32, "host_name": "sunny", "status": "stopped"}
    caller = RecordingMngrCaller(result=MngrCallResult(returncode=0, stdout=json.dumps(payload)))
    cli = ImbueCloudCli(connector_url=AnyUrl("https://connector.example"), mngr_caller=caller)

    cli.resize_machine("owner@example.com", "host-" + "a" * 32, target_memory_units=None, target_disk_gb=56)

    assert "--units" not in caller.calls[0]
    assert caller.calls[0][4:6] == ["--disk-gb", "56"]


def test_resize_machine_raises_the_typed_quota_error_on_the_connectors_structured_refusal() -> None:
    stderr = json.dumps(
        {
            "error": "Quota exceeded: active machine units limit is 16 (currently 8)",
            "error_class": "ImbueCloudQuotaExceededError",
            "code": "quota_exceeded",
            "entitlement": "max_active_machine_units",
            "limit": 16,
            "current": 8,
        }
    )
    caller = RecordingMngrCaller(result=MngrCallResult(returncode=1, stdout="", stderr=stderr))
    cli = ImbueCloudCli(connector_url=AnyUrl("https://connector.example"), mngr_caller=caller)

    with pytest.raises(ImbueCloudQuotaExceededCliError) as exc_info:
        cli.resize_machine("owner@example.com", "host-" + "a" * 32, target_memory_units=32, target_disk_gb=None)

    assert "active machine units limit is 16" in str(exc_info.value)


def test_a_session_expired_failure_raises_the_typed_error_naming_the_account() -> None:
    body = json.dumps(
        {
            "error": "Refresh rejected by connector: Session missing in db or has expired",
            "error_class": "ImbueCloudSessionExpiredError",
            "code": "session_expired",
            "account": "alice@example.com",
        },
        indent=2,
    )
    cli, _ = _cli_with_result(MngrCallResult(returncode=1, stdout="", stderr=f"a log line\n{body}\n"))

    with pytest.raises(ImbueCloudSessionExpiredCliError) as exc_info:
        cli.list_hosts("alice@example.com")

    assert exc_info.value.account == "alice@example.com"
    assert "Session missing in db or has expired" in str(exc_info.value)


def test_a_plain_auth_failure_is_not_the_session_expired_error() -> None:
    body = json.dumps({"error": "Unauthenticated (401): no", "error_class": "ImbueCloudAuthError"})
    cli, _ = _cli_with_result(MngrCallResult(returncode=1, stdout="", stderr=body))

    with pytest.raises(ImbueCloudCliError) as exc_info:
        cli.list_hosts("alice@example.com")

    assert not isinstance(exc_info.value, ImbueCloudSessionExpiredCliError)


def test_is_plugin_auth_failure_recognizes_only_the_plain_auth_error_class() -> None:
    plain = ImbueCloudCliError("auth is-verified failed: Unauthenticated (401)")
    plain.stderr = "a log line\n" + json.dumps(
        {"error": "Unauthenticated (401)", "error_class": "ImbueCloudAuthError"}
    )
    other = ImbueCloudCliError("auth is-verified failed: Connector error 502")
    other.stderr = json.dumps({"error": "Connector error 502", "error_class": "ImbueCloudConnectorError"})
    crashed = ImbueCloudCliError("auth is-verified failed (exit 1)")
    crashed.stderr = "Traceback (most recent call last)"

    assert is_plugin_auth_failure(plain)
    assert not is_plugin_auth_failure(other)
    assert not is_plugin_auth_failure(crashed)


def test_list_shared_with_me_parses_the_listing_and_runs_under_the_account() -> None:
    payload = {
        "matches": [{"share_key": "agent-1", "version": 7, "response": None, "is_visited": False}],
        "shares": [
            {
                "host_id": "host-1",
                "workspace_id": "agent-1",
                "share_key": "agent-1",
                "workspace_domain": "host-1.owner.us1.shares.example",
                "workspace_name": "alpha",
                "owner": {"user_id": "u-1", "email": "owner@example.com", "display_name": "Owner"},
                "status": "invited",
                "granted_via": "domain",
                "last_seen_at": "2026-11-04T09:00:00+00:00",
                "latest_grant_at": "2026-11-03T18:12:41+00:00",
                "targets": [
                    {"app": "system_interface", "display_name": "alpha", "link": "https://s.example/"},
                    {
                        "app": "notes",
                        "display_name": None,
                        "link": None,
                        "granted_via": "user",
                        "is_granted_as_app": True,
                    },
                ],
            }
        ],
    }
    caller = RecordingMngrCaller(result=MngrCallResult(returncode=0, stdout=json.dumps(payload)))
    cli = ImbueCloudCli(connector_url=AnyUrl("https://connector.example"), mngr_caller=caller)

    listing = cli.list_shared_with_me(account="viewer@example.com")

    assert [(match.share_key, match.version) for match in listing.matches] == [("agent-1", 7)]
    (share,) = listing.shares
    assert (share.share_key, share.status, share.granted_via, share.workspace_name) == (
        "agent-1",
        "invited",
        "domain",
        "alpha",
    )
    assert share.owner.email == "owner@example.com"
    assert [(target.app, target.link, target.is_granted_as_app) for target in share.targets] == [
        ("system_interface", "https://s.example/", False),
        ("notes", None, True),
    ]
    assert caller.calls[0][:3] == ["imbue_cloud", "shares", "shared-with-me"]
    assert caller.calls[0][caller.calls[0].index("--account") + 1] == "viewer@example.com"


def test_list_shared_with_me_relays_an_old_connectors_refusal_as_unavailable() -> None:
    caller = RecordingMngrCaller(result=_refusal_result("shared_with_me_unavailable"))
    cli = ImbueCloudCli(connector_url=AnyUrl("https://connector.example"), mngr_caller=caller)

    with pytest.raises(ImbueCloudShareRefusedCliError) as exc_info:
        cli.list_shared_with_me(account="viewer@example.com")

    assert exc_info.value.code == "shared_with_me_unavailable"


def test_mint_browser_session_code_reads_the_code() -> None:
    caller = RecordingMngrCaller(
        result=MngrCallResult(returncode=0, stdout=json.dumps({"code": "abc", "expires_in_seconds": 60}))
    )
    cli = ImbueCloudCli(connector_url=AnyUrl("https://connector.example"), mngr_caller=caller)

    minted = cli.mint_browser_session_code(account="viewer@example.com")

    assert (minted.code, minted.expires_in_seconds) == ("abc", 60)
    assert caller.calls[0][:3] == ["imbue_cloud", "auth", "browser-session-code"]


def test_sync_records_pull_reads_the_shared_with_me_matches_when_present() -> None:
    with_matches = {
        "records": [],
        "shared_with_me_matches": [{"share_key": "agent-9", "version": 2, "response": "declined", "is_visited": True}],
    }
    caller = RecordingMngrCaller(result=MngrCallResult(returncode=0, stdout=json.dumps(with_matches)))
    cli = ImbueCloudCli(connector_url=AnyUrl("https://connector.example"), mngr_caller=caller)

    matches = cli.sync_records_pull("viewer@example.com").shared_with_me_matches
    assert matches is not None
    (match,) = matches
    assert (match.share_key, match.version, match.response, match.is_visited) == ("agent-9", 2, "declined", True)

    caller.result = MngrCallResult(returncode=0, stdout=json.dumps({"records": []}))
    assert cli.sync_records_pull("viewer@example.com").shared_with_me_matches is None


def test_run_records_a_span_named_by_the_cg_name_and_never_by_the_arguments(profile_collector: None) -> None:
    caller = RecordingMngrCaller(result=MngrCallResult(returncode=3, stderr="refused"))
    cli = ImbueCloudCli(mngr_caller=caller, connector_url=AnyUrl("https://connector.example/"))

    cli._run(["auth", "signin", "--password", "hunter2"], cg_name="imbue-cloud-auth-signin")

    [span] = [event for event in drain_events() if event["ph"] == "X"]
    assert span["name"] == "imbue_cloud_cli.run"
    assert span["args"] == {"cg_name": "imbue-cloud-auth-signin", "returncode": 3, "is_timed_out": False}
    assert "hunter2" not in json.dumps(span)


_SYNC_ACCOUNT = "alice@example.com"


def _refusing_cli(error_class: str, **body_members: object) -> tuple[ImbueCloudCli, RecordingMngrCaller]:
    """A CLI whose every command fails as the plugin fails: exit 1, with one indented JSON object on stderr."""
    body = json.dumps({"error": f"refused as {error_class}", "error_class": error_class, **body_members}, indent=2)
    return _cli_with_result(MngrCallResult(returncode=1, stdout="", stderr=body + "\n"))


def test_a_record_push_conflict_carries_the_stored_row_past_surrounding_log_lines() -> None:
    """The indented error body may follow log lines that hold braces and be followed by more output."""
    stored = {"host_id": "h1", "revision": 4}
    body = json.dumps({"error": "conflict", "error_class": "ImbueCloudSyncConflictError", "stored": stored}, indent=2)
    stderr = "2026-07-12 10:00:00 | WARNING | retrying {attempt 1} after HTTP 409\n" + body + "\ntrailing log line\n"
    cli, _caller = _cli_with_result(MngrCallResult(returncode=1, stdout="", stderr=stderr))

    with pytest.raises(ImbueCloudSyncConflictCliError) as raised:
        cli.sync_record_push(_SYNC_ACCOUNT, {"agent_id": "agent-1", "revision": 2})

    assert raised.value.stored_record == stored


def test_a_record_push_conflict_over_an_active_agent_carries_no_stored_row() -> None:
    cli, _caller = _refusing_cli("ImbueCloudSyncConflictError", stored=None)

    with pytest.raises(ImbueCloudSyncConflictCliError) as raised:
        cli.sync_record_push(_SYNC_ACCOUNT, {"agent_id": "agent-1", "revision": 1})

    assert raised.value.stored_record is None


@pytest.mark.parametrize("stored", [{"agent_id": "agent-1", "revision": 7, "record_format": 9}, None])
def test_a_push_refused_for_a_row_a_newer_client_wrote_is_typed_and_carries_that_row(
    stored: dict[str, object] | None,
) -> None:
    cli, _caller = _refusing_cli("ImbueCloudRecordFormatTooNewError", stored=stored)

    with pytest.raises(ImbueCloudRecordFormatTooNewCliError) as record_refusal:
        cli.sync_record_push(_SYNC_ACCOUNT, {"agent_id": "agent-1", "revision": 2})
    with pytest.raises(ImbueCloudRecordFormatTooNewCliError) as document_refusal:
        cli.sync_document_push(_SYNC_ACCOUNT, {"kind": "connection", "doc_id": "conn-1", "revision": 2})

    assert record_refusal.value.stored_record == stored
    assert document_refusal.value.stored_record == stored


def test_a_push_sealed_under_a_key_that_is_not_the_accounts_is_typed() -> None:
    cli, _caller = _refusing_cli("ImbueCloudKeyNotCurrentError", code="key_not_current")

    with pytest.raises(ImbueCloudKeyNotCurrentCliError):
        cli.sync_record_push(_SYNC_ACCOUNT, {"agent_id": "agent-1", "revision": 2, "sealing_key_check": "a2V5"})
    with pytest.raises(ImbueCloudKeyNotCurrentCliError):
        cli.sync_document_push(_SYNC_ACCOUNT, {"kind": "connection", "doc_id": "conn-1", "revision": 1})


def test_a_push_refused_for_want_of_a_master_password_is_typed_and_names_no_rows() -> None:
    cli, _caller = _refusing_cli(
        "ImbueCloudMasterPasswordRequiredError", code="master_password_required", records=[], documents=[]
    )

    with pytest.raises(ImbueCloudMasterPasswordRequiredCliError) as raised:
        cli.sync_record_push(_SYNC_ACCOUNT, {"agent_id": "agent-1", "revision": 2})

    assert (raised.value.workspace_ids, raised.value.document_keys) == ((), ())


def test_the_default_key_is_decoded_from_the_plugins_answer() -> None:
    default_key = bytes(range(32))
    answer = json.dumps({"default_key": base64.b64encode(default_key).decode("ascii")})
    cli, caller = _cli_with_result(MngrCallResult(returncode=0, stdout=answer))

    assert cli.sync_default_key(_SYNC_ACCOUNT) == default_key
    assert caller.recorded_calls[0].argv == ("imbue_cloud", "sync", "default-key", "--account", _SYNC_ACCOUNT)


def test_a_connector_that_cannot_derive_the_default_key_is_a_typed_refusal() -> None:
    cli, _caller = _refusing_cli("ImbueCloudDefaultKeyUnavailableError", code="default_key_unavailable")

    with pytest.raises(ImbueCloudDefaultKeyUnavailableCliError):
        cli.sync_default_key(_SYNC_ACCOUNT)


@pytest.mark.parametrize(
    "answer",
    [
        {"default_key": "not base64 at all!"},
        {"default_key": base64.b64encode(b"a key that is too short").decode("ascii")},
        {"default_key": 7},
        {},
    ],
)
def test_a_default_key_answer_that_holds_no_key_is_an_error_that_quotes_none_of_it(answer: dict[str, object]) -> None:
    cli, _caller = _cli_with_result(MngrCallResult(returncode=0, stdout=json.dumps(answer)))

    with pytest.raises(ImbueCloudCliError) as raised:
        cli.sync_default_key(_SYNC_ACCOUNT)

    assert not isinstance(raised.value, ImbueCloudDefaultKeyUnavailableCliError)
    assert str(answer.get("default_key", "no key")) not in str(raised.value)


def test_a_default_key_answer_beside_a_stray_line_is_an_error_that_quotes_none_of_it() -> None:
    encoded_key = base64.b64encode(bytes(range(32))).decode("ascii")
    stdout = json.dumps({"default_key": encoded_key}) + "\na line some plugin printed\n"
    cli, _caller = _cli_with_result(MngrCallResult(returncode=0, stdout=stdout))

    with pytest.raises(ImbueCloudCliError) as raised:
        cli.sync_default_key(_SYNC_ACCOUNT)

    assert encoded_key not in str(raised.value)
    assert encoded_key not in raised.value.stdout
    assert raised.value.__cause__ is None and raised.value.__suppress_context__


def test_the_sealed_blobs_listing_is_read_with_every_row() -> None:
    listing = {
        "records": [
            {"workspace_id": "agent-1", "revision": 7, "provider_kind": "docker", "encrypted_secrets": "c2VjcmV0"}
        ],
        "documents": [{"kind": "connection", "doc_id": "conn-1", "revision": 3, "encrypted_payload": "cGF5bG9hZA=="}],
    }
    cli, caller = _cli_with_result(MngrCallResult(returncode=0, stdout=json.dumps(listing)))

    blobs = cli.sync_sealed_blobs(_SYNC_ACCOUNT)

    assert blobs.model_dump() == {
        "records": (listing["records"][0],),
        "documents": (listing["documents"][0],),
    }
    assert caller.recorded_calls[0].argv == ("imbue_cloud", "sync", "sealed-blobs", "--account", _SYNC_ACCOUNT)


def test_a_sealed_blobs_listing_that_does_not_read_is_not_taken_for_an_account_with_nothing_sealed() -> None:
    cli, _caller = _cli_with_result(MngrCallResult(returncode=0, stdout=json.dumps({"records": []})))

    with pytest.raises(ImbueCloudCliError):
        cli.sync_sealed_blobs(_SYNC_ACCOUNT)


def test_a_rekey_is_sent_from_a_file_and_a_conditional_bundle_push_names_the_wrapped_key_it_expects() -> None:
    cli, caller = _cli_with_result(MngrCallResult(returncode=0, stdout=json.dumps({"records": [], "documents": []})))

    cli.sync_rekey(_SYNC_ACCOUNT, {"expected_wrapped_dek": None, "bundle": None, "records": [], "documents": []})

    rekey_argv = caller.recorded_calls[0].argv
    assert rekey_argv[:5] == ("imbue_cloud", "sync", "rekey", "--account", _SYNC_ACCOUNT)
    assert rekey_argv[5] == "--input-file"
    # The plugin never sends a rekey again, so it is not killed while it still waits for the connector's answer.
    rekey_timeout = caller.recorded_calls[0].timeout
    assert rekey_timeout is not None and rekey_timeout > KEY_OP_TIMEOUT_SECONDS

    push_cli, push_caller = _cli_with_result(MngrCallResult(returncode=0, stdout=json.dumps({"status": "ok"})))

    push_cli.sync_bundle_push(_SYNC_ACCOUNT, {"wrapped_dek": "bmV3"}, expected_wrapped_dek="b2xk")

    push_argv = push_caller.recorded_calls[0].argv
    assert push_argv[:8] == (
        "imbue_cloud",
        "sync",
        "bundle",
        "push",
        "--account",
        _SYNC_ACCOUNT,
        "--if-wrapped-dek",
        "b2xk",
    )
    assert "--if-absent" not in push_argv


def test_a_bundle_that_is_not_the_one_expected_is_a_typed_refusal_of_a_push_and_of_a_rekey() -> None:
    cli, _caller = _refusing_cli("ImbueCloudKeyBundleChangedError", code="bundle_changed")

    with pytest.raises(ImbueCloudKeyBundleChangedCliError):
        cli.sync_bundle_push(_SYNC_ACCOUNT, {"wrapped_dek": "bmV3"}, expected_wrapped_dek="b2xk")
    with pytest.raises(ImbueCloudKeyBundleChangedCliError):
        cli.sync_rekey(_SYNC_ACCOUNT, {"expected_wrapped_dek": None, "bundle": None, "records": [], "documents": []})


@pytest.mark.parametrize(
    ("error_class", "code", "error_type"),
    [
        ("ImbueCloudSealedBlobsChangedError", "blobs_changed", ImbueCloudSealedBlobsChangedCliError),
        (
            "ImbueCloudMasterPasswordRequiredError",
            "master_password_required",
            ImbueCloudMasterPasswordRequiredCliError,
        ),
    ],
)
def test_a_rekey_refused_over_sealed_blobs_names_the_rows_concerned(
    error_class: str, code: str, error_type: type[ImbueCloudSealedBlobsRefusedCliError]
) -> None:
    cli, _caller = _refusing_cli(
        error_class,
        code=code,
        records=[{"workspace_id": "agent-1"}, {"workspace_id": "agent-2"}],
        documents=[{"kind": "connection", "doc_id": "conn-1"}],
    )

    with pytest.raises(error_type) as raised:
        cli.sync_rekey(_SYNC_ACCOUNT, {"expected_wrapped_dek": None, "bundle": None, "records": [], "documents": []})

    assert raised.value.workspace_ids == ("agent-1", "agent-2")
    assert raised.value.document_keys == (("connection", "conn-1"),)


def test_a_pulled_bundle_carries_its_key_check_only_when_the_stored_one_does() -> None:
    bundle = {"kdf_salt": "c2FsdA==", "wrapped_dek": "d3JhcHBlZA==", "key_epoch": 1}
    without_check, _caller = _cli_with_result(MngrCallResult(returncode=0, stdout=json.dumps({"bundle": bundle})))
    with_check, _caller = _cli_with_result(
        MngrCallResult(returncode=0, stdout=json.dumps({"bundle": {**bundle, "key_check": "Y2hlY2s="}}))
    )
    with_none, _caller = _cli_with_result(MngrCallResult(returncode=0, stdout=json.dumps({"bundle": None})))

    assert without_check.sync_bundle_pull(_SYNC_ACCOUNT) == bundle
    assert with_check.sync_bundle_pull(_SYNC_ACCOUNT) == {**bundle, "key_check": "Y2hlY2s="}
    assert with_none.sync_bundle_pull(_SYNC_ACCOUNT) is None


@pytest.mark.parametrize("answer", [{}, {"bundles": None}, {"bundle": "wrapped"}, [], None])
def test_a_bundle_answer_that_does_not_say_whether_one_is_stored_is_not_read_as_none_stored(answer: object) -> None:
    """A device acts on no stored bundle as on the master password having been removed."""
    cli, _caller = _cli_with_result(MngrCallResult(returncode=0, stdout=json.dumps(answer)))

    with pytest.raises(ImbueCloudCliError):
        cli.sync_bundle_pull(_SYNC_ACCOUNT)
