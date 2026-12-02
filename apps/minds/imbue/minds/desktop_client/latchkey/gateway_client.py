"""Synchronous HTTP client for the latchkey gateway's bundled extensions.

The shared latchkey gateway (spawned by ``mngr latchkey forward``)
exposes two extensions added in version 2.9.0:

* ``permission-requests`` -- pending-permission queue. Agents POST to
  ``/permission-requests`` when they hit a blocked service; the desktop
  client consumes ``GET /permission-requests?follow=true`` to learn
  about new requests and ``DELETE /permission-requests/<id>`` to remove
  them once granted or denied.
* ``permissions`` -- per-host permissions config editor. The desktop
  client POSTs to ``/permissions/rules?path=<host_file>&rule_key=<scope>``
  with ``{"permissions": [...], "schemas": {...}}`` to apply a grant; the
  extension merges exactly what it is given (see
  :mod:`imbue.mngr_latchkey.account_scopes`, which composes the per-account
  schemas).

Both extensions sit behind the gateway's standard auth wall: callers
present the listen password in ``Authorization: Bearer <password>`` and
a permissions-override JWT in
``X-Latchkey-Gateway-Permissions-Override``. This client always sends
the admin JWT (minted via :meth:`Latchkey.create_admin_permissions_jwt`)
because the desktop client needs wildcard access to both extensions.

All operations are synchronous. The streaming consumer in
:mod:`permission_requests_consumer` drives the long-running
``?follow=true`` connection from a daemon thread; everything else is
called from the FastAPI request thread under
``asyncio.get_running_loop().run_in_executor``.
"""

import json
import ssl
import threading
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any
from typing import Final
from typing import Self

import httpx2
from loguru import logger
from pydantic import Field
from pydantic import JsonValue
from pydantic import PrivateAttr
from pydantic import model_validator

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.mutable_model import MutableModel
from imbue.minds.desktop_client.folder_sync_settings import FolderSyncConflict
from imbue.mngr_latchkey.core import Latchkey
from imbue.mngr_latchkey.custom_services import CustomServiceError
from imbue.mngr_latchkey.custom_services import LoginFlow
from imbue.mngr_latchkey.custom_services import Scheme
from imbue.mngr_latchkey.custom_services import validate_credential_header
from imbue.mngr_latchkey.custom_services import validate_credential_instructions
from imbue.mngr_latchkey.custom_services import validate_login_flow
from imbue.mngr_latchkey.file_sharing import FileSharingAccess
from imbue.mngr_latchkey.forward_supervisor import live_forward_owner
from imbue.mngr_latchkey.store import LatchkeyForwardOwner
from imbue.mngr_latchkey.store import LatchkeyPermissionsConfig
from imbue.mngr_latchkey.store import forward_log_path

# Header names baked into the upstream gateway's wire contract.
GATEWAY_PASSWORD_HEADER: Final[str] = "X-Latchkey-Gateway-Password"
GATEWAY_PERMISSIONS_OVERRIDE_HEADER: Final[str] = "X-Latchkey-Gateway-Permissions-Override"

# Per-line read timeout on the follow stream. Finite (not ``None``) so
# the consumer thread can exit promptly on shutdown -- a read=None would
# leave the consumer wedged inside ``response.iter_lines()`` until the
# gateway happened to push the next request, which on a clean shutdown
# is never, and the root concurrency group would then time out waiting
# for the thread to join. The trade-off is that an idle stream gets torn
# down and rebuilt every ~2 seconds, which is fine for the local
# 127.0.0.1 gateway (negligible network cost) and bounds shutdown delay
# to one read-timeout interval. The consumer's reconnect loop treats a
# ReadTimeout-driven close as "no work to do", not as an error.
_FOLLOW_READ_TIMEOUT: Final[httpx2.Timeout] = httpx2.Timeout(connect=10.0, read=2.0, write=10.0, pool=10.0)

# Short timeout for one-shot POST / DELETE / GET calls.
_ONE_SHOT_TIMEOUT_SECONDS: Final[float] = 10.0

# How long Imbue Studio is willing to wait for ``mngr latchkey forward`` to
# bind its gateway port and stamp the port onto its on-disk supervisor
# record. Long enough to tolerate a cold gateway-binary start on a
# slow box but short enough to keep ``minds run`` from blocking
# forever if the supervisor never becomes ready.
_GATEWAY_PORT_WAIT_SECONDS: Final[float] = 30.0
_GATEWAY_PORT_POLL_INTERVAL_SECONDS: Final[float] = 0.2


class LatchkeyGatewayClientError(Exception):
    """Raised for any HTTP / parse failure when talking to the gateway."""


class LatchkeyGatewayInitializationError(LatchkeyGatewayClientError):
    """Raised when initialization didn't succeed."""


class LatchkeyGatewayClientNotInitializedError(LatchkeyGatewayClientError):
    """Raised when the client isn't initialized yet."""


class PermissionRequestRefusedError(LatchkeyGatewayClientError):
    """Raised when the gateway refuses the body of a permission request it is asked to file (an HTTP 400).

    The request is not one any gateway will ever take, so the caller has to
    treat it as such rather than retry it. Every other failure, a 403 for a
    caller the gateway does not let name the target among them, says nothing
    about the body and stays a :class:`LatchkeyGatewayClientError`.
    """


