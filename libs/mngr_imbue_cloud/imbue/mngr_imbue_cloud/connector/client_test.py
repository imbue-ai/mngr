"""Tests for the connector HTTP client.

We mount an httpx2 MockTransport on the underlying transport so the calls
never go to the network; this isolates the tests from connector availability
and makes them deterministic.
"""

import ast
import inspect
import json as _json
import re
from collections.abc import Callable
from typing import Any

import httpx2
import pytest
from pydantic import AnyUrl
from pydantic import Field
from pydantic import SecretStr

from imbue.imbue_common.profiling import TraceContext
from imbue.imbue_common.profiling import drain_events
from imbue.imbue_common.profiling import get_profiler
from imbue.imbue_common.profiling import parse_traceparent
from imbue.imbue_common.suspension import ClockReading
from imbue.imbue_common.suspension import read_clocks
from imbue.mngr.primitives import parse_published_port_declarations
from imbue.mngr.utils.testing import capture_loguru
from imbue.mngr_imbue_cloud.connector import client as connector_client_module
from imbue.mngr_imbue_cloud.connector.client import CLIENT_ID_HEADER
from imbue.mngr_imbue_cloud.connector.client import ImbueCloudConnectorClient
from imbue.mngr_imbue_cloud.connector.client import TRACEPARENT_HEADER
from imbue.mngr_imbue_cloud.connector.client import create_litellm_key_rotating_on_exists
from imbue.mngr_imbue_cloud.connector.testing import make_jwt_expiring_in
from imbue.mngr_imbue_cloud.connector.testing import make_jwt_with_payload
from imbue.mngr_imbue_cloud.data_types import LeaseAttributes
from imbue.mngr_imbue_cloud.data_types import SyncRekeyRequest
from imbue.mngr_imbue_cloud.data_types import VerificationEmailSendResult
from imbue.mngr_imbue_cloud.errors import ImbueCloudAccountDeletedError
from imbue.mngr_imbue_cloud.errors import ImbueCloudAccountError
from imbue.mngr_imbue_cloud.errors import ImbueCloudAccountSuspendedError
from imbue.mngr_imbue_cloud.errors import ImbueCloudAuthError
from imbue.mngr_imbue_cloud.errors import ImbueCloudBackupRepositoryDeleteTimeoutError
from imbue.mngr_imbue_cloud.errors import ImbueCloudBackupRepositoryError
from imbue.mngr_imbue_cloud.errors import ImbueCloudBackupRepositoryNotFoundError
from imbue.mngr_imbue_cloud.errors import ImbueCloudBackupStoreUnavailableError
from imbue.mngr_imbue_cloud.errors import ImbueCloudBucketExistsError
from imbue.mngr_imbue_cloud.errors import ImbueCloudBucketLimitError
from imbue.mngr_imbue_cloud.errors import ImbueCloudBucketNotEmptyError
from imbue.mngr_imbue_cloud.errors import ImbueCloudBucketNotFoundError
from imbue.mngr_imbue_cloud.errors import ImbueCloudCleanupGrantBudgetError
from imbue.mngr_imbue_cloud.errors import ImbueCloudClientTooOldError
from imbue.mngr_imbue_cloud.errors import ImbueCloudConnectorError
from imbue.mngr_imbue_cloud.errors import ImbueCloudDataKeyError
from imbue.mngr_imbue_cloud.errors import ImbueCloudDefaultKeyRotationNotInProgressError
from imbue.mngr_imbue_cloud.errors import ImbueCloudDefaultKeyUnavailableError
from imbue.mngr_imbue_cloud.errors import ImbueCloudDocumentLimitError
from imbue.mngr_imbue_cloud.errors import ImbueCloudDocumentNotFoundError
from imbue.mngr_imbue_cloud.errors import ImbueCloudEmailNotVerifiedError
from imbue.mngr_imbue_cloud.errors import ImbueCloudKeyBundleChangedError
from imbue.mngr_imbue_cloud.errors import ImbueCloudKeyBundleExistsError
from imbue.mngr_imbue_cloud.errors import ImbueCloudKeyError
from imbue.mngr_imbue_cloud.errors import ImbueCloudKeyNotCurrentError
from imbue.mngr_imbue_cloud.errors import ImbueCloudLeaseUnavailableError
from imbue.mngr_imbue_cloud.errors import ImbueCloudMasterPasswordRequiredError
from imbue.mngr_imbue_cloud.errors import ImbueCloudPlanRefusedError
from imbue.mngr_imbue_cloud.errors import ImbueCloudQuotaExceededError
from imbue.mngr_imbue_cloud.errors import ImbueCloudRateLimitedError
from imbue.mngr_imbue_cloud.errors import ImbueCloudRecordFormatTooNewError
from imbue.mngr_imbue_cloud.errors import ImbueCloudSealedBlobsChangedError
from imbue.mngr_imbue_cloud.errors import ImbueCloudSealedBlobsRefusedError
from imbue.mngr_imbue_cloud.errors import ImbueCloudShareError
from imbue.mngr_imbue_cloud.errors import ImbueCloudShareRefusedError
from imbue.mngr_imbue_cloud.errors import ImbueCloudSyncConflictError
from imbue.mngr_imbue_cloud.errors import ImbueCloudSyncError
from imbue.mngr_imbue_cloud.errors import ImbueCloudUnreachableError
from imbue.mngr_imbue_cloud.errors import ImbueCloudUserNotFoundError
from imbue.mngr_imbue_cloud.errors import ImbueCloudWorkspaceActiveError
from imbue.mngr_imbue_cloud.errors import ImbueCloudWorkspaceHeldError
from imbue.mngr_imbue_cloud.errors import ImbueCloudWorkspaceRetiredError
from imbue.mngr_imbue_cloud.errors import ImbueCloudWorkspacesPresentError
from imbue.mngr_imbue_cloud.errors import WORKSPACE_HELD_MESSAGE
from imbue.mngr_imbue_cloud.errors import WORKSPACE_RETIRED_MESSAGE
from imbue.mngr_imbue_cloud.errors import WorkspaceHasNoStopError
from imbue.mngr_imbue_cloud.errors import WorkspaceStopKindRouteUnavailableError
from imbue.mngr_imbue_cloud.errors import WorkspacesEndpointUnavailableError
from imbue.mngr_imbue_cloud.errors import workspace_hold_message_in
from imbue.mngr_imbue_cloud.wire_types import BackupRepositoryCredentials
from imbue.mngr_imbue_cloud.wire_types import BackupStorageMode
from imbue.mngr_imbue_cloud.wire_types import DefaultKeyRotationSweepBatch
from imbue.mngr_imbue_cloud.wire_types import InvitationOutcome
from imbue.mngr_imbue_cloud.wire_types import LiteLLMKeyInfo
from imbue.mngr_imbue_cloud.wire_types import LiteLLMKeyMaterial
from imbue.mngr_imbue_cloud.wire_types import MobileAccessLinkOutcome
from imbue.mngr_imbue_cloud.wire_types import PublishedPortInfo
from imbue.mngr_imbue_cloud.wire_types import PublishedPortProtocol
from imbue.mngr_imbue_cloud.wire_types import ShareGrantedVia
from imbue.mngr_imbue_cloud.wire_types import ShareResponseKind
from imbue.mngr_imbue_cloud.wire_types import ShareStatus
from imbue.mngr_imbue_cloud.wire_types import SyncDocument
from imbue.mngr_imbue_cloud.wire_types import SyncDocumentPush
from imbue.mngr_imbue_cloud.wire_types import SyncKeyBundle
from imbue.mngr_imbue_cloud.wire_types import SyncWorkspaceRecord
from imbue.mngr_imbue_cloud.wire_types import SyncWorkspaceRecordPush
from imbue.mngr_imbue_cloud.wire_types import WorkspaceStatus
from imbue.mngr_imbue_cloud.wire_types import WorkspaceStopKind


def _make_client(handler) -> tuple[ImbueCloudConnectorClient, httpx2.MockTransport]:
    transport = httpx2.MockTransport(handler)

    # Patch httpx2 module-level functions to use the transport for the duration of the test.
    # The client uses module-level httpx2.* calls; intercept them via monkeypatch in tests.
    return ImbueCloudConnectorClient(base_url=AnyUrl("https://example.com")), transport


def _auth_upstream_unavailable_response(message: str) -> httpx2.Response:
    """The connector's structured 503 for a SuperTokens core outage mid-session-check."""
    return httpx2.Response(503, json={"detail": {"code": "auth_upstream_unavailable", "message": message}})


def _install_fake_transport(monkeypatch: pytest.MonkeyPatch, handler) -> None:
    """Route the client's module-level httpx2.* calls through a MockTransport.

    Thin alias over ``_install_mock_httpx`` (defined below) for call sites
    that construct their own client; sharing the one patch loop keeps the
    test-patching ratchet count minimal.
    """
    _install_mock_httpx(monkeypatch, handler)


def test_lease_host_503_raises_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        # An absent region must not be sent so the connector treats the lease
        # as unconstrained on it.
        body = _json.loads(request.content)
        assert "region" not in body
        return httpx2.Response(503, json={"detail": "no match"})

    _install_fake_transport(monkeypatch, handler)
    client = ImbueCloudConnectorClient(base_url=AnyUrl("https://example.com"))
    with pytest.raises(ImbueCloudLeaseUnavailableError):
        client.lease_host(SecretStr("tok"), LeaseAttributes(cpus=2), "ssh-ed25519 AAAA", "my-host")


def test_lease_host_auth_upstream_unavailable_503_is_not_pool_exhaustion(monkeypatch: pytest.MonkeyPatch) -> None:
    """The connector's structured auth-outage 503 on the lease route is the retryable unreachable error."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        return _auth_upstream_unavailable_response("The authentication service answered 502")

    _install_fake_transport(monkeypatch, handler)
    client = ImbueCloudConnectorClient(base_url=AnyUrl("https://example.com"))
    with pytest.raises(ImbueCloudUnreachableError, match="answered 502") as exc_info:
        client.lease_host(SecretStr("tok"), LeaseAttributes(cpus=2), "ssh-ed25519 AAAA", "my-host")
    assert not isinstance(exc_info.value, ImbueCloudLeaseUnavailableError)


def test_lease_host_success_parses_response(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        body = _json.loads(request.content)
        assert body["attributes"] == {"cpus": 2}
        assert body["ssh_public_key"] == "ssh-ed25519 AAAA"
        assert body["host_name"] == "my-host"
        # The hard region rides alongside attributes as a top-level field
        # when set.
        assert body["region"] == "US-EAST-VA"
        # Every lease declares the highest box generation this client can
        # operate (the slow path drops the template tag, so this field alone
        # keeps generation routing correct there).
        assert body["max_box_generation"] == 2
        return httpx2.Response(
            200,
            json={
                "host_db_id": "00000000-0000-0000-0000-000000000001",
                "vps_address": "10.0.0.1",
                "ssh_port": 22,
                "ssh_user": "root",
                "container_ssh_port": 2222,
                "agent_id": "agent-abc",
                "host_id": "host-xyz",
                "host_name": "my-host",
                "attributes": {"cpus": 2},
            },
        )

    _install_fake_transport(monkeypatch, handler)
    client = ImbueCloudConnectorClient(base_url=AnyUrl("https://example.com"))
    result = client.lease_host(
        SecretStr("tok"),
        LeaseAttributes(cpus=2),
        "ssh-ed25519 AAAA",
        "my-host",
        region="US-EAST-VA",
    )
    assert result.vps_address == "10.0.0.1"
    assert result.agent_id == "agent-abc"
    assert result.host_name == "my-host"
    assert result.attributes == {"cpus": 2}


def test_lease_host_retries_connect_error_then_succeeds() -> None:
    # ConnectError is a connect-phase failure (e.g. DNS EAI_NONAME); it is retried.
    calls = {"n": 0}

    def handler(request: httpx2.Request) -> httpx2.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx2.ConnectError("simulated DNS failure", request=request)
        return httpx2.Response(
            200,
            json={
                "host_db_id": "00000000-0000-0000-0000-000000000001",
                "vps_address": "10.0.0.1",
                "ssh_port": 22,
                "ssh_user": "root",
                "container_ssh_port": 2222,
                "agent_id": "agent-abc",
                "host_id": "host-xyz",
                "host_name": "my-host",
                "attributes": {"cpus": 2},
            },
        )

    client = ImbueCloudConnectorClient(base_url=AnyUrl("https://example.com"), transport=httpx2.MockTransport(handler))
    result = client.lease_host(SecretStr("tok"), LeaseAttributes(cpus=2), "ssh-ed25519 AAAA", "my-host")
    assert result.vps_address == "10.0.0.1"
    assert calls["n"] == 2


def test_lease_host_does_not_retry_post_send_error() -> None:
    # ReadError is a post-send failure, so a non-idempotent lease must not retry it.
    calls = {"n": 0}

    def handler(request: httpx2.Request) -> httpx2.Response:
        calls["n"] += 1
        raise httpx2.ReadError("simulated post-send failure", request=request)

    client = ImbueCloudConnectorClient(base_url=AnyUrl("https://example.com"), transport=httpx2.MockTransport(handler))
    with pytest.raises(ImbueCloudUnreachableError):
        client.lease_host(SecretStr("tok"), LeaseAttributes(cpus=2), "ssh-ed25519 AAAA", "my-host")
    assert calls["n"] == 1


def test_auth_signin_transport_error_raises_typed_auth_error() -> None:
    # A transport failure surfaces as a typed ImbueCloudAuthError, not a raw httpx2 error.
    calls = {"n": 0}

    def handler(request: httpx2.Request) -> httpx2.Response:
        calls["n"] += 1
        raise httpx2.ReadError("simulated post-send failure", request=request)

    client = ImbueCloudConnectorClient(base_url=AnyUrl("https://example.com"), transport=httpx2.MockTransport(handler))
    with pytest.raises(ImbueCloudAuthError):
        client.auth_signin("alice@imbue.com", "hunter2")
    assert calls["n"] == 1


def test_auth_refresh_transport_error_raises_the_unreachable_error() -> None:
    """A connector that cannot be reached never counts as refusing the refresh (minds signs out on the auth class)."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ReadError("simulated post-send failure", request=request)

    client = ImbueCloudConnectorClient(base_url=AnyUrl("https://example.com"), transport=httpx2.MockTransport(handler))
    with pytest.raises(ImbueCloudUnreachableError):
        client.auth_refresh_session(SecretStr("rt-1"))


def test_auth_refresh_server_error_raises_the_connector_error() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(502, text="bad gateway")

    client = ImbueCloudConnectorClient(base_url=AnyUrl("https://example.com"), transport=httpx2.MockTransport(handler))
    with pytest.raises(ImbueCloudConnectorError) as exc_info:
        client.auth_refresh_session(SecretStr("rt-1"))
    assert not isinstance(exc_info.value, ImbueCloudAuthError)


def test_auth_refresh_auth_upstream_unavailable_503_raises_the_unreachable_error() -> None:
    """A SuperTokens core outage during the refresh is an outage, never a refused refresh (which would sign the account out)."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        return _auth_upstream_unavailable_response("The authentication service answered 502")

    client = ImbueCloudConnectorClient(base_url=AnyUrl("https://example.com"), transport=httpx2.MockTransport(handler))
    with pytest.raises(ImbueCloudUnreachableError) as exc_info:
        client.auth_refresh_session(SecretStr("rt-1"))
    assert not isinstance(exc_info.value, ImbueCloudAuthError)
    assert "authentication service answered 502" in str(exc_info.value)


def test_auth_refresh_refusal_raises_the_auth_error() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(401, json={"detail": "refresh token revoked"})

    client = ImbueCloudConnectorClient(base_url=AnyUrl("https://example.com"), transport=httpx2.MockTransport(handler))
    with pytest.raises(ImbueCloudAuthError):
        client.auth_refresh_session(SecretStr("rt-1"))


def test_rename_host_success_posts_new_name(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx2.Request) -> httpx2.Response:
        captured["url"] = str(request.url)
        captured["body"] = _json.loads(request.content)
        return httpx2.Response(
            200,
            json={"host_db_id": "00000000-0000-0000-0000-000000000009", "host_name": "new-name"},
        )

    _install_fake_transport(monkeypatch, handler)
    client = ImbueCloudConnectorClient(base_url=AnyUrl("https://example.com"))
    client.rename_host(SecretStr("tok"), "00000000-0000-0000-0000-000000000009", "new-name")

    assert captured["url"] == "https://example.com/hosts/00000000-0000-0000-0000-000000000009/rename"
    assert captured["body"] == {"host_name": "new-name"}


def test_rename_host_error_raises_connector_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(500, text="boom")

    _install_fake_transport(monkeypatch, handler)
    client = ImbueCloudConnectorClient(base_url=AnyUrl("https://example.com"))
    with pytest.raises(ImbueCloudConnectorError):
        client.rename_host(SecretStr("tok"), "00000000-0000-0000-0000-000000000009", "new-name")


def test_unauthenticated_responses_raise_auth_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(401, json={"detail": "no token"})

    _install_fake_transport(monkeypatch, handler)
    client = ImbueCloudConnectorClient(base_url=AnyUrl("https://example.com"))
    with pytest.raises(ImbueCloudAuthError):
        client.list_hosts(SecretStr("tok"))


def test_500_lease_raises_connector_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(500, text="boom")

    _install_fake_transport(monkeypatch, handler)
    client = ImbueCloudConnectorClient(base_url=AnyUrl("https://example.com"))
    with pytest.raises(ImbueCloudConnectorError):
        client.lease_host(SecretStr("tok"), LeaseAttributes(cpus=1), "ssh-ed25519 X", "my-host")


# Auth email verification


def test_auth_is_email_verified_sends_bearer_token_and_parses_verified() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/auth/email/is-verified"
        assert request.headers["Authorization"] == "Bearer at-secret"
        assert _json.loads(request.content) == {"email": "alice@imbue.com"}
        return httpx2.Response(200, json={"verified": True})

    client = ImbueCloudConnectorClient(base_url=AnyUrl("https://example.com"), transport=httpx2.MockTransport(handler))
    assert client.auth_is_email_verified(SecretStr("at-secret"), "alice@imbue.com") is True


@pytest.mark.parametrize(
    ("answered_fields", "is_already_verified"),
    [({}, False), ({"already_verified": True}, True)],
    ids=["cooldown", "already_verified"],
)
def test_auth_send_verification_email_reports_why_nothing_was_sent(
    answered_fields: dict[str, bool], is_already_verified: bool
) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/auth/email/send-verification"
        assert request.headers["Authorization"] == "Bearer at-secret"
        assert _json.loads(request.content) == {"email": "alice@imbue.com"}
        return httpx2.Response(200, json={"status": "OK", "sent": False, **answered_fields})

    client = ImbueCloudConnectorClient(base_url=AnyUrl("https://example.com"), transport=httpx2.MockTransport(handler))
    result = client.auth_send_verification_email(SecretStr("at-secret"), "alice@imbue.com")
    assert result == VerificationEmailSendResult(is_sent=False, is_already_verified=is_already_verified)


def test_auth_send_verification_email_raises_on_missing_sent() -> None:
    """A 2xx body without a 'sent' bool is a broken contract, not a cooldown suppression."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"status": "OK"})

    client = ImbueCloudConnectorClient(base_url=AnyUrl("https://example.com"), transport=httpx2.MockTransport(handler))
    with pytest.raises(ImbueCloudAuthError, match="Malformed send-verification response"):
        client.auth_send_verification_email(SecretStr("at-secret"), "alice@imbue.com")


def test_auth_is_email_verified_raises_on_missing_verified() -> None:
    """A 2xx body without a 'verified' bool is a broken contract, not "not verified"."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"status": "OK"})

    client = ImbueCloudConnectorClient(base_url=AnyUrl("https://example.com"), transport=httpx2.MockTransport(handler))
    with pytest.raises(ImbueCloudAuthError, match="Malformed is-verified response"):
        client.auth_is_email_verified(SecretStr("at-secret"), "alice@imbue.com")


def test_auth_is_email_verified_raises_auth_error_on_401() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(401, json={"detail": "Invalid token"})

    client = ImbueCloudConnectorClient(base_url=AnyUrl("https://example.com"), transport=httpx2.MockTransport(handler))
    with pytest.raises(ImbueCloudAuthError):
        client.auth_is_email_verified(SecretStr("stale"), "alice@imbue.com")


# R2 buckets
#
# Same MockTransport approach as above, but patched through a single loop so the
# monkeypatch ratchet counts one occurrence regardless of how many HTTP verbs
# the bucket routes exercise.


def _install_mock_httpx(
    monkeypatch: pytest.MonkeyPatch,
    handler,
) -> ImbueCloudConnectorClient:
    transport = httpx2.MockTransport(handler)

    def _make(method_name: str):
        def _call(*args, **kwargs):
            with httpx2.Client(transport=transport) as inner:
                return inner.request(method_name, *args, **kwargs)

        return _call

    for method_name in ("POST", "GET", "DELETE", "PUT"):
        monkeypatch.setattr(httpx2, method_name.lower(), _make(method_name))
    return ImbueCloudConnectorClient(base_url=AnyUrl("https://example.com"))


def _bucket_create_response() -> dict:
    endpoint = "https://acct.r2.cloudflarestorage.com"
    return {
        "bucket": {"bucket_name": "u--data", "s3_endpoint": endpoint},
        "key": {
            "access_key_id": "akid1",
            "secret_access_key": "deadbeef",
            "s3_endpoint": endpoint,
            "bucket_name": "u--data",
            "access": "readwrite",
        },
    }


def test_create_bucket_parses_result(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/buckets"
        assert _json.loads(request.content) == {"name": "data", "access": "readwrite"}
        return httpx2.Response(200, json=_bucket_create_response())

    client = _install_mock_httpx(monkeypatch, handler)
    result = client.create_bucket(SecretStr("tok"), "data", "readwrite")
    assert result.bucket.bucket_name == "u--data"
    assert result.key.access_key_id == "akid1"
    assert result.key.secret_access_key.get_secret_value() == "deadbeef"
    assert result.key.access == "readwrite"


def test_create_bucket_exists_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(409, json={"detail": "Bucket already exists: u--data"})

    client = _install_mock_httpx(monkeypatch, handler)
    with pytest.raises(ImbueCloudBucketExistsError):
        client.create_bucket(SecretStr("tok"), "data", "readwrite")


def test_create_bucket_limit_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(409, json={"detail": "Account is at the maximum of 50 buckets; destroy one first."})

    client = _install_mock_httpx(monkeypatch, handler)
    with pytest.raises(ImbueCloudBucketLimitError):
        client.create_bucket(SecretStr("tok"), "data", "readwrite")


def test_destroy_bucket_not_empty_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(409, json={"detail": "Bucket is not empty: u--data. Empty it before destroying."})

    client = _install_mock_httpx(monkeypatch, handler)
    with pytest.raises(ImbueCloudBucketNotEmptyError):
        client.destroy_bucket(SecretStr("tok"), "data")


def test_get_bucket_info_not_found_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(404, json={"detail": "Bucket not found: u--data"})

    client = _install_mock_httpx(monkeypatch, handler)
    with pytest.raises(ImbueCloudBucketNotFoundError):
        client.get_bucket_info(SecretStr("tok"), "data")


def test_bucket_route_auth_upstream_unavailable_503_raises_the_unreachable_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bucket ladder maps the connector's structured auth-outage 503 like every other route, not to a bucket error."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        return _auth_upstream_unavailable_response("The authentication service answered 502")

    client = _install_mock_httpx(monkeypatch, handler)
    with pytest.raises(ImbueCloudUnreachableError, match="answered 502"):
        client.get_bucket_info(SecretStr("tok"), "data")


def test_list_buckets_parses(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/buckets"
        return httpx2.Response(
            200, json=[{"bucket_name": "u--a", "s3_endpoint": "https://acct.r2.cloudflarestorage.com"}]
        )

    client = _install_mock_httpx(monkeypatch, handler)
    items = client.list_buckets(SecretStr("tok"))
    assert [b.bucket_name for b in items] == ["u--a"]


def test_roll_bucket_key_parses(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/buckets/data/roll-key"
        assert request.method == "POST"
        return httpx2.Response(
            200,
            json={
                "access_key_id": "akid2",
                "secret_access_key": "s2",
                "s3_endpoint": "https://acct.r2.cloudflarestorage.com",
                "bucket_name": "u--data",
                "access": "readwrite",
            },
        )

    client = _install_mock_httpx(monkeypatch, handler)
    material = client.roll_bucket_key(SecretStr("tok"), "data")
    assert material.access_key_id == "akid2"
    assert material.secret_access_key.get_secret_value() == "s2"


def test_list_bucket_keys_account_wide_uses_bucket_keys_path(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen["path"] = request.url.path
        return httpx2.Response(200, json=[])

    client = _install_mock_httpx(monkeypatch, handler)
    client.list_bucket_keys(SecretStr("tok"), None)
    assert seen["path"] == "/bucket-keys"


def test_list_bucket_keys_per_bucket_uses_scoped_path(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen["path"] = request.url.path
        return httpx2.Response(
            200,
            json=[
                {
                    "access_key_id": "akid",
                    "bucket_name": "u--data",
                    "access": "readwrite",
                    "alias": "default",
                    "created_at": "2026-01-01T00:00:00+00:00",
                }
            ],
        )

    client = _install_mock_httpx(monkeypatch, handler)
    items = client.list_bucket_keys(SecretStr("tok"), "data")
    assert seen["path"] == "/buckets/data/keys"
    assert items[0].access_key_id == "akid"


def test_quota_exceeded_403_raises_typed_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """The connector's structured quota rejection surfaces as ImbueCloudQuotaExceededError."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            403,
            json={
                "detail": {
                    "code": "quota_exceeded",
                    "entitlement": "max_buckets",
                    "limit": 5,
                    "current": 5,
                    "message": "Quota exceeded: this account allows 5 buckets and 5 are already in use.",
                }
            },
        )

    client = _install_mock_httpx(monkeypatch, handler)
    with pytest.raises(ImbueCloudQuotaExceededError) as exc_info:
        client.create_bucket(SecretStr("tok"), "one-more", "readwrite")
    assert exc_info.value.entitlement == "max_buckets"
    assert exc_info.value.limit == 5
    assert exc_info.value.current == 5


