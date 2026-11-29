"""Unit tests for :class:`LatchkeyGatewayClient`.

A :class:`httpx2.MockTransport` is injected via the ``transport`` field
so each test can stub the gateway's HTTP layer without any real I/O.
"""

import json
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Final

import httpx2
import pytest
from pydantic import JsonValue

from imbue.minds.desktop_client.latchkey.gateway_client import AccountsRequestPayload
from imbue.minds.desktop_client.latchkey.gateway_client import CustomServiceRequestPayload
from imbue.minds.desktop_client.latchkey.gateway_client import FileSharingRequestPayload
from imbue.minds.desktop_client.latchkey.gateway_client import LatchkeyGatewayClient
from imbue.minds.desktop_client.latchkey.gateway_client import LatchkeyGatewayClientError
from imbue.minds.desktop_client.latchkey.gateway_client import PermissionRequestDeleted
from imbue.minds.desktop_client.latchkey.gateway_client import PermissionRequestRefusedError
from imbue.minds.desktop_client.latchkey.gateway_client import PredefinedRequestPayload
from imbue.minds.desktop_client.latchkey.gateway_client import StreamedPermissionRequest
from imbue.minds.desktop_client.latchkey.gateway_client import WorkspaceRequestPayload
from imbue.mngr_latchkey.account_scopes import build_account_grant
from imbue.mngr_latchkey.file_sharing import FileSharingAccess
from imbue.mngr_latchkey.store import acquire_forward_lock
from imbue.mngr_latchkey.store import update_forward_owner_gateway_port
from imbue.mngr_latchkey.testing import make_full_fake_latchkey

# How long the restart-window test leaves initialization waiting with nothing
# owning the latchkey directory. A few of the wait's poll intervals is all it
# takes to tell waiting apart from giving up.
_RESTART_WINDOW_SECONDS: Final[float] = 1.0
_INITIALIZATION_TIMEOUT_SECONDS: Final[float] = 10.0


def _pending_only(
    items: list[StreamedPermissionRequest | PermissionRequestDeleted],
) -> list[StreamedPermissionRequest]:
    """The streamed lines as pending requests, which every line of a stream carrying no deletion is."""
    pending: list[StreamedPermissionRequest] = []
    for item in items:
        assert isinstance(item, StreamedPermissionRequest), item
        pending.append(item)
    return pending


def _build_client(handler: Callable[[httpx2.Request], httpx2.Response]) -> LatchkeyGatewayClient:
    """Build a pre-initialized :class:`LatchkeyGatewayClient` whose transport is the handler.

    The credential attrs are private and populated in production by
    :meth:`LatchkeyGatewayClient.ensure_initialized` reading from a
    :class:`Latchkey`. Tests skip that lazy-init path entirely by
    pre-populating the credentials directly on the instance.
    """
    client = LatchkeyGatewayClient.from_credentials(
        base_url="http://gateway.invalid:1989",
        password="hunter2",
        admin_jwt="admin-jwt-token",
        transport=httpx2.MockTransport(handler),
    )
    return client


def test_set_permission_rule_sends_expected_headers_body_and_url() -> None:
    """``set_permission_rule`` POSTs with admin headers and the right query params."""
    captured: dict[str, object] = {}

    def _handler(request: httpx2.Request) -> httpx2.Response:
        captured["url"] = str(request.url)
        captured["method"] = request.method
        captured["auth"] = request.headers.get("X-Latchkey-Gateway-Password")
        captured["override"] = request.headers.get("X-Latchkey-Gateway-Permissions-Override")
        captured["body"] = json.loads(request.content)
        return httpx2.Response(201, json={"slack-api": ["any"]})

    client = _build_client(_handler)
    client.set_permission_rule(
        permissions_file_path=Path("/perms/host-1/latchkey_permissions.json"),
        rule_key="slack-api",
        granted_permissions=["any"],
    )
    assert captured["method"] == "POST"
    url = str(captured["url"])
    assert url.startswith("http://gateway.invalid:1989/permissions/rules")
    assert "rule_key=slack-api" in url
    assert "latchkey_permissions.json" in url
    assert captured["auth"] == "hunter2"
    assert captured["override"] == "admin-jwt-token"
    # No schemas to define for a rule key detent already knows.
    assert captured["body"] == {"permissions": ["any"]}