class PredefinedRequestPayload(FrozenModel):
    """Payload for ``type == "predefined"`` permission requests."""

    scope: str = Field(description="Detent scope schema name (e.g. ``slack-api``).")
    permissions: tuple[str, ...] = Field(
        default=(),
        description=(
            "Permission schemas the agent is requesting under the scope. May be empty, "
            "in which case the agent is asking for any permissions the user chooses to grant."
        ),
    )
    account: str | None = Field(
        default=None,
        description=(
            "Latchkey account the grant should apply to (the unnamed default account is the "
            "empty string), or ``None`` when the agent named none -- grants are per account, so "
            "the user then picks one (or signs a new one in) in the approval dialog."
        ),
    )
    proxy: bool = Field(
        default=False,
        description=(
            "Whether the agent also asks for the service's requests to leave through the desktop that "
            "approves the request. Not a permission: the gateway carries it, and that desktop puts itself "
            "first on the service's desktop egress route in the change that carries the grant to the machine."
        ),
    )


# The rationale stored on a request Imbue Studio files for itself. The request is
# approved in the same breath so nobody reads it in the UI, but the gateway
# requires one and a reader of the permissions file deserves to know the grant
# did not come from an agent asking.
_MINDS_SHARE_RATIONALE: Final[str] = "Shared by the user from Imbue Studio."


class FileSharingSyncRequest(FrozenModel):
    """The sync an agent asks for alongside a file-sharing grant.

    Its presence on the payload is the ask; the one setting inside it is the
    clash rule, which only a two-way sync ever consults. Which way changes
    travel is not a setting: it follows the access the grant ends up with.
    """

    conflict: FolderSyncConflict = Field(
        default=FolderSyncConflict.NEWER,
        description="Which side wins when a two-way sync finds the same file changed on both.",
    )


class FileSharingRequestPayload(FrozenModel):
    """Payload for ``type == "file-sharing"`` permission requests."""

    path: str = Field(description="Absolute filesystem path the agent wants to share.")
    access: FileSharingAccess = Field(
        description=(
            "Access mode the agent is requesting for ``path``. ``READ`` grants the non-mutating "
            "WebDAV verbs; ``WRITE`` is a superset that also grants the mutating ones."
        ),
    )
    sync: FileSharingSyncRequest | None = Field(
        default=None,
        description=(
            "Present when the agent also asks for a synchronized copy of the folder on its machine. "
            "Not a permission: the gateway carries it and the desktop starts the sync after the grant."
        ),
    )


class WorkspaceRequestPayload(FrozenModel):
    """Payload for ``type == "workspace"`` permission requests.

    Grants access to the Imbue Studio cross-workspace management API under the
    ``minds-workspaces`` detent scope. ``permissions`` are the verb schema
    names the agent wants; ``target_workspace_id`` is the workspace the
    targeted verbs (destroy / lifecycle / backups-export / ssh) act on, or
    ``None`` when the request concerns only the non-targeted verbs
    (read / create).
    """

    permissions: tuple[str, ...] = Field(
        default=(),
        description="``minds-workspaces`` verb schema names the agent is requesting.",
    )
    target_workspace_id: str | None = Field(
        default=None,
        description="Workspace (agent) id the targeted verbs act on, or ``None`` for non-targeted verbs.",
    )


class AccountsRequestPayload(FrozenModel):
    """Payload for ``type == "accounts"`` permission requests.

    The accounts read grant (``GET /api/v1/accounts``) is all-or-nothing with no
    parameters, so the payload is empty. It is parameter-free on purpose: it lets
    the gateway mint a single fixed permission under ``latchkey-self`` (like
    file-sharing) without a new scope, and -- combined with the
    ``request_type``-keyed payload dispatch on :class:`StreamedPermissionRequest`
    -- keeps it unambiguous from the other (all-optional) payload shapes.
    """


class RemoteExecutionRequestPayload(FrozenModel):
    """Payload for ``type == "remote-execution"`` permission requests.

    The grant is running commands on the desktop that approves it: any program
    when ``program`` is None, or only calls whose ``program`` query parameter
    is exactly ``program`` (a bare name resolved on the user's PATH, or a
    ``~``-rooted or absolute path). The desktop is whichever one the request
    was addressed to, never a field of the payload. Told apart from the other
    payloads by the ``request_type``-keyed dispatch on
    :class:`StreamedPermissionRequest`.
    """

    program: str | None = Field(
        default=None,
        description=(
            "The one program the grant admits as the route's program query parameter, as the gateway validated "
            "it; None for a grant that admits any program"
        ),
    )


class CustomServiceLogin(FrozenModel):
    """The browser sign-in a ``custom-service`` request asks for, as ``latchkey services register`` takes it.

    ``url``, ``flow`` and ``flow_params`` are the CLI's ``--login-url``,
    ``--login-flow`` and ``--login-flow-params``: one schema for the
    agent-facing API and the CLI. The parameters are validated against the
    flow's schema (see :func:`validate_login_flow`) and registered verbatim.
    """

    url: str = Field(description="Page the browser opens for the user to sign in.")
    flow: LoginFlow = Field(description="Which generic browser sign-in runs at that page.")
    flow_params: dict[str, JsonValue] = Field(description="The flow's parameters, keyed as latchkey keys them.")