def test_get_account_parses(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/account"
        return httpx2.Response(
            200,
            json={
                "user_id": "user-1",
                "email": "alice@imbue.com",
                "plan_name": "ally",
                "entitlements": {
                    "max_remote_workspaces": 10,
                    "max_total_workspaces": 50,
                    "max_buckets": 20,
                    "max_total_bucket_bytes": 536870912000,
                    "monthly_llm_spend_usd": 1000.0,
                    "max_active_synced_workspaces": 200,
                    # The connector serves these tunnel-era compat zeros for
                    # v0.3.11 clients; this client must tolerate them.
                    "max_tunnels": 0,
                    "max_services_per_tunnel": 0,
                },
                "usage": {
                    "remote_workspaces": 2,
                    "total_workspaces": 3,
                    "buckets": 1,
                    "total_bucket_bytes": 12345,
                    "llm_spend_usd_this_period": 42.5,
                    "llm_budget_resets_at": "2026-08-01T00:00:00Z",
                    "active_synced_workspaces": 4,
                    "tunnels": 0,
                },
                "available_plans": ["ally", "explorer"],
            },
        )

    client = _install_mock_httpx(monkeypatch, handler)
    info = client.get_account(SecretStr("tok"))
    assert info.plan_name == "ally"
    assert info.entitlements.max_remote_workspaces == 10
    assert info.entitlements.max_total_workspaces == 50
    assert info.usage.llm_spend_usd_this_period == 42.5
    assert info.usage.total_workspaces == 3
    assert info.available_plans == ("ally", "explorer")


def test_create_storage_cleanup_grant_parses(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/account/storage-cleanup-grant"
        return httpx2.Response(
            200,
            json={
                "status": "granted",
                "expires_at": "2026-07-21T13:00:00+00:00",
                "baseline_bytes": 1000,
                "keys": [
                    {
                        "access_key_id": "akid",
                        "bucket_name": "u--data",
                        "access": "readwrite",
                        "alias": "default",
                        "created_at": "2026-01-01T00:00:00+00:00",
                        "enforced_access": None,
                    }
                ],
            },
        )

    client = _install_mock_httpx(monkeypatch, handler)
    grant = client.create_storage_cleanup_grant(SecretStr("tok"))
    assert grant.status == "granted"
    assert grant.baseline_bytes == 1000
    assert grant.keys[0].enforced_access is None


def test_create_storage_cleanup_grant_budget_exhausted_raises_typed_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            403,
            json={
                "detail": {
                    "code": "cleanup_grant_budget_exhausted",
                    "limit": 5,
                    "current": 5,
                    "window_hours": 24,
                    "message": "Cleanup-grant budget exhausted",
                }
            },
        )

    client = _install_mock_httpx(monkeypatch, handler)
    with pytest.raises(ImbueCloudCleanupGrantBudgetError) as exc_info:
        client.create_storage_cleanup_grant(SecretStr("tok"))
    assert exc_info.value.limit == 5
    assert exc_info.value.current == 5
    assert exc_info.value.window_hours == 24


def test_recheck_storage_parses(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/account/storage-recheck"
        return httpx2.Response(
            200,
            json={
                "usage_bytes": 40,
                "limit_bytes": 100,
                "is_over_quota": False,
                "is_grant_settled": True,
                "keys": [],
            },
        )

    client = _install_mock_httpx(monkeypatch, handler)
    result = client.recheck_storage(SecretStr("tok"))
    assert result.usage_bytes == 40
    assert result.is_over_quota is False
    assert result.is_grant_settled is True


def test_admin_run_r2_sweep_scopes_by_email(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen["path"] = request.url.path
        seen["email"] = request.url.params.get("email", "")
        return httpx2.Response(200, json={"status": "completed", "counters": {"keys_downgraded": 1}})

    client = _install_mock_httpx(monkeypatch, handler)
    body = client.admin_run_r2_sweep(SecretStr("admin-key"), "somebody@example.com")
    assert seen["path"] == "/admin/sweep/r2"
    assert seen["email"] == "somebody@example.com"
    assert body["counters"]["keys_downgraded"] == 1


def test_list_bucket_keys_parses_enforced_access(monkeypatch: pytest.MonkeyPatch) -> None:
    """The sweep's enforcement marker round-trips into the client's key metadata."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            json=[
                {
                    "access_key_id": "akid",
                    "bucket_name": "u--data",
                    "access": "readwrite",
                    "alias": "default",
                    "created_at": "2026-01-01T00:00:00+00:00",
                    "enforced_access": "read",
                }
            ],
        )

    client = _install_mock_httpx(monkeypatch, handler)
    items = client.list_bucket_keys(SecretStr("tok"), None)
    assert items[0].enforced_access == "read"


def test_set_account_plan_posts_plan(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/account/plan"
        assert _json.loads(request.content) == {"plan": "ally"}
        return httpx2.Response(200, json={"plan_name": "ally", "entitlements": {}})

    client = _install_mock_httpx(monkeypatch, handler)
    body = client.set_account_plan(SecretStr("tok"), "ally")
    assert body["plan_name"] == "ally"


def test_set_account_plan_ineligible_403_surfaces_server_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    """An eligibility refusal raises the typed plan refusal with the server's reason, not an auth error."""
    reason = "The 'ally' plan requires partner access (a paid-listed email)"

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(403, json={"detail": reason})

    client = _install_mock_httpx(monkeypatch, handler)
    with pytest.raises(ImbueCloudPlanRefusedError, match="partner access"):
        client.set_account_plan(SecretStr("tok"), "ally")


def test_set_account_plan_waitlisted_403_surfaces_server_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    """A waitlisted guest's structured refusal is a plan refusal with the connector's message, not an auth error."""
    message = "This account is on the waitlist, so it cannot use Imbue Cloud resources yet."

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(403, json={"detail": {"code": "waitlisted", "message": message}})

    client = _install_mock_httpx(monkeypatch, handler)
    with pytest.raises(ImbueCloudPlanRefusedError, match="on the waitlist"):
        client.set_account_plan(SecretStr("tok"), "free")


def test_admin_account_endpoints_use_admin_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.url.path)
        if request.url.path.endswith("/quota"):
            assert _json.loads(request.content) == {"entitlement": "max_buckets", "value": 60.0}
            return httpx2.Response(200, json={"status": "updated", "entitlement": "max_buckets", "value": 60})
        if request.url.path.endswith("/plan"):
            return httpx2.Response(200, json={"plan_name": "ally", "entitlements": {}})
        return httpx2.Response(
            200,
            json={
                "user_id": "user-1",
                "email": "alice@imbue.com",
                "plan_name": "explorer",
                "entitlements": {
                    "max_remote_workspaces": 2,
                    "max_total_workspaces": 6,
                    "max_buckets": 5,
                    "max_total_bucket_bytes": 53687091200,
                    "monthly_llm_spend_usd": 0.0,
                    "max_active_synced_workspaces": 200,
                },
                "usage": {
                    "remote_workspaces": 0,
                    "total_workspaces": 0,
                    "buckets": 0,
                    "total_bucket_bytes": 0,
                    "llm_spend_usd_this_period": 0.0,
                    "llm_budget_resets_at": None,
                    "active_synced_workspaces": 0,
                },
                "suspended_at": "2026-08-22 00:00:00+00:00",
                "suspended_reason": "abuse",
            },
        )

    client = _install_mock_httpx(monkeypatch, handler)
    info = client.admin_get_account(SecretStr("adm"), "alice@imbue.com")
    assert info.plan_name == "explorer"
    # The operator view carries the suspension state (what `account show` renders).
    assert info.suspended_at == "2026-08-22 00:00:00+00:00"
    assert info.suspended_reason == "abuse"
    client.admin_set_account_plan(SecretStr("adm"), "alice@imbue.com", "ally")
    client.admin_set_account_quota(SecretStr("adm"), "alice@imbue.com", "max_buckets", 60)
    assert seen == [
        "/admin/accounts/alice@imbue.com",
        "/admin/accounts/alice@imbue.com/plan",
        "/admin/accounts/alice@imbue.com/quota",
    ]


def test_admin_account_path_percent_encodes_reserved_email_characters(monkeypatch: pytest.MonkeyPatch) -> None:
    """An email with URL-reserved characters ('#', '?') stays one intact path segment.

    Without percent-encoding, '?' would start a query string and '#' a
    fragment, silently addressing the wrong path.
    """
    email = "al#i?ce@imbue.com"
    seen: list[httpx2.URL] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.url)
        return httpx2.Response(200, json={"plan_name": "ally", "entitlements": {}})

    client = _install_mock_httpx(monkeypatch, handler)
    client.admin_set_account_plan(SecretStr("adm"), email, "ally")
    assert len(seen) == 1
    # httpx2 exposes the percent-decoded path: the full email survives intact.
    assert seen[0].path == f"/admin/accounts/{email}/plan"
    assert seen[0].query == b""
    assert seen[0].fragment == ""


# Paid lists (admin-key authenticated)


def test_list_paid_domains_parses_and_sends_admin_key(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/paid/domains"
        assert request.url.params.get("paid_only") == "true"
        assert request.headers["authorization"] == "Bearer admin-key-xyz"
        return httpx2.Response(
            200,
            json=[
                {"domain": "imbue.com", "is_paid": True, "created_at": "t0", "updated_at": "t1"},
            ],
        )

    client = _install_mock_httpx(monkeypatch, handler)
    entries = client.list_paid_domains(SecretStr("admin-key-xyz"), paid_only=True)
    assert len(entries) == 1
    assert entries[0].value == "imbue.com"
    assert entries[0].is_paid is True


def test_list_paid_emails_maps_email_key_to_value(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/paid/emails"
        assert request.url.params.get("paid_only") == "false"
        return httpx2.Response(
            200,
            json=[{"email": "bob@gmail.com", "is_paid": False, "created_at": "t0", "updated_at": "t1"}],
        )

    client = _install_mock_httpx(monkeypatch, handler)
    entries = client.list_paid_emails(SecretStr("k"), paid_only=False)
    assert entries[0].value == "bob@gmail.com"
    assert entries[0].is_paid is False


def test_add_paid_domain_posts_value(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen["path"] = request.url.path
        seen["body"] = _json.loads(request.content)
        return httpx2.Response(200, json={"status": "added", "domain": "imbue.com"})

    client = _install_mock_httpx(monkeypatch, handler)
    result = client.add_paid_domain(SecretStr("k"), "Imbue.com")
    assert seen["path"] == "/paid/domains/add"
    assert seen["body"] == {"value": "Imbue.com"}
    assert result == {"status": "added", "domain": "imbue.com"}


def test_remove_paid_email_posts_value(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/paid/emails/remove"
        assert _json.loads(request.content) == {"value": "bob@gmail.com"}
        return httpx2.Response(200, json={"status": "removed", "email": "bob@gmail.com"})

    client = _install_mock_httpx(monkeypatch, handler)
    result = client.remove_paid_email(SecretStr("k"), "bob@gmail.com")
    assert result == {"status": "removed", "email": "bob@gmail.com"}


def test_paid_list_unauthenticated_raises_auth_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(401, json={"detail": "Invalid admin API key"})

    client = _install_mock_httpx(monkeypatch, handler)
    with pytest.raises(ImbueCloudAuthError):
        client.list_paid_domains(SecretStr("wrong"), paid_only=False)


# Transient-transport retry (_send)
#
# The connector is a scale-to-zero Modal app, so a call can fail at the transport
# layer (DNS / reset / connect-timeout) before any HTTP response. ``_send`` rides
# those out with a bounded retry and, on terminal failure, raises a clean domain
# error (never the raw httpx2 traceback). HTTP *status* errors are NOT transport
# errors and must not be retried. One helper installs a flaky ``httpx2.get`` so the
# monkeypatch ratchet counts a single occurrence across these tests.


def _install_flaky_httpx_get(
    monkeypatch: pytest.MonkeyPatch,
    fail_times: int,
    handler,
) -> tuple[ImbueCloudConnectorClient, dict]:
    transport = httpx2.MockTransport(handler)
    state = {"calls": 0}

    def _get(*args, **kwargs):
        state["calls"] += 1
        if state["calls"] <= fail_times:
            raise httpx2.ConnectError("[Errno -2] Name or service not known")
        with httpx2.Client(transport=transport) as inner:
            return inner.get(*args, **kwargs)

    monkeypatch.setattr(httpx2, "get", _get)
    return ImbueCloudConnectorClient(base_url=AnyUrl("https://example.com")), state


def test_send_retries_transient_transport_error_then_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"shares": []})

    client, state = _install_flaky_httpx_get(monkeypatch, fail_times=1, handler=handler)
    # One transport failure then a success: the retry rides it out and the call
    # returns normally rather than surfacing the blip.
    assert client.list_shares(SecretStr("tok")) == []
    assert state["calls"] == 2


def test_send_wraps_terminal_transport_error_cleanly(monkeypatch: pytest.MonkeyPatch) -> None:
    # The handler is never reached: every attempt fails at the transport layer.
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"shares": []})

    client, state = _install_flaky_httpx_get(monkeypatch, fail_times=99, handler=handler)
    with pytest.raises(ImbueCloudShareError) as exc_info:
        client.list_shares(SecretStr("tok"))
    # Retried up to the cap, then a clean domain error -- no raw traceback leaks
    # into the message that routes surface to API callers.
    assert state["calls"] == 3
    message = str(exc_info.value)
    assert "could not reach the imbue_cloud connector" in message
    assert "Traceback" not in message


def test_send_does_not_retry_http_status_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(500, text="boom")

    client, state = _install_flaky_httpx_get(monkeypatch, fail_times=0, handler=handler)
    # A 5xx is a response, not a transport error: it surfaces immediately via
    # ``_check`` without any retry.
    with pytest.raises(ImbueCloudShareError):
        client.list_shares(SecretStr("tok"))
    assert state["calls"] == 1


def test_a_401_after_a_transport_retry_logs_the_attempt_and_the_tokens_remaining_validity() -> None:
    """A 401 on a retried request names the attempt and how long the re-sent token had left, never the token."""
    calls: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        calls.append(request.url.path)
        if len(calls) == 1:
            raise httpx2.ReadTimeout("The read operation timed out", request=request)
        return httpx2.Response(401, json={"detail": "Invalid token"})

    client = ImbueCloudConnectorClient(base_url=AnyUrl("https://example.com"), transport=httpx2.MockTransport(handler))
    token = make_jwt_expiring_in(600)

    with capture_loguru(level="INFO") as log_output:
        with pytest.raises(ImbueCloudAuthError):
            client.list_workspaces(SecretStr(token))

    assert calls == ["/workspaces", "/workspaces"]
    log_text = log_output.getvalue()
    assert "imbue_cloud connector GET /workspaces answered 401 on attempt 2/3" in log_text
    seconds_left = [int(value) for value in re.findall(r"at the (?:first|refused) attempt: \+(\d+)s", log_text)]
    assert len(seconds_left) == 2, log_text
    assert all(590 <= value <= 600 for value in seconds_left), seconds_left
    assert "machine suspended between the two: no" in log_text
    assert token not in log_text


def test_a_401_on_a_retry_after_a_sleep_reports_the_suspension_and_the_expired_token() -> None:
    """A token that expired while the machine slept between attempts is the case the 401 line exists to spot."""
    calls: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        calls.append(request.url.path)
        if len(calls) == 1:
            raise httpx2.ReadTimeout("The read operation timed out", request=request)
        return httpx2.Response(401, json={"detail": "Invalid token"})

    first_attempt = read_clocks()
    # The wall clock ran an hour further than the monotonic one before the retry: a sleep.
    retry_after_a_sleep = ClockReading(
        wall_seconds=first_attempt.wall_seconds + 3600.0, monotonic_seconds=first_attempt.monotonic_seconds + 1.0
    )
    client = ImbueCloudConnectorClient(
        base_url=AnyUrl("https://example.com"),
        transport=httpx2.MockTransport(handler),
        clock_fn=iter((first_attempt, retry_after_a_sleep)).__next__,
    )

    with capture_loguru(level="INFO") as log_output:
        with pytest.raises(ImbueCloudAuthError):
            client.list_workspaces(SecretStr(make_jwt_expiring_in(600)))

    log_text = log_output.getvalue()
    assert "answered 401 on attempt 2/3" in log_text
    validity = re.search(r"at the first attempt: \+(\d+)s, at the refused attempt: -(\d+)s", log_text)
    assert validity is not None, log_text
    assert 590 <= int(validity.group(1)) <= 600
    assert 3000 <= int(validity.group(2)) <= 3010
    assert "machine suspended between the two: yes" in log_text


@pytest.mark.parametrize(
    "token",
    [
        pytest.param("opaque-token", id="opaque"),
        pytest.param(make_jwt_with_payload(b"[]"), id="unreadable_jwt_payload"),
    ],
)
def test_a_401_with_a_bearer_whose_expiry_cannot_be_read_still_raises_the_auth_error(token: str) -> None:
    """The 401 line reports such a bearer's validity as unknown, and logging it never replaces the auth error."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(401, json={"detail": "Invalid token"})

    client = ImbueCloudConnectorClient(base_url=AnyUrl("https://example.com"), transport=httpx2.MockTransport(handler))

    with capture_loguru(level="INFO") as log_output:
        with pytest.raises(ImbueCloudAuthError):
            client.list_workspaces(SecretStr(token))

    log_text = log_output.getvalue()
    assert "answered 401 on attempt 1/3" in log_text
    assert "validity left at the first attempt: unknown, at the refused attempt: unknown" in log_text


def test_get_workspace_retries_transient_transport_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """get_workspace is the start-poll target (one GET every few seconds for up
    to 20 minutes): one transport blip must be retried, not abort the wait."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/workspaces/00000000-0000-0000-0000-000000000042"
        return httpx2.Response(200, json=_workspace_entry("running"))

    client, state = _install_flaky_httpx_get(monkeypatch, fail_times=1, handler=handler)
    workspace = client.get_workspace(SecretStr("tok"), "00000000-0000-0000-0000-000000000042")
    assert workspace.status == WorkspaceStatus.RUNNING
    assert state["calls"] == 2


def test_list_hosts_retries_transient_transport_error_then_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    """The discovery read behind `mngr list`/`mngr create` must ride out a
    transport blip instead of surfacing "could not reach Imbue Cloud"."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/hosts"
        return httpx2.Response(200, json={"hosts": []})

    client, state = _install_flaky_httpx_get(monkeypatch, fail_times=1, handler=handler)
    assert client.list_hosts(SecretStr("tok")) == []
    assert state["calls"] == 2


def test_list_workspaces_retries_transient_transport_error_then_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/workspaces"
        return httpx2.Response(200, json=[_workspace_entry("running")])

    client, state = _install_flaky_httpx_get(monkeypatch, fail_times=1, handler=handler)
    workspaces = client.list_workspaces(SecretStr("tok"))
    assert [workspace.status for workspace in workspaces] == [WorkspaceStatus.RUNNING]
    assert state["calls"] == 2


def test_list_hosts_exhausted_retries_raise_the_typed_unreachable_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Terminal transport failure on the listings surfaces as ImbueCloudUnreachableError,
    the type the provider maps back to ProviderUnavailableError (the user-facing
    "could not reach Imbue Cloud" card)."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"hosts": []})

    client, state = _install_flaky_httpx_get(monkeypatch, fail_times=99, handler=handler)
    with pytest.raises(ImbueCloudUnreachableError) as exc_info:
        client.list_hosts(SecretStr("tok"))
    assert state["calls"] == 3
    assert "could not reach the imbue_cloud connector" in str(exc_info.value)


def test_auth_upstream_unavailable_503_raises_the_unreachable_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """The connector's structured auth-outage 503 reads like not reaching the connector, never like a sign-out."""
    call_count = 0

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal call_count
        call_count += 1
        return _auth_upstream_unavailable_response(
            "The authentication service answered 502 for /recipe/session/verify; retry shortly."
        )

    client = _install_mock_httpx(monkeypatch, handler)
    with pytest.raises(ImbueCloudUnreachableError, match="retry shortly"):
        client.list_workspaces(SecretStr("tok"))
    assert call_count == 1


def test_plain_503_without_the_structured_code_keeps_the_generic_connector_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(503, json={"detail": "some other outage"})

    client = _install_mock_httpx(monkeypatch, handler)
    with pytest.raises(ImbueCloudConnectorError) as exc_info:
        client.list_workspaces(SecretStr("tok"))
    assert not isinstance(exc_info.value, ImbueCloudUnreachableError)


def test_list_hosts_does_not_retry_auth_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 401 is a response, not a transport failure: fail fast with the auth type,
    exactly one request on the wire."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(401, json={"detail": "no token"})

    client, state = _install_flaky_httpx_get(monkeypatch, fail_times=0, handler=handler)
    with pytest.raises(ImbueCloudAuthError):
        client.list_hosts(SecretStr("tok"))
    assert state["calls"] == 1


def test_list_workspaces_does_not_retry_the_old_connector_404(monkeypatch: pytest.MonkeyPatch) -> None:
    """The old-connector fallback signal is status-based, so it must keep failing
    fast (one request) and keep its type -- callers use it to fall back to /hosts."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(404, json={"detail": "Not Found"})

    client, state = _install_flaky_httpx_get(monkeypatch, fail_times=0, handler=handler)
    with pytest.raises(WorkspacesEndpointUnavailableError):
        client.list_workspaces(SecretStr("tok"))
    assert state["calls"] == 1


# Modal 303 long-request redirects
#
# The connector is a Modal web function: a synchronous request that runs long
# is answered with ``303 See Other`` pointing at an attempt-token URL the
# client must GET to fetch the eventual result. Every call path must follow
# it, or a slow-but-successful operation reads as a failure.


def test_release_host_follows_modal_303_redirect_to_result(monkeypatch: pytest.MonkeyPatch) -> None:
    seen_paths: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen_paths.append(request.url.path)
        if request.url.path == "/hosts/db-1/release":
            assert request.method == "POST"
            return httpx2.Response(303, headers={"Location": "/attempts/tok-303"})
        assert request.url.path == "/attempts/tok-303"
        assert request.method == "GET"
        return httpx2.Response(200, json={"status": "released"})

    client = _install_mock_httpx(monkeypatch, handler)
    # A slow release that Modal parked behind an attempt URL still reads as
    # success -- before follow_redirects the bare 303 raised here.
    client.release_host(SecretStr("tok"), "db-1")
    assert seen_paths == ["/hosts/db-1/release", "/attempts/tok-303"]


# Profiling (_send's connector.request span and traceparent header)


def _connector_request_spans() -> list[dict[str, Any]]:
    return [event for event in drain_events() if event["ph"] == "X" and event["name"] == "connector.request"]


def test_send_carries_its_spans_traceparent_and_records_the_status_when_profiling(collecting_profiler: None) -> None:
    seen_headers: list[httpx2.Headers] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen_headers.append(request.headers)
        return httpx2.Response(200, json=[])

    assert _make_transport_client(handler).list_hosts(SecretStr("tok-profiled")) == []

    [span] = _connector_request_spans()
    [headers] = seen_headers
    assert span["args"] == {
        "method": "GET",
        "path": "/hosts",
        "attempt": 1,
        "trace_id": span["args"]["trace_id"],
        "span_id": span["args"]["span_id"],
        "status": 200,
    }
    assert parse_traceparent(headers[TRACEPARENT_HEADER]) == TraceContext(
        trace_id=span["args"]["trace_id"], span_id=span["args"]["span_id"]
    )
    # The bearer and client-id headers ride alongside, untouched by the merge.
    assert headers["Authorization"] == "Bearer tok-profiled"
    assert headers[CLIENT_ID_HEADER] == connector_client_module.get_client_identifier()


def test_send_omits_the_traceparent_header_while_profiling_is_off() -> None:
    seen_headers: list[httpx2.Headers] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen_headers.append(request.headers)
        return httpx2.Response(200, json=[])

    assert get_profiler().is_enabled is False
    assert _make_transport_client(handler).list_hosts(SecretStr("tok")) == []

    [headers] = seen_headers
    assert TRACEPARENT_HEADER not in headers
    assert headers["Authorization"] == "Bearer tok"


def test_send_records_one_connector_request_span_per_attempt(collecting_profiler: None) -> None:
    seen_traceparents: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen_traceparents.append(request.headers[TRACEPARENT_HEADER])
        if len(seen_traceparents) == 1:
            raise httpx2.ConnectError("simulated DNS failure", request=request)
        return httpx2.Response(200, json=[])

    # In a warm mngr child the command's root span encloses the connector calls; stand in for it here.
    with get_profiler().span("mngr imbue_cloud hosts list") as operation:
        assert _make_transport_client(handler).list_hosts(SecretStr("tok")) == []

    [failed_span, succeeded_span] = _connector_request_spans()
    assert failed_span["args"]["attempt"] == 1
    assert failed_span["args"]["error"] == "ConnectError"
    assert failed_span["args"]["is_failed"] is True
    assert "status" not in failed_span["args"]
    assert succeeded_span["args"]["attempt"] == 2
    assert succeeded_span["args"]["status"] == 200
    # Both attempts join the enclosing operation's trace, each under its own span id.
    assert {failed_span["args"]["trace_id"], succeeded_span["args"]["trace_id"]} == {operation.context.trace_id}
    assert failed_span["args"]["span_id"] != succeeded_span["args"]["span_id"]
    assert [parse_traceparent(value) for value in seen_traceparents] == [
        TraceContext(trace_id=span["args"]["trace_id"], span_id=span["args"]["span_id"])
        for span in (failed_span, succeeded_span)
    ]


def test_send_follows_modal_303_redirect_to_result() -> None:
    seen_paths: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen_paths.append(request.url.path)
        if request.url.path == "/workspaces/00000000-0000-0000-0000-000000000042":
            return httpx2.Response(303, headers={"Location": "/attempts/tok-303"})
        assert request.url.path == "/attempts/tok-303"
        assert request.method == "GET"
        return httpx2.Response(200, json=_workspace_entry("running"))

    client = ImbueCloudConnectorClient(base_url=AnyUrl("https://example.com"), transport=httpx2.MockTransport(handler))
    workspace = client.get_workspace(SecretStr("tok"), "00000000-0000-0000-0000-000000000042")
    assert workspace.status == WorkspaceStatus.RUNNING
    assert seen_paths == ["/workspaces/00000000-0000-0000-0000-000000000042", "/attempts/tok-303"]


def test_every_module_level_httpx_call_in_client_follows_redirects() -> None:
    """The client mixes ``_send``-routed calls with direct module-level httpx2
    calls, so "every connector call follows redirects" holds only if each
    direct call site carries the flag itself. A new endpoint written in the
    direct-call style without it would silently reintroduce the 303 bug for
    that endpoint, so pin the invariant over the module source."""
    tree = ast.parse(inspect.getsource(connector_client_module))
    lines_missing_follow_redirects: list[int] = []
    checked_call_count = 0
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        is_module_level_httpx_verb = (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id == "httpx2"
            and func.attr in ("get", "post", "put", "delete")
        )
        if not is_module_level_httpx_verb:
            continue
        checked_call_count += 1
        if "follow_redirects" not in {keyword.arg for keyword in node.keywords}:
            lines_missing_follow_redirects.append(node.lineno)
    # A floor well below the current count, purely to prove the scan matched
    # real call sites rather than passing vacuously after a refactor.
    assert checked_call_count >= 5
    assert lines_missing_follow_redirects == []


# Workspace sync methods


def _sync_record_json(host_id: str = "host-1", revision: int = 1) -> dict[str, object]:
    return {
        "host_id": host_id,
        "agent_id": "agent-1",
        "display_name": "ws",
        "color": None,
        "provider_kind": "lima",
        "hosting_device_id": "device-1",
        "device_label": "laptop",
        "state": "active",
        "restored_from_host_id": None,
        "encrypted_secrets": None,
        "revision": revision,
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:00+00:00",
    }


def test_list_sync_records_parses_records(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/sync/records"
        assert request.headers["authorization"] == "Bearer tok"
        return httpx2.Response(200, json={"records": [_sync_record_json()]})

    client = _install_mock_httpx(monkeypatch, handler)
    records = client.list_sync_records(SecretStr("tok"))
    assert len(records) == 1
    assert records[0].host_id == "host-1"
    assert records[0].state == "active"
    assert records[0].destroyed_at is None


def test_list_sync_records_with_shares_parses_the_shared_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/sync/records"
        return httpx2.Response(
            200,
            json={
                "records": [_sync_record_json(), {**_sync_record_json(host_id="host-2"), "agent_id": "agent-2"}],
                "shared_agent_ids": ["agent-2"],
            },
        )

    client = _install_mock_httpx(monkeypatch, handler)
    listing = client.list_sync_records_with_shares(SecretStr("tok"))
    assert [record.agent_id for record in listing.records] == ["agent-1", "agent-2"]
    assert listing.shared_agent_ids == ("agent-2",)
    # The exact JSON object `mngr imbue_cloud sync records pull` prints.
    dumped = listing.model_dump(mode="json")
    assert set(dumped) == {"records", "shared_agent_ids", "shared_with_me_matches"}
    assert dumped["shared_agent_ids"] == ["agent-2"]
    assert dumped["shared_with_me_matches"] is None
    assert [record["agent_id"] for record in dumped["records"]] == ["agent-1", "agent-2"]


def test_list_sync_records_with_shares_reports_no_shares_against_an_older_connector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _install_mock_httpx(
        monkeypatch, lambda request: httpx2.Response(200, json={"records": [_sync_record_json()]})
    )
    listing = client.list_sync_records_with_shares(SecretStr("tok"))
    assert len(listing.records) == 1
    assert listing.shared_agent_ids == ()


def test_list_sync_records_with_shares_rejects_a_malformed_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _install_mock_httpx(
        monkeypatch,
        lambda request: httpx2.Response(200, json={"records": [_sync_record_json()], "shared_agent_ids": "agent-1"}),
    )
    with pytest.raises(ImbueCloudSyncError):
        client.list_sync_records_with_shares(SecretStr("tok"))


def test_list_sync_records_keeps_the_server_destroyed_at_stamp(monkeypatch: pytest.MonkeyPatch) -> None:
    # The stamp must survive the strict (extra="forbid") transport model so
    # minds can age destroyed workspaces' backups against the server's clock.
    tombstone = {**_sync_record_json(), "state": "destroyed", "destroyed_at": "2026-07-01T00:00:00+00:00"}

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"records": [tombstone]})

    client = _install_mock_httpx(monkeypatch, handler)
    records = client.list_sync_records(SecretStr("tok"))
    assert records[0].destroyed_at == "2026-07-01T00:00:00+00:00"


def test_put_sync_record_uses_the_workspace_keyed_route(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "PUT"
        assert request.url.path == "/sync/records/by-workspace/agent-1"
        body = _json.loads(request.content)
        assert body["revision"] == 1
        return httpx2.Response(200, json=_sync_record_json())

    client = _install_mock_httpx(monkeypatch, handler)
    stored = client.put_sync_record(SecretStr("tok"), SyncWorkspaceRecord.model_validate(_sync_record_json()))
    assert stored.revision == 1


def test_put_sync_record_sends_only_the_fields_the_record_was_given(monkeypatch: pytest.MonkeyPatch) -> None:
    """The connector keeps its stored value for a field a request leaves out, and clears one sent as null."""
    sent_bodies: list[dict[str, object]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        sent_bodies.append(_json.loads(request.content))
        return httpx2.Response(200, json=_sync_record_json())

    client = _install_mock_httpx(monkeypatch, handler)
    given = {
        "host_id": "host-1",
        "agent_id": "agent-1",
        "display_name": "renamed",
        "provider_kind": "lima",
        "state": "active",
        "color": None,
        "revision": 2,
    }
    client.put_sync_record(SecretStr("tok"), SyncWorkspaceRecord.model_validate(given))

    assert sent_bodies == [given]


def test_put_sync_record_falls_back_to_the_host_route_on_an_older_connector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_paths: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen_paths.append(request.url.path)
        if request.url.path.startswith("/sync/records/by-workspace/"):
            return httpx2.Response(404, json={"detail": "Not Found"})
        return httpx2.Response(200, json=_sync_record_json())

    client = _install_mock_httpx(monkeypatch, handler)
    stored = client.put_sync_record(SecretStr("tok"), SyncWorkspaceRecord.model_validate(_sync_record_json()))
    assert stored.revision == 1
    assert seen_paths == ["/sync/records/by-workspace/agent-1", "/sync/records/host-1"]


def test_delete_sync_record_by_workspace_uses_the_workspace_keyed_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, str]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        calls.append((request.method, request.url.path))
        return httpx2.Response(200, json={"status": "deleted"})

    client = _install_mock_httpx(monkeypatch, handler)
    client.delete_sync_record_by_workspace(SecretStr("tok"), "agent-1")
    assert calls == [("DELETE", "/sync/records/by-workspace/agent-1")]


@pytest.mark.parametrize(("server_status", "is_kept"), [("retired", True), ("deleted", False)])
def test_retire_sync_record_by_workspace_asks_for_retirement_and_reports_whether_the_tombstone_was_kept(
    monkeypatch: pytest.MonkeyPatch, server_status: str, is_kept: bool
) -> None:
    calls: list[tuple[str, str]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        calls.append((request.method, request.url.path))
        return httpx2.Response(200, json={"status": server_status})

    client = _install_mock_httpx(monkeypatch, handler)
    assert client.retire_sync_record_by_workspace(SecretStr("tok"), "agent-1") is is_kept
    assert calls == [("POST", "/sync/records/by-workspace/agent-1/retire")]


def test_retire_sync_record_by_workspace_raises_instead_of_deleting_against_a_connector_without_the_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, str]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        calls.append((request.method, request.url.path))
        return httpx2.Response(404, json={"detail": "Not Found"})

    client = _install_mock_httpx(monkeypatch, handler)
    with pytest.raises(ImbueCloudSyncError):
        client.retire_sync_record_by_workspace(SecretStr("tok"), "agent-1")
    assert calls == [("POST", "/sync/records/by-workspace/agent-1/retire")]


def test_delete_sync_record_by_workspace_falls_back_via_the_listing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, str]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        calls.append((request.method, request.url.path))
        if request.method == "DELETE" and request.url.path.startswith("/sync/records/by-workspace/"):
            return httpx2.Response(404, json={"detail": "Not Found"})
        if request.method == "GET" and request.url.path == "/sync/records":
            return httpx2.Response(200, json={"records": [_sync_record_json()]})
        return httpx2.Response(200, json={"status": "deleted"})

    client = _install_mock_httpx(monkeypatch, handler)
    client.delete_sync_record_by_workspace(SecretStr("tok"), "agent-1")
    assert calls == [
        ("DELETE", "/sync/records/by-workspace/agent-1"),
        ("GET", "/sync/records"),
        ("DELETE", "/sync/records/host-1"),
    ]


def test_put_sync_record_conflict_carries_stored_row(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            409, json={"detail": {"message": "revision conflict", "stored": _sync_record_json(revision=4)}}
        )

    client = _install_mock_httpx(monkeypatch, handler)
    with pytest.raises(ImbueCloudSyncConflictError) as exc_info:
        client.put_sync_record(SecretStr("tok"), SyncWorkspaceRecord.model_validate(_sync_record_json()))
    assert exc_info.value.stored_record is not None
    assert exc_info.value.stored_record["revision"] == 4


def test_put_sync_record_agent_conflict_has_no_stored_row(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(409, json={"detail": {"message": "another ACTIVE record already exists"}})

    client = _install_mock_httpx(monkeypatch, handler)
    with pytest.raises(ImbueCloudSyncConflictError) as exc_info:
        client.put_sync_record(SecretStr("tok"), SyncWorkspaceRecord.model_validate(_sync_record_json()))
    assert exc_info.value.stored_record is None


def test_scrub_sync_secrets_returns_count(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/sync/scrub-secrets"
        return httpx2.Response(200, json={"scrubbed": 3})

    client = _install_mock_httpx(monkeypatch, handler)
    assert client.scrub_sync_secrets(SecretStr("tok")) == 3


# Account document methods


def _sync_document_json(doc_id: str = "conn-1", revision: int = 1, state: str = "active") -> dict[str, object]:
    return {
        "kind": "connection",
        "doc_id": doc_id,
        "metadata": {"backend": "aws", "alias": "work"},
        "encrypted_payload": None,
        "state": state,
        "revision": revision,
        "document_format": 1,
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:00+00:00",
        "deleted_at": None,
    }


def test_list_sync_documents_parses_documents_of_the_kind(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "GET"
        assert request.url.path == "/sync/documents/connection"
        assert request.headers["authorization"] == "Bearer tok"
        return httpx2.Response(
            200, json={"documents": [_sync_document_json(), _sync_document_json(doc_id="conn-2", state="deleted")]}
        )

    client = _install_mock_httpx(monkeypatch, handler)
    documents = client.list_sync_documents(SecretStr("tok"), "connection")
    assert [document.doc_id for document in documents] == ["conn-1", "conn-2"]
    assert documents[0].metadata == {"backend": "aws", "alias": "work"}
    assert documents[1].state == "deleted"


def test_list_sync_documents_tolerates_additive_server_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"documents": [{**_sync_document_json(), "added_later": True}]})

    client = _install_mock_httpx(monkeypatch, handler)
    documents = client.list_sync_documents(SecretStr("tok"), "connection")
    assert documents[0].doc_id == "conn-1"


def test_put_sync_document_sends_only_the_fields_set_on_the_document(monkeypatch: pytest.MonkeyPatch) -> None:
    seen_bodies: list[dict[str, object]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "PUT"
        assert request.url.path == "/sync/documents/connection/conn-1"
        seen_bodies.append(_json.loads(request.content))
        return httpx2.Response(200, json=_sync_document_json(revision=2))

    client = _install_mock_httpx(monkeypatch, handler)
    # A document built without encrypted_payload must not send the field (the
    # server then preserves the stored blob); an explicit None must send null.
    without_payload = SyncDocument(
        kind="connection", doc_id="conn-1", metadata={"alias": "renamed"}, state="active", revision=2
    )
    stored = client.put_sync_document(SecretStr("tok"), without_payload)
    assert stored.revision == 2
    with_null_payload = SyncDocument(
        kind="connection", doc_id="conn-1", metadata={}, encrypted_payload=None, state="active", revision=2
    )
    client.put_sync_document(SecretStr("tok"), with_null_payload)

    assert "encrypted_payload" not in seen_bodies[0]
    assert seen_bodies[0]["metadata"] == {"alias": "renamed"}
    assert seen_bodies[1]["encrypted_payload"] is None


def test_put_sync_document_conflict_carries_stored_row(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            409,
            json={
                "detail": {
                    "code": "revision_conflict",
                    "message": "revision conflict",
                    "stored": _sync_document_json(revision=4),
                }
            },
        )

    client = _install_mock_httpx(monkeypatch, handler)
    with pytest.raises(ImbueCloudSyncConflictError) as exc_info:
        client.put_sync_document(SecretStr("tok"), SyncDocument.model_validate(_sync_document_json()))
    assert str(exc_info.value) == "revision conflict"
    assert exc_info.value.stored_record is not None
    assert exc_info.value.stored_record["revision"] == 4


def test_put_sync_document_insert_at_wrong_revision_has_no_stored_row(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            409, json={"detail": {"code": "revision_conflict", "message": "revision conflict", "stored": None}}
        )

    client = _install_mock_httpx(monkeypatch, handler)
    with pytest.raises(ImbueCloudSyncConflictError) as exc_info:
        client.put_sync_document(SecretStr("tok"), SyncDocument.model_validate(_sync_document_json(revision=3)))
    assert exc_info.value.stored_record is None


def test_put_sync_document_maps_the_format_refusal_to_its_typed_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            409,
            json={
                "detail": {
                    "code": "document_format_too_new",
                    "message": "update the app to modify it",
                    "stored": _sync_document_json(),
                }
            },
        )

    client = _install_mock_httpx(monkeypatch, handler)
    with pytest.raises(ImbueCloudRecordFormatTooNewError) as exc_info:
        client.put_sync_document(SecretStr("tok"), SyncDocument.model_validate(_sync_document_json(revision=2)))
    assert str(exc_info.value) == "update the app to modify it"
    assert exc_info.value.stored_record == _sync_document_json()


def test_put_sync_document_maps_the_limit_refusal_to_its_typed_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            409,
            json={"detail": {"code": "document_limit_exceeded", "message": "too many connections", "limit": 500}},
        )

    client = _install_mock_httpx(monkeypatch, handler)
    with pytest.raises(ImbueCloudDocumentLimitError) as exc_info:
        client.put_sync_document(SecretStr("tok"), SyncDocument.model_validate(_sync_document_json()))
    assert str(exc_info.value) == "too many connections"
    assert exc_info.value.limit == 500


def test_delete_sync_document_returns_the_stored_tombstone(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "DELETE"
        assert request.url.path == "/sync/documents/connection/conn-1"
        return httpx2.Response(
            200, json={**_sync_document_json(revision=2, state="deleted"), "deleted_at": "2026-07-01"}
        )

    client = _install_mock_httpx(monkeypatch, handler)
    tombstone = client.delete_sync_document(SecretStr("tok"), "connection", "conn-1")
    assert tombstone.state == "deleted"
    assert tombstone.revision == 2
    assert tombstone.deleted_at == "2026-07-01"


def test_delete_sync_document_distinguishes_a_missing_document_from_an_old_connector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def structured_handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(404, json={"detail": {"code": "document_not_found", "message": "no such document"}})

    client = _install_mock_httpx(monkeypatch, structured_handler)
    with pytest.raises(ImbueCloudDocumentNotFoundError) as exc_info:
        client.delete_sync_document(SecretStr("tok"), "connection", "conn-1")
    assert str(exc_info.value) == "no such document"

    def bare_handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(404, json={"detail": "Not Found"})

    old_connector_client = _install_mock_httpx(monkeypatch, bare_handler)
    with pytest.raises(ImbueCloudSyncError):
        old_connector_client.delete_sync_document(SecretStr("tok"), "connection", "conn-1")


def test_sync_documents_auth_error_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(401, json={"detail": "Invalid token"})

    client = _install_mock_httpx(monkeypatch, handler)
    with pytest.raises(ImbueCloudAuthError):
        client.list_sync_documents(SecretStr("tok"), "connection")


def test_get_key_bundle_returns_none_on_404(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(404, json={"detail": "No key bundle stored for this account"})

    client = _install_mock_httpx(monkeypatch, handler)
    assert client.get_key_bundle(SecretStr("tok")) is None


def test_key_bundle_round_trip(monkeypatch: pytest.MonkeyPatch) -> None:
    bundle_json = {
        "kdf_salt": "c2FsdHNhbHRzYWx0c2FsdA==",
        "kdf_time_cost": 3,
        "kdf_memory_kib": 65536,
        "kdf_parallelism": 4,
        "wrapped_dek": "d3JhcHBlZA==",
        "key_epoch": 1,
        "updated_at": "2026-01-01T00:00:00+00:00",
    }

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.method == "PUT":
            body = _json.loads(request.content)
            assert body["wrapped_dek"] == bundle_json["wrapped_dek"]
            return httpx2.Response(200, json={"status": "ok"})
        if request.method == "GET":
            return httpx2.Response(200, json=bundle_json)
        return httpx2.Response(200, json={"status": "deleted"})

    client = _install_mock_httpx(monkeypatch, handler)
    client.put_key_bundle(SecretStr("tok"), SyncKeyBundle.model_validate(bundle_json))
    fetched = client.get_key_bundle(SecretStr("tok"))
    assert fetched is not None
    assert fetched.key_epoch == 1
    client.delete_key_bundle(SecretStr("tok"))


def test_sync_records_auth_error_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(401, json={"detail": "Invalid token"})

    client = _install_mock_httpx(monkeypatch, handler)
    with pytest.raises(ImbueCloudAuthError):
        client.list_sync_records(SecretStr("bad"))


# The account's data key (the default key, the bundle's conditions, sealed blobs, the rekey)

_KEY_CHECK = "a2V5LWNoZWNrLXZhbHVlLW9mLXRoZS1kYXRhLWtleS0zMg=="
# A wrapped key whose base64 holds every character a query string would mangle unencoded.
_WRAPPED_DEK_WITH_RESERVED_CHARACTERS = "d3Jh+cHBl/ZA=="


def _key_bundle_json() -> dict[str, object]:
    return {
        "kdf_salt": "c2FsdHNhbHRzYWx0c2FsdA==",
        "kdf_time_cost": 3,
        "kdf_memory_kib": 65536,
        "kdf_parallelism": 4,
        "wrapped_dek": "d3JhcHBlZA==",
        "key_epoch": 1,
        "updated_at": "2026-01-01T00:00:00+00:00",
    }


def _data_key_refusal(code: str, **named: object) -> httpx2.Response:
    return httpx2.Response(409, json={"detail": {"code": code, "message": f"refused: {code}", **named}})


def test_get_key_bundle_parses_a_bundle_with_and_without_a_key_check() -> None:
    answers = [_key_bundle_json(), {**_key_bundle_json(), "key_check": _KEY_CHECK}]
    client = _make_transport_client(lambda request: httpx2.Response(200, json=answers.pop(0)))

    without_check = client.get_key_bundle(SecretStr("tok"))
    with_check = client.get_key_bundle(SecretStr("tok"))

    assert without_check is not None and without_check.key_check is None
    assert with_check is not None and with_check.key_check == _KEY_CHECK


def test_put_key_bundle_sends_the_key_check_it_was_given() -> None:
    seen_bodies: list[dict[str, object]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen_bodies.append(_json.loads(request.content))
        return httpx2.Response(200, json={"status": "ok"})

    client = _make_transport_client(handler)
    client.put_key_bundle(
        SecretStr("tok"), SyncKeyBundle.model_validate({**_key_bundle_json(), "key_check": _KEY_CHECK})
    )
    client.put_key_bundle(SecretStr("tok"), SyncKeyBundle.model_validate(_key_bundle_json()))

    assert seen_bodies[0]["key_check"] == _KEY_CHECK
    # A bundle that names no check value must store none, which a null does as well as an absent member.
    assert seen_bodies[1].get("key_check") is None


def test_put_key_bundle_sends_no_condition_unless_asked() -> None:
    seen_queries: list[bytes] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen_queries.append(request.url.query)
        return httpx2.Response(200, json={"status": "ok"})

    _make_transport_client(handler).put_key_bundle(SecretStr("tok"), SyncKeyBundle.model_validate(_key_bundle_json()))

    assert seen_queries == [b""]


def test_put_key_bundle_create_only_sends_if_absent_and_types_the_refusal() -> None:
    seen_queries: list[bytes] = []
    answers = [httpx2.Response(200, json={"status": "ok"}), _data_key_refusal("bundle_exists")]

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "PUT"
        assert request.url.path == "/sync/bundle"
        seen_queries.append(request.url.query)
        return answers.pop(0)

    client = _make_transport_client(handler)
    bundle = SyncKeyBundle.model_validate(_key_bundle_json())
    client.put_key_bundle(SecretStr("tok"), bundle, is_create_only=True)
    with pytest.raises(ImbueCloudKeyBundleExistsError) as exc_info:
        client.put_key_bundle(SecretStr("tok"), bundle, is_create_only=True)

    assert seen_queries == [b"if_absent=true", b"if_absent=true"]
    assert str(exc_info.value) == "refused: bundle_exists"
    assert exc_info.value.code == "bundle_exists"


def test_put_key_bundle_sends_the_expected_wrapped_key_percent_encoded_and_types_the_refusal() -> None:
    seen_urls: list[httpx2.URL] = []
    answers = [httpx2.Response(200, json={"status": "ok"}), _data_key_refusal("bundle_changed")]

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen_urls.append(request.url)
        return answers.pop(0)

    client = _make_transport_client(handler)
    bundle = SyncKeyBundle.model_validate(_key_bundle_json())
    client.put_key_bundle(SecretStr("tok"), bundle, expected_wrapped_dek=_WRAPPED_DEK_WITH_RESERVED_CHARACTERS)
    with pytest.raises(ImbueCloudKeyBundleChangedError) as exc_info:
        client.put_key_bundle(SecretStr("tok"), bundle, expected_wrapped_dek=_WRAPPED_DEK_WITH_RESERVED_CHARACTERS)

    # A "+" left bare would reach the connector as a space, and the comparison would never match.
    assert seen_urls[0].query == b"if_wrapped_dek=d3Jh%2BcHBl%2FZA%3D%3D"
    assert seen_urls[0].params["if_wrapped_dek"] == _WRAPPED_DEK_WITH_RESERVED_CHARACTERS
    assert exc_info.value.code == "bundle_changed"


def test_a_conditional_bundle_write_is_not_sent_again_after_a_read_error() -> None:
    attempts: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        attempts.append(request.url.query.decode())
        raise httpx2.ReadError("connection reset after the request was sent")

    client = _make_transport_client(handler)
    with pytest.raises(ImbueCloudSyncError, match="could not reach"):
        client.put_key_bundle(SecretStr("tok"), SyncKeyBundle.model_validate(_key_bundle_json()), is_create_only=True)

    # A second attempt would meet the bundle its own first attempt stored and be refused as bundle_exists.
    assert attempts == ["if_absent=true"]


def test_get_default_key_returns_the_key_the_connector_derives() -> None:
    default_key = "ZGVmYXVsdC1rZXktb2YtdGhlLWFjY291bnQtMzItYnl0ZXM="

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "GET"
        assert request.url.path == "/sync/default-key"
        assert request.headers["authorization"] == "Bearer tok"
        return httpx2.Response(200, json={"default_key": default_key}, headers={"Cache-Control": "no-store"})

    answer = _make_transport_client(handler).get_default_key(SecretStr("tok"))

    assert answer.default_key.get_secret_value() == default_key
    # The key never appears where a model is printed or logged.
    assert default_key not in repr(answer)


def test_get_default_key_types_the_refusal_of_a_connector_with_no_secret() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            503,
            json={
                "detail": {
                    "code": "default_key_unavailable",
                    "message": "This server cannot derive the account's default key.",
                }
            },
        )

    with pytest.raises(ImbueCloudDefaultKeyUnavailableError) as exc_info:
        _make_transport_client(handler).get_default_key(SecretStr("tok"))
    assert str(exc_info.value) == "This server cannot derive the account's default key."
    assert exc_info.value.code == "default_key_unavailable"


def test_get_default_key_keeps_an_auth_outage_apart_from_a_missing_secret() -> None:
    client = _make_transport_client(lambda request: _auth_upstream_unavailable_response("core down"))

    with pytest.raises(ImbueCloudUnreachableError):
        client.get_default_key(SecretStr("tok"))


def test_get_default_key_quotes_nothing_of_an_answer_it_cannot_read() -> None:
    client = _make_transport_client(lambda request: httpx2.Response(200, json={"default_key": ["not-a-string-7741"]}))

    with pytest.raises(ImbueCloudSyncError) as exc_info:
        client.get_default_key(SecretStr("tok"))
    assert "default_key" in str(exc_info.value)
    assert "not-a-string-7741" not in str(exc_info.value)


def _sealed_blobs_json() -> dict[str, object]:
    return {
        "records": [
            {
                "workspace_id": "agent-1",
                "revision": 7,
                "provider_kind": "imbue_cloud_alice",
                "encrypted_secrets": "c2VhbGVkLXJlY29yZA==",
            }
        ],
        "documents": [
            {"kind": "connection", "doc_id": "conn-1", "revision": 3, "encrypted_payload": "c2VhbGVkLWRvYw=="}
        ],
    }


def test_list_sealed_blobs_parses_every_row_the_connector_lists() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "GET"
        assert request.url.path == "/sync/sealed-blobs"
        return httpx2.Response(200, json={**_sealed_blobs_json(), "added_later": True})

    sealed_blobs = _make_transport_client(handler).list_sealed_blobs(SecretStr("tok"))

    # The exact JSON object `mngr imbue_cloud sync sealed-blobs` prints.
    assert sealed_blobs.model_dump(mode="json") == _sealed_blobs_json()


def test_list_sealed_blobs_accepts_an_account_that_holds_none() -> None:
    client = _make_transport_client(lambda request: httpx2.Response(200, json={"records": [], "documents": []}))

    sealed_blobs = client.list_sealed_blobs(SecretStr("tok"))

    assert sealed_blobs.records == ()
    assert sealed_blobs.documents == ()


@pytest.mark.parametrize(
    "body",
    [
        {"records": []},
        {"records": [{"workspace_id": "agent-1", "revision": 7}], "documents": []},
    ],
    ids=["a_member_missing", "one_entry_unreadable"],
)
def test_list_sealed_blobs_raises_rather_than_answer_a_partial_listing(body: dict[str, object]) -> None:
    """A row missing from the listing would be a row a rekey leaves under the old key."""
    client = _make_transport_client(lambda request: httpx2.Response(200, json=body))

    with pytest.raises(ImbueCloudSyncError, match="GET /sync/sealed-blobs"):
        client.list_sealed_blobs(SecretStr("tok"))


def _rekey_request_json() -> dict[str, object]:
    return {
        "expected_wrapped_dek": None,
        "bundle": {**_key_bundle_json(), "key_check": _KEY_CHECK},
        "records": [{"workspace_id": "agent-1", "revision": 7, "encrypted_secrets": "cmVzZWFsZWQ="}],
        "documents": [{"kind": "connection", "doc_id": "conn-1", "revision": 3, "encrypted_payload": None}],
    }


def test_rekey_account_sends_the_request_whole_and_returns_the_replaced_rows() -> None:
    seen_bodies: list[dict[str, object]] = []
    answer = {
        "records": [{"workspace_id": "agent-1", "revision": 8}],
        "documents": [{"kind": "connection", "doc_id": "conn-2", "revision": 5}],
    }

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "POST"
        assert request.url.path == "/sync/rekey"
        seen_bodies.append(_json.loads(request.content))
        return httpx2.Response(200, json=answer)

    result = _make_transport_client(handler).rekey_account(
        SecretStr("tok"), SyncRekeyRequest.model_validate(_rekey_request_json())
    )

    # Every member rides the request, the nulls included: each of them means something to the connector.
    assert seen_bodies == [_rekey_request_json()]
    assert result.model_dump(mode="json") == answer


def test_rekey_account_sends_a_null_bundle_to_leave_the_account_with_none() -> None:
    seen_bodies: list[dict[str, object]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen_bodies.append(_json.loads(request.content))
        return httpx2.Response(200, json={"records": [], "documents": []})

    request = SyncRekeyRequest.model_validate(
        {"expected_wrapped_dek": "d3JhcHBlZA==", "bundle": None, "records": [], "documents": []}
    )
    result = _make_transport_client(handler).rekey_account(SecretStr("tok"), request)

    assert seen_bodies == [{"expected_wrapped_dek": "d3JhcHBlZA==", "bundle": None, "records": [], "documents": []}]
    assert result.records == ()
    assert result.documents == ()


def test_rekey_account_sends_the_sealing_key_check_of_a_request_that_names_its_key() -> None:
    seen_bodies: list[dict[str, object]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen_bodies.append(_json.loads(request.content))
        return httpx2.Response(200, json={"records": [], "documents": []})

    client = _make_transport_client(handler)
    naming_its_key = {**_rekey_request_json(), "sealing_key_check": _KEY_CHECK}
    client.rekey_account(SecretStr("tok"), SyncRekeyRequest.model_validate(naming_its_key))
    client.rekey_account(SecretStr("tok"), SyncRekeyRequest.model_validate(_rekey_request_json()))
    client.rekey_account(
        SecretStr("tok"), SyncRekeyRequest.model_validate({**_rekey_request_json(), "sealing_key_check": None})
    )

    # A request that names no key carries no member, whether it left the member out or gave it as null.
    assert seen_bodies == [naming_its_key, _rekey_request_json(), _rekey_request_json()]


def test_rekey_account_types_a_changed_bundle() -> None:
    client = _make_transport_client(lambda request: _data_key_refusal("bundle_changed"))

    with pytest.raises(ImbueCloudKeyBundleChangedError) as exc_info:
        client.rekey_account(SecretStr("tok"), SyncRekeyRequest.model_validate(_rekey_request_json()))
    assert str(exc_info.value) == "refused: bundle_changed"


def test_rekey_account_types_blobs_sealed_under_a_key_the_account_is_not_left_with() -> None:
    client = _make_transport_client(lambda request: _data_key_refusal("key_not_current"))
    request = SyncRekeyRequest.model_validate({**_rekey_request_json(), "sealing_key_check": _KEY_CHECK})

    with pytest.raises(ImbueCloudKeyNotCurrentError) as exc_info:
        client.rekey_account(SecretStr("tok"), request)
    assert type(exc_info.value) is ImbueCloudKeyNotCurrentError
    assert exc_info.value.code == "key_not_current"
    assert str(exc_info.value) == "refused: key_not_current"


@pytest.mark.parametrize(
    ("code", "error_cls"),
    [
        ("blobs_changed", ImbueCloudSealedBlobsChangedError),
        ("master_password_required", ImbueCloudMasterPasswordRequiredError),
    ],
)
def test_rekey_account_types_a_refusal_over_sealed_blobs_and_carries_the_rows_it_names(
    code: str, error_cls: type[ImbueCloudSealedBlobsRefusedError]
) -> None:
    client = _make_transport_client(
        lambda request: _data_key_refusal(
            code,
            records=[{"workspace_id": "agent-1"}, {"workspace_id": "agent-2", "added_later": True}],
            documents=[{"kind": "connection", "doc_id": "conn-1"}],
        )
    )

    with pytest.raises(error_cls) as exc_info:
        client.rekey_account(SecretStr("tok"), SyncRekeyRequest.model_validate(_rekey_request_json()))
    assert type(exc_info.value) is error_cls
    assert exc_info.value.code == code
    assert str(exc_info.value) == f"refused: {code}"
    assert exc_info.value.workspace_ids == ("agent-1", "agent-2")
    assert exc_info.value.document_keys == (("connection", "conn-1"),)


def test_a_sealed_blob_refusal_skips_the_named_rows_it_cannot_read() -> None:
    client = _make_transport_client(
        lambda request: _data_key_refusal(
            "blobs_changed",
            records=[{"workspace_id": "agent-1"}, {"agent_id": "agent-2"}, "agent-3"],
            documents=[{"kind": "connection"}, {"kind": "connection", "doc_id": "conn-1"}],
        )
    )

    with capture_loguru(level="WARNING") as log_output:
        with pytest.raises(ImbueCloudSealedBlobsChangedError) as exc_info:
            client.rekey_account(SecretStr("tok"), SyncRekeyRequest.model_validate(_rekey_request_json()))

    assert exc_info.value.workspace_ids == ("agent-1",)
    assert exc_info.value.document_keys == (("connection", "conn-1"),)
    assert log_output.getvalue().count("Skipped an unreadable") == 3


def test_rekey_account_is_not_sent_again_after_a_read_error() -> None:
    attempt_count = 0

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal attempt_count
        attempt_count += 1
        raise httpx2.ReadError("connection reset after the request was sent")

    client = _make_transport_client(handler)
    with pytest.raises(ImbueCloudSyncError, match="could not reach"):
        client.rekey_account(SecretStr("tok"), SyncRekeyRequest.model_validate(_rekey_request_json()))

    # A second attempt would meet the bundle its own first attempt stored and be refused as bundle_changed.
    assert attempt_count == 1


def test_rekey_account_reports_an_answer_it_cannot_read_as_accepted() -> None:
    client = _make_transport_client(lambda request: httpx2.Response(200, json={"records": [{"revision": 8}]}))

    with pytest.raises(ImbueCloudSyncError, match="accepted the request"):
        client.rekey_account(SecretStr("tok"), SyncRekeyRequest.model_validate(_rekey_request_json()))


def test_put_sync_record_sends_the_sealing_key_check_of_a_push() -> None:
    seen_bodies: list[dict[str, object]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen_bodies.append(_json.loads(request.content))
        return httpx2.Response(200, json=_sync_record_json(revision=2))

    client = _make_transport_client(handler)
    given = {
        "host_id": "host-1",
        "agent_id": "agent-1",
        "provider_kind": "imbue_cloud_alice",
        "state": "active",
        "revision": 2,
        "encrypted_secrets": "c2VhbGVk",
    }
    stored = client.put_sync_record(
        SecretStr("tok"), SyncWorkspaceRecordPush.model_validate({**given, "sealing_key_check": _KEY_CHECK})
    )
    client.put_sync_record(SecretStr("tok"), SyncWorkspaceRecordPush.model_validate(given))

    assert seen_bodies == [{**given, "sealing_key_check": _KEY_CHECK}, given]
    # The connector never answers the member, and the stored record has no place for it.
    assert "sealing_key_check" not in stored.model_dump(mode="json")


def test_put_sync_document_sends_the_sealing_key_check_of_a_push() -> None:
    seen_bodies: list[dict[str, object]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen_bodies.append(_json.loads(request.content))
        return httpx2.Response(200, json=_sync_document_json())

    given = {
        "kind": "connection",
        "doc_id": "conn-1",
        "metadata": {"alias": "work"},
        "encrypted_payload": "c2VhbGVk",
        "state": "active",
        "revision": 1,
        "sealing_key_check": _KEY_CHECK,
    }
    stored = _make_transport_client(handler).put_sync_document(
        SecretStr("tok"), SyncDocumentPush.model_validate(given)
    )

    assert seen_bodies == [given]
    assert "sealing_key_check" not in stored.model_dump(mode="json")


@pytest.mark.parametrize(
    ("code", "error_cls"),
    [
        ("key_not_current", ImbueCloudKeyNotCurrentError),
        ("master_password_required", ImbueCloudMasterPasswordRequiredError),
    ],
)
def test_a_record_or_document_push_types_a_blob_that_does_not_fit_the_accounts_key(
    code: str, error_cls: type[ImbueCloudDataKeyError]
) -> None:
    client = _make_transport_client(lambda request: _data_key_refusal(code))
    record = SyncWorkspaceRecordPush.model_validate({**_sync_record_json(), "encrypted_secrets": "c2VhbGVk"})
    document = SyncDocumentPush.model_validate({**_sync_document_json(), "encrypted_payload": "c2VhbGVk"})

    for push in (
        lambda: client.put_sync_record(SecretStr("tok"), record),
        lambda: client.put_sync_document(SecretStr("tok"), document),
    ):
        with pytest.raises(error_cls) as exc_info:
            push()
        # Not a revision conflict: a caller that merged and retried would send the same blob again.
        assert not isinstance(exc_info.value, ImbueCloudSyncConflictError)
        assert type(exc_info.value) is error_cls
        assert exc_info.value.code == code
        assert str(exc_info.value) == f"refused: {code}"


def test_a_write_refused_for_want_of_a_master_password_names_no_rows() -> None:
    client = _make_transport_client(lambda request: _data_key_refusal("master_password_required"))

    with pytest.raises(ImbueCloudMasterPasswordRequiredError) as exc_info:
        client.put_sync_document(SecretStr("tok"), SyncDocumentPush.model_validate(_sync_document_json()))
    assert exc_info.value.workspace_ids == ()
    assert exc_info.value.document_keys == ()


# create_litellm_key_rotating_on_exists


class _RotationScriptedConnectorClient(ImbueCloudConnectorClient):
    """Concrete fake for the rotation helper: scripted create failures, canned key list."""

    existing_keys: list[LiteLLMKeyInfo] = Field(default_factory=list)
    alias_exists_failure_count: int = Field(
        default=0, description="How many leading creates fail on the unique-alias constraint"
    )
    create_call_count: int = Field(default=0, description="Creates attempted so far")
    list_call_count: int = Field(default=0, description="List calls so far")
    deleted_key_ids: list[str] = Field(default_factory=list)

    def create_litellm_key(
        self,
        access_token: SecretStr,
        key_alias: str | None,
        max_budget: float | None,
        budget_duration: str | None,
        metadata: dict[str, str] | None,
    ) -> LiteLLMKeyMaterial:
        self.create_call_count += 1
        if self.create_call_count <= self.alias_exists_failure_count:
            raise ImbueCloudKeyError(
                f"Key creation failed (400): LiteLLM error: Key with alias '{key_alias}' already exists. "
                "Unique key aliases across all keys are required."
            )
        return LiteLLMKeyMaterial(key=SecretStr("sk-rotated"), base_url=AnyUrl("https://llm.example.com"))

    def list_litellm_keys(self, access_token: SecretStr) -> list[LiteLLMKeyInfo]:
        self.list_call_count += 1
        return list(self.existing_keys)

    def delete_litellm_key(self, access_token: SecretStr, key_id: str) -> None:
        self.deleted_key_ids.append(key_id)


def test_rotating_create_deletes_only_the_matching_alias_and_recreates() -> None:
    client = _RotationScriptedConnectorClient(
        base_url=AnyUrl("https://example.com"),
        alias_exists_failure_count=1,
        existing_keys=[
            LiteLLMKeyInfo(token="hash-other", key_alias="workspace-host-other"),
            LiteLLMKeyInfo(token="hash-abc", key_alias="workspace-host-abc"),
        ],
    )

    material = create_litellm_key_rotating_on_exists(
        client=client,
        access_token=SecretStr("tok"),
        key_alias="workspace-host-abc",
        max_budget=100.0,
        budget_duration="1d",
        metadata={"workspace_host_id": "host-abc"},
    )

    assert material.key.get_secret_value() == "sk-rotated"
    assert client.deleted_key_ids == ["hash-abc"]
    assert client.create_call_count == 2
    assert client.list_call_count == 1


def test_rotating_create_returns_directly_when_the_alias_is_free() -> None:
    client = _RotationScriptedConnectorClient(base_url=AnyUrl("https://example.com"))

    material = create_litellm_key_rotating_on_exists(
        client=client,
        access_token=SecretStr("tok"),
        key_alias="workspace-host-abc",
        max_budget=None,
        budget_duration=None,
        metadata=None,
    )

    assert material.key.get_secret_value() == "sk-rotated"
    assert client.create_call_count == 1
    assert client.list_call_count == 0
    assert client.deleted_key_ids == []


class _AlwaysFailingCreateConnectorClient(_RotationScriptedConnectorClient):
    """Fake whose create always fails with a non-alias error (transport, 5xx, ...)."""

    def create_litellm_key(
        self,
        access_token: SecretStr,
        key_alias: str | None,
        max_budget: float | None,
        budget_duration: str | None,
        metadata: dict[str, str] | None,
    ) -> LiteLLMKeyMaterial:
        self.create_call_count += 1
        raise ImbueCloudKeyError("Key creation HTTP request failed: connection reset")


def test_rotating_create_propagates_unrelated_create_errors_without_rotating() -> None:
    client = _AlwaysFailingCreateConnectorClient(base_url=AnyUrl("https://example.com"))

    with pytest.raises(ImbueCloudKeyError, match="HTTP request failed"):
        create_litellm_key_rotating_on_exists(
            client=client,
            access_token=SecretStr("tok"),
            key_alias="workspace-host-abc",
            max_budget=None,
            budget_duration=None,
            metadata=None,
        )

    assert client.list_call_count == 0
    assert client.deleted_key_ids == []


def test_rotating_create_errors_when_no_listable_key_matches_the_alias() -> None:
    # The alias is taken but not listable under this account (e.g. it belongs
    # to another account): fail with a clear message, delete nothing.
    client = _RotationScriptedConnectorClient(
        base_url=AnyUrl("https://example.com"),
        alias_exists_failure_count=1,
        existing_keys=[LiteLLMKeyInfo(token="hash-other", key_alias="workspace-host-other")],
    )

    with pytest.raises(ImbueCloudKeyError, match="already taken"):
        create_litellm_key_rotating_on_exists(
            client=client,
            access_token=SecretStr("tok"),
            key_alias="workspace-host-abc",
            max_budget=None,
            budget_duration=None,
            metadata=None,
        )

    assert client.deleted_key_ids == []
    assert client.create_call_count == 1


# Shares (self-hosted relays)

_SHARE_HOST_ID = "host-" + "a" * 32
_SHARE_DOMAIN = _SHARE_HOST_ID + "." + "b" * 32 + ".us1.imbueminds.com"


def test_create_share_parses_token_and_domain(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/shares"
        assert _json.loads(request.content) == {"host_id": _SHARE_HOST_ID}
        assert request.headers["authorization"] == "Bearer tok"
        return httpx2.Response(
            200,
            json={
                "host_id": _SHARE_HOST_ID,
                "workspace_domain": _SHARE_DOMAIN,
                "region": "us1",
                "relay_endpoints": [{"relay_id": "relay-" + "1" * 16, "endpoint": "relay-us1.infra.imbue.com:7000"}],
                "relay_token": "secret-relay-token",
                "chrome_origin": "https://minds.example.com",
            },
        )

    client = _install_mock_httpx(monkeypatch, handler)

    info = client.create_share(SecretStr("tok"), _SHARE_HOST_ID)

    assert info.workspace_domain == _SHARE_DOMAIN
    assert info.region == "us1"
    assert info.state == "active"
    assert [entry.endpoint for entry in info.relay_endpoints] == ["relay-us1.infra.imbue.com:7000"]
    assert info.relay_endpoints[0].relay_id == "relay-" + "1" * 16
    assert info.relay_token is not None
    assert info.relay_token.get_secret_value() == "secret-relay-token"
    assert info.chrome_origin == "https://minds.example.com"


def test_create_share_defaults_chrome_origin_to_none_when_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    # A connector that predates the field (or a tier with no hosted chrome)
    # sends nothing; callers use None to fall back to the connector origin.
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/shares"
        return httpx2.Response(
            200,
            json={
                "host_id": _SHARE_HOST_ID,
                "workspace_domain": _SHARE_DOMAIN,
                "region": "us1",
                "relay_endpoints": [],
                "relay_token": "secret-relay-token",
            },
        )

    client = _install_mock_httpx(monkeypatch, handler)

    info = client.create_share(SecretStr("tok"), _SHARE_HOST_ID)

    assert info.chrome_origin is None


def test_create_share_sends_preferred_region(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/shares"
        assert _json.loads(request.content) == {"host_id": _SHARE_HOST_ID, "preferred_region": "us2"}
        return httpx2.Response(
            200,
            json={
                "host_id": _SHARE_HOST_ID,
                "workspace_domain": _SHARE_DOMAIN,
                "region": "us2",
                "relay_endpoints": [{"relay_id": "relay-" + "2" * 16, "endpoint": "relay-us2.infra.imbue.com:7000"}],
                "relay_token": "secret-relay-token",
            },
        )

    client = _install_mock_httpx(monkeypatch, handler)

    info = client.create_share(SecretStr("tok"), _SHARE_HOST_ID, preferred_region="us2")

    assert info.region == "us2"


def test_create_share_sends_workspace_id(monkeypatch: pytest.MonkeyPatch) -> None:
    workspace_id = "agent-" + "c" * 32

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/shares"
        # The workspace id must ride the body: dropping it silently downgrades
        # the share to the legacy host-keyed flow (host-id-led domain that
        # does not follow the workspace across machines).
        assert _json.loads(request.content) == {"host_id": _SHARE_HOST_ID, "workspace_id": workspace_id}
        return httpx2.Response(
            200,
            json={
                "host_id": _SHARE_HOST_ID,
                "workspace_id": workspace_id,
                "workspace_domain": _SHARE_DOMAIN,
                "region": "us1",
                "relay_endpoints": [{"relay_id": "relay-" + "1" * 16, "endpoint": "relay-us1.infra.imbue.com:7000"}],
                "relay_token": "secret-relay-token",
            },
        )

    client = _install_mock_httpx(monkeypatch, handler)

    info = client.create_share(SecretStr("tok"), _SHARE_HOST_ID, workspace_id=workspace_id)

    assert info.workspace_domain == _SHARE_DOMAIN


def test_list_share_relays_parses(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/shares/relays"
        assert request.method == "GET"
        assert request.headers["authorization"] == "Bearer tok"
        return httpx2.Response(
            200,
            json={
                "relays": {
                    "us1": ["relay-us1.infra.imbue.com:7000", "relay-us1b.infra.imbue.com:7000"],
                    "us2": ["relay-us2.infra.imbue.com:7000"],
                },
            },
        )

    client = _install_mock_httpx(monkeypatch, handler)

    relay_map = client.list_share_relays(SecretStr("tok"))

    assert relay_map.relay_endpoints_by_region == {
        "us1": ("relay-us1.infra.imbue.com:7000", "relay-us1b.infra.imbue.com:7000"),
        "us2": ("relay-us2.infra.imbue.com:7000",),
    }


@pytest.mark.parametrize(
    "malformed_body",
    [
        {"unexpected": True},
        # The old region -> single-endpoint shape: a non-list per-region value.
        {"relays": {"us1": "relay-us1.infra.imbue.com:7000"}},
    ],
)
def test_list_share_relays_raises_on_a_malformed_body(
    monkeypatch: pytest.MonkeyPatch, malformed_body: dict[str, object]
) -> None:
    # A malformed body must raise rather than degrade to an empty or partial
    # map (which would silently disable latency-based region picking).
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json=malformed_body)

    client = _install_mock_httpx(monkeypatch, handler)

    with pytest.raises(ImbueCloudShareError, match="malformed relays response"):
        client.list_share_relays(SecretStr("tok"))


def test_admin_relay_endpoints_use_admin_paths_and_parse_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    _relay_id = "relay-" + "1" * 16
    relay_row = {
        "relay_id": _relay_id,
        "region": "us1",
        "tunnel_endpoint": "198.51.100.7:7000",
        "ip_address": "198.51.100.7",
        "instance_name": "share-relay-staging-us1-1",
        "is_active": True,
        "health": "healthy",
        "consecutive_probe_failures": 0,
    }
    seen: list[tuple[str, str]] = []
    posted_bodies: list[dict] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append((request.method, request.url.path))
        assert request.headers["Authorization"] == "Bearer adm"
        if request.method == "GET":
            return httpx2.Response(200, json={"relays": [relay_row]})
        if request.method == "POST":
            posted_bodies.append(_json.loads(request.content))
            return httpx2.Response(200, json=relay_row)
        return httpx2.Response(200, json={"relay_id": _relay_id, "is_active": False})

    client = _install_mock_httpx(monkeypatch, handler)

    listed = client.admin_list_relays(SecretStr("adm"))
    assert [row.relay_id for row in listed] == [_relay_id]
    assert listed[0].health == "healthy"

    # Without a relay id, the body omits the key (the connector mints one);
    # with an id, it re-registers/revives that relay in place.
    registered = client.admin_register_relay(
        SecretStr("adm"),
        relay_id=None,
        region="us1",
        tunnel_endpoint="198.51.100.7:7000",
        ip_address="198.51.100.7",
        instance_name="share-relay-staging-us1-1",
    )
    assert registered.relay_id == _relay_id
    client.admin_register_relay(
        SecretStr("adm"),
        relay_id=_relay_id,
        region="us1",
        tunnel_endpoint="198.51.100.7:7000",
        ip_address="198.51.100.7",
        instance_name="share-relay-staging-us1-1",
    )
    assert "relay_id" not in posted_bodies[0]
    assert posted_bodies[1]["relay_id"] == _relay_id

    retired = client.admin_retire_relay(SecretStr("adm"), _relay_id)
    assert retired == {"relay_id": _relay_id, "is_active": False}

    assert seen == [
        ("GET", "/admin/relays"),
        ("POST", "/admin/relays"),
        ("POST", "/admin/relays"),
        ("DELETE", f"/admin/relays/{_relay_id}"),
    ]


def test_create_share_quota_surfaces_as_quota_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            403,
            json={
                "detail": {
                    "code": "quota_exceeded",
                    "entitlement": "max_shared_workspaces",
                    "limit": 50,
                    "current": 50,
                    "message": "too many",
                }
            },
        )

    client = _install_mock_httpx(monkeypatch, handler)

    with pytest.raises(ImbueCloudQuotaExceededError):
        client.create_share(SecretStr("tok"), _SHARE_HOST_ID)


def test_create_share_server_error_raises_share_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(503, json={"detail": "sharing not configured"})

    client = _install_mock_httpx(monkeypatch, handler)

    with pytest.raises(ImbueCloudShareError):
        client.create_share(SecretStr("tok"), _SHARE_HOST_ID)


def test_get_share_status_returns_none_on_404(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(404, json={"detail": "No share found"})

    client = _install_mock_httpx(monkeypatch, handler)

    assert client.get_share_status(SecretStr("tok"), _SHARE_HOST_ID) is None


def test_get_share_status_parses_status_document(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == f"/shares/{_SHARE_HOST_ID}/status"
        return httpx2.Response(
            200,
            json={
                "host_id": _SHARE_HOST_ID,
                "workspace_domain": _SHARE_DOMAIN,
                "region": "us1",
                "state": "active",
                "relay_endpoints": [{"relay_id": "relay-" + "1" * 16, "endpoint": "relay-us1.infra.imbue.com:7000"}],
                "relays": [{"relay_id": "relay-" + "1" * 16, "last_login_at": "2026-07-29 01:02:03+00:00"}],
                "last_tunnel_login_at": "2026-07-29 01:02:03+00:00",
                "cert_not_after": "2026-10-01 00:00:00+00:00",
            },
        )

    client = _install_mock_httpx(monkeypatch, handler)

    info = client.get_share_status(SecretStr("tok"), _SHARE_HOST_ID)

    assert info is not None
    assert info.state == "active"
    assert info.last_tunnel_login_at == "2026-07-29 01:02:03+00:00"
    # The per-relay login stamps identify WHICH relay the tunnel reached.
    assert [(entry.relay_id, entry.last_login_at) for entry in info.relays] == [
        ("relay-" + "1" * 16, "2026-07-29 01:02:03+00:00")
    ]
    assert info.cert_not_after == "2026-10-01 00:00:00+00:00"
    assert info.relay_token is None
    # A connector that predates the domain-migration flag sends nothing.
    assert info.needs_reshare is False


def test_get_share_status_parses_the_media_port(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            json={
                "host_id": _SHARE_HOST_ID,
                "workspace_domain": _SHARE_DOMAIN,
                "region": "us1",
                "state": "active",
                "media_port": 40123,
            },
        )

    client = _install_mock_httpx(monkeypatch, handler)

    info = client.get_share_status(SecretStr("tok"), _SHARE_HOST_ID)

    assert info is not None
    assert info.media_port == 40123


def test_get_share_status_parses_the_needs_reshare_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            json={
                "host_id": _SHARE_HOST_ID,
                "workspace_domain": _SHARE_DOMAIN,
                "region": "us1",
                "state": "active",
                "needs_reshare": True,
            },
        )

    client = _install_mock_httpx(monkeypatch, handler)

    info = client.get_share_status(SecretStr("tok"), _SHARE_HOST_ID)

    assert info is not None
    assert info.needs_reshare is True


def test_delete_share_hits_the_share_route(monkeypatch: pytest.MonkeyPatch) -> None:
    seen_paths: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen_paths.append(request.url.path)
        return httpx2.Response(200, json={"host_id": _SHARE_HOST_ID, "state": "inactive"})

    client = _install_mock_httpx(monkeypatch, handler)

    client.delete_share(SecretStr("tok"), _SHARE_HOST_ID)

    assert seen_paths == [f"/shares/{_SHARE_HOST_ID}"]


def test_list_shares_parses_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/shares"
        return httpx2.Response(
            200,
            json={
                "shares": [
                    {
                        "host_id": _SHARE_HOST_ID,
                        "workspace_domain": _SHARE_DOMAIN,
                        "region": "us1",
                        "state": "inactive",
                        "created_at": "2026-09-01 10:00:00+00:00",
                        "updated_at": "2026-09-02 10:00:00+00:00",
                        "last_seen_at": "2026-09-02 09:59:00+00:00",
                        "entry_label": "system-interface-ab12",
                        "share_label": "c" * 32,
                    }
                ]
            },
        )

    client = _install_mock_httpx(monkeypatch, handler)

    items = client.list_shares(SecretStr("tok"))

    assert len(items) == 1
    assert items[0].host_id == _SHARE_HOST_ID
    assert items[0].state == "inactive"
    assert items[0].needs_reshare is False
    assert items[0].created_at == "2026-09-01 10:00:00+00:00"
    assert items[0].updated_at == "2026-09-02 10:00:00+00:00"
    assert items[0].last_seen_at == "2026-09-02 09:59:00+00:00"
    assert items[0].entry_label == "system-interface-ab12"
    assert items[0].share_label == "c" * 32


def test_list_shares_parses_the_needs_reshare_flag_per_row(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            json={
                "shares": [
                    {
                        "host_id": _SHARE_HOST_ID,
                        "workspace_domain": _SHARE_DOMAIN,
                        "region": "us1",
                        "state": "active",
                        "needs_reshare": True,
                    },
                    {
                        "host_id": "host-" + "b" * 32,
                        "workspace_domain": _SHARE_DOMAIN,
                        "region": "us1",
                        "state": "active",
                        "needs_reshare": False,
                    },
                ]
            },
        )

    client = _install_mock_httpx(monkeypatch, handler)

    items = client.list_shares(SecretStr("tok"))

    assert [item.needs_reshare for item in items] == [True, False]


# Browser-login support probe + device-token exchange


def _make_transport_client(handler) -> ImbueCloudConnectorClient:
    """Client using the injected-transport seam (no module-level httpx2 patching)."""
    return ImbueCloudConnectorClient(
        base_url=AnyUrl("https://example.com"),
        transport=httpx2.MockTransport(handler),
    )


def test_supports_browser_login_true_when_accounts_config_is_served() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/accounts/api/config"
        return httpx2.Response(200, json={"turnstile_site_key": "", "google_enabled": False})

    assert _make_transport_client(handler).supports_browser_login() is True


def test_supports_browser_login_false_when_the_connector_is_too_old() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(404, json={"detail": "Not Found"})

    assert _make_transport_client(handler).supports_browser_login() is False


def test_auth_device_token_maps_404_to_a_too_old_connector_error() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(404, json={"detail": "Not Found"})

    client = _make_transport_client(handler)
    with pytest.raises(ImbueCloudAuthError, match="minds-admin env deploy"):
        client.auth_device_token(code="c", code_verifier="v", redirect_uri="http://127.0.0.1:1/callback")


def test_auth_device_token_parses_a_successful_exchange() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        body = _json.loads(request.content)
        assert body == {"code": "c", "code_verifier": "v", "redirect_uri": "http://127.0.0.1:1/callback"}
        return httpx2.Response(
            200,
            json={
                "status": "OK",
                "user": {"user_id": "u-1", "email": "a@example.com", "display_name": None},
                "tokens": {"access_token": "at", "refresh_token": "rt"},
            },
        )

    response = _make_transport_client(handler).auth_device_token(
        code="c", code_verifier="v", redirect_uri="http://127.0.0.1:1/callback"
    )
    assert response.status == "OK"
    assert response.tokens == {"access_token": "at", "refresh_token": "rt"}


def test_auth_device_token_maps_structured_verification_403_to_typed_error() -> None:
    """An exchange refused for an unverified account is that refusal, not a generic auth failure."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/auth/device/token"
        return httpx2.Response(
            403,
            json={
                "detail": {
                    "code": "email_not_verified",
                    "email": "alice@example.com",
                    "message": "Signing in requires a verified email address (alice@example.com).",
                }
            },
        )

    client = _make_transport_client(handler)
    with pytest.raises(ImbueCloudEmailNotVerifiedError, match="Signing in requires a verified email") as exc_info:
        client.auth_device_token(code="c", code_verifier="v", redirect_uri="http://127.0.0.1:1/callback")
    assert exc_info.value.email == "alice@example.com"


def test_auth_revoke_current_session_treats_success_and_401_as_revoked(monkeypatch: pytest.MonkeyPatch) -> None:
    """200/204/401 all count as revoked (401 = already revoked); no fallback call is made."""
    for status_code in (200, 204, 401):
        calls: list[str] = []

        def handler(request: httpx2.Request, calls: list[str] = calls, status_code: int = status_code):
            calls.append(request.url.path)
            return httpx2.Response(status_code)

        client = _install_mock_httpx(monkeypatch, handler)
        client.auth_revoke_current_session(SecretStr("tok"))
        assert calls == ["/auth/session/revoke-current"]


def test_auth_revoke_current_session_falls_back_to_revoke_all_on_an_old_connector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A connector without the device-scoped route (404) gets the revoke-all fallback, so the token never stays live."""
    calls: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        calls.append(request.url.path)
        if request.url.path == "/auth/session/revoke-current":
            return httpx2.Response(404, json={"detail": "Not Found"})
        return httpx2.Response(204)

    client = _install_mock_httpx(monkeypatch, handler)
    client.auth_revoke_current_session(SecretStr("tok"))
    assert calls == ["/auth/session/revoke-current", "/auth/session/revoke"]


def test_auth_revoke_current_session_raises_on_server_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(500, text="boom")

    client = _install_mock_httpx(monkeypatch, handler)
    with pytest.raises(ImbueCloudAuthError, match="Revoke failed"):
        client.auth_revoke_current_session(SecretStr("tok"))


def test_set_account_plan_maps_structured_verification_403_to_typed_error() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/account/plan"
        return httpx2.Response(
            403,
            json={
                "detail": {
                    "code": "email_not_verified",
                    "email": "alice@example.com",
                    "message": "This action requires a verified email address (alice@example.com).",
                }
            },
        )

    client = _make_transport_client(handler)
    with pytest.raises(ImbueCloudEmailNotVerifiedError) as exc_info:
        client.set_account_plan(SecretStr("tok"), "ally")
    assert exc_info.value.email == "alice@example.com"


def _workspace_entry(status: str = "stopped") -> dict:
    return {
        "host_db_id": "00000000-0000-0000-0000-000000000042",
        "status": status,
        "vps_address": None if status == "stopped" else "10.0.0.9",
        "ssh_port": None if status == "stopped" else 22000,
        "ssh_user": "root",
        "container_ssh_port": None if status == "stopped" else 22001,
        "agent_id": "agent-abc",
        "host_id": "host-" + "a" * 32,
        "host_name": "my-workspace",
        "attributes": {"cpus": 2},
        "leased_at": "2026-01-01T00:00:00+00:00",
        "stop_requested_at": "2026-01-02T00:00:00+00:00",
        "stopped_at": "2026-01-02T00:20:00+00:00" if status == "stopped" else None,
        "transition_error": None,
    }


def test_list_workspaces_parses_all_lifecycle_states(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/workspaces"
        return httpx2.Response(200, json=[_workspace_entry("running"), _workspace_entry("stopped")])

    client = _install_mock_httpx(monkeypatch, handler)
    workspaces = client.list_workspaces(SecretStr("tok"))

    assert [w.status for w in workspaces] == [WorkspaceStatus.RUNNING, WorkspaceStatus.STOPPED]
    assert workspaces[0].vps_address == "10.0.0.9"
    assert workspaces[1].vps_address is None
    assert workspaces[1].container_ssh_port is None


def test_list_workspaces_raises_unavailable_on_old_connector(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(404, json={"detail": "Not Found"})

    client = _install_mock_httpx(monkeypatch, handler)
    with pytest.raises(WorkspacesEndpointUnavailableError):
        client.list_workspaces(SecretStr("tok"))


def test_stop_workspace_404_with_specific_detail_is_not_the_old_connector_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A modern connector's own 404 (e.g. the row was released concurrently)
    carries a specific detail and must surface as a real error, not be
    misdiagnosed as a connector without the /workspaces endpoints."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(404, json={"detail": "No such workspace"})

    client = _install_mock_httpx(monkeypatch, handler)
    with pytest.raises(ImbueCloudConnectorError) as excinfo:
        client.stop_workspace(SecretStr("tok"), "00000000-0000-0000-0000-000000000042")
    assert not isinstance(excinfo.value, WorkspacesEndpointUnavailableError)
    assert "No such workspace" in str(excinfo.value)


def test_resize_machine_raises_the_connectors_own_sentence_for_a_size_it_refuses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    refusal = "target_memory_units must be a multiple of 8 between 8 and 128, got 12"

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/machines/00000000-0000-0000-0000-000000000042/resize"
        return httpx2.Response(400, json={"detail": refusal})

    client = _install_mock_httpx(monkeypatch, handler)
    with pytest.raises(ImbueCloudConnectorError) as excinfo:
        client.resize_machine(
            SecretStr("tok"), "00000000-0000-0000-0000-000000000042", target_memory_units=12, target_disk_gb=None
        )

    assert str(excinfo.value) == refusal


def test_stop_workspace_returns_wire_status(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/workspaces/00000000-0000-0000-0000-000000000042/stop"
        return httpx2.Response(202, json={"host_db_id": "00000000-0000-0000-0000-000000000042", "status": "stopping"})

    client = _install_mock_httpx(monkeypatch, handler)
    status = client.stop_workspace(SecretStr("tok"), "00000000-0000-0000-0000-000000000042")

    assert status == WorkspaceStatus.STOPPING


def test_start_workspace_surfaces_quota_exceeded(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            403,
            json={
                "detail": {
                    "code": "quota_exceeded",
                    "entitlement": "max_remote_workspaces",
                    "limit": 2,
                    "current": 2,
                    "message": "over quota",
                }
            },
        )

    client = _install_mock_httpx(monkeypatch, handler)
    with pytest.raises(ImbueCloudQuotaExceededError):
        client.start_workspace(SecretStr("tok"), "00000000-0000-0000-0000-000000000042")


def test_start_workspace_surfaces_an_operator_hold_as_the_typed_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            409,
            json={"detail": {"code": "workspace_under_maintenance", "message": WORKSPACE_HELD_MESSAGE}},
        )

    client = _install_mock_httpx(monkeypatch, handler)
    with pytest.raises(ImbueCloudWorkspaceHeldError) as excinfo:
        client.start_workspace(SecretStr("tok"), "00000000-0000-0000-0000-000000000042")
    assert str(excinfo.value) == WORKSPACE_HELD_MESSAGE


def test_start_workspace_surfaces_a_retired_workspace_as_the_retired_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            409, json={"detail": {"code": "workspace_retired", "message": WORKSPACE_RETIRED_MESSAGE}}
        )

    client = _install_mock_httpx(monkeypatch, handler)
    with pytest.raises(ImbueCloudWorkspaceRetiredError) as excinfo:
        client.start_workspace(SecretStr("tok"), "00000000-0000-0000-0000-000000000042")
    # A hold for every caller that stands down for one, with its own sentence.
    assert isinstance(excinfo.value, ImbueCloudWorkspaceHeldError)
    assert str(excinfo.value) == WORKSPACE_RETIRED_MESSAGE
    assert str(ImbueCloudWorkspaceRetiredError("")) == WORKSPACE_RETIRED_MESSAGE
    assert str(ImbueCloudWorkspaceRetiredError("archived")) == f"{WORKSPACE_RETIRED_MESSAGE} (archived)"
    assert workspace_hold_message_in(f"error: {WORKSPACE_RETIRED_MESSAGE}") == WORKSPACE_RETIRED_MESSAGE
    assert workspace_hold_message_in(f"error: {WORKSPACE_HELD_MESSAGE}") == WORKSPACE_HELD_MESSAGE
    assert workspace_hold_message_in("error: no capacity") is None


def test_admin_start_reports_a_parked_rows_hold_as_a_plain_connector_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    # The same detail the owner start maps to the typed hold error is, on the
    # operator's route, an ordinary refusal: the operator is the one doing the
    # maintenance, so the user-facing sentence is not the error they get.
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            409,
            json={"detail": {"code": "workspace_under_maintenance", "message": WORKSPACE_HELD_MESSAGE}},
        )

    client = _install_mock_httpx(monkeypatch, handler)
    with pytest.raises(ImbueCloudConnectorError) as excinfo:
        client.admin_start_workspace(SecretStr("adm"), "00000000-0000-0000-0000-000000000042")
    assert not isinstance(excinfo.value, ImbueCloudWorkspaceHeldError)
    assert "workspace_under_maintenance" in str(excinfo.value)


def test_workspace_held_error_always_leads_with_the_sentence_and_never_shows_an_empty_detail() -> None:
    # The desktop matches the sentence in mngr's stderr, so it must lead; a
    # server detail with no message must not leave an empty "()" behind it.
    assert str(ImbueCloudWorkspaceHeldError(WORKSPACE_HELD_MESSAGE)) == WORKSPACE_HELD_MESSAGE
    assert str(ImbueCloudWorkspaceHeldError("")) == WORKSPACE_HELD_MESSAGE
    assert str(ImbueCloudWorkspaceHeldError("  ")) == WORKSPACE_HELD_MESSAGE
    assert str(ImbueCloudWorkspaceHeldError("held for a migration")) == (
        f"{WORKSPACE_HELD_MESSAGE} (held for a migration)"
    )


def test_hold_errors_read_an_older_connectors_machine_sentence_as_their_own() -> None:
    assert (
        str(ImbueCloudWorkspaceHeldError("This machine is undergoing maintenance and will be back shortly."))
        == WORKSPACE_HELD_MESSAGE
    )
    legacy_retired = (
        "This machine has been retired and cannot be started again. "
        "Download its data from its backups, or contact support if it has none."
    )
    assert str(ImbueCloudWorkspaceRetiredError(legacy_retired)) == WORKSPACE_RETIRED_MESSAGE


def test_admin_stop_workspace_posts_the_kind_and_set_stop_kind_hits_its_route(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, dict]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append((request.url.path, _json.loads(request.content)))
        return httpx2.Response(
            202,
            json={
                "host_db_id": "00000000-0000-0000-0000-000000000042",
                "status": "stopping",
                "stop_kind": "maintenance",
            },
        )

    client = _install_mock_httpx(monkeypatch, handler)
    stopped = client.admin_stop_workspace(
        SecretStr("adminkey"), "00000000-0000-0000-0000-000000000042", WorkspaceStopKind.MAINTENANCE
    )
    client.admin_set_workspace_stop_kind(
        SecretStr("adminkey"), "00000000-0000-0000-0000-000000000042", WorkspaceStopKind.IDLE
    )

    assert stopped["stop_kind"] == "maintenance"
    assert seen == [
        ("/admin/workspaces/00000000-0000-0000-0000-000000000042/stop", {"kind": "maintenance"}),
        ("/admin/workspaces/00000000-0000-0000-0000-000000000042/stop-kind", {"kind": "idle"}),
    ]


def test_admin_set_workspace_stop_kind_types_the_missing_route_and_the_running_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Operator tooling probes the connector for stop-kind support through this
    # route and reads its answers by type: an older connector's fixed 404
    # (no such route), the connector's 409 (a running row has no stop to
    # describe). A modern connector's own 404 is neither.
    host_db_id = "00000000-0000-0000-0000-000000000042"
    answers: dict[str, httpx2.Response] = {
        "fixed-404": httpx2.Response(404, json={"detail": "Not Found"}),
        "running-409": httpx2.Response(409, json={"detail": "Workspace is running and has no stop to describe"}),
        "unknown-row-404": httpx2.Response(404, json={"detail": "No such workspace"}),
        "restamped-200": httpx2.Response(
            200, json={"host_db_id": host_db_id, "status": "stopped", "stop_kind": "idle"}
        ),
    }
    current = {"answer": "fixed-404"}

    def handler(request: httpx2.Request) -> httpx2.Response:
        return answers[current["answer"]]

    client = _install_mock_httpx(monkeypatch, handler)
    with pytest.raises(WorkspaceStopKindRouteUnavailableError, match="migration 042"):
        client.admin_set_workspace_stop_kind(SecretStr("adm"), host_db_id, WorkspaceStopKind.MAINTENANCE)
    current["answer"] = "running-409"
    with pytest.raises(WorkspaceHasNoStopError, match="no stop to describe"):
        client.admin_set_workspace_stop_kind(SecretStr("adm"), host_db_id, WorkspaceStopKind.MAINTENANCE)
    current["answer"] = "unknown-row-404"
    with pytest.raises(ImbueCloudConnectorError) as excinfo:
        client.admin_set_workspace_stop_kind(SecretStr("adm"), host_db_id, WorkspaceStopKind.MAINTENANCE)
    assert not isinstance(excinfo.value, (WorkspaceStopKindRouteUnavailableError, WorkspaceHasNoStopError))
    current["answer"] = "restamped-200"
    assert (
        client.admin_set_workspace_stop_kind(SecretStr("adm"), host_db_id, WorkspaceStopKind.IDLE)["stop_kind"]
        == "idle"
    )


def test_admin_abandon_workspace_posts_reason_with_admin_key(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict = {}

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen["path"] = request.url.path
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = _json.loads(request.content)
        return httpx2.Response(200, json={"host_db_id": "00000000-0000-0000-0000-000000000042", "status": "crashed"})

    client = _install_mock_httpx(monkeypatch, handler)
    client.admin_abandon_workspace(SecretStr("adminkey"), "00000000-0000-0000-0000-000000000042", "box died")

    assert seen["path"] == "/admin/workspaces/00000000-0000-0000-0000-000000000042/abandon"
    assert seen["auth"] == "Bearer adminkey"
    assert seen["body"] == {"reason": "box died"}


def test_admin_release_workspace_posts_with_admin_key_and_returns_the_status(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict = {}

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen["path"] = request.url.path
        seen["auth"] = request.headers.get("authorization")
        return httpx2.Response(200, json={"status": "released"})

    client = _install_mock_httpx(monkeypatch, handler)
    status = client.admin_release_workspace(SecretStr("adminkey"), "00000000-0000-0000-0000-000000000043")

    assert status == "released"
    assert seen["path"] == "/admin/workspaces/00000000-0000-0000-0000-000000000043/release"
    assert seen["auth"] == "Bearer adminkey"


def test_admin_run_share_retirement_sweep_passes_dry_run_as_a_query_param(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict = {}

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen["path"] = request.url.path
        seen["query"] = dict(request.url.params)
        seen["auth"] = request.headers.get("authorization")
        return httpx2.Response(200, json={"status": "completed", "result": {"is_dry_run": True, "candidates": []}})

    client = _install_mock_httpx(monkeypatch, handler)
    rehearsed = client.admin_run_share_retirement_sweep(SecretStr("adminkey"), dry_run=True)
    swept = client.admin_run_share_retirement_sweep(SecretStr("adminkey"), dry_run=False)

    assert rehearsed["result"]["is_dry_run"] is True
    assert swept["status"] == "completed"
    assert seen["path"] == "/admin/sweep/share-retirement"
    assert seen["query"] == {}
    assert seen["auth"] == "Bearer adminkey"


def test_admin_push_backup_entitlements_posts_the_account_route_with_the_key(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict = {}

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen["path"] = request.url.raw_path.decode()
        seen["auth"] = request.headers.get("authorization")
        return httpx2.Response(200, json={"status": "pushed"})

    client = _install_mock_httpx(monkeypatch, handler)
    body = client.admin_push_backup_entitlements(SecretStr("adminkey"), "alice+1@example.com")

    assert body == {"status": "pushed"}
    assert seen["path"] == "/admin/accounts/alice%2B1@example.com/backup-entitlements"
    assert seen["auth"] == "Bearer adminkey"


def test_admin_run_legacy_bucket_sweep_passes_dry_run_as_a_query_param(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, dict[str, str]]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append((request.url.path, dict(request.url.params)))
        return httpx2.Response(200, json={"candidates": []})

    client = _install_mock_httpx(monkeypatch, handler)
    assert client.admin_run_legacy_bucket_sweep(SecretStr("adminkey"), dry_run=True) == {"candidates": []}
    assert client.admin_run_legacy_bucket_sweep(SecretStr("adminkey"), dry_run=False) == {"candidates": []}

    assert seen == [("/admin/sweep/legacy-buckets", {"dry_run": "1"}), ("/admin/sweep/legacy-buckets", {})]


def test_admin_run_legacy_bucket_sweep_surfaces_a_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _install_mock_httpx(monkeypatch, lambda request: httpx2.Response(401, json={"detail": "bad key"}))
    with pytest.raises(ImbueCloudAuthError, match="bad key"):
        client.admin_run_legacy_bucket_sweep(SecretStr("adminkey"), dry_run=False)


def test_admin_run_lease_record_sweep_passes_dry_run_and_grace_as_query_params(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict = {}

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen["path"] = request.url.path
        seen["query"] = dict(request.url.params)
        seen["auth"] = request.headers.get("authorization")
        return httpx2.Response(200, json={"status": "completed", "result": {"dry_run": True}})

    client = _install_mock_httpx(monkeypatch, handler)
    result = client.admin_run_lease_record_sweep(SecretStr("adminkey"), dry_run=True, grace_seconds=0.0)

    assert result["result"] == {"dry_run": True}
    assert seen["path"] == "/admin/sweep/lease-records"
    assert seen["query"] == {"dry_run": "1", "grace_seconds": "0.0"}
    assert seen["auth"] == "Bearer adminkey"


def test_every_request_carries_the_client_identification_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    seen_headers: list[httpx2.Headers] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen_headers.append(request.headers)
        return httpx2.Response(200, json=[])

    _install_fake_transport(monkeypatch, handler)
    client = ImbueCloudConnectorClient(base_url=AnyUrl("https://example.com"))
    client.list_hosts(SecretStr("token"))
    client.auth_forgot_password("a@b.com")

    assert len(seen_headers) == 2
    for headers in seen_headers:
        identifier = headers.get(CLIENT_ID_HEADER)
        assert identifier is not None and "imbue-cloud-plugin/" in identifier
        assert headers.get("user-agent") == identifier


def test_http_426_raises_the_typed_client_too_old_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            426,
            json={
                "detail": {
                    "code": "client_too_old",
                    "min_version": "0.4.0",
                    "sunset_date": "2026-10-01",
                    "message": "This app version is no longer supported; please update it.",
                }
            },
        )

    _install_fake_transport(monkeypatch, handler)
    client = ImbueCloudConnectorClient(base_url=AnyUrl("https://example.com"))

    with pytest.raises(ImbueCloudClientTooOldError) as exc_info:
        client.get_account(SecretStr("token"))
    assert exc_info.value.min_version == "0.4.0"
    assert exc_info.value.sunset_date == "2026-10-01"


def test_record_push_maps_the_format_conflict_to_its_typed_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            409,
            json={
                "detail": {
                    "code": "record_format_too_new",
                    "message": "update the app to modify it",
                    "stored": {**_sync_record_json(revision=4), "record_format": 2},
                }
            },
        )

    _install_fake_transport(monkeypatch, handler)
    client = ImbueCloudConnectorClient(base_url=AnyUrl("https://example.com"))
    record = SyncWorkspaceRecord(
        host_id="host-1", agent_id="agent-1", provider_kind="lima", state="active", revision=2
    )

    with pytest.raises(ImbueCloudRecordFormatTooNewError) as exc_info:
        client.put_sync_record(SecretStr("token"), record)
    # The typed error carries the connector's human message alone, not the
    # repr of the whole detail dict (stored row included).
    assert str(exc_info.value) == "update the app to modify it"
    # The stored row is what the caller marks its own copy as too new from.
    assert exc_info.value.stored_record == {**_sync_record_json(revision=4), "record_format": 2}


def test_listing_with_every_entry_unparseable_raises_instead_of_reporting_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json=[{"unrelated": 1}, {"unrelated": 2}])

    _install_fake_transport(monkeypatch, handler)
    client = ImbueCloudConnectorClient(base_url=AnyUrl("https://example.com"))

    with pytest.raises(ImbueCloudConnectorError, match="refusing to report an empty listing"):
        client.list_workspaces(SecretStr("token"))


def test_workspace_with_unrecognized_status_coerces_to_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    entry = {
        "host_db_id": "00000000-0000-0000-0000-000000000001",
        "status": "migrating",
        "agent_id": "agent-1",
        "host_id": "host-1",
        "host_name": "ws",
        "added_by_a_newer_server": True,
    }

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json=[entry])

    _install_fake_transport(monkeypatch, handler)
    client = ImbueCloudConnectorClient(base_url=AnyUrl("https://example.com"))

    workspaces = client.list_workspaces(SecretStr("token"))

    assert len(workspaces) == 1
    assert workspaces[0].status is WorkspaceStatus.UNKNOWN


def test_admin_suspension_endpoints_hit_the_right_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, str, dict[str, object] | None]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        body = _json.loads(request.content) if request.content else None
        seen.append((request.method, request.url.path, body))
        return httpx2.Response(200, json={"status": "ok", "steps": {}})

    client = _install_mock_httpx(monkeypatch, handler)
    client.admin_revoke_sessions(SecretStr("adm"), "alice@imbue.com")
    client.admin_suspend_account(SecretStr("adm"), "alice@imbue.com", "abuse", block_storage=True)
    client.admin_unsuspend_account(SecretStr("adm"), "alice@imbue.com")
    client.admin_stop_workspace(SecretStr("adm"), "11111111-2222-3333-4444-555566667777", WorkspaceStopKind.SUSPENSION)
    client.admin_start_workspace(SecretStr("adm"), "11111111-2222-3333-4444-555566667777")
    assert seen == [
        ("POST", "/admin/accounts/alice@imbue.com/revoke-sessions", None),
        ("POST", "/admin/accounts/alice@imbue.com/suspend", {"reason": "abuse", "block_storage": True}),
        ("POST", "/admin/accounts/alice@imbue.com/unsuspend", None),
        ("POST", "/admin/workspaces/11111111-2222-3333-4444-555566667777/stop", {"kind": "suspension"}),
        ("POST", "/admin/workspaces/11111111-2222-3333-4444-555566667777/start", None),
    ]


def _admin_account_payload(**deletion_marks: object) -> dict[str, object]:
    """The operator view of an account as the connector answers it, with the given deletion marks."""
    return {
        "user_id": "user-1",
        "email": "alice@imbue.com",
        "plan_name": "explorer",
        "entitlements": {
            "max_remote_workspaces": 2,
            "max_total_workspaces": 6,
            "max_buckets": 5,
            "max_total_bucket_bytes": 53687091200,
            "monthly_llm_spend_usd": 0.0,
            "max_active_synced_workspaces": 200,
        },
        "usage": {
            "remote_workspaces": 0,
            "total_workspaces": 0,
            "buckets": 0,
            "total_bucket_bytes": 0,
            "llm_spend_usd_this_period": 0.0,
            "llm_budget_resets_at": None,
            "active_synced_workspaces": 0,
        },
        **deletion_marks,
    }


def test_admin_get_account_reads_the_deletion_marks() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            json=_admin_account_payload(
                deleted_at="2026-10-01T00:00:00+00:00", deleted_by="operator", finalized_at=None
            ),
        )

    info = _make_transport_client(handler).admin_get_account(SecretStr("adm"), "alice@imbue.com")
    assert info.deleted_at == "2026-10-01T00:00:00+00:00"
    assert info.deleted_by == "operator"
    assert info.finalized_at is None


def test_admin_get_account_reads_absent_deletion_marks_as_none() -> None:
    # An older connector sends no marks at all; the wire model must not require them.
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json=_admin_account_payload())

    info = _make_transport_client(handler).admin_get_account(SecretStr("adm"), "alice@imbue.com")
    assert (info.deleted_at, info.deleted_by, info.finalized_at) == (None, None, None)


def test_admin_get_account_maps_an_unknown_email_to_user_not_found() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(404, json={"detail": "No account found for email 'nobody@imbue.com'"})

    with pytest.raises(ImbueCloudUserNotFoundError, match="nobody@imbue.com"):
        _make_transport_client(handler).admin_get_account(SecretStr("adm"), "nobody@imbue.com")


def test_admin_deletion_endpoints_post_to_their_routes_and_return_the_answers() -> None:
    seen: list[tuple[str, str, bytes]] = []
    delete_answer = {
        "user_id": "user-1",
        "deleted_at": "2026-10-01T00:00:00+00:00",
        "deleted_by": "operator",
        "finalize_after": "2026-10-31T00:00:00+00:00",
        "steps": {},
        "documents_tombstoned": 1,
        "bundle_tombstoned": True,
        "records_destroyed": 0,
    }
    finalize_answer = {
        "user_id": "user-1",
        "finalized_at": "2026-10-01T00:00:10+00:00",
        "rows_deleted": {"workspace_records": 0, "relay_tokens": 0, "shares": 0},
        "litellm_user_deleted": True,
    }

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.headers["authorization"] == "Bearer adm"
        seen.append((request.method, request.url.path, request.content))
        if request.url.path.endswith("/delete"):
            return httpx2.Response(200, json=delete_answer)
        return httpx2.Response(200, json=finalize_answer)

    client = _make_transport_client(handler)
    assert client.admin_delete_account(SecretStr("adm"), "alice@imbue.com") == delete_answer
    assert client.admin_finalize_account(SecretStr("adm"), "alice@imbue.com") == finalize_answer
    assert seen == [
        ("POST", "/admin/accounts/alice@imbue.com/delete", b""),
        ("POST", "/admin/accounts/alice@imbue.com/finalize", b""),
    ]


def test_admin_delete_account_types_the_workspaces_present_refusal() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            403,
            json={
                "detail": {
                    "code": "workspaces_present",
                    "workspace_count": 2,
                    "message": "Delete the account's 2 workspace(s) before deleting the account.",
                }
            },
        )

    with pytest.raises(ImbueCloudWorkspacesPresentError) as exc_info:
        _make_transport_client(handler).admin_delete_account(SecretStr("adm"), "alice@imbue.com")
    assert exc_info.value.workspace_count == 2
    assert str(exc_info.value) == "Delete the account's 2 workspace(s) before deleting the account."


def test_admin_finalize_account_types_the_workspaces_present_refusal() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            403,
            json={"detail": {"code": "workspaces_present", "workspace_count": 1, "message": "One workspace remains."}},
        )

    with pytest.raises(ImbueCloudWorkspacesPresentError) as exc_info:
        _make_transport_client(handler).admin_finalize_account(SecretStr("adm"), "alice@imbue.com")
    assert exc_info.value.workspace_count == 1


@pytest.mark.parametrize("route", ("delete", "finalize"))
def test_admin_deletion_endpoints_map_an_unknown_email_to_user_not_found(route: str) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(404, json={"detail": "No account found for email 'nobody@imbue.com'"})

    client = _make_transport_client(handler)
    call = client.admin_delete_account if route == "delete" else client.admin_finalize_account
    with pytest.raises(ImbueCloudUserNotFoundError, match="nobody@imbue.com"):
        call(SecretStr("adm"), "nobody@imbue.com")


def test_admin_delete_account_on_a_connector_without_the_route_is_a_connector_error() -> None:
    # FastAPI's bare 404 for an unknown path is not the connector's "no account" answer.
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(404, json={"detail": "Not Found"})

    with pytest.raises(ImbueCloudConnectorError, match="does not serve"):
        _make_transport_client(handler).admin_delete_account(SecretStr("adm"), "alice@imbue.com")


def test_admin_finalize_account_surfaces_not_deleted_as_an_account_error() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            409, json={"detail": {"code": "not_deleted", "message": "The account is not deleted; delete it first."}}
        )

    with pytest.raises(ImbueCloudAccountError, match="not_deleted"):
        _make_transport_client(handler).admin_finalize_account(SecretStr("adm"), "alice@imbue.com")


def test_admin_reset_master_password_posts_to_its_route_and_returns_what_was_discarded() -> None:
    seen: list[tuple[str, str, bytes]] = []
    answer = {"user_id": "user-1", "bundle_deleted": True, "records_stripped": 2, "documents_stripped": 1}

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.headers["authorization"] == "Bearer adm"
        seen.append((request.method, request.url.path, request.content))
        return httpx2.Response(200, json=answer)

    assert _make_transport_client(handler).admin_reset_master_password(SecretStr("adm"), "alice@imbue.com") == answer
    assert seen == [("POST", "/admin/accounts/alice@imbue.com/reset-master-password", b"")]


def test_admin_reset_master_password_maps_an_unknown_email_to_user_not_found() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(404, json={"detail": "No account found for email 'nobody@imbue.com'"})

    with pytest.raises(ImbueCloudUserNotFoundError, match="nobody@imbue.com"):
        _make_transport_client(handler).admin_reset_master_password(SecretStr("adm"), "nobody@imbue.com")


def test_admin_reset_master_password_on_a_connector_without_the_route_is_a_connector_error() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(404, json={"detail": "Not Found"})

    with pytest.raises(ImbueCloudConnectorError, match="does not serve"):
        _make_transport_client(handler).admin_reset_master_password(SecretStr("adm"), "alice@imbue.com")


def test_admin_reset_master_password_is_not_sent_again_after_a_read_error() -> None:
    attempt_count = 0

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal attempt_count
        attempt_count += 1
        raise httpx2.ReadError("connection reset after the request was sent")

    with pytest.raises(ImbueCloudAccountError, match="could not reach"):
        _make_transport_client(handler).admin_reset_master_password(SecretStr("adm"), "alice@imbue.com")

    # A second attempt would answer zeros, hiding what the first one discarded.
    assert attempt_count == 1


def test_admin_run_default_key_rotation_sweep_posts_one_batch_and_reads_its_answer() -> None:
    seen: list[tuple[str, str, dict[str, str], str | None]] = []
    answers = iter(
        [
            {
                "accounts_examined": 2,
                "accounts_failed": 1,
                "parts_resealed": 3,
                "parts_left": 4,
                "next_after_user_id": "user-b",
                "a_member_a_newer_connector_adds": True,
            },
            {
                "accounts_examined": 0,
                "accounts_failed": 0,
                "parts_resealed": 0,
                "parts_left": 0,
                "next_after_user_id": None,
            },
        ]
    )

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append((request.method, request.url.path, dict(request.url.params), request.headers.get("authorization")))
        return httpx2.Response(200, json=next(answers))

    client = _make_transport_client(handler)
    first = client.admin_run_default_key_rotation_sweep(SecretStr("adm"), after_user_id=None, limit=None)
    last = client.admin_run_default_key_rotation_sweep(SecretStr("adm"), after_user_id="user-b", limit=2)

    assert first == DefaultKeyRotationSweepBatch(
        accounts_examined=2, accounts_failed=1, parts_resealed=3, parts_left=4, next_after_user_id="user-b"
    )
    assert last.next_after_user_id is None
    assert seen == [
        ("POST", "/admin/sweep/default-key-rotation", {}, "Bearer adm"),
        ("POST", "/admin/sweep/default-key-rotation", {"after_user_id": "user-b", "limit": "2"}, "Bearer adm"),
    ]


def test_admin_run_default_key_rotation_sweep_types_the_refusal_of_a_connector_that_is_not_rotating() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            409,
            json={
                "detail": {
                    "code": "rotation_not_in_progress",
                    "message": "No rotation of the default-key secret is in progress: this server holds no "
                    "previous default-key secret. Nothing was changed.",
                }
            },
        )

    with pytest.raises(ImbueCloudDefaultKeyRotationNotInProgressError, match="holds no previous") as refusal:
        _make_transport_client(handler).admin_run_default_key_rotation_sweep(SecretStr("adm"), None, None)

    assert refusal.value.code == "rotation_not_in_progress"


def test_admin_run_default_key_rotation_sweep_on_a_connector_without_the_route_is_a_connector_error() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(404, json={"detail": "Not Found"})

    with pytest.raises(ImbueCloudConnectorError, match="does not serve the default-key rotation sweep"):
        _make_transport_client(handler).admin_run_default_key_rotation_sweep(SecretStr("adm"), None, None)


@pytest.mark.parametrize(
    ("status_code", "body", "error_class"),
    [
        pytest.param(401, {"detail": "Invalid admin API key"}, ImbueCloudAuthError, id="wrong-key"),
        pytest.param(400, {"detail": "limit must be between 1 and 1000"}, ImbueCloudSyncError, id="limit-refused"),
        pytest.param(
            409, {"detail": {"code": "another_refusal", "message": "no"}}, ImbueCloudSyncError, id="other-409"
        ),
    ],
)
def test_admin_run_default_key_rotation_sweep_surfaces_any_other_refusal(
    status_code: int, body: dict[str, object], error_class: type[Exception]
) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(status_code, json=body)

    with pytest.raises(error_class) as refusal:
        _make_transport_client(handler).admin_run_default_key_rotation_sweep(SecretStr("adm"), None, 5000)

    assert not isinstance(refusal.value, ImbueCloudDefaultKeyRotationNotInProgressError)


def test_admin_run_default_key_rotation_sweep_sends_a_batch_again_after_a_read_error() -> None:
    attempt_count = 0

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal attempt_count
        attempt_count += 1
        if attempt_count == 1:
            raise httpx2.ReadError("connection reset after the request was sent")
        return httpx2.Response(
            200,
            json={
                "accounts_examined": 1,
                "accounts_failed": 0,
                "parts_resealed": 0,
                "parts_left": 2,
                "next_after_user_id": None,
            },
        )

    batch = _make_transport_client(handler).admin_run_default_key_rotation_sweep(SecretStr("adm"), None, None)

    # A batch the first attempt already ran seals nothing again, so sending it twice is safe.
    assert attempt_count == 2
    assert (batch.parts_resealed, batch.parts_left) == (0, 2)


def test_account_suspended_403_raises_the_typed_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            403,
            json={
                "detail": {
                    "code": "account_suspended",
                    "message": "This account is suspended. Contact support@imbue.com.",
                }
            },
        )

    client = _install_mock_httpx(monkeypatch, handler)
    with pytest.raises(ImbueCloudAccountSuspendedError, match="support@imbue.com"):
        client.auth_device_token("code-1", "verifier-1", "http://127.0.0.1:1234/callback")


def test_account_deleted_403_raises_the_typed_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """A deleted holder's device-token exchange is refused in the connector's own words, not as an auth failure."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            403,
            json={
                "detail": {
                    "code": "account_deleted",
                    "message": "This account has been deleted. If you believe this is a mistake, contact support@imbue.com.",
                }
            },
        )

    client = _install_mock_httpx(monkeypatch, handler)
    with pytest.raises(ImbueCloudAccountDeletedError, match="has been deleted"):
        client.auth_device_token("code-1", "verifier-1", "http://127.0.0.1:1234/callback")