def test_set_permission_rule_sends_the_supplied_schemas() -> None:
    """The definitions a rule key needs travel with the request.

    The extension authors no schemas of its own, so a per-account grant only
    resolves if its generated schema is in the body.
    """
    captured: dict[str, object] = {}

    def _handler(request: httpx2.Request) -> httpx2.Response:
        captured["body"] = json.loads(request.content)
        return httpx2.Response(201, json={})

    rule_key, permissions, schemas = build_account_grant("slack-api", "a@b", ("slack-read-all",))
    client = _build_client(_handler)
    client.set_permission_rule(
        permissions_file_path=Path("/perms/host-1/latchkey_permissions.json"),
        rule_key=rule_key,
        granted_permissions=permissions,
        schemas=schemas,
    )

    assert captured["body"] == {"permissions": ["slack-read-all"], "schemas": schemas}


def test_set_permission_rule_raises_on_non_2xx() -> None:
    def _handler(request: httpx2.Request) -> httpx2.Response:
        del request
        return httpx2.Response(403, json={"error": "outside root"})

    client = _build_client(_handler)
    with pytest.raises(LatchkeyGatewayClientError) as exc_info:
        client.set_permission_rule(
            permissions_file_path=Path("/etc/passwd"),
            rule_key="any",
            granted_permissions=["any"],
        )
    assert "403" in str(exc_info.value)
    assert "outside root" in str(exc_info.value)