class CustomServiceRequestPayload(FrozenModel):
    """Payload for ``type == "custom-service"`` permission requests.

    A request to create a latchkey service for a domain latchkey has no entry
    for, *and* to grant the asking workspace access to it, in one decision.

    There is deliberately no display-name field. A custom service is labelled by
    its domain everywhere it is named, because that is the one string that cannot
    misdescribe what the connection reaches -- an agent able to name it could
    present a tracker as a familiar product. The gateway rejects a smuggled label
    rather than ignoring it, so this model simply has nowhere to put one.
    """

    domain: str = Field(description="Hostname the service covers; also its label everywhere it is named.")
    scheme: Scheme = Field(
        description=(
            "Scheme the service is reached over. The dialog shows the resulting origin, and says so when it is "
            "plain http."
        ),
    )
    login: CustomServiceLogin | None = Field(
        default=None,
        description=(
            "The browser sign-in, or None when the service has none -- which means the user supplies a "
            "token through the dialog's credential form, not that the service needs no credentials."
        ),
    )
    header: str | None = Field(
        default=None,
        description=(
            "The header line the pasted token is sent as, with {token} where the value goes; None means the "
            "bearer default. Only without a login flow, which supplies its own credential shape."
        ),
    )
    credential_instructions: str | None = Field(
        default=None,
        description=(
            "The agent's note on where the user finds the credential, shown beside the input it is pasted "
            "into. Only without a login flow, which has nothing to paste."
        ),
    )
    proxy: bool = Field(
        default=False,
        description=(
            "Whether the agent also asks for the service's requests to leave through the desktop that "
            "approves the request, as on a predefined request."
        ),
    )

    @model_validator(mode="after")
    def _credential_shape_is_valid(self) -> Self:
        # CustomServiceError is a ValueError, which is what pydantic turns into
        # a validation error, so it propagates as-is.
        if self.login is not None:
            validate_login_flow(self.domain, self.scheme, self.login.url, self.login.flow, self.login.flow_params)
            if self.header is not None:
                raise CustomServiceError("header cannot be combined with login: a login flow supplies its own shape.")
        if self.header is not None:
            validate_credential_header(self.header, "header")
        if self.credential_instructions is not None:
            if self.login is not None:
                raise CustomServiceError("credential_instructions cannot be combined with login.")
            validate_credential_instructions(self.credential_instructions)
        return self


class PermissionEffect(FrozenModel):
    """Pre-computed patch the gateway will splice into ``target`` when a request is approved.

    Mirrors the shape produced by ``computeEffect`` in
    ``permission_requests.mjs``. The desktop client carries this
    through for traceability and does not have to interpret it; the
    gateway is responsible for merging it into the target
    ``permissions.json`` on approve.
    """

    rules: tuple[Mapping[str, tuple[str, ...]], ...] = Field(
        default=(),
        description=(
            "Scope-to-permissions grants. Each element is a single-key mapping from a detent "
            "scope schema name to the permission schema names being granted under it."
        ),
    )
    schemas: Mapping[str, JsonValue] = Field(
        default_factory=dict,
        description=(
            "Detent schema definitions referenced by ``rules``. Populated for ``file-sharing`` "
            "requests (custom per-path schemas) and for ``predefined`` requests that name an "
            "account (the generated schema gating the built-in scope on that account)."
        ),
    )


# The wire ``request_type`` values, mirroring the request-type constants in
# ``extensions/permission_requests.mjs``. The handlers claim requests by these
# strings (see ``RequestEventHandler.handles_request_type``).
REQUEST_TYPE_PREDEFINED: Final[str] = "predefined"
REQUEST_TYPE_FILE_SHARING: Final[str] = "file-sharing"
REQUEST_TYPE_WORKSPACE: Final[str] = "workspace"
REQUEST_TYPE_ACCOUNTS: Final[str] = "accounts"
REQUEST_TYPE_CUSTOM_SERVICE: Final[str] = "custom-service"
REQUEST_TYPE_REMOTE_EXECUTION: Final[str] = "remote-execution"

# Maps the wire ``request_type`` to its payload model, so
# ``StreamedPermissionRequest`` selects the variant deterministically instead of
# relying on pydantic shape resolution (the ``workspace``, ``accounts`` and
# ``remote-execution`` payloads are all satisfiable by an empty object).
_PAYLOAD_CLASS_BY_REQUEST_TYPE: Final[Mapping[str, type[FrozenModel]]] = {
    REQUEST_TYPE_PREDEFINED: PredefinedRequestPayload,
    REQUEST_TYPE_FILE_SHARING: FileSharingRequestPayload,
    REQUEST_TYPE_WORKSPACE: WorkspaceRequestPayload,
    REQUEST_TYPE_ACCOUNTS: AccountsRequestPayload,
    REQUEST_TYPE_CUSTOM_SERVICE: CustomServiceRequestPayload,
    REQUEST_TYPE_REMOTE_EXECUTION: RemoteExecutionRequestPayload,
}