# Users, contacts, and the share grantee index


def test_get_user_parses_the_identity_record(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/users/user-1"
        return httpx2.Response(
            200,
            json={
                "user_id": "user-1",
                "email": "alice@imbue.com",
                "display_name": "Alice",
                "profile_picture_url": "https://accounts.example/users/user-1/profile-picture/abc",
                # A newer connector field must be tolerated by shipped clients.
                "pronouns": "she/her",
            },
        )

    _install_fake_transport(monkeypatch, handler)
    client = ImbueCloudConnectorClient(base_url=AnyUrl("https://example.com"))
    record = client.get_user(SecretStr("tok"), "user-1")
    assert record.user_id == "user-1"
    assert record.email == "alice@imbue.com"
    assert record.display_name == "Alice"
    assert record.profile_picture_url == "https://accounts.example/users/user-1/profile-picture/abc"


def test_get_public_profile_sends_no_credentials_and_tolerates_nulls(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        # httpx2 decodes the path; the client must have percent-encoded the id.
        assert request.url.raw_path == b"/users/user%201/profile"
        assert "authorization" not in request.headers
        return httpx2.Response(200, json={"user_id": "user 1", "display_name": None, "profile_picture_url": None})

    _install_fake_transport(monkeypatch, handler)
    client = ImbueCloudConnectorClient(base_url=AnyUrl("https://example.com"))
    profile = client.get_public_profile("user 1")
    assert profile.user_id == "user 1"
    assert profile.display_name is None
    assert profile.profile_picture_url is None


def test_get_public_profile_parses_a_populated_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_transport(
        monkeypatch,
        lambda request: httpx2.Response(
            200,
            json={
                "user_id": "user-1",
                "display_name": "Alice",
                "profile_picture_url": "https://accounts.example/users/user-1/profile-picture/abc",
                "pronouns": "she/her",
            },
        ),
    )
    client = ImbueCloudConnectorClient(base_url=AnyUrl("https://example.com"))
    profile = client.get_public_profile("user-1")
    assert profile.display_name == "Alice"
    assert profile.profile_picture_url == "https://accounts.example/users/user-1/profile-picture/abc"


def test_get_user_404_raises_the_typed_not_found_error(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_transport(monkeypatch, lambda request: httpx2.Response(404, json={"detail": "No such user"}))
    client = ImbueCloudConnectorClient(base_url=AnyUrl("https://example.com"))
    with pytest.raises(ImbueCloudUserNotFoundError):
        client.get_user(SecretStr("tok"), "user-missing")


def test_resolve_user_by_email_sends_the_address_as_a_query_parameter(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/users/resolve"
        assert request.url.params["email"] == "Bob@Example.com"
        return httpx2.Response(200, json={"user_id": "user-2", "email": "bob@example.com", "display_name": None})

    _install_fake_transport(monkeypatch, handler)
    client = ImbueCloudConnectorClient(base_url=AnyUrl("https://example.com"))
    record = client.resolve_user_by_email(SecretStr("tok"), "Bob@Example.com")
    assert record.user_id == "user-2"
    assert record.profile_picture_url is None


def test_resolve_user_by_email_maps_404_and_429_to_typed_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_transport(monkeypatch, lambda request: httpx2.Response(404, json={"detail": "no match"}))
    client = ImbueCloudConnectorClient(base_url=AnyUrl("https://example.com"))
    with pytest.raises(ImbueCloudUserNotFoundError):
        client.resolve_user_by_email(SecretStr("tok"), "nobody@example.com")

    _install_fake_transport(
        monkeypatch,
        lambda request: httpx2.Response(429, json={"detail": {"code": "rate_limited", "message": "slow down"}}),
    )
    with pytest.raises(ImbueCloudRateLimitedError):
        client.resolve_user_by_email(SecretStr("tok"), "nobody@example.com")


def test_contacts_round_trip_through_the_contacts_routes(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, str]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append((request.method, request.url.path))
        if request.method == "GET":
            return httpx2.Response(
                200,
                json={
                    "contacts": [
                        {"user_id": "user-2", "email": "bob@example.com", "trust_level": "known", "created_at": "t"}
                    ]
                },
            )
        if request.method == "PUT":
            return httpx2.Response(200, json={"user_id": "user-3", "email": None, "trust_level": "known"})
        return httpx2.Response(200, json={"deleted": True})

    _install_fake_transport(monkeypatch, handler)
    client = ImbueCloudConnectorClient(base_url=AnyUrl("https://example.com"))
    contacts = client.list_contacts(SecretStr("tok"))
    assert [entry.user_id for entry in contacts] == ["user-2"]
    assert contacts[0].trust_level == "known"
    added = client.add_contact(SecretStr("tok"), "user-3")
    assert added.user_id == "user-3"
    assert added.email is None
    client.remove_contact(SecretStr("tok"), "user-3")
    assert seen == [("GET", "/contacts"), ("PUT", "/contacts/user-3"), ("DELETE", "/contacts/user-3")]


def test_set_share_grantees_replaces_the_index_and_returns_the_count(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "PUT"
        assert request.url.path == "/shares/host-abc/grantees"
        assert _json.loads(request.content) == {"grantee_user_ids": ["user-2", "user-3"]}
        return httpx2.Response(200, json={"count": 2})

    _install_fake_transport(monkeypatch, handler)
    client = ImbueCloudConnectorClient(base_url=AnyUrl("https://example.com"))
    assert client.set_share_grantees(SecretStr("tok"), "host-abc", ["user-2", "user-3"]) == 2


# Signup codes (admin-key authenticated)


def test_admin_signup_code_methods_hit_their_routes_and_parse(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, str, str]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append((request.method, request.url.path, str(request.url.params)))
        assert request.headers["authorization"] == "Bearer adm"
        if request.method == "POST" and request.url.path == "/admin/signup-codes":
            body = _json.loads(request.content)
            assert body == {"email": "alice@imbue.com", "plan": "ally", "expires_in_days": 7, "note": "vip"}
            return httpx2.Response(
                200,
                json={
                    "id": "code-1",
                    "code": "plaintext-once",
                    "invite_url": "https://accounts.example.com/invite/plaintext-once",
                    "email": "alice@imbue.com",
                    "plan_name": "ally",
                    "expires_at": "2026-10-03T00:00:00+00:00",
                    "revoked_count": 1,
                },
            )
        if request.method == "GET":
            return httpx2.Response(
                200,
                json=[
                    {"id": "code-1", "email": "alice@imbue.com", "created_at": "t0", "is_active": True},
                    {"id": "code-0", "email": "alice@imbue.com", "created_at": "t-1", "revoked_at": "t0"},
                ],
            )
        return httpx2.Response(200, json={"status": "revoked", "id": "code-1"})

    client = _install_mock_httpx(monkeypatch, handler)
    created = client.admin_create_signup_code(
        SecretStr("adm"), "alice@imbue.com", plan="ally", expires_in_days=7, note="vip"
    )
    assert created.code.get_secret_value() == "plaintext-once"
    assert created.invite_url.endswith("/invite/plaintext-once")
    assert created.revoked_count == 1
    listed = client.admin_list_signup_codes(SecretStr("adm"), "alice@imbue.com")
    assert [entry.is_active for entry in listed] == [True, False]
    assert client.admin_revoke_signup_code(SecretStr("adm"), "code-1")["status"] == "revoked"
    assert seen == [
        ("POST", "/admin/signup-codes", ""),
        ("GET", "/admin/signup-codes", "email=alice%40imbue.com"),
        ("POST", "/admin/signup-codes/code-1/revoke", ""),
    ]


# Invitations (specs/inviting-granted-visitors/spec.md)


def test_push_share_grants_sends_the_document_and_parses_the_count(monkeypatch: pytest.MonkeyPatch) -> None:
    document = {"workspace": {"users": [], "emails": ["bob@example.com"], "email_domains": []}, "services": {}}

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "PUT"
        assert request.url.path == "/shares/host-abc/grants"
        assert _json.loads(request.content) == document
        return httpx2.Response(200, json={"host_id": "host-abc", "appended": 1})

    client = _install_mock_httpx(monkeypatch, handler)

    assert client.push_share_grants(SecretStr("tok"), "host-abc", document).appended == 1


def test_push_share_grants_surfaces_the_not_published_refusal_with_its_code(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(409, json={"detail": {"code": "not_published", "message": "not published"}})

    client = _install_mock_httpx(monkeypatch, handler)

    with pytest.raises(ImbueCloudShareRefusedError) as excinfo:
        client.push_share_grants(SecretStr("tok"), "host-abc", {})
    assert excinfo.value.code == "not_published"


def test_invite_grantee_sends_only_the_fields_given_and_parses_the_outcome(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "POST"
        assert request.url.path == "/shares/host-abc/invitations"
        assert _json.loads(request.content) == {
            "email": "bob@example.com",
            "app": "world-of-nonsense",
            "workspace_name": "alpha",
            "app_display_name": "World of Nonsense",
        }
        return httpx2.Response(200, json={"outcome": "invited", "invited_at": "2026-09-30T12:00:00+00:00"})

    client = _install_mock_httpx(monkeypatch, handler)

    result = client.invite_grantee(
        SecretStr("tok"),
        "host-abc",
        user_id=None,
        email="bob@example.com",
        app="world-of-nonsense",
        link=None,
        workspace_name="alpha",
        app_display_name="World of Nonsense",
    )

    assert result.outcome is InvitationOutcome.INVITED
    assert result.invited_at == "2026-09-30T12:00:00+00:00"


def test_invite_grantee_maps_the_409_codes_and_tolerates_an_unknown_outcome(monkeypatch: pytest.MonkeyPatch) -> None:
    answers = iter(
        [
            httpx2.Response(409, json={"detail": {"code": "grants_out_of_date", "message": "push first"}}),
            httpx2.Response(409, json={"detail": {"code": "not_invitable", "message": "already joined"}}),
            httpx2.Response(200, json={"outcome": "something_newer", "invited_at": None}),
        ]
    )

    def handler(request: httpx2.Request) -> httpx2.Response:
        return next(answers)

    client = _install_mock_httpx(monkeypatch, handler)

    with pytest.raises(ImbueCloudShareRefusedError) as out_of_date:
        client.invite_grantee(
            SecretStr("tok"),
            "host-abc",
            user_id="u",
            email=None,
            app=None,
            link=None,
            workspace_name=None,
            app_display_name=None,
        )
    with pytest.raises(ImbueCloudShareRefusedError) as not_invitable:
        client.invite_grantee(
            SecretStr("tok"),
            "host-abc",
            user_id="u",
            email=None,
            app=None,
            link=None,
            workspace_name=None,
            app_display_name=None,
        )
    newer = client.invite_grantee(
        SecretStr("tok"),
        "host-abc",
        user_id="u",
        email=None,
        app=None,
        link=None,
        workspace_name=None,
        app_display_name=None,
    )

    assert out_of_date.value.code == "grants_out_of_date"
    assert not_invitable.value.code == "not_invitable"
    assert newer.outcome is InvitationOutcome.UNKNOWN


def test_list_invitation_outcomes_parses_each_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/shares/host-abc/invitation-outcomes"
        return httpx2.Response(
            200,
            json={
                "host_id": "host-abc",
                "outcomes": [
                    {
                        "kind": "email",
                        "value": "bob@example.com",
                        "app": "system_interface",
                        "outcome": "invited",
                        "invited_at": "2026-09-30T12:00:00+00:00",
                        "joined_at": None,
                        "last_visited_at": None,
                    },
                    {"kind": "user", "value": "u-2", "app": "notes", "outcome": None, "invited_at": None},
                ],
            },
        )

    client = _install_mock_httpx(monkeypatch, handler)

    outcomes = client.list_invitation_outcomes(SecretStr("tok"), "host-abc")

    assert [entry.outcome for entry in outcomes] == [InvitationOutcome.INVITED, None]
    assert outcomes[1].joined_at is None


def test_send_mobile_access_link_sends_only_the_fields_given_and_parses_the_outcome(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app_link = "https://world-of-nonsense-fs6k.host-abc.owner.us1.shares.example/"
    bodies: list[dict[str, str]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "POST"
        assert request.url.path == "/shares/host-abc/mobile-access-link"
        bodies.append(_json.loads(request.content))
        return httpx2.Response(
            200,
            json={"outcome": "sent", "recipient_email": "owner@example.com", "sent_at": "2026-09-30T12:00:00+00:00"},
        )

    client = _install_mock_httpx(monkeypatch, handler)

    for_app = client.send_mobile_access_link(
        SecretStr("tok"), "host-abc", link=app_link, workspace_name="alpha", app_name="World of Nonsense"
    )
    client.send_mobile_access_link(SecretStr("tok"), "host-abc", link=None, workspace_name=None, app_name=None)

    assert for_app.outcome is MobileAccessLinkOutcome.SENT
    assert for_app.recipient_email == "owner@example.com"
    assert bodies == [{"link": app_link, "workspace_name": "alpha", "app_name": "World of Nonsense"}, {}]


def test_notification_preferences_round_trip(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, str]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append((request.method, request.url.path))
        if request.method == "PUT":
            assert _json.loads(request.content) == {"email_enabled": False, "in_app_enabled": True}
            return httpx2.Response(200, json={"email_enabled": False, "in_app_enabled": True})
        return httpx2.Response(200, json={"email_enabled": True, "in_app_enabled": True})

    client = _install_mock_httpx(monkeypatch, handler)

    before = client.get_notification_preferences(SecretStr("tok"))
    after = client.set_notification_preferences(SecretStr("tok"), email_enabled=False, in_app_enabled=True)

    assert before.email_enabled is True
    assert after.email_enabled is False
    assert seen == [
        ("GET", "/accounts/me/notification-preferences"),
        ("PUT", "/accounts/me/notification-preferences"),
    ]


def test_lease_host_sends_the_declared_ports_only_when_declared(monkeypatch: pytest.MonkeyPatch) -> None:
    """The create's declarations ride the lease body as ``{guest_port, protocol}`` entries
    (specs/published-ports); a create without declarations keeps the old body shape."""
    bodies: list[dict[str, object]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        bodies.append(_json.loads(request.content))
        return httpx2.Response(
            200,
            json={
                "host_db_id": "00000000-0000-0000-0000-000000000001",
                "vps_address": "10.0.0.1",
                "ssh_port": 22,
                "ssh_user": "root",
                "container_ssh_port": 2222,
                "agent_id": "agent-abc",
                "host_id": "host-xyz",
                "host_name": "my-host",
                "published_ports": [{"guest_port": 59000, "protocol": "udp", "host_port": 22012}],
            },
        )

    _install_fake_transport(monkeypatch, handler)
    client = ImbueCloudConnectorClient(base_url=AnyUrl("https://example.com"))
    result = client.lease_host(
        SecretStr("tok"),
        LeaseAttributes(cpus=2),
        "ssh-ed25519 AAAA",
        "my-host",
        published_ports=parse_published_port_declarations(["59000/udp", "59000/tcp"]),
    )
    assert bodies[-1]["published_ports"] == [
        {"guest_port": 59000, "protocol": "udp"},
        {"guest_port": 59000, "protocol": "tcp"},
    ]
    assert result.published_ports == (
        PublishedPortInfo(guest_port=59000, protocol=PublishedPortProtocol.UDP, host_port=22012),
    )
    client.lease_host(SecretStr("tok"), LeaseAttributes(cpus=2), "ssh-ed25519 AAAA", "my-host")
    assert "published_ports" not in bodies[-1]


def test_push_share_grants_parses_the_share_the_outcomes_and_the_identities(monkeypatch: pytest.MonkeyPatch) -> None:
    # One push answers everything the share panel reads after a save: the
    # share's status document, the invitation outcomes, and the grantees' records.
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            json={
                "host_id": "host-abc",
                "appended": 2,
                "share": {
                    "host_id": "host-abc",
                    "workspace_domain": "host-abc.owner.us1.shares.example",
                    "region": "us1",
                    "state": "active",
                    "relay_endpoints": [{"relay_id": "relay-1", "endpoint": "relay-us1.example:7000"}],
                    "relays": [{"relay_id": "relay-1", "last_login_at": "2026-09-30T12:00:00+00:00"}],
                    "last_tunnel_login_at": "2026-09-30T12:00:00+00:00",
                    "cert_not_after": "2026-12-30T00:00:00+00:00",
                    "needs_reshare": False,
                    "media_port": 40001,
                },
                "outcomes": [
                    {"kind": "email", "value": "bob@example.com", "app": "system_interface", "outcome": "invited"},
                    {"kind": "user", "value": "u-2", "app": "notes", "outcome": "a-newer-outcome"},
                ],
                "identities": [{"user_id": "u-2", "email": "carol@example.com", "display_name": "Carol"}],
            },
        )

    client = _install_mock_httpx(monkeypatch, handler)

    result = client.push_share_grants(SecretStr("tok"), "host-abc", {})

    assert result.appended == 2
    assert result.share is not None
    assert result.share.workspace_domain == "host-abc.owner.us1.shares.example"
    assert result.share.state == "active"
    assert result.share.media_port == 40001
    assert [entry.relay_id for entry in result.share.relay_endpoints] == ["relay-1"]
    assert result.outcomes is not None
    assert [entry.outcome for entry in result.outcomes] == [InvitationOutcome.INVITED, InvitationOutcome.UNKNOWN]
    assert result.identities is not None
    assert [(record.user_id, record.email, record.display_name) for record in result.identities] == [
        ("u-2", "carol@example.com", "Carol")
    ]


def test_push_share_grants_leaves_what_an_older_connector_omits_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    # A connector that answers only the count says nothing about the share, the
    # outcomes, or the identities: None, never an empty answer the caller
    # would mistake for "no outcomes" or "unpublished".
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"host_id": "host-abc", "appended": 1})

    client = _install_mock_httpx(monkeypatch, handler)

    result = client.push_share_grants(SecretStr("tok"), "host-abc", {})

    assert result.appended == 1
    assert result.share is None
    assert result.outcomes is None
    assert result.identities is None


# Backup repositories (the backup store)


def _make_backup_client(handler) -> ImbueCloudConnectorClient:
    return ImbueCloudConnectorClient(base_url=AnyUrl("https://example.com"), transport=httpx2.MockTransport(handler))


def _backup_credentials_response() -> dict:
    return {
        "workspace_id": "agent-abc",
        "repository_url": "rest:https://backups.example.com/user1/agent-abc/",
        "rest_username": "agent-abc",
        "rest_password": "tok-secret",
    }


def test_create_backup_repository_parses_credentials() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "POST"
        assert request.url.path == "/backups/repositories"
        assert _json.loads(request.content) == {"workspace_id": "agent-abc"}
        return httpx2.Response(200, json=_backup_credentials_response())

    credentials = _make_backup_client(handler).create_backup_repository(SecretStr("tok"), "agent-abc")
    assert credentials.workspace_id == "agent-abc"
    assert credentials.repository_url == "rest:https://backups.example.com/user1/agent-abc/"
    assert credentials.rest_username == "agent-abc"
    assert credentials.rest_password.get_secret_value() == "tok-secret"
    # The token is a secret: it never shows in the model's repr.
    assert "tok-secret" not in repr(credentials)


def test_create_backup_repository_quota_exceeded_raises_the_quota_error() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            403,
            json={
                "detail": {
                    "code": "quota_exceeded",
                    "entitlement": "max_buckets",
                    "limit": 5,
                    "current": 5,
                    "message": "Quota exceeded: 5 of 5 backup repositories",
                }
            },
        )

    with pytest.raises(ImbueCloudQuotaExceededError) as exc_info:
        _make_backup_client(handler).create_backup_repository(SecretStr("tok"), "agent-abc")
    assert exc_info.value.entitlement == "max_buckets"


def test_create_backup_repository_account_suspended_403_raises_the_typed_error() -> None:
    # The backup routes answer the account refusals like every other account
    # route; a suspended user must not read as a bad token.
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            403,
            json={"detail": {"code": "account_suspended", "message": "This account is suspended. Contact support."}},
        )

    with pytest.raises(ImbueCloudAccountSuspendedError, match="suspended"):
        _make_backup_client(handler).create_backup_repository(SecretStr("tok"), "agent-abc")


def test_create_backup_repository_store_unavailable_raises_typed_error() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            503, json={"detail": {"code": "backup_store_unavailable", "message": "backup store unreachable"}}
        )

    with pytest.raises(ImbueCloudBackupStoreUnavailableError, match="^backup store unreachable$"):
        _make_backup_client(handler).create_backup_repository(SecretStr("tok"), "agent-abc")


def test_create_backup_repository_bad_workspace_raises_generic_error() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(400, json={"detail": "No workspace record named agent-zzz"})

    with pytest.raises(ImbueCloudBackupRepositoryError, match="agent-zzz"):
        _make_backup_client(handler).create_backup_repository(SecretStr("tok"), "agent-zzz")


# this tests: IF the connector answers 200 with credentials that lack a member
# THEN: the client raises its own backup repository error, and neither its text nor a chained cause holds the token
@pytest.mark.parametrize(
    "ask_for_credentials",
    [ImbueCloudConnectorClient.create_backup_repository, ImbueCloudConnectorClient.roll_backup_repository_token],
)
def test_backup_repository_credentials_the_client_cannot_read_raise_without_the_token(
    ask_for_credentials: Callable[[ImbueCloudConnectorClient, SecretStr, str], BackupRepositoryCredentials],
) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        body = _backup_credentials_response()
        del body["repository_url"]
        return httpx2.Response(200, json=body)

    with pytest.raises(ImbueCloudBackupRepositoryError, match="repository_url") as exc_info:
        ask_for_credentials(_make_backup_client(handler), SecretStr("tok"), "agent-abc")

    assert "tok-secret" not in str(exc_info.value)
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__suppress_context__ is True


@pytest.mark.parametrize(
    "ask_for_credentials",
    [ImbueCloudConnectorClient.create_backup_repository, ImbueCloudConnectorClient.roll_backup_repository_token],
)
def test_backup_repository_credentials_cut_short_raise_without_the_token(
    ask_for_credentials: Callable[[ImbueCloudConnectorClient, SecretStr, str], BackupRepositoryCredentials],
) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, content=b'{"rest_username": "agent-abc", "rest_password": "tok-secret')

    with pytest.raises(ImbueCloudBackupRepositoryError, match="non-JSON") as exc_info:
        ask_for_credentials(_make_backup_client(handler), SecretStr("tok"), "agent-abc")

    assert "tok-secret" not in str(exc_info.value)
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__suppress_context__ is True


def test_list_backup_repositories_parses_entries() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/backups/repositories"
        return httpx2.Response(
            200,
            json=[
                {
                    "workspace_id": "agent-abc",
                    "repository_url": "rest:https://backups.example.com/user1/agent-abc/",
                    "used_bytes": 1234,
                    "created_at": "2026-10-31T00:00:00Z",
                    "a_future_field": "ignored",
                }
            ],
        )

    items = _make_backup_client(handler).list_backup_repositories(SecretStr("tok"))
    assert [(item.workspace_id, item.used_bytes) for item in items] == [("agent-abc", 1234)]


def test_roll_backup_repository_token_posts_to_the_workspace_route() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "POST"
        assert request.url.path == "/backups/repositories/agent-abc/roll-token"
        return httpx2.Response(200, json=_backup_credentials_response())

    credentials = _make_backup_client(handler).roll_backup_repository_token(SecretStr("tok"), "agent-abc")
    assert credentials.rest_password.get_secret_value() == "tok-secret"


def test_roll_backup_repository_token_not_found_raises() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(404, json={"detail": {"code": "not_found", "message": "no such repository"}})

    with pytest.raises(ImbueCloudBackupRepositoryNotFoundError, match="^no such repository$"):
        _make_backup_client(handler).roll_backup_repository_token(SecretStr("tok"), "agent-abc")


def test_destroy_backup_repository_loops_while_objects_remain() -> None:
    calls: list[str] = []
    waits: list[float] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "DELETE"
        assert request.url.path == "/backups/repositories/agent-abc"
        calls.append(request.url.path)
        if len(calls) < 3:
            return httpx2.Response(202, json={"status": "deleting", "remaining": True})
        return httpx2.Response(200, json={"status": "deleted"})

    _make_backup_client(handler).destroy_backup_repository(
        SecretStr("tok"), "agent-abc", wait_between_calls=waits.append
    )
    assert len(calls) == 3
    assert len(waits) == 2


def test_destroy_backup_repository_gives_up_after_the_bounded_number_of_calls() -> None:
    call_count = 0

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal call_count
        call_count += 1
        return httpx2.Response(202, json={"status": "deleting", "remaining": True})

    with pytest.raises(ImbueCloudBackupRepositoryDeleteTimeoutError):
        _make_backup_client(handler).destroy_backup_repository(
            SecretStr("tok"), "agent-abc", wait_between_calls=lambda seconds: None
        )
    assert call_count == connector_client_module._REPOSITORY_DESTROY_MAX_CALLS


def test_destroy_backup_repository_workspace_active_raises_typed_error() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            409, json={"detail": {"code": "workspace_active", "message": "destroy the workspace first"}}
        )

    with pytest.raises(ImbueCloudWorkspaceActiveError, match="^destroy the workspace first$"):
        _make_backup_client(handler).destroy_backup_repository(
            SecretStr("tok"), "agent-abc", wait_between_calls=lambda seconds: None
        )


def test_get_backup_storage_usage_parses_and_coerces_unknown_mode() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/backups/usage"
        return httpx2.Response(
            200,
            json={"used_bytes": 10, "quota_bytes": 100, "hard_limit_bytes": 110, "mode": "some-future-mode"},
        )

    usage = _make_backup_client(handler).get_backup_storage_usage(SecretStr("tok"))
    assert usage.used_bytes == 10
    assert usage.hard_limit_bytes == 110
    assert usage.mode == BackupStorageMode.UNKNOWN


def test_get_backup_storage_usage_parses_known_mode() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200, json={"used_bytes": 0, "quota_bytes": 100, "hard_limit_bytes": 110, "mode": "readonly"}
        )

    assert _make_backup_client(handler).get_backup_storage_usage(SecretStr("tok")).mode == BackupStorageMode.READONLY


def test_backup_route_auth_upstream_unavailable_503_raises_the_unreachable_error() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(503, json={"detail": {"code": "auth_upstream_unavailable", "message": "down"}})

    with pytest.raises(ImbueCloudUnreachableError):
        _make_backup_client(handler).get_backup_storage_usage(SecretStr("tok"))


def test_freeze_bucket_posts_to_the_compat_route() -> None:
    seen: list[tuple[str, str]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append((request.method, request.url.path))
        return httpx2.Response(200, json={"status": "frozen"})

    _make_backup_client(handler).freeze_bucket(SecretStr("tok"), "u--agent-abc")
    assert seen == [("POST", "/buckets/u--agent-abc/freeze")]


# The recipient's side of sharing (specs/shared-with-me/spec.md)


def test_list_shared_with_me_parses_the_match_set_and_each_share(monkeypatch: pytest.MonkeyPatch) -> None:
    share = {
        "host_id": "host-abc",
        "workspace_id": "agent-abc",
        "share_key": "agent-abc",
        "workspace_domain": "k3j9.a1b2.us1.shares.example",
        "workspace_name": "alpha",
        "owner": {"user_id": "11111111-1111-4111-8111-111111111111", "email": "o@example.com"},
        "status": "invited",
        "granted_via": "domain",
        "latest_grant_at": "2026-11-04T09:00:00+00:00",
        "targets": [
            {
                "app": "system_interface",
                "link": "https://shell-1.k3j9.a1b2.us1.shares.example/",
                "granted_via": "domain",
            },
            {"app": "notes", "link": None, "granted_via": "user", "is_granted_as_app": True},
        ],
        "a_field_from_a_newer_connector": 1,
    }

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "GET"
        assert request.url.path == "/shares/shared-with-me"
        return httpx2.Response(
            200,
            json={
                "matches": [{"share_key": "agent-abc", "version": 3, "response": "accepted", "is_visited": True}],
                "shares": [share],
            },
        )

    client = _install_mock_httpx(monkeypatch, handler)

    listing = client.list_shared_with_me(SecretStr("tok"))

    assert [(match.share_key, match.version, match.response, match.is_visited) for match in listing.matches] == [
        ("agent-abc", 3, ShareResponseKind.ACCEPTED, True)
    ]
    assert len(listing.shares) == 1
    assert listing.shares[0].status is ShareStatus.INVITED
    assert listing.shares[0].granted_via is ShareGrantedVia.DOMAIN
    assert listing.shares[0].owner.email == "o@example.com"
    assert listing.shares[0].targets[0].link == "https://shell-1.k3j9.a1b2.us1.shares.example/"
    assert [(target.app, target.is_granted_as_app) for target in listing.shares[0].targets] == [
        ("system_interface", False),
        ("notes", True),
    ]


def test_list_shared_with_me_coerces_unknown_enum_values_defaults_absent_fields_and_reads_the_matches_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/shares/shared-with-me/matches":
            return httpx2.Response(200, json={"matches": [{"share_key": "host-abc", "version": 2}]})
        share = {
            "host_id": "host-abc",
            "share_key": "host-abc",
            "workspace_domain": "d.example",
            "owner": {"user_id": "11111111-1111-4111-8111-111111111111"},
            "status": "something-new",
            "granted_via": "telepathy",
            "latest_grant_at": "2026-11-04T09:00:00+00:00",
        }
        return httpx2.Response(200, json={"matches": [], "shares": [share]})

    client = _install_mock_httpx(monkeypatch, handler)

    listing = client.list_shared_with_me(SecretStr("tok"))
    assert listing.shares[0].status is ShareStatus.UNKNOWN
    assert listing.shares[0].granted_via is ShareGrantedVia.UNKNOWN
    share_parsed = listing.shares[0]
    assert (share_parsed.workspace_id, share_parsed.workspace_name, share_parsed.targets) == (None, None, ())
    assert (share_parsed.last_seen_at, share_parsed.first_visited_at, share_parsed.last_visited_at) == (
        None,
        None,
        None,
    )
    (polled,) = client.list_shared_with_me_matches(SecretStr("tok"))
    assert (polled.share_key, polled.version, polled.response, polled.is_visited) == ("host-abc", 2, None, False)


def test_the_listing_and_its_matches_report_an_old_connector_as_unavailable_but_not_a_specific_404(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def old_connector(request: httpx2.Request) -> httpx2.Response:
        # The listing path matches the old DELETE /shares/{host_id} route with
        # the wrong method, so FastAPI answers 405 there and 404 elsewhere.
        if request.url.path == "/shares/shared-with-me":
            return httpx2.Response(405, json={"detail": "Method Not Allowed"})
        return httpx2.Response(404, json={"detail": "Not Found"})

    client = _install_mock_httpx(monkeypatch, old_connector)
    with pytest.raises(ImbueCloudShareRefusedError) as listing_refusal:
        client.list_shared_with_me(SecretStr("tok"))
    with pytest.raises(ImbueCloudShareRefusedError) as matches_refusal:
        client.list_shared_with_me_matches(SecretStr("tok"))

    def specific_404(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(404, json={"detail": "No such thing"})

    client = _install_mock_httpx(monkeypatch, specific_404)
    with pytest.raises(ImbueCloudShareError) as specific:
        client.list_shared_with_me(SecretStr("tok"))

    assert listing_refusal.value.code == "shared_with_me_unavailable"
    assert matches_refusal.value.code == "shared_with_me_unavailable"
    assert not isinstance(specific.value, ImbueCloudShareRefusedError)


def test_set_and_clear_share_response_send_the_right_requests_and_map_refusals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, str, bytes]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append((request.method, request.url.path, request.content))
        if request.method == "PUT" and b"reported" in request.content:
            return httpx2.Response(429, json={"detail": {"code": "rate_limited", "message": "too many"}})
        if request.method == "DELETE" and request.url.path.endswith("/host-frozen/response"):
            return httpx2.Response(409, json={"detail": {"code": "already_reported", "message": "frozen"}})
        if request.method == "DELETE":
            return httpx2.Response(200, json={"host_id": "host-abc", "share_key": "agent-abc", "response": None})
        return httpx2.Response(200, json={"host_id": "host-abc", "share_key": "agent-abc", "response": "accepted"})

    client = _install_mock_httpx(monkeypatch, handler)

    accepted = client.set_share_response(SecretStr("tok"), "host-abc", ShareResponseKind.ACCEPTED)
    assert accepted.response is ShareResponseKind.ACCEPTED
    assert seen[0][:2] == ("PUT", "/shares/shared-with-me/host-abc/response")
    assert _json.loads(seen[0][2]) == {"response": "accepted"}
    cleared = client.clear_share_response(SecretStr("tok"), "host-abc")
    assert cleared.response is None and cleared.share_key == "agent-abc"
    assert seen[1][:2] == ("DELETE", "/shares/shared-with-me/host-abc/response")
    with pytest.raises(ImbueCloudRateLimitedError):
        client.set_share_response(SecretStr("tok"), "host-abc", ShareResponseKind.REPORTED)
    with pytest.raises(ImbueCloudShareRefusedError) as excinfo:
        client.clear_share_response(SecretStr("tok"), "host-frozen")
    assert excinfo.value.code == "already_reported"


def test_a_response_on_a_share_that_does_not_name_the_caller_is_refused_as_share_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(404, json={"detail": "No share found for host 'host-abc'"})

    client = _install_mock_httpx(monkeypatch, handler)

    with pytest.raises(ImbueCloudShareRefusedError, match="No share found") as set_excinfo:
        client.set_share_response(SecretStr("tok"), "host-abc", ShareResponseKind.DECLINED)
    with pytest.raises(ImbueCloudShareRefusedError) as clear_excinfo:
        client.clear_share_response(SecretStr("tok"), "host-abc")
    assert (set_excinfo.value.code, clear_excinfo.value.code) == ("share_not_found", "share_not_found")


def test_the_wire_enums_coercion_member_is_never_sent_as_a_response(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        sent.append(request.url.path)
        return httpx2.Response(200, json={"host_id": "host-abc", "share_key": "agent-abc", "response": "accepted"})

    client = _install_mock_httpx(monkeypatch, handler)

    with pytest.raises(ImbueCloudShareError, match="accepted, declined, or reported"):
        client.set_share_response(SecretStr("tok"), "host-abc", ShareResponseKind.UNKNOWN)
    assert sent == []


def test_a_response_against_a_connector_without_the_routes_is_refused_as_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(404, json={"detail": "Not Found"})

    client = _install_mock_httpx(monkeypatch, handler)

    with pytest.raises(ImbueCloudShareRefusedError) as set_excinfo:
        client.set_share_response(SecretStr("tok"), "host-abc", ShareResponseKind.DECLINED)
    with pytest.raises(ImbueCloudShareRefusedError) as clear_excinfo:
        client.clear_share_response(SecretStr("tok"), "host-abc")
    assert (set_excinfo.value.code, clear_excinfo.value.code) == (
        "shared_with_me_unavailable",
        "shared_with_me_unavailable",
    )


def test_mint_browser_session_code_relays_the_per_minute_limit_with_its_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(429, json={"detail": {"code": "rate_limited", "message": "Too many codes minted"}})

    client = _install_mock_httpx(monkeypatch, handler)

    with pytest.raises(ImbueCloudRateLimitedError, match="Too many codes minted"):
        client.mint_browser_session_code(SecretStr("tok"))


def test_mint_browser_session_code_parses_the_code_and_the_ttl(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "POST"
        assert request.url.path == "/auth/browser-session-code"
        return httpx2.Response(200, json={"code": "c0de", "expires_in_seconds": 60})

    client = _install_mock_httpx(monkeypatch, handler)

    minted = client.mint_browser_session_code(SecretStr("tok"))

    assert minted.code.get_secret_value() == "c0de"
    assert minted.expires_in_seconds == 60


def test_list_sync_records_with_shares_carries_the_shared_with_me_matches_when_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            json={
                "records": [],
                "shared_agent_ids": [],
                "shared_with_me_matches": [
                    {"share_key": "agent-9", "version": 4, "response": None, "is_visited": False}
                ],
            },
        )

    client = _install_mock_httpx(monkeypatch, handler)

    matches = client.list_sync_records_with_shares(SecretStr("tok")).shared_with_me_matches
    assert matches is not None
    (match,) = matches
    assert (match.share_key, match.version, match.response, match.is_visited) == ("agent-9", 4, None, False)


def test_list_sync_records_with_shares_reads_null_matches_as_none_and_refuses_a_wrong_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def null_matches(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"records": [], "shared_agent_ids": [], "shared_with_me_matches": None})

    assert (
        _install_mock_httpx(monkeypatch, null_matches)
        .list_sync_records_with_shares(SecretStr("tok"))
        .shared_with_me_matches
        is None
    )

    def scalar_matches(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"records": [], "shared_agent_ids": [], "shared_with_me_matches": 7})

    with pytest.raises(ImbueCloudSyncError, match="shared-with-me matches"):
        _install_mock_httpx(monkeypatch, scalar_matches).list_sync_records_with_shares(SecretStr("tok"))


def test_push_share_grants_carries_the_refused_entries_of_a_grants_refused_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            409,
            json={
                "detail": {
                    "code": "grants_refused",
                    "message": "acme.example is not your domain",
                    "refusals": [
                        {"scope": "workspace", "kind": "email_domain", "value": "acme.example", "message": "no"}
                    ],
                }
            },
        )

    client = _install_mock_httpx(monkeypatch, handler)

    with pytest.raises(ImbueCloudShareRefusedError) as excinfo:
        client.push_share_grants(SecretStr("tok"), "host-abc", {"workspace": {"email_domains": ["acme.example"]}})

    assert excinfo.value.code == "grants_refused"
    assert excinfo.value.refusals == (
        {"scope": "workspace", "kind": "email_domain", "value": "acme.example", "message": "no"},
    )


def test_admin_resize_machine_posts_only_the_given_targets_to_the_admin_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, str | None, dict]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append((request.url.path, request.headers.get("authorization"), _json.loads(request.content)))
        return httpx2.Response(
            200,
            json={
                "host_db_id": "00000000-0000-0000-0000-000000000042",
                "status": "leased",
                "memory_units": 8,
                "target_memory_units": 16,
                "disk_gb": 44,
                "target_disk_gb": None,
            },
        )

    client = _install_mock_httpx(monkeypatch, handler)
    recorded = client.admin_resize_machine(
        SecretStr("adminkey"), "00000000-0000-0000-0000-000000000042", target_memory_units=16, target_disk_gb=None
    )
    client.admin_resize_machine(
        SecretStr("adminkey"), "00000000-0000-0000-0000-000000000042", target_memory_units=None, target_disk_gb=80
    )

    assert recorded["target_memory_units"] == 16
    assert seen == [
        (
            "/admin/machines/00000000-0000-0000-0000-000000000042/resize",
            "Bearer adminkey",
            {"target_memory_units": 16},
        ),
        ("/admin/machines/00000000-0000-0000-0000-000000000042/resize", "Bearer adminkey", {"target_disk_gb": 80}),
    ]