def test_get_permission_rules_flattens_and_merges() -> None:
    """``get_permission_rules`` returns every scope's granted permissions, merging duplicates."""

    def _handler(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "GET"
        assert "/permissions" in str(request.url)
        return httpx2.Response(
            200,
            json={
                "rules": [
                    {"slack-api": ["slack-read-all"]},
                    {"github-rest-api": ["github-read-all"]},
                    {"slack-api": ["slack-write-all", "slack-read-all"]},
                ]
            },
        )

    client = _build_client(_handler)
    rules = client.get_permission_rules(Path("/perms/host-1/latchkey_permissions.json"))
    assert rules["github-rest-api"] == ("github-read-all",)
    assert rules["slack-api"] == ("slack-read-all", "slack-write-all")


def test_get_permission_rules_treats_404_as_empty() -> None:
    def _handler(request: httpx2.Request) -> httpx2.Response:
        del request
        return httpx2.Response(404, json={"error": "missing"})

    client = _build_client(_handler)
    assert client.get_permission_rules(Path("/perms/missing.json")) == {}


def test_delete_permission_rule_sends_expected_url_and_tolerates_404() -> None:
    captured: dict[str, object] = {}

    def _handler(request: httpx2.Request) -> httpx2.Response:
        captured["method"] = request.method
        captured["url"] = str(request.url)
        return httpx2.Response(404, json={"error": "gone"})

    client = _build_client(_handler)
    # 404 must not raise -- the intent ("scope must not be granted") is satisfied.
    client.delete_permission_rule(Path("/perms/host-1/latchkey_permissions.json"), "slack-api")
    assert captured["method"] == "DELETE"
    url = str(captured["url"])
    assert "/permissions/rules" in url
    assert "rule_key=slack-api" in url


def test_delete_permission_rule_raises_on_other_4xx() -> None:
    def _handler(request: httpx2.Request) -> httpx2.Response:
        del request
        return httpx2.Response(403, json={"error": "outside root"})

    client = _build_client(_handler)
    with pytest.raises(LatchkeyGatewayClientError) as exc_info:
        client.delete_permission_rule(Path("/etc/passwd"), "any")
    assert "403" in str(exc_info.value)


def test_delete_permission_request_tolerates_404() -> None:
    """Deletes that race a concurrent grant/deny succeed silently."""

    def _handler(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "DELETE"
        assert request.url.path == "/permission-requests/evt-abc"
        return httpx2.Response(404, json={"error": "gone"})

    client = _build_client(_handler)
    # No assertion -- this must not raise.
    client.delete_permission_request("evt-abc")


def test_delete_permission_request_raises_on_other_4xx() -> None:
    def _handler(request: httpx2.Request) -> httpx2.Response:
        del request
        return httpx2.Response(401, json={"error": "no auth"})

    client = _build_client(_handler)
    with pytest.raises(LatchkeyGatewayClientError) as exc_info:
        client.delete_permission_request("evt-abc")
    assert "401" in str(exc_info.value)


def test_iter_permission_requests_parses_jsonl_stream() -> None:
    """``iter_permission_requests`` decodes JSONL into :class:`StreamedPermissionRequest`."""
    requests_payload = [
        {
            "request_id": "abc",
            "agent_id": "a1",
            "rationale": "why",
            "request_type": "predefined",
            "payload": {"scope": "slack-api", "permissions": ["slack-read-all"]},
            "target": "/tmp/permissions.json",
            "effect": {"rules": [{"slack-api": ["slack-read-all"]}]},
        },
        {
            "request_id": "def",
            "agent_id": "a2",
            "rationale": "test",
            "request_type": "file-sharing",
            "payload": {"path": "/home/user/file.txt", "access": "READ"},
            "target": "/tmp/permissions.json",
            "effect": {"rules": [{"latchkey-self": ["minds-file-server-cafef00d"]}]},
        },
        {
            "request_id": "ghi",
            "agent_id": "a3",
            "rationale": "manage sibling",
            "request_type": "workspace",
            "payload": {
                "permissions": ["minds-workspaces-destroy"],
                "target_workspace_id": "agent-" + "1" * 32,
            },
            "target": "/tmp/permissions.json",
            "effect": {"rules": [{"minds-workspaces": ["minds-workspaces-destroy"]}]},
        },
    ]
    body = "".join(json.dumps(item) + "\n" for item in requests_payload).encode("utf-8")

    def _handler(request: httpx2.Request) -> httpx2.Response:
        assert request.headers["X-Latchkey-Gateway-Password"] == "hunter2"
        assert request.headers["X-Latchkey-Gateway-Permissions-Override"] == "admin-jwt-token"
        assert "follow=true" in str(request.url)
        return httpx2.Response(200, content=body, headers={"Content-Type": "application/x-ndjson"})

    client = _build_client(_handler)
    items = _pending_only(list(client.iter_permission_requests()))
    assert [item.request_id for item in items] == ["abc", "def", "ghi"]
    assert items[0].request_type == "predefined"
    predefined_payload = items[0].payload
    assert isinstance(predefined_payload, PredefinedRequestPayload)
    assert predefined_payload.scope == "slack-api"
    assert predefined_payload.permissions == ("slack-read-all",)
    assert items[1].request_type == "file-sharing"
    file_sharing_payload = items[1].payload
    assert isinstance(file_sharing_payload, FileSharingRequestPayload)
    assert file_sharing_payload.path == "/home/user/file.txt"
    assert str(file_sharing_payload.access) == "READ"
    assert items[2].request_type == "workspace"
    workspace_payload = items[2].payload
    assert isinstance(workspace_payload, WorkspaceRequestPayload)
    assert workspace_payload.permissions == ("minds-workspaces-destroy",)
    assert workspace_payload.target_workspace_id == "agent-" + "1" * 32


@pytest.mark.parametrize(
    "request_type,effect,payload,expected_payload_class",
    [
        pytest.param(
            "predefined",
            {"rules": [{"slack-api": ["slack-read-all"]}]},
            {"scope": "slack-api", "permissions": ["slack-read-all"], "account": None},
            PredefinedRequestPayload,
            id="predefined",
        ),
        pytest.param(
            "custom-service",
            {},
            {
                "domain": "api.example.com",
                "scheme": "https",
                "login": None,
                "header": None,
                "credential_instructions": None,
            },
            CustomServiceRequestPayload,
            id="custom-service",
        ),
    ],
)
def test_iter_permission_requests_parses_whether_a_request_asks_for_a_proxy(
    request_type: str,
    effect: dict[str, JsonValue],
    # The request's payload without the ``proxy`` field.
    payload: dict[str, JsonValue],
    expected_payload_class: type[PredefinedRequestPayload] | type[CustomServiceRequestPayload],
) -> None:
    """A request line may carry ``proxy: true``; one without it asks for no proxy."""
    base = {
        "agent_id": "a1",
        "rationale": "why",
        "request_type": request_type,
        "target": "/tmp/permissions.json",
        "effect": effect,
    }
    with_proxy = {**base, "request_id": "with-proxy", "payload": {**payload, "proxy": True}}
    without_proxy = {**base, "request_id": "without-proxy", "payload": payload}
    body = "".join(json.dumps(item) + "\n" for item in (with_proxy, without_proxy)).encode("utf-8")

    def _handler(request: httpx2.Request) -> httpx2.Response:
        del request
        return httpx2.Response(200, content=body)

    items = _pending_only(list(_build_client(_handler).iter_permission_requests()))

    assert [item.request_id for item in items] == ["with-proxy", "without-proxy"]
    payload_with_proxy, payload_without_proxy = items[0].payload, items[1].payload
    assert isinstance(payload_with_proxy, expected_payload_class)
    assert payload_with_proxy.proxy is True
    assert isinstance(payload_without_proxy, expected_payload_class)
    assert payload_without_proxy.proxy is False


def test_streamed_request_payload_selected_by_request_type() -> None:
    """The payload variant is chosen from ``request_type``, not pydantic shape.

    The ``accounts`` and ``machine`` payloads are both satisfiable by an empty
    object, so without ``request_type`` discrimination an accounts request would
    mis-parse as a machine one. This pins the deterministic selection.
    """
    base = {"request_id": "r", "agent_id": "a", "rationale": "why", "target": "/tmp/p.json", "effect": {}}

    accounts = StreamedPermissionRequest.model_validate({**base, "request_type": "accounts", "payload": {}})
    assert isinstance(accounts.payload, AccountsRequestPayload)

    workspace_empty = StreamedPermissionRequest.model_validate({**base, "request_type": "workspace", "payload": {}})
    assert isinstance(workspace_empty.payload, WorkspaceRequestPayload)

    workspace_verbs = StreamedPermissionRequest.model_validate(
        {**base, "request_type": "workspace", "payload": {"permissions": ["minds-workspaces-read"]}}
    )
    assert isinstance(workspace_verbs.payload, WorkspaceRequestPayload)
    assert workspace_verbs.payload.permissions == ("minds-workspaces-read",)


def test_iter_permission_requests_skips_malformed_lines() -> None:
    """Garbage lines (non-JSON or wrong shape) are dropped with a warning, not raised."""
    valid_record = {
        "request_id": "x",
        "agent_id": "a2",
        "rationale": "r",
        "request_type": "predefined",
        "payload": {"scope": "s-api", "permissions": ["p"]},
        "target": "/tmp/permissions.json",
        "effect": {"rules": [{"s-api": ["p"]}]},
    }
    payload = b'not valid json\n{"agent_id": "a1"}\n' + json.dumps(valid_record).encode("utf-8") + b"\n"

    def _handler(request: httpx2.Request) -> httpx2.Response:
        del request
        return httpx2.Response(200, content=payload)

    client = _build_client(_handler)
    items = _pending_only(list(client.iter_permission_requests()))
    assert [item.request_id for item in items] == ["x"]
    assert items[0].request_type == "predefined"
    predefined_payload = items[0].payload
    assert isinstance(predefined_payload, PredefinedRequestPayload)
    assert predefined_payload.scope == "s-api"


def test_iter_permission_requests_yields_a_deletion_for_a_request_that_stopped_being_pending() -> None:
    """The one stream line that is not a request names the request that is gone, in its own type."""
    record = {
        "request_id": "gone-soon",
        "agent_id": "a1",
        "rationale": "r",
        "request_type": "accounts",
        "payload": {},
        "target": "/tmp/permissions.json",
        "effect": {"rules": []},
    }
    payload = (
        json.dumps(record).encode("utf-8")
        + b"\n"
        + json.dumps({"event": "deleted", "request_id": "gone-soon"}).encode("utf-8")
        + b"\n"
        + json.dumps({"event": "deleted"}).encode("utf-8")
        + b"\n"
    )

    def _handler(request: httpx2.Request) -> httpx2.Response:
        del request
        return httpx2.Response(200, content=payload)

    items = list(_build_client(_handler).iter_permission_requests())

    assert isinstance(items[0], StreamedPermissionRequest)
    assert items[1] == PermissionRequestDeleted(request_id="gone-soon")
    # A deletion naming no request is the malformed line it is: dropped, like any other.
    assert len(items) == 2


def test_list_permission_requests_lists_only_pending_requests() -> None:
    """A point-in-time list carries no deletions; one that somehow did is not a pending request."""
    record = {
        "request_id": "still-here",
        "agent_id": "a1",
        "rationale": "r",
        "request_type": "accounts",
        "payload": {},
        "target": "/tmp/permissions.json",
        "effect": {"rules": []},
    }
    payload = json.dumps(record).encode("utf-8") + b"\n" + b'{"event": "deleted", "request_id": "other"}\n'

    def _handler(request: httpx2.Request) -> httpx2.Response:
        del request
        return httpx2.Response(200, content=payload)

    listed = _build_client(_handler).list_permission_requests()

    assert [item.request_id for item in listed] == ["still-here"]


def _filed_elsewhere_body() -> dict[str, JsonValue]:
    return {"agent_id": "agent-" + "0" * 32, "rationale": "please", "type": "accounts", "payload": {}}


def test_filing_a_request_as_filed_elsewhere_posts_the_body_under_the_machines_id_against_the_target() -> None:
    posted: list[dict[str, JsonValue]] = []

    def _handler(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "POST"
        assert str(request.url) == "http://gateway.invalid:1989/permission-requests"
        posted.append(json.loads(request.content))
        return httpx2.Response(201, json={"request_id": "machine-id-41"})

    is_filed = _build_client(_handler).file_permission_request_as_filed_elsewhere(
        _filed_elsewhere_body(), "machine-id-41", Path("/perms/hosts/h/latchkey_permissions.json")
    )

    assert is_filed
    assert posted == [
        {
            **_filed_elsewhere_body(),
            "request_id": "machine-id-41",
            "target": "/perms/hosts/h/latchkey_permissions.json",
        }
    ]


def test_filing_a_request_already_pending_under_its_id_is_success_and_files_nothing() -> None:
    def _handler(request: httpx2.Request) -> httpx2.Response:
        del request
        return httpx2.Response(409, json={"error": "Permission request 'machine-id-41' is already pending."})

    is_filed = _build_client(_handler).file_permission_request_as_filed_elsewhere(
        _filed_elsewhere_body(), "machine-id-41", Path("/perms/latchkey_permissions.json")
    )

    assert not is_filed


def test_filing_a_request_the_gateway_refuses_raises_the_refusal_apart_from_other_failures() -> None:
    """Only a 400 says the body is one no desktop will take; a gateway that will not let this caller name the
    target (a 403) or that failed (a 500) says nothing about the body, so the request is left for a retry."""

    def _refusing(request: httpx2.Request) -> httpx2.Response:
        del request
        return httpx2.Response(400, json={"error": "Invalid request body: field 'type' must be one of ..."})

    def _forbidding(request: httpx2.Request) -> httpx2.Response:
        del request
        return httpx2.Response(403, json={"error": "only the desktop client may file a permission request ..."})

    def _failing(request: httpx2.Request) -> httpx2.Response:
        del request
        return httpx2.Response(500, json={"error": "Internal error"})

    with pytest.raises(PermissionRequestRefusedError, match="refused permission request machine-id-41 with 400"):
        _build_client(_refusing).file_permission_request_as_filed_elsewhere(
            _filed_elsewhere_body(), "machine-id-41", Path("/perms/latchkey_permissions.json")
        )
    for handler, expected_status in ((_forbidding, "403"), (_failing, "500")):
        with pytest.raises(LatchkeyGatewayClientError, match=f"returned {expected_status}") as failure:
            _build_client(handler).file_permission_request_as_filed_elsewhere(
                _filed_elsewhere_body(), "machine-id-41", Path("/perms/latchkey_permissions.json")
            )
        assert not isinstance(failure.value, PermissionRequestRefusedError)


def test_a_file_sharing_request_the_gateway_refuses_raises_the_refusal_apart_from_other_failures() -> None:
    def _refusing(request: httpx2.Request) -> httpx2.Response:
        del request
        return httpx2.Response(400, json={"error": "Invalid request body: payload.'path' must be absolute"})

    def _failing(request: httpx2.Request) -> httpx2.Response:
        del request
        return httpx2.Response(500, json={"error": "Internal error"})

    target = Path("/perms/latchkey_permissions.json")
    with pytest.raises(PermissionRequestRefusedError, match="payload.'path' must be absolute"):
        _build_client(_refusing).create_file_sharing_request("agent-1", "notes", FileSharingAccess.READ, target)
    with pytest.raises(LatchkeyGatewayClientError, match="returned 500") as failure:
        _build_client(_failing).create_file_sharing_request("agent-1", "/notes", FileSharingAccess.READ, target)
    assert not isinstance(failure.value, PermissionRequestRefusedError)


def test_approve_permission_request_posts_through_gateway() -> None:
    """``approve_permission_request`` POSTs to /permission-requests/approve/<id> and tolerates the gateway's 200."""
    captured: dict[str, object] = {}

    def _handler(request: httpx2.Request) -> httpx2.Response:
        captured["method"] = request.method
        captured["path"] = request.url.path
        return httpx2.Response(200, json={"request_id": "evt-abc", "target": "/tmp/p.json", "applied": {}})

    client = _build_client(_handler)
    # Must not raise.
    client.approve_permission_request("evt-abc")
    assert captured == {"method": "POST", "path": "/permission-requests/approve/evt-abc"}


def test_approve_permission_request_sends_no_body_without_override() -> None:
    """Without an override path the approve POST carries an empty body (gateway uses the precomputed effect)."""
    captured: dict[str, object] = {}

    def _handler(request: httpx2.Request) -> httpx2.Response:
        captured["content"] = request.content
        return httpx2.Response(200, json={"request_id": "evt-abc"})

    client = _build_client(_handler)
    client.approve_permission_request("evt-abc")
    assert captured["content"] == b""


def test_approve_permission_request_sends_override_body() -> None:
    """An override body is sent verbatim as JSON so the gateway recomputes the effect."""
    captured: dict[str, object] = {}

    def _handler(request: httpx2.Request) -> httpx2.Response:
        captured["content"] = request.content
        captured["content_type"] = request.headers.get("content-type")
        return httpx2.Response(200, json={"request_id": "evt-abc"})

    client = _build_client(_handler)
    # File-sharing override.
    client.approve_permission_request("evt-abc", override_body={"path": "/Users/glenn/Documents/Shared"})
    sent_body = captured["content"]
    assert isinstance(sent_body, bytes)
    assert json.loads(sent_body) == {"path": "/Users/glenn/Documents/Shared"}
    assert captured["content_type"] == "application/json"
    # Workspace override (verbs + target).
    client.approve_permission_request(
        "evt-abc",
        override_body={"permissions": ["minds-workspaces-destroy"], "target_workspace_id": "agent-" + "1" * 32},
    )
    ws_body = captured["content"]
    assert isinstance(ws_body, bytes)
    assert json.loads(ws_body) == {
        "permissions": ["minds-workspaces-destroy"],
        "target_workspace_id": "agent-" + "1" * 32,
    }


def test_approve_permission_request_raises_on_4xx() -> None:
    """Unlike ``delete``, ``approve`` does *not* swallow 404 / 4xx: a missing grant is a hard error."""

    def _handler(request: httpx2.Request) -> httpx2.Response:
        del request
        return httpx2.Response(404, json={"error": "not found"})

    client = _build_client(_handler)
    with pytest.raises(LatchkeyGatewayClientError) as exc_info:
        client.approve_permission_request("evt-abc")
    assert "404" in str(exc_info.value)


def test_get_permissions_config_returns_rules_and_schemas() -> None:
    """The reader hands back the whole file: readers need the schemas, not just the rules."""
    rule_key, permissions, schemas = build_account_grant("slack-api", "a@b", ("slack-read-all",))

    def _handler(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "GET"
        assert request.url.path == "/permissions"
        assert "path=" in str(request.url)
        return httpx2.Response(200, json={"rules": [{rule_key: list(permissions)}], "schemas": schemas})

    client = _build_client(_handler)
    config = client.get_permissions_config(Path("/perms/host-1/latchkey_permissions.json"))

    assert config.rules == ({rule_key: ["slack-read-all"]},)
    assert config.schemas == schemas


def test_get_permissions_config_returns_empty_on_404() -> None:
    """A missing permissions file is treated as the deny-all default, not an error."""

    def _handler(request: httpx2.Request) -> httpx2.Response:
        del request
        return httpx2.Response(404, json={"error": "not found"})

    client = _build_client(_handler)
    config = client.get_permissions_config(Path("/perms/host-1/latchkey_permissions.json"))

    assert config.rules == ()
    assert config.schemas == {}


def test_get_permissions_config_raises_on_other_4xx() -> None:
    def _handler(request: httpx2.Request) -> httpx2.Response:
        del request
        return httpx2.Response(403, json={"error": "outside root"})

    client = _build_client(_handler)
    with pytest.raises(LatchkeyGatewayClientError):
        client.get_permissions_config(Path("/etc/passwd"))


def test_get_permissions_config_raises_on_a_malformed_file() -> None:
    def _handler(request: httpx2.Request) -> httpx2.Response:
        del request
        return httpx2.Response(200, json={"rules": "not-a-list"})

    client = _build_client(_handler)
    with pytest.raises(LatchkeyGatewayClientError):
        client.get_permissions_config(Path("/perms/host-1/latchkey_permissions.json"))


def test_iter_permission_requests_raises_on_http_error() -> None:
    def _handler(request: httpx2.Request) -> httpx2.Response:
        del request
        return httpx2.Response(500, content=b"explode")

    client = _build_client(_handler)
    with pytest.raises(LatchkeyGatewayClientError):
        list(client.iter_permission_requests())


def test_invalidate_initialization_clears_cached_state() -> None:
    """After ``invalidate_initialization`` the client behaves as if never initialized.

    A ``from_credentials``-built client has no :class:`Latchkey` to
    re-derive from, so post-invalidate HTTP calls surface as
    ``LatchkeyGatewayClientNotInitializedError`` (a subclass of
    ``LatchkeyGatewayClientError``). The production code path always
    builds via :meth:`from_latchkey` and re-resolves cleanly; this
    test pins the contract that invalidation actually clears state.
    """

    def _handler(request: httpx2.Request) -> httpx2.Response:
        del request
        return httpx2.Response(200, json={})

    client = _build_client(_handler)
    # First call works against the cached credentials.
    client.delete_permission_request("evt-abc")

    client.invalidate_initialization()

    # No ``_latchkey`` to re-resolve from, so the next call refuses to
    # build a URL at all.
    with pytest.raises(LatchkeyGatewayClientError):
        client.delete_permission_request("evt-abc")


@pytest.mark.parametrize(
    "transport_error",
    [
        httpx2.ConnectError("connection refused"),
        httpx2.ConnectTimeout("connect timeout"),
    ],
)
def test_one_shot_methods_invalidate_on_connect_level_errors(transport_error: httpx2.HTTPError) -> None:
    """Connect-level transport failures clear the cached gateway URL.

    This is the load-bearing self-heal that lets the desktop client
    recover from a stale cached port (typically observed when the
    supervisor restarted on a new port after the gateway client
    cached the previous one).
    """

    def _handler(request: httpx2.Request) -> httpx2.Response:
        del request
        raise transport_error

    client = _build_client(_handler)
    with pytest.raises(LatchkeyGatewayClientError):
        client.get_permissions_config(Path("/tmp/p.json"))
    # ``_require_base_url`` now raises ``LatchkeyGatewayClientNotInitializedError``
    # (a subclass of ``LatchkeyGatewayClientError``) because the cache
    # was cleared by the connect-error handler.
    with pytest.raises(LatchkeyGatewayClientError):
        client.get_permissions_config(Path("/tmp/p.json"))


def test_non_connect_transport_errors_do_not_invalidate() -> None:
    """Non-connect transport failures (e.g. mid-response ``ReadError``) propagate without invalidating.

    A read-level failure indicates a problem mid-stream rather than a
    stale local cache. Clearing state on every transient transport
    hiccup would force an unnecessary supervisor-record re-read; the
    cached URL is still very likely correct.
    """

    call_count = {"value": 0}

    def _handler(request: httpx2.Request) -> httpx2.Response:
        del request
        call_count["value"] += 1
        raise httpx2.ReadError("server hung up mid-response")

    client = _build_client(_handler)
    with pytest.raises(LatchkeyGatewayClientError):
        client.get_permissions_config(Path("/tmp/p.json"))
    # The cache was *not* cleared, so the second call hits the
    # transport again (instead of failing fast on the missing
    # ``base_url``).
    with pytest.raises(LatchkeyGatewayClientError):
        client.get_permissions_config(Path("/tmp/p.json"))
    assert call_count["value"] == 2


def test_iter_permission_requests_invalidates_on_connect_error() -> None:
    """The streaming path also self-heals on connect-level failures.

    This is the one consumers of the stream care most about: the
    background reconnect loop in ``PermissionRequestsConsumer`` will
    call ``iter_permission_requests`` again after our exception, and
    the cleared state means the next call re-resolves the gateway URL
    from the supervisor record instead of pounding the stale port.
    """

    def _handler(request: httpx2.Request) -> httpx2.Response:
        del request
        raise httpx2.ConnectError("connection refused")

    client = _build_client(_handler)
    with pytest.raises(LatchkeyGatewayClientError):
        list(client.iter_permission_requests())
    # State cleared -- next call cannot build a URL.
    with pytest.raises(LatchkeyGatewayClientError):
        list(client.iter_permission_requests())


def test_ensure_initialized_waits_out_a_supervisor_restart(tmp_path: Path) -> None:
    """A caller arriving while the supervisor is being restarted waits for the new gateway.

    Imbue Studio terminates and respawns ``mngr latchkey forward`` on every start, and
    the terminated forward's record -- bound port and all -- stays on disk until
    the new one claims the directory an ``mngr`` cold start later. A gateway
    read landing in that window is early, not broken, so it has to wait for the
    fresh forward instead of reporting the supervisor gone.
    """
    latchkey = make_full_fake_latchkey(tmp_path)
    plugin_dir = latchkey.plugin_data_dir
    # The state a restart passes through: the departed forward's record beside
    # a lock nobody holds. Its pid is this live test process, so only the lock
    # can say the forward behind it is gone.
    departed_lock = acquire_forward_lock(plugin_dir)
    assert departed_lock is not None
    update_forward_owner_gateway_port(plugin_dir, 41111)
    departed_lock.release()

    client = LatchkeyGatewayClient.from_latchkey(latchkey)
    initialization_errors: list[BaseException] = []
    is_initialized = threading.Event()

    def _initialize() -> None:
        try:
            client.ensure_initialized()
        except LatchkeyGatewayClientError as e:
            initialization_errors.append(e)
        finally:
            is_initialized.set()

    initializer = threading.Thread(target=_initialize, name="gateway-client-init-test", daemon=True)
    initializer.start()
    try:
        assert not is_initialized.wait(timeout=_RESTART_WINDOW_SECONDS), (
            f"initialization gave up during the restart window: {initialization_errors}"
        )
        # The fresh forward claims the directory and binds its gateway.
        fresh_lock = acquire_forward_lock(plugin_dir)
        assert fresh_lock is not None
        try:
            update_forward_owner_gateway_port(plugin_dir, 42222)
            assert is_initialized.wait(timeout=_INITIALIZATION_TIMEOUT_SECONDS), (
                "initialization never picked up the fresh forward's gateway port"
            )
            assert initialization_errors == []
        finally:
            fresh_lock.release()
    finally:
        initializer.join(timeout=_INITIALIZATION_TIMEOUT_SECONDS)