class StreamedPermissionRequest(FrozenModel):
    """Single JSONL record produced by ``GET /permission-requests``.

    The on-disk schema is versioned (``permission_requests/v3``). The ``payload``
    field is the type-specific variant of its ``request_type``. The variants are
    *not* all shape-disjoint -- ``workspace``, ``accounts`` and ``remote-execution``
    payloads all validate against an empty object (every field defaulted / no
    fields) -- so the variant is selected up front from the sibling ``request_type`` by
    :meth:`_select_payload_variant_by_request_type` rather than by pydantic's
    shape resolution. Consumers then dispatch with ``isinstance`` on ``payload``.
    """

    request_id: str = Field(description="Filename-safe request id generated by the extension.")
    agent_id: str = Field(description="Agent that submitted the request.")
    rationale: str = Field(description="One-paragraph human-readable rationale supplied by the agent.")
    request_type: str = Field(
        description=(
            "Wire kind of the request (``predefined`` / ``file-sharing`` / ``workspace`` / "
            "``accounts`` / ``custom-service`` / ``remote-execution``). This is the authoritative discriminator: "
            "the matching ``payload`` variant is selected from it before validation."
        ),
    )
    payload: (
        PredefinedRequestPayload
        | FileSharingRequestPayload
        | WorkspaceRequestPayload
        | AccountsRequestPayload
        | CustomServiceRequestPayload
        | RemoteExecutionRequestPayload
    ) = Field(description="Type-specific payload; selected by ``request_type`` then dispatched with ``isinstance``.")

    @model_validator(mode="before")
    @classmethod
    def _select_payload_variant_by_request_type(cls, data: Any) -> Any:
        """Coerce ``payload`` into the variant named by ``request_type`` before validation.

        Without this, an empty/all-defaulted ``payload`` would resolve to whichever
        union member happens to win pydantic's shape resolution (``workspace`` and
        ``accounts`` are both satisfiable by ``{}``), which would mis-dispatch an
        ``accounts`` request as a ``workspace`` one. An unknown ``request_type`` is
        left untouched so the field's own validation produces the error.
        """
        if not isinstance(data, dict):
            return data
        payload_class = _PAYLOAD_CLASS_BY_REQUEST_TYPE.get(data.get("request_type"))
        raw_payload = data.get("payload")
        if payload_class is None or not isinstance(raw_payload, dict):
            return data
        return {**data, "payload": payload_class.model_validate(raw_payload)}

    target: str = Field(
        description="Absolute path of the permissions.json that an approval would modify.",
    )
    effect: PermissionEffect = Field(
        description=(
            "Pre-computed patch the gateway will splice into ``target`` when this request is "
            "approved. Carried here mainly for traceability; the desktop client does not have "
            "to interpret it."
        ),
    )
    # CLEANUP: make this required once no pending request on disk can predate the field.
    created_at: datetime | None = Field(
        default=None,
        description="When the request was filed; None for a record written before the gateway stamped it",
    )


class PermissionRequestDeleted(FrozenModel):
    """The one follow-stream line that is not a pending request: a request that stopped being pending.

    The gateway writes it when a request is approved or deleted through it,
    as ``{"event": "deleted", "request_id": "..."}``.
    """

    request_id: str = Field(description="The request that is no longer pending.")


# The ``event`` a stream line carries when it is not a pending request.
_STREAM_EVENT_DELETED: Final[str] = "deleted"

# The HTTP status the gateway answers a request already pending under the same
# id with; what a desktop filing a request it learned of twice gets.
_HTTP_STATUS_CONFLICT: Final[int] = 409

# The one status that says the body (or the id) of a permission request is not
# acceptable; the other 4xx are about the caller or the route, not the request.
_HTTP_STATUS_BAD_REQUEST: Final[int] = 400