def test_admin_resize_machine_raises_the_connectors_own_sentence_for_a_size_it_refuses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    refusal = "target_memory_units must be a multiple of 8 between 8 and 128, got 12"

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/admin/machines/00000000-0000-0000-0000-000000000042/resize"
        return httpx2.Response(400, json={"detail": refusal})

    client = _install_mock_httpx(monkeypatch, handler)
    with pytest.raises(ImbueCloudConnectorError) as excinfo:
        client.admin_resize_machine(
            SecretStr("adminkey"), "00000000-0000-0000-0000-000000000042", target_memory_units=12, target_disk_gb=None
        )

    assert str(excinfo.value) == refusal


def test_admin_resize_machine_names_a_connector_without_the_route(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(404, json={"detail": "Not Found"})

    client = _install_mock_httpx(monkeypatch, handler)
    with pytest.raises(ImbueCloudConnectorError, match="does not serve machine resizing"):
        client.admin_resize_machine(
            SecretStr("adminkey"), "00000000-0000-0000-0000-000000000042", target_memory_units=16, target_disk_gb=None
        )


# Studio referrals (admin-key authenticated)

_REFERRAL_LINK_WIRE: dict[str, object] = {
    "id": "link-1",
    "url": "https://accounts.example.com/join/tok",
    "owner_user_id": "user-1",
    "owner_email": "alice@imbue.com",
    "is_default": True,
    "label": None,
    "max_uses": 5,
    "used_count": 1,
    "remaining_uses": 4,
    "created_at": "t0",
    "granted_at": "t0",
    "seen_at": None,
    "revoked_at": None,
}


def test_admin_referral_methods_hit_their_routes_and_parse(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, str, str, object]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        body = _json.loads(request.content) if request.content else None
        seen.append((request.method, request.url.path, str(request.url.params), body))
        assert request.headers["authorization"] == "Bearer adm"
        path = request.url.path
        if path == "/admin/referrals/candidates":
            return httpx2.Response(
                200,
                json={
                    "items": [
                        {
                            "user_id": "user-1",
                            "email": "alice@imbue.com",
                            "plan_name": "explorer",
                            "account_created_at": "t0",
                            "remaining_referrals": 0,
                            "granted_referrals": 0,
                            "referred_signups": 0,
                            "flagged_referees": 1,
                            "is_paused": True,
                        }
                    ],
                    "total": 7,
                    "offset": 100,
                },
            )
        if path == "/admin/referrals/grants":
            return httpx2.Response(200, json={**_REFERRAL_LINK_WIRE, "resolved_request": True})
        if path == "/admin/referrals/links":
            if request.method == "POST":
                return httpx2.Response(200, json=_REFERRAL_LINK_WIRE)
            return httpx2.Response(200, json={"items": [_REFERRAL_LINK_WIRE], "next_cursor": "c-2", "total": 3})
        if path == "/admin/referrals/signups":
            return httpx2.Response(
                200,
                json={
                    "items": [{"id": "s-1", "referral_link_id": "link-1", "user_id": "user-2", "created_at": "t1"}],
                    "next_cursor": None,
                    "total": 1,
                },
            )
        if path == "/admin/referrals/requests":
            return httpx2.Response(
                200,
                json={
                    "items": [
                        {
                            "id": "r-1",
                            "user_id": "user-1",
                            "created_at": "t0",
                            "requested_referrals": 12,
                            "referral_summary": {
                                "granted_referrals": 5,
                                "used_referrals": 1,
                                "remaining_referrals": 4,
                                "flagged_referees": 0,
                            },
                        }
                    ],
                    "next_cursor": None,
                    "total": 1,
                },
            )
        return httpx2.Response(200, json={"status": "ok"})

    client = _install_mock_httpx(monkeypatch, handler)
    key = SecretStr("adm")
    candidates_page = client.admin_list_referral_candidates(key, 50, 100)
    assert (candidates_page.total, candidates_page.offset) == (7, 100)
    assert [(c.flagged_referees, c.is_paused) for c in candidates_page.items] == [(1, True)]
    assert client.admin_grant_referrals(key, "alice@imbue.com", 5).resolved_request is True
    assert client.admin_create_referral_link(key, 100, "newsletter", None).remaining_uses == 4
    links_page = client.admin_list_referral_links(key, "alice@imbue.com", query="news", before="c-1")
    assert [link.id for link in links_page.items] == ["link-1"]
    assert (links_page.next_cursor, links_page.total) == ("c-2", 3)
    assert client.admin_revoke_referral_link(key, "link-1") == {"status": "ok"}
    assert [s.user_id for s in client.admin_list_referral_signups(key, None).items] == ["user-2"]
    requests_page = client.admin_list_referral_requests(key, include_resolved=True)
    assert [r.id for r in requests_page.items] == ["r-1"]
    first_summary = requests_page.items[0].referral_summary
    assert first_summary is not None and first_summary.remaining_referrals == 4
    assert client.admin_decline_referral_request(key, "r-1") == {"status": "ok"}
    assert client.admin_ignore_referral_request(key, "r-2") == {"status": "ok"}
    assert client.admin_referrals_post(key, "pause", {"email": None}) == {"status": "ok"}
    assert client.admin_get_referrals_status(key) == {"status": "ok"}
    assert seen[-3:] == [
        ("POST", "/admin/referrals/requests/r-2/ignore", "", None),
        ("POST", "/admin/referrals/pause", "", {"email": None}),
        ("GET", "/admin/referrals/status", "", None),
    ]
    assert seen[:-3] == [
        ("GET", "/admin/referrals/candidates", "limit=50&offset=100", None),
        ("POST", "/admin/referrals/grants", "", {"email": "alice@imbue.com", "uses": 5}),
        ("POST", "/admin/referrals/links", "", {"max_uses": 100, "label": "newsletter", "owner_email": None}),
        ("GET", "/admin/referrals/links", "limit=50&email=alice%40imbue.com&q=news&before=c-1", None),
        ("POST", "/admin/referrals/links/link-1/revoke", "", None),
        ("GET", "/admin/referrals/signups", "limit=50", None),
        ("GET", "/admin/referrals/requests", "include_resolved=true&limit=50", None),
        ("POST", "/admin/referrals/requests/r-1/decline", "", None),
    ]