class LatchkeyGatewayClient(MutableModel):
    """Synchronous client for the latchkey gateway's HTTP extensions.

    The client owns a single :class:`httpx2.Client` used for everything
    except the long-lived follow-stream (which gets its own short-lived
    client per connect attempt so a stream restart cannot poison the
    pool used by the request thread).
    """

    _latchkey: Latchkey | None = PrivateAttr(default=None)

    _transport: httpx2.BaseTransport | None = PrivateAttr(default=None)
    # Built once and handed to every per-call client: httpx2 otherwise builds a
    # context per client, loading its CA roots each time.
    _ssl_context: ssl.SSLContext = PrivateAttr(default_factory=httpx2.create_ssl_context)
    _base_url: str | None = PrivateAttr(default=None)
    _password: str | None = PrivateAttr(default=None)
    _admin_jwt: str | None = PrivateAttr(default=None)

    _init_lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)

    # ``httpx2.BaseTransport`` is not pydantic-native; allow it through.
    model_config = {"arbitrary_types_allowed": True, "frozen": False, "extra": "forbid"}

    def ensure_initialized(self) -> None:
        """Block until the supervised ``mngr latchkey forward`` binds its gateway port, then derive credentials.

        Idempotent: subsequent calls return immediately once the
        credentials have been populated. Ideally avoid running this on
        the main thread; ``minds run`` kicks it off from a background
        thread so startup does not block on the supervisor.

        Requires ``self.latchkey`` to be set; tests that pre-populate
        the private credential attrs directly skip this entirely.
        """
        with self._init_lock:
            if self._base_url is not None:
                # Already initialized.
                return
            if self._latchkey is None:
                raise LatchkeyGatewayClientNotInitializedError(
                    "LatchkeyGatewayClient was constructed without a Latchkey instance; cannot initialize.",
                )
            owner = self._wait_for_gateway_port()
            self._base_url = f"http://{self._latchkey.listen_host}:{owner.gateway_port}"
            self._admin_jwt = self._latchkey.create_admin_permissions_jwt()
            self._password = self._latchkey.derive_gateway_password()

    def invalidate_initialization(self) -> None:
        """Drop cached gateway URL + auth credentials so the next call re-resolves from disk.

        The cached ``_base_url`` is built once from the record naming the
        forward that owns the latchkey directory. If the supervisor
        restarts mid-session -- or if Imbue Studio startup raced the
        supervisor restart and cached the previous gateway's port --
        every subsequent connection attempt will fail with a
        transport-level error (typically ``[Errno 111] Connection
        refused``). Calling this method clears the cached state so the
        next :meth:`ensure_initialized` re-reads the record and
        rebinds the URL.

        Callers that rely on :meth:`from_credentials` (test fixtures
        that have no :class:`Latchkey` to re-derive from) should not
        call this method: subsequent HTTP calls would fail with
        :class:`LatchkeyGatewayClientNotInitializedError`. In
        production the client is built via :meth:`from_latchkey` and
        re-resolution is safe.
        """
        with self._init_lock:
            self._base_url = None
            self._admin_jwt = None
            self._password = None

    @classmethod
    def from_latchkey(cls, latchkey: Latchkey) -> "LatchkeyGatewayClient":
        client = cls()
        client._latchkey = latchkey
        return client

    @classmethod
    def from_credentials(
        cls, base_url: str, password: str, admin_jwt: str, transport: httpx2.BaseTransport | None = None
    ) -> "LatchkeyGatewayClient":
        client = cls()
        client._base_url = base_url
        client._password = password
        client._admin_jwt = admin_jwt
        client._transport = transport
        return client

    def _require_base_url(self) -> str:
        if self._base_url is None:
            raise LatchkeyGatewayClientNotInitializedError("LatchkeyGatewayClient is not initialized yet.")
        return self._base_url

    def _wait_for_gateway_port(self) -> LatchkeyForwardOwner:
        """Block until the live ``mngr latchkey forward`` stamps its bound gateway port.

        The supervisor records itself as the directory's owner when it claims
        the ownership lock, carrying no port yet, and rewrites that record once
        it has bound the shared ``latchkey gateway`` subprocess to a free TCP
        port. We poll until the port becomes non-None (or the timeout expires)
        so subsequent Imbue Studio startup steps can build the gateway URL
        deterministically without racing the supervisor's own startup.

        What is polled is the *live* owner's record, never one a departed
        forward left behind: Imbue Studio terminates and respawns the supervisor on
        every start (see ``_restart_mngr_latchkey_forward_supervisor``), and the
        record only names the new forward once that forward claims the
        directory -- an ``mngr`` cold start later. A caller arriving in that
        window is early, not broken, so an unowned directory is waited out like
        any other not-yet-bound state and only the deadline is fatal.
        """
        if self._latchkey is None:
            raise LatchkeyGatewayInitializationError(
                "LatchkeyGatewayClient was constructed without a Latchkey instance; cannot wait for gateway port.",
            )
        plugin_dir = self._latchkey.plugin_data_dir
        deadline = threading.Event()
        timer = threading.Timer(_GATEWAY_PORT_WAIT_SECONDS, deadline.set)
        timer.daemon = True
        timer.start()
        try:
            while not deadline.is_set():
                owner = live_forward_owner(plugin_dir)
                if owner is not None and owner.gateway_port is not None:
                    return owner
                # Use the same event as the deadline so we wake up promptly
                # when the timer fires; the wait returns True iff the
                # deadline was reached during the sleep.
                if deadline.wait(timeout=_GATEWAY_PORT_POLL_INTERVAL_SECONDS):
                    break
        finally:
            timer.cancel()
        raise LatchkeyGatewayInitializationError(
            f"Timed out after {_GATEWAY_PORT_WAIT_SECONDS:.1f}s waiting for a live ``mngr latchkey forward`` to "
            f"bind its gateway port and stamp it onto {plugin_dir}; check {forward_log_path(plugin_dir)} for "
            "details.",
        )

    def _build_headers(self) -> dict[str, str]:
        if self._password is None or self._admin_jwt is None:
            raise LatchkeyGatewayClientNotInitializedError("LatchkeyGatewayClient is not initialized yet.")
        return {
            GATEWAY_PASSWORD_HEADER: self._password,
            GATEWAY_PERMISSIONS_OVERRIDE_HEADER: self._admin_jwt,
        }

    def _one_shot_client(self) -> httpx2.Client:
        """Return a per-call :class:`httpx2.Client` honouring the optional test transport."""
        if self._transport is not None:
            return httpx2.Client(timeout=_ONE_SHOT_TIMEOUT_SECONDS, transport=self._transport)
        return httpx2.Client(timeout=_ONE_SHOT_TIMEOUT_SECONDS, verify=self._ssl_context)

    def _wrap_transport_error(self, e: httpx2.HTTPError, context: str) -> LatchkeyGatewayClientError:
        """Turn an :mod:`httpx2` exception into our error type, invalidating cached init on connect-level failures.

        Connect-level errors (:class:`httpx2.ConnectError`,
        :class:`httpx2.ConnectTimeout`) strongly suggest the cached
        gateway URL is pointing at a port that nothing is listening on
        anymore -- typically because the supervisor restarted on a new
        port mid-session or because startup raced the supervisor and
        cached the previous gateway's port. We drop the cached state
        so the *next* call to :meth:`ensure_initialized` re-reads the
        supervisor's on-disk record and picks up the current port.

        Non-connect errors (5xx, malformed responses, read errors
        mid-stream, etc.) are propagated without invalidation: those
        usually indicate a problem at the gateway end rather than a
        stale local cache, and re-resolving the URL would not help.
        """
        if isinstance(e, (httpx2.ConnectError, httpx2.ConnectTimeout)):
            self.invalidate_initialization()
        return LatchkeyGatewayClientError(f"{context}: {e}")

    def _stream_client(self) -> httpx2.Client:
        """Return a per-stream :class:`httpx2.Client` honouring the optional test transport."""
        if self._transport is not None:
            return httpx2.Client(timeout=_FOLLOW_READ_TIMEOUT, transport=self._transport)
        return httpx2.Client(timeout=_FOLLOW_READ_TIMEOUT, verify=self._ssl_context)

    def iter_permission_requests(self) -> Iterator[StreamedPermissionRequest | PermissionRequestDeleted]:
        """Yield every existing + future pending permission request, and every request that stops being pending.

        Connects to ``GET /permission-requests?follow=true`` and parses
        each newline-delimited JSON line as a
        :class:`StreamedPermissionRequest`, or as a
        :class:`PermissionRequestDeleted` for the line the gateway writes
        when a request is approved or deleted through it. The iterator is
        exhausted (raising :class:`LatchkeyGatewayClientError` on any HTTP
        error) when the gateway closes the connection or a network error
        terminates the stream.

        ``httpx2.ReadTimeout`` is treated specially: the stream uses a
        finite per-read timeout (see ``_FOLLOW_READ_TIMEOUT``) so the
        consumer thread can unblock on shutdown, and a timeout therefore
        means "no events arrived in the polling window" -- not an
        error. We swallow it and return cleanly so the caller's
        reconnect loop can decide whether to keep going (idle) or exit
        (stop event set).
        """
        self.ensure_initialized()
        url = f"{self._require_base_url().rstrip('/')}/permission-requests"
        params = {"follow": "true"}
        try:
            with self._stream_client() as client:
                with client.stream("GET", url, params=params, headers=self._build_headers()) as response:
                    response.raise_for_status()
                    for raw_line in response.iter_lines():
                        parsed = _parse_permission_request_line(raw_line)
                        if parsed is not None:
                            yield parsed
        except httpx2.ReadTimeout:
            # Idle window -- not an error. Return so the caller's
            # reconnect loop can check its stop event and either exit or
            # reconnect promptly without backoff.
            return
        except httpx2.HTTPError as e:
            raise self._wrap_transport_error(e, "GET /permission-requests stream failed") from e

    def list_permission_requests(self) -> tuple[StreamedPermissionRequest, ...]:
        """The gateway's current pending permission requests, as one point-in-time read.

        ``GET /permission-requests`` without ``follow`` writes every pending
        request as JSONL and closes; unparsable lines are logged and skipped
        (same tolerance as the follow stream).
        """
        self.ensure_initialized()
        url = f"{self._require_base_url().rstrip('/')}/permission-requests"
        requests: list[StreamedPermissionRequest] = []
        try:
            with self._stream_client() as client:
                with client.stream("GET", url, headers=self._build_headers()) as response:
                    response.raise_for_status()
                    for raw_line in response.iter_lines():
                        parsed = _parse_permission_request_line(raw_line)
                        if isinstance(parsed, StreamedPermissionRequest):
                            requests.append(parsed)
        except httpx2.HTTPError as e:
            raise self._wrap_transport_error(e, "GET /permission-requests failed") from e
        return tuple(requests)

    def delete_permission_request(self, request_id: str) -> None:
        """Remove the named pending request from the gateway's queue.

        404s are tolerated because the desktop-client UI may race the
        gateway (e.g. when the same request is granted and deny is
        clicked in a different tab); the intent is satisfied either
        way.
        """
        self.ensure_initialized()
        url = f"{self._require_base_url().rstrip('/')}/permission-requests/{request_id}"
        try:
            with self._one_shot_client() as client:
                response = client.delete(url, headers=self._build_headers())
        except httpx2.HTTPError as e:
            raise self._wrap_transport_error(e, f"DELETE {url} failed") from e
        if response.status_code == 404:
            logger.debug("DELETE {} returned 404; request already gone", url)
            return
        if response.status_code >= 400:
            raise LatchkeyGatewayClientError(
                f"DELETE {url} returned {response.status_code}: {response.text.strip()}",
            )

    def create_file_sharing_request(
        self,
        agent_id: str,
        path: str,
        access: FileSharingAccess,
        target: Path,
    ) -> str:
        """File a file-sharing permission request against ``target`` and return its id.

        Normally an *agent* files these and the user answers; Imbue Studio files one
        itself when the user shares a path from the Local files pane, having
        decided already. Approving it right after is what turns it into a grant.

        ``target`` is the workspace's own permissions file. Naming it is
        necessary and privileged: the gateway otherwise writes an approved
        effect into whichever file the *caller's* context names, which for Imbue Studio
        is its own admin file -- and a file-sharing grant landing there wedges
        the gateway, since that file declares no ``latchkey-self`` scope. The
        extension only honours the override for the desktop client.

        Going the long way round rather than writing the rule directly is
        deliberate. The gateway owns how a path becomes a permission -- the URL
        pattern over a percent-encoded WebDAV path, the verb set, the traversal
        and mount-root checks -- and a second copy of that in Python would be a
        security decision free to drift.

        Raises:
            PermissionRequestRefusedError: when the gateway refuses the body
                (a 400), which is how it answers a path it does not share.
            LatchkeyGatewayClientError: on any other failure, which says
                nothing about the path.
        """
        body: dict[str, JsonValue] = {
            "agent_id": agent_id,
            "rationale": _MINDS_SHARE_RATIONALE,
            "type": "file-sharing",
            "payload": {"path": path, "access": str(access)},
            "target": str(target),
        }
        url, response = self._post_permission_request(body)
        if response.status_code == _HTTP_STATUS_BAD_REQUEST:
            raise PermissionRequestRefusedError(
                f"POST {url} refused the file-sharing request with {response.status_code}: {response.text.strip()}"
            )
        if response.status_code >= 400:
            raise LatchkeyGatewayClientError(
                f"POST {url} returned {response.status_code}: {response.text.strip()}",
            )
        request_id = response.json().get("request_id")
        if not isinstance(request_id, str) or not request_id:
            raise LatchkeyGatewayClientError(f"POST {url} returned no request id: {response.text.strip()}")
        return request_id

    def file_permission_request_as_filed_elsewhere(
        self,
        body: Mapping[str, JsonValue],
        request_id: str,
        target: Path,
    ) -> bool:
        """File on this gateway a request an agent filed with a remote host's machine, under the id the machine gave it.

        How a desktop that was offline when the request was filed comes to
        hold it (see :mod:`imbue.mngr_latchkey.filed_permission_requests`):
        ``body`` is the agent's request exactly as the machine recorded it,
        and ``target`` the workspace's permissions file here, which only Imbue
        Studio may name (see :meth:`create_file_sharing_request`). The gateway
        judges the body as it would have live. A request already pending here
        under ``request_id`` is the one being filed, so a conflict is success.

        Returns whether this call filed the request: ``False`` for one the
        gateway already held, which is then not the caller's to take back.

        Raises:
            PermissionRequestRefusedError: when the gateway refuses the body
                (a 400), so no desktop will ever take it.
            LatchkeyGatewayClientError: on any other failure, which says
                nothing about the body and is worth retrying.
        """
        url, response = self._post_permission_request({**body, "request_id": request_id, "target": str(target)})
        if response.status_code == _HTTP_STATUS_CONFLICT:
            logger.debug("Permission request {} is already pending on the gateway", request_id)
            return False
        if response.status_code == _HTTP_STATUS_BAD_REQUEST:
            raise PermissionRequestRefusedError(
                f"POST {url} refused permission request {request_id} with {response.status_code}: "
                f"{response.text.strip()}"
            )
        if response.status_code >= 400:
            raise LatchkeyGatewayClientError(
                f"POST {url} returned {response.status_code}: {response.text.strip()}",
            )
        return True

    def _post_permission_request(self, body: Mapping[str, JsonValue]) -> tuple[str, httpx2.Response]:
        """``POST /permission-requests`` with ``body``, returning the URL posted to and the gateway's answer.

        Raises:
            LatchkeyGatewayClientError: when the gateway cannot be reached.
        """
        self.ensure_initialized()
        url = f"{self._require_base_url().rstrip('/')}/permission-requests"
        try:
            with self._one_shot_client() as client:
                response = client.post(url, headers=self._build_headers(), json=dict(body))
        except httpx2.HTTPError as e:
            raise self._wrap_transport_error(e, f"POST {url} failed") from e
        return url, response

    def approve_permission_request(
        self,
        request_id: str,
        override_body: Mapping[str, JsonValue] | None = None,
    ) -> None:
        """Approve the named pending request via the gateway's bundled extension.

        Wraps ``POST /permission-requests/approve/<request_id>``. The
        extension owns the actual work: it reads the request file,
        splices the (possibly recomputed) ``effect`` into the stored
        ``target`` permissions.json, and removes the pending-request
        file. Failure leaves the request pending so the user can retry.

        ``override_body`` carries the user's approval-time adjustments and
        is recomputed into the effect by the gateway instead of the
        agent-supplied one. It is request-type specific: a *file-sharing*
        request sends ``{"path": ...}`` (the user-edited share path); a
        *workspace* request sends ``{"permissions": [...],
        "target_workspace_id": ...}`` (the verbs the user ticked and the
        all-vs-selected target). Leaving it ``None`` sends no body, so the
        gateway applies the precomputed effect verbatim.

        Unlike :meth:`delete_permission_request`, ``404`` is *not*
        tolerated here -- approving a request that the gateway has
        forgotten about would silently drop the user's intent on the
        floor, which is much worse for a grant than for a deny.
        """
        self.ensure_initialized()
        url = f"{self._require_base_url().rstrip('/')}/permission-requests/approve/{request_id}"
        json_body = dict(override_body) if override_body is not None else None
        try:
            with self._one_shot_client() as client:
                response = client.post(url, headers=self._build_headers(), json=json_body)
        except httpx2.HTTPError as e:
            raise self._wrap_transport_error(e, f"POST {url} failed") from e
        if response.status_code >= 400:
            raise LatchkeyGatewayClientError(
                f"POST {url} returned {response.status_code}: {response.text.strip()}",
            )

    def get_permissions_config(
        self,
        permissions_file_path: Path,
    ) -> LatchkeyPermissionsConfig:
        """Return the whole permissions file (rules *and* schemas).

        Wraps ``GET /permissions?path=<...>``. Callers that need to know what a
        rule actually grants must look at its schema (see
        :mod:`imbue.mngr_latchkey.account_scopes`), so the schemas travel with
        the rules. A missing file (404) is reported as an empty config, matching
        the deny-all default a host starts from; any other non-2xx surfaces as
        :class:`LatchkeyGatewayClientError`.
        """
        self.ensure_initialized()
        url = f"{self._require_base_url().rstrip('/')}/permissions"
        params = {"path": str(permissions_file_path)}
        try:
            with self._one_shot_client() as client:
                response = client.get(url, params=params, headers=self._build_headers())
        except httpx2.HTTPError as e:
            raise self._wrap_transport_error(e, f"GET {url} failed") from e
        if response.status_code == 404:
            return LatchkeyPermissionsConfig()
        if response.status_code >= 400:
            raise LatchkeyGatewayClientError(
                f"GET {url} returned {response.status_code}: {response.text.strip()}",
            )
        try:
            payload = response.json()
        except ValueError as e:
            raise LatchkeyGatewayClientError(f"GET {url} returned non-JSON body: {e}") from e
        if not isinstance(payload, dict):
            raise LatchkeyGatewayClientError(f"GET {url} returned non-object JSON: {payload!r}")
        try:
            return LatchkeyPermissionsConfig.model_validate(payload)
        except ValueError as e:
            raise LatchkeyGatewayClientError(f"GET {url} returned a malformed permissions file: {e}") from e

    def get_permission_rules(
        self,
        permissions_file_path: Path,
    ) -> dict[str, tuple[str, ...]]:
        """Return every rule in the file as a ``{rule_key: (permission, ...)}`` mapping.

        A flattened view of :meth:`get_permissions_config`'s ``rules``, for the
        callers that only care about permission names under a *known* rule key
        (the gateway-self scope's file-sharing / workspace verbs). Anything that
        has to interpret a rule key goes through the config instead.

        Duplicate keys (which the on-disk format does not expect) are merged by
        union so no grant is silently dropped.
        """
        merged: dict[str, list[str]] = {}
        for rule in self.get_permissions_config(permissions_file_path).rules:
            for rule_key, permissions in rule.items():
                bucket = merged.setdefault(rule_key, [])
                for permission in permissions:
                    if permission not in bucket:
                        bucket.append(permission)
        return {rule_key: tuple(permissions) for rule_key, permissions in merged.items()}

    def set_permission_rule(
        self,
        permissions_file_path: Path,
        rule_key: str,
        granted_permissions: Sequence[str],
        schemas: Mapping[str, JsonValue] | None = None,
    ) -> None:
        """Add or replace the rule for ``rule_key`` in ``permissions_file_path``.

        Wraps ``POST /permissions/rules?path=<...>&rule_key=<...>`` with a
        ``{"permissions": [...], "schemas": {...}}`` body. ``schemas`` carries
        the definitions that must exist for the rule key (and anything it
        references) to resolve -- the extension merges them by name and
        synthesizes nothing itself, so a rule key that is not a built-in detent
        schema *must* be defined here (see
        :func:`imbue.mngr_latchkey.account_scopes.build_account_grant`).

        The extension creates the target file (and any missing parent
        directories, e.g. ``hosts/<host_id>/``) if it does not yet exist; it
        refuses any path outside ``LATCHKEY_EXTENSION_PERMISSIONS_ROOT`` with a
        403, which we surface verbatim so misconfigurations are loud.
        """
        self.ensure_initialized()
        url = f"{self._require_base_url().rstrip('/')}/permissions/rules"
        params = {"path": str(permissions_file_path), "rule_key": rule_key}
        body: dict[str, JsonValue] = {"permissions": list(granted_permissions)}
        if schemas:
            body["schemas"] = dict(schemas)
        try:
            with self._one_shot_client() as client:
                response = client.post(
                    url,
                    params=params,
                    json=body,
                    headers=self._build_headers(),
                )
        except httpx2.HTTPError as e:
            raise self._wrap_transport_error(e, f"POST {url} failed") from e
        if response.status_code >= 400:
            raise LatchkeyGatewayClientError(
                f"POST {url} returned {response.status_code}: {response.text.strip()}",
            )

    def delete_permission_rule(
        self,
        permissions_file_path: Path,
        rule_key: str,
    ) -> None:
        """Remove the rule for ``rule_key`` from ``permissions_file_path``.

        Wraps ``DELETE /permissions/rules?path=<...>&rule_key=<...>``.
        The gateway reads the agent's permissions through the file's
        symlink live, so the revocation takes effect on the agent's next
        request (which then falls back to the deny-all baseline for that
        scope).

        A ``404`` -- the file or the rule is already gone -- is tolerated:
        the caller's intent ("this scope must not be granted") is
        satisfied either way. Any other non-2xx surfaces as
        :class:`LatchkeyGatewayClientError`.
        """
        self.ensure_initialized()
        url = f"{self._require_base_url().rstrip('/')}/permissions/rules"
        params = {"path": str(permissions_file_path), "rule_key": rule_key}
        try:
            with self._one_shot_client() as client:
                response = client.delete(url, params=params, headers=self._build_headers())
        except httpx2.HTTPError as e:
            raise self._wrap_transport_error(e, f"DELETE {url} failed") from e
        if response.status_code == 404:
            logger.debug("DELETE {} rule_key={} returned 404; rule already gone", url, rule_key)
            return
        if response.status_code >= 400:
            raise LatchkeyGatewayClientError(
                f"DELETE {url} returned {response.status_code}: {response.text.strip()}",
            )


def _parse_permission_request_line(raw_line: str) -> StreamedPermissionRequest | PermissionRequestDeleted | None:
    """Parse one permission-requests JSONL line, logging and skipping bad ones.

    A single malformed record must never take down a whole read: the gateway
    validates request bodies up front, so this is a backstop for
    malformed/legacy on-disk records.
    """
    line = raw_line.strip()
    if not line:
        return None
    try:
        data = json.loads(line)
    except json.JSONDecodeError as e:
        logger.warning("Could not parse permission-requests JSONL line {!r}: {}", line, e)
        return None
    is_deletion = isinstance(data, dict) and data.get("event") == _STREAM_EVENT_DELETED
    try:
        if is_deletion:
            return PermissionRequestDeleted.model_validate({"request_id": data.get("request_id")})
        return StreamedPermissionRequest.model_validate(data)
    except ValueError as e:
        logger.warning("permission-requests JSONL line had unexpected shape {!r}: {}", line, e)
        return None
