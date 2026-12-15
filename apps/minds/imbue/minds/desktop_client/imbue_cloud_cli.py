"""Typed wrapper around the ``mngr imbue_cloud …`` CLI surface.

Every operation that Imbue Studio previously did via direct HTTP calls into the
``remote_service_connector`` (auth, host pool, LiteLLM keys, workspace
shares) now runs as an invocation of ``mngr imbue_cloud …`` handed to a
:class:`~imbue.minds.utils.mngr_caller.MngrCaller`, which runs it in a
pre-warmed, single-use ``mngr`` process. This avoids re-paying the
multi-second interpreter + plugin-import startup on every call.

The plugin always emits a JSON document on stdout for the success case and a
JSON ``{"error": ...}`` document on stderr for the failure case (see
``libs/mngr_imbue_cloud/imbue/mngr_imbue_cloud/cli/_common.py``); this module
parses those into typed pydantic objects.
"""

import json as _json
import os
import tempfile
import threading
import time
from base64 import b64decode
from collections.abc import Mapping
from collections.abc import Sequence
from enum import auto
from pathlib import Path
from typing import Any
from typing import Final
from typing import TypeVar

from loguru import logger
from pydantic import AnyUrl
from pydantic import Field
from pydantic import PrivateAttr
from pydantic import SecretStr
from pydantic import TypeAdapter
from pydantic import ValidationError
from pydantic import field_validator

from imbue.imbue_common.enums import UpperCaseStrEnum
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.mutable_model import MutableModel
from imbue.imbue_common.profiling import get_profiler
from imbue.imbue_common.pure import pure
from imbue.imbue_common.secret_wrapping import KEY_LENGTH_BYTES
from imbue.minds.desktop_client.host_keyed_ttl_cache import CachedLookup
from imbue.minds.desktop_client.host_keyed_ttl_cache import HostKeyedTtlCache
from imbue.minds.errors import MindError
from imbue.minds.utils.mngr_caller import MngrCallResult
from imbue.minds.utils.mngr_caller import MngrCaller
from imbue.minds.utils.mngr_caller import get_default_mngr_caller
from imbue.mngr_imbue_cloud.errors import CLIENT_TOO_OLD_FALLBACK_MESSAGE
from imbue.mngr_imbue_cloud.errors import GRANTS_REFUSED_CODE
from imbue.mngr_imbue_cloud.errors import ImbueCloudAuthError
from imbue.mngr_imbue_cloud.errors import ImbueCloudSessionExpiredError
from imbue.mngr_imbue_cloud.errors import SHARED_WITH_ME_UNAVAILABLE_CODE
from imbue.mngr_imbue_cloud.wire import WireModel
from imbue.mngr_imbue_cloud.wire import describe_problems_without_values

_CliErrorT = TypeVar("_CliErrorT", bound="ImbueCloudCliError")

_DEFAULT_TIMEOUT_SECONDS = 60.0
_LEASE_TIMEOUT_SECONDS = 300.0
# How long a browser sign-in keeps listening for the browser (the plugin's
# --listen-timeout). A browser that finishes after this lands on a closed local
# port, so the window covers as long as a sign-in plausibly stays open.
WEB_LOGIN_LISTEN_SECONDS: Final[float] = 60 * 60.0
# The outer kill deadline leaves headroom over the listen window (spawn, code
# exchange, session persist) so the plugin's own timeout error is the one that surfaces.
WEB_LOGIN_SUBPROCESS_TIMEOUT_SECONDS: Final[float] = WEB_LOGIN_LISTEN_SECONDS + 30.0
_KEY_OP_TIMEOUT_SECONDS = 90.0
# The plugin waits 90 seconds for the connector's answer to a rekey and never
# sends one again, so the outer kill deadline leaves headroom over that wait:
# a rekey killed here may already have been carried out.
_REKEY_TIMEOUT_SECONDS: Final[float] = 120.0
# Force-destroy empties the bucket over S3 before deleting it, so it can run
# far longer than the other bucket ops (many objects, plus credential
# propagation waits).
_BUCKET_DESTROY_TIMEOUT_SECONDS = 600.0

# Env var consumed by the imbue_cloud plugin's CLI + provider config to
# discover the connector URL. Mirrored in libs/mngr_imbue_cloud/.../config.py;
# kept duplicated here to avoid pulling the plugin's config module into the
# desktop client.
_CONNECTOR_URL_SUBPROCESS_ENV: str = "MNGR__PROVIDERS__IMBUE_CLOUD__CONNECTOR_URL"
_ACCOUNTS_URL_SUBPROCESS_ENV: str = "MNGR__PROVIDERS__IMBUE_CLOUD__ACCOUNTS_URL"

# The plugin's error_class marker for a structured quota refusal (a 403
# ``quota_exceeded``), as written into its JSON stderr body by
# handle_imbue_cloud_errors and into ``mngr create --format jsonl``'s error
# event. Substring-matched here (like the 503 unavailable_signal) because log
# lines may surround the body.
QUOTA_EXCEEDED_ERROR_CLASS: Final[str] = "ImbueCloudQuotaExceededError"

# The plugin's error_class marker for a structured email-verification refusal
# (``code: email_not_verified``), written by handle_imbue_cloud_errors into its
# JSON stderr body and into ``mngr create --format jsonl``'s error event.
# Substring-matched here, like the quota signal.
EMAIL_NOT_VERIFIED_ERROR_CLASS: Final[str] = "ImbueCloudEmailNotVerifiedError"

# The plugin's error_class marker for the connector's structured HTTP 426
# "client too old" refusal, written by handle_imbue_cloud_errors. Substring-
# matched like the quota signal.
_CLIENT_TOO_OLD_ERROR_CLASS_SIGNAL = "ImbueCloudClientTooOldError"

# The connector's structured code for refusing to delete or retire the record
# of a workspace that still holds its pool lease (a 409 relayed by the plugin's
# ``sync records delete`` and ``sync records retire``). Substring-matched
# like the quota signal: the code rides inside the relayed connector body.
_LEASE_ACTIVE_CODE_SIGNAL = "lease_active"

# The structured code `mngr imbue_cloud users resolve|show` and `contacts add`
# answer with when no account matches; a miss is an expected answer (the
# address may simply have no account yet), never a failure.
_USER_NOT_FOUND_CODE_SIGNAL = "user_not_found"
# The plugin's error_class marker for any authentication failure, including a
# connector that rejected an access token the session could still refresh, so
# only a forced refresh can tell whether the session is dead.
IMBUE_CLOUD_AUTH_ERROR_CLASS: Final[str] = ImbueCloudAuthError.__name__

# The plugin's error_class marker for a session the connector will no longer
# refresh (a dead or revoked refresh token, or no session at all): the account
# must sign in again. An unreachable connector or a server error reaches minds
# under other classes, which say nothing about the session.
IMBUE_CLOUD_SESSION_EXPIRED_ERROR_CLASS: Final[str] = ImbueCloudSessionExpiredError.__name__

# The plugin's error_class marker for a structured auth rejection, written by
# ``_session_from_auth_response`` in the plugin's auth CLI whenever the connector
# answers an auth call with a non-OK status. Matched on the parsed body's
# ``error_class`` field rather than as a substring, because the accompanying
# ``status`` has to be read out of that body anyway.
_AUTH_FAILED_ERROR_CLASS = "AuthFailed"


class ImbueCloudCliError(MindError):
    """Raised when a `mngr imbue_cloud ...` invocation returns a non-zero exit code.

    The plugin emits structured JSON on both stdout (success) and stderr
    (failure), so we keep both around for debugging. They are populated by
    the helper that raises this class; default to empty strings so callers
    that only want the message can use the regular MindError signature.
    """

    # click 8.5 declares ClickException.exit_code as a ClassVar, but every raise
    # site below sets a per-instance code from the subprocess's return code.
    exit_code: int = 1  # ty: ignore[incompatible-attribute-override]
    stdout: str = ""
    stderr: str = ""


class ImbueCloudUnavailableError(ImbueCloudCliError):
    """Subclass of CliError indicating the connector returned 503 (no matching pool host)."""


class ImbueCloudQuotaExceededCliError(ImbueCloudCliError):
    """Subclass of CliError indicating the connector refused the operation on a quota entitlement.

    A quota refusal is deterministic -- retrying the same call cannot
    succeed -- so callers (e.g. the backup-provisioning retry loop) treat it
    as terminal and surface it immediately instead of burning their retry
    budget.
    """

    # The refused entitlement's cap and current use as the connector reported
    # them; None when the refusal carried no structured detail.
    limit: float | None = None
    current: float | None = None


class ImbueCloudEmailNotVerifiedCliError(ImbueCloudCliError):
    """The operation was refused because the account's email is unverified.

    Raised for a sign-in the plugin would not save (``auth login`` ending on an
    unverified address), and for the connector's structured
    ``email_not_verified`` 403 on any other action (relayed through the
    plugin). Deterministic like a quota refusal -- retrying cannot succeed
    until the user clicks the verification link. ``email`` is the address the
    verification link goes to (None when none could be resolved).
    """

    email: str | None = None


class ImbueCloudSessionExpiredCliError(ImbueCloudCliError):
    """The account's Imbue Cloud session can no longer be refreshed, so the account must sign in again.

    Raised for the plugin's ``ImbueCloudSessionExpiredError``. Deterministic
    -- retrying cannot succeed until the account signs in again -- so callers
    ask for a fresh sign-in instead of reporting a generic failure.
    ``account`` is the email the plugin named, when it named one.
    """

    account: str | None = None


class ImbueCloudClientTooOldCliError(ImbueCloudCliError):
    """The connector refused the operation because this app version is no longer supported.

    Deterministic -- retrying cannot succeed until the app updates -- so
    callers surface an "update the app" prompt instead of a generic failure.
    """


class ImbueCloudAuthFailedCliError(ImbueCloudCliError):
    """The auth backend rejected an ``auth signin`` / ``signup`` / ``login`` attempt.

    ``auth_status`` carries the connector's own verdict (``WRONG_CREDENTIALS``,
    ``EMAIL_ALREADY_EXISTS``, ``FIELD_ERROR``, ...) and ``auth_message`` its
    user-facing explanation. Keeping both typed is what lets the sign-in UI
    render real copy: without this subclass every rejection collapses into the
    deliberately traceback-free "<command> failed (exit N)" fallback, which is
    right for a log line and useless in a sign-in form.
    """

    auth_status: str = "ERROR"
    auth_message: str = ""


class WebLoginIncompleteReason(UpperCaseStrEnum):
    """Why a browser sign-in ended without signing in, other than a connector verdict or an outage."""

    # Nobody finished signing in within the listen window.
    TIMED_OUT = auto()
    # The browser came back without a usable handoff (wrong state, no code).
    CALLBACK_REJECTED = auto()
    # The browser signed in, but the connector refused the one-time code.
    CODE_REFUSED = auto()


class ImbueCloudWebLoginIncompleteCliError(ImbueCloudCliError):
    """The browser sign-in (``auth login``) ended without signing this machine in; ``reason`` says why."""

    reason: WebLoginIncompleteReason = WebLoginIncompleteReason.TIMED_OUT


# The plugin's ``auth login`` error classes for a sign-in that ended without
# signing in, keyed to why. Anything else (an unreachable connector, a crash)
# stays a plain failure.
_WEB_LOGIN_INCOMPLETE_REASON_BY_ERROR_CLASS: Final[dict[str, WebLoginIncompleteReason]] = {
    "LoginTimeout": WebLoginIncompleteReason.TIMED_OUT,
    "LoginStateMismatch": WebLoginIncompleteReason.CALLBACK_REJECTED,
    "LoginCallbackMissingCode": WebLoginIncompleteReason.CALLBACK_REJECTED,
    "ImbueCloudDeviceCodeRefusedError": WebLoginIncompleteReason.CODE_REFUSED,
}


class ImbueCloudLeaseActiveCliError(ImbueCloudCliError):
    """The connector refused to delete or retire a record because its workspace still holds a pool lease.

    Tombstone-first: destroying the workspace is what releases the lease (and
    retires the record), so the remedy is destroy, not remove-from-list.
    Deterministic -- retrying cannot succeed while the lease exists.
    """


class ImbueCloudSyncConflictCliError(ImbueCloudCliError):
    """A record or account-document push hit a 409 (revision CAS, or for a record an active-agent conflict).

    ``stored_record`` carries the server's current row when the conflict was a
    revision CAS failure, so the caller can rebase and retry; None otherwise.
    """

    stored_record: dict[str, Any] | None = None


class ImbueCloudRecordFormatTooNewCliError(ImbueCloudCliError):
    """A record or account-document push was refused because the stored row was written by a newer client.

    Retrying cannot succeed until the app is updated. ``stored_record`` is the
    row as the connector holds it, when the refusal carried it.
    """

    stored_record: dict[str, Any] | None = None


class ImbueCloudKeyNotCurrentCliError(ImbueCloudCliError):
    """A push named a sealing key that is not the account's data key, or a rekey one that it would not leave the account with.

    The key was replaced since this device read it.
    """


class ImbueCloudKeyBundleChangedCliError(ImbueCloudCliError):
    """The stored key bundle is not the one a conditional bundle push or a rekey expected (none stored included)."""


class ImbueCloudDefaultKeyUnavailableCliError(ImbueCloudCliError):
    """The connector cannot derive the account's default key."""


class ImbueCloudSealedBlobsRefusedCliError(ImbueCloudCliError):
    """A refusal over the account's sealed blobs, naming the rows concerned."""

    workspace_ids: tuple[str, ...] = ()
    document_keys: tuple[tuple[str, str], ...] = ()


class ImbueCloudSealedBlobsChangedCliError(ImbueCloudSealedBlobsRefusedCliError):
    """A rekey did not list exactly the account's sealed blobs at their stored revisions, so it must be built again."""


class ImbueCloudMasterPasswordRequiredCliError(ImbueCloudSealedBlobsRefusedCliError):
    """The account has (or would be left with) no key bundle, and the blob is one only a master password may protect.

    A refused push names no rows. A refused rekey names the rows that stand in the way.
    """


# The plugin's error_class for each refusal over the account's data key, keyed to its typed error here.
_DATA_KEY_REFUSAL_BY_ERROR_CLASS: Final[Mapping[str, type[ImbueCloudCliError]]] = {
    "ImbueCloudKeyNotCurrentError": ImbueCloudKeyNotCurrentCliError,
    "ImbueCloudKeyBundleChangedError": ImbueCloudKeyBundleChangedCliError,
    "ImbueCloudDefaultKeyUnavailableError": ImbueCloudDefaultKeyUnavailableCliError,
    "ImbueCloudSealedBlobsChangedError": ImbueCloudSealedBlobsChangedCliError,
    "ImbueCloudMasterPasswordRequiredError": ImbueCloudMasterPasswordRequiredCliError,
}
_SYNC_CONFLICT_ERROR_CLASS: Final[str] = "ImbueCloudSyncConflictError"
_RECORD_FORMAT_TOO_NEW_ERROR_CLASS: Final[str] = "ImbueCloudRecordFormatTooNewError"


# The connector's structured refusals of a grants push or an invitation,
# relayed by the plugin as the JSON body's ``code``.
_SHARE_REFUSAL_CODES: Final[frozenset[str]] = frozenset(
    {
        GRANTS_REFUSED_CODE,
        "not_published",
        "grants_out_of_date",
        "not_invitable",
        "no_workspace_link",
        SHARED_WITH_ME_UNAVAILABLE_CODE,
    }
)


class ImbueCloudShareRefusedCliError(ImbueCloudCliError):
    """The connector refused a grants push, an invitation, a mobile access link, or a listing with a structured code.

    ``code`` is the reason: ``not_published`` (the workspace is unpublished),
    ``grants_out_of_date`` (the centralized grants table holds no open grant
    for the subject: push the document, then try once more), ``not_invitable``
    (the grantee has already joined), ``no_workspace_link`` (the workspace's
    shell has registered no address or name yet, so there is nothing to invite
    to or email), ``shared_with_me_unavailable``
    (the connector does not serve the listing yet, so nothing is shared as far
    as this app can tell), or ``grants_refused`` (the push adds a domain grant
    the connector's rules forbid; ``refusals`` names each entry the way the
    desktop's own do).
    """

    code: str = ""
    refusals: tuple[dict[str, Any], ...] = ()


class AuthRefreshOutcome(UpperCaseStrEnum):
    """What a forced token refresh proved about an account's session."""

    # The connector rotated the tokens: the session is alive.
    REFRESHED = auto()
    # The connector refused the refresh token: the session is dead and the
    # account must sign in again.
    SESSION_DEAD = auto()
    # The refresh could not be completed (connector unreachable, a server
    # error); the session may well be fine.
    TRANSIENT_FAILURE = auto()


class ImbueCloudAuthSession(WireModel):
    """Result of a successful auth login invocation."""

    user_id: str
    email: str
    display_name: str | None = None
    active_workspace_count: int | None = Field(
        default=None,
        description=(
            "How many active workspaces the account had as the sign-in was handed off; "
            "None when the hand-off did not say (an older connector)"
        ),
    )

    @field_validator("active_workspace_count", mode="before")
    @classmethod
    def _read_only_a_non_negative_integer_count(cls, value: object) -> int | None:
        """The count is routing information, so anything but a non-negative integer reads as not given."""
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return None
        return value


class ImbueCloudAuthAccount(WireModel):
    """One entry from `mngr imbue_cloud auth list`."""

    user_id: str
    email: str
    display_name: str | None = None
    profile_picture_url: str | None = None
    is_active: bool = False


class IdentityRefreshCliInfo(WireModel):
    """What `mngr imbue_cloud auth refresh-identity` prints: the account's identity as its session now holds it."""

    user_id: str
    email: str
    display_name: str | None = None
    profile_picture_url: str | None = None
    is_changed: bool = Field(description="Whether the name or the picture differed, so the session was saved again")


class UserIdentityCliInfo(WireModel):
    """One user's identity record from `mngr imbue_cloud users show|resolve` or `contacts add`.

    ``email`` is None when the connector holds no verified email for the user.
    """

    user_id: str
    email: str | None = None
    display_name: str | None = None
    profile_picture_url: str | None = None


class LeasedHost(WireModel):
    """One row of `mngr imbue_cloud hosts list`."""

    host_db_id: str
    host_id: str
    agent_id: str
    vps_address: str
    ssh_user: str
    ssh_port: int
    container_ssh_port: int
    attributes: dict[str, Any] = Field(default_factory=dict)
    leased_at: str


class MachineSizeCliInfo(WireModel):
    """Result of `mngr imbue_cloud machines show <ref>`: the machine's sizes and the restart-to-apply flag."""

    host_db_id: str
    host_id: str
    host_name: str
    status: str
    # Why the machine's current stop happened (owner / maintenance / idle /
    # suspension), None while running or against a connector without kinds.
    stop_kind: str | None = None
    memory_units: int | None = None
    target_memory_units: int | None = None
    disk_gb: int | None = None
    target_disk_gb: int | None = None
    is_restart_needed_to_apply: bool = False


_MACHINES_LISTING_ADAPTER: Final = TypeAdapter(list[MachineSizeCliInfo])

# The command repr `resize_machine` raises its failures under: every message
# of a wrapped `mngr imbue_cloud machines resize` failure starts with it (as
# "<repr>: ..." for a typed refusal, "<repr> failed: ..." for a plain one).
MACHINES_RESIZE_COMMAND_REPR: Final[str] = "machines resize"


class ShareCliRelayEndpoint(WireModel):
    """One relay a shared workspace tunnels to (from `shares create` / `shares status`)."""

    relay_id: str
    endpoint: str


class ShareCliRelayLogin(WireModel):
    """One relay's last tunnel Login stamp for a share (from `shares status`)."""

    relay_id: str
    last_login_at: str | None = None


class ShareCliInfo(WireModel):
    """Result of `mngr imbue_cloud shares create` / `shares status`."""

    host_id: str
    # The workspace the share is keyed by; None on rows old clients created
    # (host-keyed legacy shares) or against a connector that predates it.
    workspace_id: str | None = None
    workspace_domain: str
    region: str
    state: str
    relay_endpoints: tuple[ShareCliRelayEndpoint, ...] = ()
    # Per-relay tunnel login stamps; `shares status` output only (ops signal,
    # not shown in the end-user UI).
    relays: tuple[ShareCliRelayLogin, ...] = ()
    relay_token: SecretStr | None = None
    last_tunnel_login_at: str | None = None
    # When the workspace's tunnel last proved itself alive (a relay Login or
    # heartbeat, stamped at most once per fifteen minutes); the shared-
    # workspaces page tells a live share from a leaked one by it. None for a
    # share never seen, or against a connector that predates the stamp.
    last_seen_at: str | None = None
    created_at: str | None = None
    updated_at: str | None = None
    entry_label: str | None = None
    share_label: str | None = None
    cert_not_after: str | None = None
    # The tier's hosted web-chrome origin, stamped into share.env as
    # SHARE_CHROME_ORIGIN; None against a connector that predates the field or
    # a tier with none configured (callers fall back to the connector origin).
    chrome_origin: str | None = None
    # True while the share is active on a content domain the tier no longer
    # serves; the share panel repairs it by re-sharing. False against a
    # connector that predates the flag.
    needs_reshare: bool = False


class InvitationCliResult(WireModel):
    """Result of `mngr imbue_cloud shares invite`: what the granter may learn about the attempt."""

    outcome: str
    invited_at: str | None = None


class MobileAccessLinkCliResult(WireModel):
    """Result of `mngr imbue_cloud shares mobile-access-link`: how the request to be emailed the link ended."""

    outcome: str
    recipient_email: str = ""
    sent_at: str | None = None


class InvitationOutcomeCliEntry(WireModel):
    """One row of `mngr imbue_cloud shares invitation-outcomes`."""

    kind: str
    value: str
    app: str
    outcome: str | None = None
    invited_at: str | None = None
    joined_at: str | None = None
    last_visited_at: str | None = None


class ShareGrantsPushCliResult(WireModel):
    """Result of `mngr imbue_cloud shares push-grants`: what the push appended, and what the connector now knows of the share.

    ``share``, ``outcomes``, and ``identities`` are None against a connector
    that predates them: not said, never "none".
    """

    appended: int = 0
    share: ShareCliInfo | None = None
    outcomes: tuple[InvitationOutcomeCliEntry, ...] | None = None
    identities: tuple[UserIdentityCliInfo, ...] | None = None


class SharedWithMeOwnerCliInfo(WireModel):
    """The owner's identity record on one row of `mngr imbue_cloud shares shared-with-me` (email only when verified)."""

    user_id: str
    email: str | None = None
    display_name: str | None = None
    profile_picture_url: str | None = None


class SharedWithMeTargetCliInfo(WireModel):
    """One target the recipient may open, on a row of `mngr imbue_cloud shares shared-with-me`."""

    app: str
    display_name: str | None = None
    link: str | None = None
    granted_via: str = "unknown"
    is_granted_as_app: bool = False


class SharedWithMeShareCliInfo(WireModel):
    """One row of `mngr imbue_cloud shares shared-with-me`: a share whose grants name the account.

    ``share_key`` is the share's durable key (its workspace id, else its host
    id); ``status`` is ``invited``, ``accepted``, or ``declined``, and
    ``granted_via`` the strongest kind of grant admitting the account
    (``user``, ``email``, or ``domain``); both arrive as the connector's
    lowercase strings, and a value the plugin does not recognize arrives as
    ``unknown``, since its wire enums coerce one before printing.
    """

    host_id: str
    workspace_id: str | None = None
    share_key: str
    workspace_domain: str
    workspace_name: str | None = None
    owner: SharedWithMeOwnerCliInfo
    status: str = "unknown"
    granted_via: str = "unknown"
    last_seen_at: str | None = None
    latest_grant_at: str = ""
    first_visited_at: str | None = None
    last_visited_at: str | None = None
    targets: tuple[SharedWithMeTargetCliInfo, ...] = ()


class SharedWithMeMatchCliInfo(WireModel):
    """One entry of the match set a listing and the records pull carry: compared whole to detect a changed listing."""

    share_key: str
    version: int
    response: str | None = None
    is_visited: bool = False


class SharedWithMeListingCliInfo(WireModel):
    """What `mngr imbue_cloud shares shared-with-me` prints: the match set the listing was built from, and the rows."""

    matches: tuple[SharedWithMeMatchCliInfo, ...] = ()
    shares: tuple[SharedWithMeShareCliInfo, ...] = ()


class BrowserSessionCodeCliInfo(WireModel):
    """What `mngr imbue_cloud auth browser-session-code` prints: the single-use code of the reverse device handoff."""

    code: str
    expires_in_seconds: int = 60


# How long a readiness poll may reuse a cached connector share lookup. The
# share's domain is immutable for its lifetime and the progress stamps riding
# along (cert expiry, tunnel login) change on the scale of the ACME/tunnel
# bring-up, so one connector read per window is plenty -- while the poll
# itself fires every ~2 seconds and each uncached read is a multi-second
# ``mngr imbue_cloud shares status`` subprocess.
_ACTIVE_SHARE_CACHE_TTL_SECONDS: Final[float] = 20.0


class ActiveShareCache(HostKeyedTtlCache[ShareCliInfo | None]):
    """Short-TTL cache of connector share lookups, keyed by host id.

    The readiness poll needs the share's (immutable) domain plus slow-moving
    progress stamps, and an uncached lookup costs a multi-second CLI
    subprocess. A cached None is a hit meaning "not actively shared".
    """

    ttl_seconds: float = Field(
        default=_ACTIVE_SHARE_CACHE_TTL_SECONDS,
        frozen=True,
        description="How long one lookup may be reused",
    )


class KnownShareDomains(MutableModel):
    """The domain of each workspace's active share as Imbue Cloud last said it, for as long as this app runs.

    A share's links are built from its domain, and only the connector can say
    what that is: the copy inside the workspace is the workspace's to rewrite,
    so it is never what a link shown to the user is built from. Remembering the
    connector's last answer lets the share panel draw a link before the
    connector has answered again. None is remembered for a workspace the
    connector said has no active share.
    """

    _domain_by_host_id: dict[str, str | None] = PrivateAttr(default_factory=dict)
    _lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)

    def remember(self, host_id: str, share: ShareCliInfo | None) -> None:
        domain = share.workspace_domain if share is not None and share.state == "active" else None
        with self._lock:
            self._domain_by_host_id[host_id] = domain

    def lookup(self, host_id: str) -> CachedLookup[str | None] | None:
        """What the connector last said of ``host_id``'s share, or None when it has not been asked in this run."""
        with self._lock:
            if host_id not in self._domain_by_host_id:
                return None
            return CachedLookup[str | None](value=self._domain_by_host_id[host_id])


class SyncRecordsPullResult(FrozenModel):
    """What `mngr imbue_cloud sync records pull` reports: the account's records and which of its workspaces are shared."""

    records: tuple[dict[str, Any], ...] = Field(description="The account's workspace records, as wire dicts")
    shared_agent_ids: tuple[str, ...] = Field(
        description="Agent ids of the account's actively shared workspaces (the connector's shares index)"
    )
    shared_with_me_matches: tuple[SharedWithMeMatchCliInfo, ...] | None = Field(
        default=None,
        description=(
            "The account's shared-with-me match set (specs/shared-with-me, section 4.4), which a changed listing "
            "moves; None against a connector or plugin too old to report it"
        ),
    )


class SealedRecordBlobCliInfo(WireModel):
    """One workspace record that holds an encrypted part, as `mngr imbue_cloud sync sealed-blobs` lists it."""

    workspace_id: str
    revision: int
    provider_kind: str
    encrypted_secrets: str


class SealedDocumentBlobCliInfo(WireModel):
    """One account document that holds an encrypted payload, as `mngr imbue_cloud sync sealed-blobs` lists it."""

    kind: str
    doc_id: str
    revision: int
    encrypted_payload: str


class SealedBlobsCliInfo(WireModel):
    """Every sealed blob the account holds: what a rekey request must list, each row at the revision read here."""

    records: tuple[SealedRecordBlobCliInfo, ...]
    documents: tuple[SealedDocumentBlobCliInfo, ...]


class R2BucketKeyMaterial(WireModel):
    """A bucket-scoped S3 credential, as emitted by `mngr imbue_cloud bucket ...`.

    Mirror of the plugin's ``R2KeyMaterial`` JSON shape; the secret is
    revealed once at creation and never persisted by the connector.
    """

    access_key_id: str
    secret_access_key: SecretStr
    s3_endpoint: AnyUrl
    bucket_name: str
    access: str


class R2BucketInfo(WireModel):
    """Metadata for an R2 bucket, as emitted by `mngr imbue_cloud bucket info`."""

    bucket_name: str
    s3_endpoint: AnyUrl


class R2BucketCreateResult(WireModel):
    """Result of `mngr imbue_cloud bucket create`: the bucket plus its default key."""

    bucket: R2BucketInfo
    key: R2BucketKeyMaterial


class BackupRepositoryCredentials(WireModel):
    """A backup-store repository and its token, as emitted by `mngr imbue_cloud backup-repo create|roll-token`.

    The token is revealed once per mint and never persisted by the connector.
    """

    workspace_id: str
    repository_url: str
    rest_username: str
    rest_password: SecretStr


class BackupRepositoryInfo(WireModel):
    """One backup-store repository of the account, as emitted by `mngr imbue_cloud backup-repo list`."""

    workspace_id: str
    repository_url: str
    used_bytes: int
    created_at: str


class BackupStorageUsage(WireModel):
    """The account's backup storage usage, as emitted by `mngr imbue_cloud backup-repo usage`."""

    used_bytes: int
    quota_bytes: int
    hard_limit_bytes: int
    mode: str


class ImbueCloudCli(MutableModel):
    """Run ``mngr imbue_cloud …`` subcommands via a :class:`MngrCaller`.

    All invocations are routed through the shared ``MngrCaller``, which runs each
    one in a pre-warmed, single-use ``mngr`` process so repeated calls don't
    re-pay the interpreter + plugin-import startup cost.
    """

    mngr_caller: MngrCaller = Field(
        default_factory=get_default_mngr_caller,
        description=(
            "Runs each `mngr imbue_cloud …` invocation in a pre-warmed process. Defaults to the "
            "process-wide shared caller (initialized at startup) so imbue_cloud calls reuse the same "
            "warm-process machinery as the rest of the app."
        ),
    )
    connector_url: AnyUrl = Field(
        frozen=True,
        description=(
            "Base URL of the `remote_service_connector` for this environment. Passed into every "
            "`mngr imbue_cloud …` subprocess via the MNGR__PROVIDERS__IMBUE_CLOUD__CONNECTOR_URL "
            "env var; the plugin has no baked-in default."
        ),
    )
    accounts_base_url: AnyUrl | None = Field(
        default=None,
        frozen=True,
        description=(
            "Base URL of the tier's browser accounts origin (client.toml `accounts_base_url`, "
            "e.g. https://accounts.imbue.com on production). Passed to the plugin via the "
            "MNGR__PROVIDERS__IMBUE_CLOUD__ACCOUNTS_URL env var so `auth login` opens the hosted "
            "login page on the origin where Google OAuth and session cookies actually work. None "
            "on tiers without a dedicated accounts domain (the connector host serves the pages)."
        ),
    )
    known_share_domains: KnownShareDomains = Field(
        default_factory=KnownShareDomains,
        frozen=True,
        description="Each workspace's share domain as the connector last answered it through this CLI",
    )

    def _run(
        self,
        args: Sequence[str],
        *,
        cg_name: str,
        timeout_seconds: float = _DEFAULT_TIMEOUT_SECONDS,
    ) -> MngrCallResult:
        argv = ["imbue_cloud", *args]
        # Layer the connector URL onto the warm process's inherited env so the
        # `mngr imbue_cloud` plugin reaches the right backend without a
        # baked-in default. The warm process already inherits HOME / PATH /
        # MNGR_HOST_DIR etc. from the Imbue Studio backend, so only this override is
        # needed.
        env_overrides = {_CONNECTOR_URL_SUBPROCESS_ENV: str(self.connector_url).rstrip("/")}
        if self.accounts_base_url is not None:
            env_overrides[_ACCOUNTS_URL_SUBPROCESS_ENV] = str(self.accounts_base_url).rstrip("/")
        # Run from $HOME like every other laptop-side mngr invocation, so this
        # does not resolve project config from Imbue Studio's cwd (the monorepo root in
        # a dev checkout). Otherwise `mngr imbue_cloud auth list` loads
        # `<repo>/.mngr/settings.toml`, which under the e2e test trips mngr's
        # pytest config guard and the account-discovery poll fails every cycle.
        #
        # Debug timing so a slow/timed-out imbue_cloud command tells us which
        # subcommand it was and how long it took before the timeout fired.
        # cg_name uniquely identifies the subcommand; the raw args are
        # deliberately not logged because some callsites (e.g. auth
        # signin/signup) pass secrets like --password.
        logger.debug("Running imbue_cloud command (cg={}, timeout={}s)", cg_name, timeout_seconds)
        start_time = time.monotonic()
        with get_profiler().span("imbue_cloud_cli.run", cg_name=cg_name) as span:
            result = self.mngr_caller.call(
                argv,
                timeout=float(timeout_seconds),
                env_overrides=env_overrides,
                cwd=Path.home(),
            )
            span.add_args(returncode=result.returncode, is_timed_out=result.is_timed_out)
        logger.debug(
            "Finished imbue_cloud command (cg={}) in {:.1f}s: returncode={} timed_out={}",
            cg_name,
            time.monotonic() - start_time,
            result.returncode,
            result.is_timed_out,
        )
        return result

    def _expect_success(
        self,
        result: MngrCallResult,
        command_repr: str,
        *,
        unavailable_signal: str | None = None,
        # True for a command whose answer is itself a secret: an answer that does not read is then quoted nowhere.
        is_stdout_secret: bool = False,
    ) -> Any:
        if result.returncode == 0:
            return _parse_stdout_json(result.stdout, command_repr, is_stdout_secret=is_stdout_secret)
        exit_code = result.returncode if result.returncode is not None else 1
        if unavailable_signal and unavailable_signal in result.stderr:
            exc = ImbueCloudUnavailableError(f"{command_repr}: connector returned 503 (no matching pool host)")
            exc.exit_code = exit_code
            exc.stdout = result.stdout
            exc.stderr = result.stderr
            raise exc
        if _CLIENT_TOO_OLD_ERROR_CLASS_SIGNAL in result.stderr:
            too_old_message = _parse_stderr_error_message(result.stderr)
            too_old_exc = ImbueCloudClientTooOldCliError(
                too_old_message if too_old_message else CLIENT_TOO_OLD_FALLBACK_MESSAGE
            )
            too_old_exc.exit_code = exit_code
            too_old_exc.stdout = result.stdout
            too_old_exc.stderr = result.stderr
            raise too_old_exc
        if QUOTA_EXCEEDED_ERROR_CLASS in result.stderr:
            quota_message = _parse_stderr_error_message(result.stderr)
            quota_exc = ImbueCloudQuotaExceededCliError(
                f"{command_repr}: {quota_message}" if quota_message else f"{command_repr}: quota exceeded"
            )
            quota_body = _parse_stderr_error_body(result.stderr) or {}
            quota_exc.limit = _number_or_none(quota_body.get("limit"))
            quota_exc.current = _number_or_none(quota_body.get("current"))
            quota_exc.exit_code = exit_code
            quota_exc.stdout = result.stdout
            quota_exc.stderr = result.stderr
            raise quota_exc
        if _LEASE_ACTIVE_CODE_SIGNAL in result.stderr:
            lease_active_exc = ImbueCloudLeaseActiveCliError(
                f"{command_repr}: the workspace still holds its cloud lease; destroy it instead"
            )
            lease_active_exc.exit_code = exit_code
            lease_active_exc.stdout = result.stdout
            lease_active_exc.stderr = result.stderr
            raise lease_active_exc
        if EMAIL_NOT_VERIFIED_ERROR_CLASS in result.stderr:
            verification_body = _parse_stderr_error_body(result.stderr) or {}
            verification_message = _parse_stderr_error_message(result.stderr)
            verification_exc = ImbueCloudEmailNotVerifiedCliError(
                f"{command_repr}: {verification_message}"
                if verification_message
                else f"{command_repr}: this action requires a verified email"
            )
            raw_email = verification_body.get("email")
            verification_exc.email = raw_email if isinstance(raw_email, str) and raw_email else None
            verification_exc.exit_code = exit_code
            verification_exc.stdout = result.stdout
            verification_exc.stderr = result.stderr
            raise verification_exc
        error_body = _parse_stderr_error_body(result.stderr)
        if error_body is not None and error_body.get("error_class") == IMBUE_CLOUD_SESSION_EXPIRED_ERROR_CLASS:
            raw_account = error_body.get("account")
            expired_exc = ImbueCloudSessionExpiredCliError(f"{command_repr}: {error_body['error']}")
            expired_exc.account = raw_account if isinstance(raw_account, str) and raw_account else None
            expired_exc.exit_code = exit_code
            expired_exc.stdout = result.stdout
            expired_exc.stderr = result.stderr
            raise expired_exc
        auth_failure_body = _parse_auth_failure_body(result.stderr)
        if auth_failure_body is not None:
            auth_message = str(auth_failure_body["error"])
            raw_status = auth_failure_body.get("status")
            auth_exc = ImbueCloudAuthFailedCliError(f"{command_repr}: {auth_message}")
            # A body without a ``status`` is the plugin's own malformed-response
            # guard rather than a connector verdict, so it stays a plain ERROR.
            auth_exc.auth_status = raw_status if isinstance(raw_status, str) and raw_status else "ERROR"
            auth_exc.auth_message = auth_message
            auth_exc.exit_code = exit_code
            auth_exc.stdout = result.stdout
            auth_exc.stderr = result.stderr
            raise auth_exc
        # Log the full subprocess output server-side -- it may be a multi-line
        # Python traceback (e.g. an httpx2 transport error inside the connector
        # subprocess) -- but keep the exception *message* clean and
        # traceback-free, so routes that surface ``str(exc)`` to an API caller
        # never leak it. The full detail stays on ``.stderr`` for any caller that
        # wants it programmatically.
        logger.warning(
            "{} failed (exit {}); full subprocess output:\n{}",
            command_repr,
            exit_code,
            result.stderr or result.stdout or "(no output)",
        )
        # The plugin reports failures as a JSON body with an ``error`` string --
        # a written sentence ("Session missing in db or has expired"), not a
        # traceback. That is the one thing the user can act on, so carry it.
        # Only when there is no such body (a crash, a non-JSON death) does the
        # message fall back to pointing at the logs, which is all we have.
        error_message = _parse_stderr_error_message(result.stderr)
        plain_exc = ImbueCloudCliError(
            f"{command_repr} failed: {error_message}"
            if error_message
            else f"{command_repr} failed (exit {exit_code}); see the desktop client logs for details"
        )
        plain_exc.exit_code = exit_code
        plain_exc.stdout = result.stdout
        plain_exc.stderr = result.stderr
        raise plain_exc

    # Auth

    def auth_login(
        self,
        success_redirect_url: str | None = None,
        url_file: Path | None = None,
    ) -> ImbueCloudAuthSession:
        """Run the browser login flow (``mngr imbue_cloud auth login``).

        The plugin opens the hosted accounts page in the system browser,
        listens on a localhost loopback for the one-time code, and exchanges
        it (PKCE) for this machine's session. ``url_file`` is where the plugin
        writes the sign-in URL once its listener is live -- the desktop
        client's copy-the-link fallback reads it. Blocks until the flow
        finishes or the listen window passes. A sign-in that ends without
        signing in raises ``ImbueCloudWebLoginIncompleteCliError``, and one the
        plugin would not save because the account's email is unverified raises
        ``ImbueCloudEmailNotVerifiedCliError``.
        """
        args: list[str] = ["auth", "login", "--listen-timeout", str(WEB_LOGIN_LISTEN_SECONDS)]
        if success_redirect_url is not None:
            args.extend(["--success-redirect-url", success_redirect_url])
        if url_file is not None:
            args.extend(["--url-file", str(url_file)])
        result = self._run(
            args, cg_name="imbue-cloud-auth-login", timeout_seconds=WEB_LOGIN_SUBPROCESS_TIMEOUT_SECONDS
        )
        incomplete_reason = classify_incomplete_web_login(result)
        if incomplete_reason is not None:
            error_message = _parse_stderr_error_message(result.stderr) or result.stderr.strip()
            incomplete_exc = ImbueCloudWebLoginIncompleteCliError(f"auth login: {error_message}")
            incomplete_exc.reason = incomplete_reason
            incomplete_exc.exit_code = result.returncode if result.returncode is not None else 1
            incomplete_exc.stdout = result.stdout
            incomplete_exc.stderr = result.stderr
            raise incomplete_exc
        body = self._expect_success(result, "auth login")
        return ImbueCloudAuthSession.model_validate(body)

    def auth_signout(self, account: str) -> None:
        result = self._run(
            ["auth", "signout", "--account", account],
            cg_name="imbue-cloud-auth-signout",
        )
        # Even if the session was already gone, the CLI exits 0 with
        # {"removed": False, "reason": "no session"} -- treat as success.
        self._expect_success(result, "auth signout")

    def auth_status(self, account: str) -> dict[str, Any]:
        result = self._run(
            ["auth", "status", "--account", account],
            cg_name="imbue-cloud-auth-status",
        )
        return self._expect_success(result, "auth status")

    def auth_list(self) -> list[ImbueCloudAuthAccount]:
        """Return the canonical list of signed-in accounts.

        Wraps ``mngr imbue_cloud auth list`` and parses its JSON array
        output into typed records. The plugin owns the SuperTokens
        session store on disk; Imbue Studio calls this whenever it needs
        identity (UI rendering, bootstrap reconciliation, sharing
        editor) instead of mirroring email/display_name into its own
        files.
        """
        result = self._run(
            ["auth", "list"],
            cg_name="imbue-cloud-auth-list",
        )
        body = self._expect_success(result, "auth list")
        if not isinstance(body, list):
            return []
        return [ImbueCloudAuthAccount.model_validate(entry) for entry in body if isinstance(entry, dict)]

    def auth_refresh(self, account: str) -> dict[str, Any]:
        result = self._run(
            ["auth", "refresh", "--account", account],
            cg_name="imbue-cloud-auth-refresh",
        )
        return self._expect_success(result, "auth refresh")

    def auth_refresh_identity(self, account: str) -> IdentityRefreshCliInfo:
        """Bring the account's saved display name and profile picture in line with the connector's record."""
        result = self._run(
            ["auth", "refresh-identity", "--account", account],
            cg_name="imbue-cloud-auth-refresh-identity",
        )
        parsed = self._expect_success(result, "auth refresh-identity")
        try:
            return IdentityRefreshCliInfo.model_validate(parsed)
        except ValidationError as e:
            raise ImbueCloudCliError(
                f"Malformed auth refresh-identity output: {describe_problems_without_values(e)}"
            ) from e

    def auth_refresh_outcome(self, account: str) -> AuthRefreshOutcome:
        """Force a refresh and classify the result: alive, provably dead, or unknown (transient failure).

        Only the plugin's session-expired error counts as proof that the
        session is dead; every other failure leaves the account active.
        """
        try:
            self.auth_refresh(account)
        except ImbueCloudSessionExpiredCliError as exc:
            logger.info("The session of {} is dead: {}", account, exc)
            return AuthRefreshOutcome.SESSION_DEAD
        except ImbueCloudCliError as exc:
            logger.warning("Could not refresh the session of {} (treating it as transient): {}", account, exc)
            return AuthRefreshOutcome.TRANSIENT_FAILURE
        return AuthRefreshOutcome.REFRESHED

    # Hosts (list / release)

    def list_hosts(self, account: str) -> list[LeasedHost]:
        result = self._run(
            ["hosts", "list", "--account", account],
            cg_name="imbue-cloud-hosts-list",
        )
        body = self._expect_success(result, "hosts list")
        if isinstance(body, dict):
            # If the CLI ever emits a wrapped shape, recover the list.
            entries = body.get("hosts", [])
        else:
            entries = body
        if not isinstance(entries, list):
            return []
        return [LeasedHost.model_validate(entry) for entry in entries if isinstance(entry, dict)]

    def show_machine(self, account: str, machine_ref: str) -> MachineSizeCliInfo | None:
        """The machine's sizes for one leased host (by mngr host id, row id, or name), or None when unknown.

        None covers both "no such machine" and any CLI failure: the settings
        surface then says the machine's size could not be read.
        """
        result = self._run(
            ["machines", "show", machine_ref, "--account", account],
            cg_name="imbue-cloud-machines-show",
        )
        if result.returncode != 0:
            logger.debug(
                "imbue_cloud machines show failed for {} (exit {}): {}",
                machine_ref,
                result.returncode,
                _short(result.stderr or result.stdout),
            )
            return None
        body = _parse_stdout_json(result.stdout, "machines show")
        if not isinstance(body, dict):
            return None
        return MachineSizeCliInfo.model_validate(body)

    def resize_machine(
        self,
        account: str,
        machine_ref: str,
        target_memory_units: int | None,
        target_disk_gb: int | None,
    ) -> MachineSizeCliInfo:
        """Record a resize for one leased machine (``mngr imbue_cloud machines resize``), applied at its next restart.

        Returns the connector's recorded sizes. A quota refusal raises
        :class:`ImbueCloudQuotaExceededCliError`; any other refusal (a size
        outside the allowed set, a disk shrink, a machine mid-start) raises
        :class:`ImbueCloudCliError` carrying the connector's own words, which
        the plugin prints as they are.
        """
        args = ["machines", "resize", machine_ref]
        if target_memory_units is not None:
            args.extend(["--units", str(target_memory_units)])
        if target_disk_gb is not None:
            args.extend(["--disk-gb", str(target_disk_gb)])
        args.extend(["--account", account])
        result = self._run(args, cg_name="imbue-cloud-machines-resize")
        body = self._expect_success(result, MACHINES_RESIZE_COMMAND_REPR)
        return MachineSizeCliInfo.model_validate(body)

    def list_machines(self, account: str) -> list[MachineSizeCliInfo]:
        """Every machine of one account with its lifecycle status, sizes and stop kind.

        The stop-kind tracker's one round trip per account: the machines list
        is the connector's full lifecycle listing, so it names stopped machines
        discovery only knows by their state. A CLI failure raises
        :class:`ImbueCloudCliError` rather than reading as an empty account, so
        the tracker can keep what it last read instead of forgetting a hold.
        """
        result = self._run(["machines", "show", "--account", account], cg_name="imbue-cloud-machines-list")
        body = self._expect_success(result, "machines show")
        # Not an empty account: a listing of unknown shape, or one with an
        # entry that is not a machine, must not read as "no machine is held"
        # and clear the tracker's kinds.
        try:
            return _MACHINES_LISTING_ADAPTER.validate_python(body)
        except ValidationError as exc:
            raise _machines_listing_shape_error(result.stdout, exc) from exc

    def release_host(self, account: str, host_db_id: str) -> bool:
        result = self._run(
            ["hosts", "release", host_db_id, "--account", account],
            cg_name="imbue-cloud-hosts-release",
        )
        if result.returncode == 0:
            return True
        logger.warning(
            "imbue_cloud hosts release failed for {} (exit {}): {}",
            host_db_id,
            result.returncode,
            _short(result.stderr or result.stdout),
        )
        return False

    # LiteLLM keys

    def list_litellm_keys(self, account: str) -> list[dict[str, Any]]:
        result = self._run(
            ["keys", "litellm", "list", "--account", account],
            cg_name="imbue-cloud-keys-list",
            timeout_seconds=_KEY_OP_TIMEOUT_SECONDS,
        )
        body = self._expect_success(result, "keys litellm list")
        if isinstance(body, list):
            return body
        return []

    def delete_litellm_key(self, account: str, key_id: str) -> None:
        result = self._run(
            ["keys", "litellm", "delete", key_id, "--account", account],
            cg_name="imbue-cloud-keys-delete",
            timeout_seconds=_KEY_OP_TIMEOUT_SECONDS,
        )
        self._expect_success(result, "keys litellm delete")

    def update_litellm_key_budget(
        self,
        account: str,
        key_id: str,
        max_budget: float | None,
        budget_duration: str | None = None,
    ) -> None:
        args: list[str] = ["keys", "litellm", "budget", key_id, "--account", account]
        if max_budget is not None:
            args.extend(["--max-budget", str(max_budget)])
        if budget_duration is not None:
            args.extend(["--budget-duration", budget_duration])
        result = self._run(args, cg_name="imbue-cloud-keys-budget", timeout_seconds=_KEY_OP_TIMEOUT_SECONDS)
        self._expect_success(result, "keys litellm budget")

    def get_litellm_key_info(self, account: str, key_id: str) -> dict[str, Any]:
        result = self._run(
            ["keys", "litellm", "show", key_id, "--account", account],
            cg_name="imbue-cloud-keys-show",
            timeout_seconds=_KEY_OP_TIMEOUT_SECONDS,
        )
        return self._expect_success(result, "keys litellm show")

    # Shares (self-hosted relays)

    def create_share(
        self,
        *,
        account: str,
        host_id: str,
        entry_label: str | None = None,
        preferred_region: str | None = None,
        workspace_id: str | None = None,
    ) -> ShareCliInfo:
        """Enable sharing for a workspace host; the returned relay token is only ever returned here.

        ``entry_label`` is the workspace's shell-service origin label, recorded
        server-side so the hosted web chrome knows the routable origin to enter
        the workspace at; None keeps any previously recorded label.
        ``preferred_region`` steers a first-time share of a local workspace to
        a specific relay region; the connector ignores it for pool hosts and
        keeps an existing share's region.
        """
        args = ["shares", "create", host_id, "--account", account]
        if workspace_id:
            args.extend(["--workspace-id", workspace_id])
        if entry_label:
            args.extend(["--entry-label", entry_label])
        if preferred_region:
            args.extend(["--preferred-region", preferred_region])
        result = self._run(
            args,
            cg_name="imbue-cloud-shares-create",
        )
        body = self._expect_success(result, "shares create")
        if not isinstance(body, dict) or not body.get("workspace_domain"):
            # Describe only the body's shape, never its contents: a well-formed
            # body carries the relay token, which must not leak into an error
            # message that reaches logs and the sharing UI.
            shape = _describe_body_shape(body)
            raise ImbueCloudCliError(f"Malformed shares create output: expected a share object, got {shape}")
        share = ShareCliInfo.model_validate({"state": "active", **body})
        self.known_share_domains.remember(host_id, share)
        return share

    def delete_share(self, *, account: str, host_id: str) -> None:
        result = self._run(
            ["shares", "delete", host_id, "--account", account],
            cg_name="imbue-cloud-shares-delete",
        )
        self._expect_success(result, "shares delete")
        self.known_share_domains.remember(host_id, None)

    def get_share_status(self, *, account: str, host_id: str) -> ShareCliInfo | None:
        """The share's status document, or None when this workspace has never been shared."""
        result = self._run(
            ["shares", "status", host_id, "--account", account],
            cg_name="imbue-cloud-shares-status",
        )
        body = self._expect_success(result, "shares status")
        share = (
            None
            if not isinstance(body, dict) or body.get("state") in (None, "", "none")
            else ShareCliInfo.model_validate(body)
        )
        self.known_share_domains.remember(host_id, share)
        return share

    def _share_refusal_from(self, result: MngrCallResult, command_repr: str) -> ImbueCloudShareRefusedCliError | None:
        """The typed refusal a failed push or invitation carries, or None when the failure is something else."""
        if result.returncode == 0:
            return None
        body = _parse_stderr_error_body(result.stderr)
        code = body.get("code") if body is not None else None
        if not isinstance(code, str) or code not in _SHARE_REFUSAL_CODES:
            return None
        refused = ImbueCloudShareRefusedCliError(f"{command_repr}: {body['error'] if body else code}")
        refused.code = code
        raw_refusals = body.get("refusals") if body is not None else None
        if isinstance(raw_refusals, list):
            refused.refusals = tuple(entry for entry in raw_refusals if isinstance(entry, dict))
        refused.exit_code = result.returncode if result.returncode is not None else 1
        refused.stdout = result.stdout
        refused.stderr = result.stderr
        return refused

    def push_share_grants(
        self, *, account: str, host_id: str, document: Mapping[str, Any]
    ) -> ShareGrantsPushCliResult:
        """Record the workspace's grants document in the connector's centralized grants table.

        The connector mirrors the granted accounts into the share's index and
        the owner's contacts itself, and answers the share's status, the
        invitation outcomes, and the grantees' identities, so a save or a load
        of the share panel costs this one connector call. Raises
        :class:`ImbueCloudShareRefusedCliError` (code ``not_published``) while
        the workspace is unpublished. The document travels via a temp file like
        a sync record, since it can be long.
        """
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as handle:
            os.fchmod(handle.fileno(), 0o600)
            _json.dump(dict(document), handle)
            document_path = handle.name
        try:
            result = self._run(
                ["shares", "push-grants", host_id, "--account", account, "--document-file", document_path],
                cg_name="imbue-cloud-shares-push-grants",
            )
        finally:
            Path(document_path).unlink(missing_ok=True)
        refused = self._share_refusal_from(result, "shares push-grants")
        if refused is not None:
            raise refused
        body = self._expect_success(result, "shares push-grants")
        if not isinstance(body, dict):
            raise ImbueCloudCliError("Malformed shares push-grants output: expected an object")
        pushed = ShareGrantsPushCliResult.model_validate(body)
        # An older connector answers no share with the push: nothing new is known then.
        if pushed.share is not None:
            self.known_share_domains.remember(host_id, pushed.share)
        return pushed

    def invite_grantee(
        self,
        *,
        account: str,
        host_id: str,
        user_id: str | None,
        email: str | None,
        app: str | None,
        link: str | None,
        workspace_name: str | None,
        app_display_name: str | None,
    ) -> InvitationCliResult:
        """Invite one grant's grantee; raises :class:`ImbueCloudShareRefusedCliError` on the connector's 409 codes."""
        args = ["shares", "invite", host_id, "--account", account]
        for option, value in (
            ("--user-id", user_id),
            ("--email", email),
            ("--app", app),
            ("--link", link),
            ("--workspace-name", workspace_name),
            ("--app-display-name", app_display_name),
        ):
            if value:
                args.extend([option, value])
        result = self._run(args, cg_name="imbue-cloud-shares-invite")
        refused = self._share_refusal_from(result, "shares invite")
        if refused is not None:
            raise refused
        parsed = self._expect_success(result, "shares invite")
        if not isinstance(parsed, dict) or not isinstance(parsed.get("outcome"), str):
            raise ImbueCloudCliError("Malformed shares invite output: expected an outcome")
        return InvitationCliResult.model_validate(parsed)

    def send_mobile_access_link(
        self, *, account: str, host_id: str, link: str | None, workspace_name: str | None, app_name: str | None
    ) -> MobileAccessLinkCliResult:
        """Have the connector email the account its own workspace's link, or the link of the one app ``app_name`` names; raises on the connector's 409 codes."""
        args = ["shares", "mobile-access-link", host_id, "--account", account]
        for option, value in (("--link", link), ("--workspace-name", workspace_name), ("--app-name", app_name)):
            if value:
                args.extend([option, value])
        result = self._run(args, cg_name="imbue-cloud-shares-mobile-access-link")
        refused = self._share_refusal_from(result, "shares mobile-access-link")
        if refused is not None:
            raise refused
        parsed = self._expect_success(result, "shares mobile-access-link")
        if not isinstance(parsed, dict) or not isinstance(parsed.get("outcome"), str):
            raise ImbueCloudCliError("Malformed shares mobile-access-link output: expected an outcome")
        return MobileAccessLinkCliResult.model_validate(parsed)

    def list_invitation_outcomes(self, *, account: str, host_id: str) -> list[InvitationOutcomeCliEntry]:
        """What the granter may learn about each open user or email grant of the share."""
        result = self._run(
            ["shares", "invitation-outcomes", host_id, "--account", account],
            cg_name="imbue-cloud-shares-invitation-outcomes",
        )
        refused = self._share_refusal_from(result, "shares invitation-outcomes")
        if refused is not None:
            raise refused
        parsed = self._expect_success(result, "shares invitation-outcomes")
        if not isinstance(parsed, list):
            raise ImbueCloudCliError("Malformed shares invitation-outcomes output: expected a list")
        return [InvitationOutcomeCliEntry.model_validate(entry) for entry in parsed if isinstance(entry, dict)]

    # The recipient's side of sharing (specs/shared-with-me/spec.md)

    def list_shared_with_me(self, *, account: str) -> SharedWithMeListingCliInfo:
        """Every active share whose grants name the account, with what it may open and where each stands.

        Raises :class:`ImbueCloudShareRefusedCliError` with code
        ``shared_with_me_unavailable`` against a connector that predates the listing.
        """
        result = self._run(["shares", "shared-with-me", "--account", account], cg_name="imbue-cloud-shared-with-me")
        refused = self._share_refusal_from(result, "shares shared-with-me")
        if refused is not None:
            raise refused
        return SharedWithMeListingCliInfo.model_validate(self._expect_success(result, "shares shared-with-me"))

    def mint_browser_session_code(self, *, account: str) -> BrowserSessionCodeCliInfo:
        """Mint the single-use code the embedded browser redeems for a session on the accounts origin."""
        result = self._run(
            ["auth", "browser-session-code", "--account", account],
            cg_name="imbue-cloud-auth-browser-session-code",
        )
        return BrowserSessionCodeCliInfo.model_validate(self._expect_success(result, "auth browser-session-code"))

    def list_share_relays(self, *, account: str) -> dict[str, tuple[str, ...]]:
        """The relay fleet as ``{region: tunnel-control endpoints}`` (for latency-based region picking)."""
        result = self._run(
            ["shares", "relays", "--account", account],
            cg_name="imbue-cloud-shares-relays",
        )
        body = self._expect_success(result, "shares relays")
        relays = body.get("relays") if isinstance(body, dict) else None
        if not isinstance(relays, dict):
            raise ImbueCloudCliError("Malformed shares relays output: expected a relays map")
        if not all(isinstance(endpoints, list) for endpoints in relays.values()):
            raise ImbueCloudCliError("Malformed shares relays output: expected an endpoint list per region")
        return {str(region): tuple(str(endpoint) for endpoint in endpoints) for region, endpoints in relays.items()}

    # Legacy R2 buckets (one per workspace before the backup store; reaped, frozen,
    # and checked through these until the migration's legacy reap has run).
    # CLEANUP: remove with the bucket group once that reap has run on production.

    def create_bucket(
        self,
        *,
        account: str,
        name: str,
        access: str = "readwrite",
    ) -> R2BucketCreateResult:
        """Create an R2 bucket and mint its default key.

        ``name`` is the short, user-facing bucket name; the connector
        prepends the account's user-id prefix to form the full R2 name
        returned in the result. Raises ``ImbueCloudCliError`` (whose
        ``stderr`` carries the plugin's structured error) on failure --
        the caller distinguishes "already exists" from other failures to
        drive idempotent reuse.
        """
        result = self._run(
            ["bucket", "create", name, "--access", access, "--account", account],
            cg_name="imbue-cloud-bucket-create",
            timeout_seconds=_KEY_OP_TIMEOUT_SECONDS,
        )
        body = self._expect_success(result, "bucket create")
        return R2BucketCreateResult.model_validate(body)

    def get_bucket_info(self, account: str, name: str) -> R2BucketInfo:
        """Return metadata for the bucket ``name`` (short name) under ``account``."""
        result = self._run(
            ["bucket", "info", name, "--account", account],
            cg_name="imbue-cloud-bucket-info",
            timeout_seconds=_KEY_OP_TIMEOUT_SECONDS,
        )
        body = self._expect_success(result, "bucket info")
        return R2BucketInfo.model_validate(body)

    def destroy_bucket_force(self, account: str, name: str) -> None:
        """Empty and destroy the bucket ``name`` (short name) under ``account``.

        The plugin CLI empties the bucket client-side (batched S3 deletes)
        and then destroys it. The connector refuses to destroy a
        workspace-backup bucket whose workspace record is still ACTIVE, so a
        live workspace's backups can never be deleted through this.
        """
        result = self._run(
            ["bucket", "destroy", name, "--force", "-y", "--account", account],
            cg_name="imbue-cloud-bucket-destroy",
            timeout_seconds=_BUCKET_DESTROY_TIMEOUT_SECONDS,
        )
        self._expect_success(result, "bucket destroy")

    def roll_bucket_key(
        self,
        *,
        account: str,
        name: str,
    ) -> R2BucketKeyMaterial:
        """Roll the bucket's single key (same Access Key ID, fresh secret) and return it.

        Each bucket has exactly one key and the secret is shown only once, so
        this is how re-provisioning gets working credentials for an existing
        bucket.
        """
        result = self._run(
            ["bucket", "roll-key", name, "--account", account],
            cg_name="imbue-cloud-bucket-roll-key",
            timeout_seconds=_KEY_OP_TIMEOUT_SECONDS,
        )
        body = self._expect_success(result, "bucket roll-key")
        return R2BucketKeyMaterial.model_validate(body)

    def freeze_bucket(self, account: str, name: str) -> None:
        """Rewrite a legacy backup bucket's S3 key read-only (the migration's post-switch step).

        CLEANUP: remove with the legacy bucket surface once the backup-store
        migration's legacy reap has run on production.
        """
        result = self._run(
            ["bucket", "freeze", name, "--account", account],
            cg_name="imbue-cloud-bucket-freeze",
            timeout_seconds=_KEY_OP_TIMEOUT_SECONDS,
        )
        self._expect_success(result, "bucket freeze")

    # Backup-store repositories (one per workspace; restic REST over the per-env Worker)

    def create_backup_repository(self, *, account: str, workspace_id: str) -> BackupRepositoryCredentials:
        """Create the workspace's backup-store repository (or re-mint its token) and return the credentials.

        Idempotent on the server: a repository that already exists gets a fresh
        token and the old one is revoked. Raises ``ImbueCloudQuotaExceededCliError``
        on the connector's structured quota refusal and ``ImbueCloudCliError``
        on every other failure.
        """
        result = self._run(
            ["backup-repo", "create", workspace_id, "--account", account],
            cg_name="imbue-cloud-backup-repo-create",
            timeout_seconds=_KEY_OP_TIMEOUT_SECONDS,
        )
        body = self._expect_success(result, "backup-repo create")
        try:
            return BackupRepositoryCredentials.model_validate(body)
        except ValidationError as e:
            # The answer holds the repository's token, and the validation error quotes what it was given, so
            # neither its text nor the error itself is carried on.
            raise ImbueCloudCliError(
                f"backup-repo create answered no credentials this app can read: {describe_problems_without_values(e)}"
            ) from None

    def list_backup_repositories(self, account: str) -> list[BackupRepositoryInfo]:
        """List the account's backup-store repositories with their usage."""
        result = self._run(
            ["backup-repo", "list", "--account", account],
            cg_name="imbue-cloud-backup-repo-list",
            timeout_seconds=_KEY_OP_TIMEOUT_SECONDS,
        )
        body = self._expect_success(result, "backup-repo list")
        if not isinstance(body, list):
            raise ImbueCloudCliError("Malformed backup-repo list output: expected a list")
        return [BackupRepositoryInfo.model_validate(entry) for entry in body]

    def destroy_backup_repository(self, account: str, workspace_id: str) -> None:
        """Delete the workspace's repository and every object in it.

        The plugin CLI loops on the connector's bounded deletion until the
        server reports nothing remaining; a repository that no longer exists
        is reported as deleted. The connector refuses to delete the repository
        of a workspace whose record is still ACTIVE.
        """
        result = self._run(
            ["backup-repo", "destroy", workspace_id, "-y", "--account", account],
            cg_name="imbue-cloud-backup-repo-destroy",
            timeout_seconds=_BUCKET_DESTROY_TIMEOUT_SECONDS,
        )
        self._expect_success(result, "backup-repo destroy")

    def get_backup_usage(self, account: str) -> BackupStorageUsage:
        """The account's backup storage usage, soft quota, hard limit, and enforcement mode."""
        result = self._run(
            ["backup-repo", "usage", "--account", account],
            cg_name="imbue-cloud-backup-repo-usage",
            timeout_seconds=_KEY_OP_TIMEOUT_SECONDS,
        )
        body = self._expect_success(result, "backup-repo usage")
        return BackupStorageUsage.model_validate(body)

    # Users + contacts (identity records)

    def _identity_or_none_on_miss(self, result: MngrCallResult, command_repr: str) -> UserIdentityCliInfo | None:
        """Parse an identity record, mapping the plugin's ``user_not_found`` refusal to None."""
        if result.returncode != 0:
            body = _parse_stderr_error_body(result.stderr)
            if body is not None and body.get("code") == _USER_NOT_FOUND_CODE_SIGNAL:
                return None
        parsed = self._expect_success(result, command_repr)
        if not isinstance(parsed, dict) or not parsed.get("user_id"):
            raise ImbueCloudCliError(f"Malformed {command_repr} output: expected an identity record")
        return UserIdentityCliInfo.model_validate(parsed)

    def show_user(self, *, account: str, user_id: str) -> UserIdentityCliInfo | None:
        """The identity record of ``user_id``, or None when the connector knows no such user."""
        result = self._run(
            ["users", "show", user_id, "--account", account],
            cg_name="imbue-cloud-users-show",
        )
        return self._identity_or_none_on_miss(result, "users show")

    # Workspace sync (records + key bundle)

    def _run_with_json_input_file(
        self,
        args: Sequence[str],
        *,
        cg_name: str,
        payload: Mapping[str, Any],
        timeout_seconds: float = _DEFAULT_TIMEOUT_SECONDS,
    ) -> MngrCallResult:
        """Run a plugin command that takes its JSON body via ``--input-file``.

        The JSON travels via a 0600 temp file so secret payloads never ride a
        command line or a log; the file is removed once the command returns.
        """
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as handle:
            os.fchmod(handle.fileno(), 0o600)
            _json.dump(dict(payload), handle)
            input_path = handle.name
        try:
            return self._run([*args, "--input-file", input_path], cg_name=cg_name, timeout_seconds=timeout_seconds)
        finally:
            Path(input_path).unlink(missing_ok=True)

    def sync_records_pull(self, account: str) -> SyncRecordsPullResult:
        """The account's records plus its shared agent ids (absent against a CLI too old to report them)."""
        result = self._run(["sync", "records", "pull", "--account", account], cg_name="imbue-cloud-sync-records-pull")
        body = self._expect_success(result, "sync records pull")
        if not isinstance(body, dict):
            raise ImbueCloudCliError(
                f"Malformed sync records pull output: expected an object, got {_describe_body_shape(body)}"
            )
        raw_records = body.get("records", [])
        raw_shared_agent_ids = body.get("shared_agent_ids", [])
        if not isinstance(raw_records, list) or not isinstance(raw_shared_agent_ids, list):
            raise ImbueCloudCliError("Malformed sync records pull output: records and shared_agent_ids must be lists")
        raw_matches = body.get("shared_with_me_matches")
        return SyncRecordsPullResult(
            records=tuple(entry for entry in raw_records if isinstance(entry, dict)),
            shared_agent_ids=tuple(agent_id for agent_id in raw_shared_agent_ids if isinstance(agent_id, str)),
            shared_with_me_matches=(
                tuple(
                    SharedWithMeMatchCliInfo.model_validate(entry) for entry in raw_matches if isinstance(entry, dict)
                )
                if isinstance(raw_matches, list)
                else None
            ),
        )

    def sync_record_push(self, account: str, record: Mapping[str, Any]) -> dict[str, Any]:
        """Push one record; returns the stored row.

        A ``sealing_key_check`` member names the key the encrypted part was
        sealed under. Raises ``ImbueCloudSyncConflictCliError`` on a 409 over
        the revision, ``ImbueCloudRecordFormatTooNewCliError`` for a row a
        newer client wrote, ``ImbueCloudKeyNotCurrentCliError`` for a part
        sealed under a key that is not the account's, and
        ``ImbueCloudMasterPasswordRequiredCliError`` for a part only a master
        password may protect, pushed for an account that has none.
        """
        result = self._run_with_json_input_file(
            ["sync", "records", "push", "--account", account], cg_name="imbue-cloud-sync-record-push", payload=record
        )
        _raise_if_sync_push_refused(result, "sync records push")
        body = self._expect_success(result, "sync records push")
        return body if isinstance(body, dict) else {}

    def sync_record_delete(self, account: str, record_id: str) -> None:
        """Delete one record by workspace id (``agent-<hex>``, preferred) or host id.

        Raises ``ImbueCloudLeaseActiveCliError`` when the connector refuses
        because the workspace still holds its pool lease.
        """
        result = self._run(
            ["sync", "records", "delete", record_id, "--account", account],
            cg_name="imbue-cloud-sync-record-delete",
        )
        self._expect_success(result, "sync records delete")

    def sync_record_retire(self, account: str, workspace_id: str) -> bool:
        """Retire one record by workspace id; returns whether it was kept as a destroyed tombstone.

        Raises ``ImbueCloudLeaseActiveCliError`` when the connector refuses
        because the workspace still holds its pool lease.
        """
        result = self._run(
            ["sync", "records", "retire", workspace_id, "--account", account],
            cg_name="imbue-cloud-sync-record-retire",
        )
        body = self._expect_success(result, "sync records retire")
        return isinstance(body, dict) and body.get("status") == "retired"

    def sync_default_key(self, account: str) -> bytes:
        """The account's default key: its data key while it has no master password.

        Raises ``ImbueCloudDefaultKeyUnavailableCliError`` when the connector cannot derive it.
        """
        result = self._run(["sync", "default-key", "--account", account], cg_name="imbue-cloud-sync-default-key")
        _raise_if_data_key_refused(result, "sync default-key")
        # The answer is the key itself, so nothing of it is carried into an error.
        body = self._expect_success(result, "sync default-key", is_stdout_secret=True)
        encoded = body.get("default_key") if isinstance(body, dict) else None
        if not isinstance(encoded, str):
            raise ImbueCloudCliError("Malformed sync default-key output: expected a default_key")
        try:
            default_key = b64decode(encoded, validate=True)
        except ValueError:
            raise ImbueCloudCliError("Malformed sync default-key output: the default_key is not base64") from None
        if len(default_key) != KEY_LENGTH_BYTES:
            raise ImbueCloudCliError(
                f"Malformed sync default-key output: a default_key of {len(default_key)} bytes, "
                f"expected {KEY_LENGTH_BYTES}"
            )
        return default_key

    def sync_sealed_blobs(self, account: str) -> SealedBlobsCliInfo:
        """Every record and every document of the account that holds a sealed blob, destroyed records included."""
        result = self._run(["sync", "sealed-blobs", "--account", account], cg_name="imbue-cloud-sync-sealed-blobs")
        body = self._expect_success(result, "sync sealed-blobs")
        try:
            return SealedBlobsCliInfo.model_validate(body)
        except ValidationError as e:
            # A listing that does not read must not pass for an account with nothing sealed.
            raise ImbueCloudCliError(
                f"Malformed sync sealed-blobs output: {describe_problems_without_values(e)}"
            ) from None

    def sync_rekey(self, account: str, rekey_request: Mapping[str, Any]) -> None:
        """Replace the account's key bundle and every sealed blob it lists together, or change nothing.

        A ``sealing_key_check`` member names the key the request's blobs are
        sealed under. Raises ``ImbueCloudKeyBundleChangedCliError`` when the
        stored bundle is not the expected one,
        ``ImbueCloudKeyNotCurrentCliError`` when the key the request names is
        not the one it would leave the account with,
        ``ImbueCloudSealedBlobsChangedCliError`` when the lists are not the
        account's sealed blobs at their stored revisions, and
        ``ImbueCloudMasterPasswordRequiredCliError`` when the account would be
        left with no bundle while holding what only a master password may
        protect; the last two name the rows concerned.
        """
        result = self._run_with_json_input_file(
            ["sync", "rekey", "--account", account],
            cg_name="imbue-cloud-sync-rekey",
            payload=rekey_request,
            timeout_seconds=_REKEY_TIMEOUT_SECONDS,
        )
        _raise_if_data_key_refused(result, "sync rekey")
        self._expect_success(result, "sync rekey")

    def sync_bundle_pull(self, account: str) -> dict[str, Any] | None:
        result = self._run(["sync", "bundle", "pull", "--account", account], cg_name="imbue-cloud-sync-bundle-pull")
        body = self._expect_success(result, "sync bundle pull")
        # An answer that does not say whether a bundle is stored is not read as none being stored: a device
        # acts on that as on the account's master password having been removed.
        if not isinstance(body, dict) or "bundle" not in body:
            raise ImbueCloudCliError("sync bundle pull: the answer does not say whether a bundle is stored")
        bundle = body["bundle"]
        if bundle is not None and not isinstance(bundle, dict):
            raise ImbueCloudCliError("sync bundle pull: the answer's bundle is not an object")
        return bundle

    def sync_bundle_push(self, account: str, bundle: Mapping[str, Any], expected_wrapped_dek: str) -> None:
        """Replace the account's key bundle, only while the stored one's wrapped key is ``expected_wrapped_dek``.

        Raises ``ImbueCloudKeyBundleChangedCliError`` when it is not, and when no bundle is stored.
        """
        result = self._run_with_json_input_file(
            ["sync", "bundle", "push", "--account", account, "--if-wrapped-dek", expected_wrapped_dek],
            cg_name="imbue-cloud-sync-bundle-push",
            payload=bundle,
        )
        _raise_if_data_key_refused(result, "sync bundle push")
        self._expect_success(result, "sync bundle push")

    # Account documents (cloud connections)

    def sync_documents_pull(self, account: str, kind: str) -> list[dict[str, Any]]:
        """Every document of ``kind`` the account holds, tombstones included."""
        result = self._run(
            ["sync", "documents", "pull", "--kind", kind, "--account", account],
            cg_name="imbue-cloud-sync-documents-pull",
        )
        body = self._expect_success(result, "sync documents pull")
        if not isinstance(body, dict):
            raise ImbueCloudCliError(
                f"Malformed sync documents pull output: expected an object, got {_describe_body_shape(body)}"
            )
        documents = body.get("documents", [])
        if not isinstance(documents, list):
            raise ImbueCloudCliError("Malformed sync documents pull output: documents must be a list")
        # A dropped entry would read as a server-side deletion of that document.
        if not all(isinstance(entry, dict) for entry in documents):
            raise ImbueCloudCliError("Malformed sync documents pull output: every document must be an object")
        return documents

    def sync_document_push(self, account: str, document: Mapping[str, Any]) -> dict[str, Any]:
        """Push one document; returns the stored row. Raises ImbueCloudSyncConflictCliError on a 409 over the revision.

        Only the keys present in ``document`` are sent: leave ``encrypted_payload``
        out to keep the stored payload. A ``sealing_key_check`` member names
        the key the payload was sealed under. The other refusals are those of
        :meth:`sync_record_push`.
        """
        result = self._run_with_json_input_file(
            ["sync", "documents", "push", "--account", account],
            cg_name="imbue-cloud-sync-document-push",
            payload=document,
        )
        _raise_if_sync_push_refused(result, "sync documents push")
        body = self._expect_success(result, "sync documents push")
        return body if isinstance(body, dict) else {}


def _refused_cli_error(
    error_type: type[_CliErrorT], result: MngrCallResult, command_repr: str, body: Mapping[str, Any]
) -> _CliErrorT:
    """A typed error for a refusal the plugin reported with a JSON body, carrying the body's sentence."""
    refused = error_type(f"{command_repr}: {body['error']}")
    refused.exit_code = result.returncode if result.returncode is not None else 1
    refused.stdout = result.stdout
    refused.stderr = result.stderr
    return refused


def _raise_if_data_key_refused(result: MngrCallResult, command_repr: str) -> None:
    """Raise the typed error for a refusal over the account's data key, with the rows it names; else return."""
    body = _parse_stderr_error_body(result.stderr) if result.returncode != 0 else None
    error_class = body.get("error_class") if body is not None else None
    error_type = _DATA_KEY_REFUSAL_BY_ERROR_CLASS.get(error_class) if isinstance(error_class, str) else None
    if body is None or error_type is None:
        return
    refused = _refused_cli_error(error_type, result, command_repr, body)
    if isinstance(refused, ImbueCloudSealedBlobsRefusedCliError):
        raw_records = body.get("records")
        raw_documents = body.get("documents")
        refused.workspace_ids = tuple(
            str(entry["workspace_id"])
            for entry in (raw_records if isinstance(raw_records, list) else [])
            if isinstance(entry, dict) and "workspace_id" in entry
        )
        refused.document_keys = tuple(
            (str(entry["kind"]), str(entry["doc_id"]))
            for entry in (raw_documents if isinstance(raw_documents, list) else [])
            if isinstance(entry, dict) and "kind" in entry and "doc_id" in entry
        )
    raise refused


def _raise_if_sync_push_refused(result: MngrCallResult, command_repr: str) -> None:
    """Raise the typed error for each refusal of a record or document push the caller acts on; else return."""
    _raise_if_data_key_refused(result, command_repr)
    body = _parse_stderr_error_body(result.stderr) if result.returncode != 0 else None
    if body is None:
        return
    raw_stored = body.get("stored")
    stored = raw_stored if isinstance(raw_stored, dict) else None
    error_class = body.get("error_class")
    if error_class == _SYNC_CONFLICT_ERROR_CLASS:
        conflict = _refused_cli_error(ImbueCloudSyncConflictCliError, result, command_repr, body)
        conflict.stored_record = stored
        raise conflict
    if error_class == _RECORD_FORMAT_TOO_NEW_ERROR_CLASS:
        too_new = _refused_cli_error(ImbueCloudRecordFormatTooNewCliError, result, command_repr, body)
        too_new.stored_record = stored
        raise too_new


def _machines_listing_shape_error(stdout: str, exc: ValidationError) -> ImbueCloudCliError:
    """The error for a successful ``machines show`` whose output is not a list of machine objects."""
    detail = "; ".join(
        f"{'.'.join(str(part) for part in error['loc']) or 'listing'}: {error['msg']}" for error in exc.errors()
    )
    shape_exc = ImbueCloudCliError(f"machines show: expected a list of machine objects ({detail})")
    shape_exc.exit_code = 0
    shape_exc.stdout = stdout
    return shape_exc


def _parse_stderr_error_body(stderr: str) -> dict[str, Any] | None:
    """Return the plugin's JSON error body from ``stderr``, if one is present.

    The body is indent-formatted JSON (its first line is a bare ``{``) that
    may be surrounded by log lines, so each candidate document is raw-decoded
    from the opening brace's actual byte offset, which consumes exactly one
    document regardless of what precedes or follows it on the stream. Only a
    document carrying a string ``error`` field counts, since that is the shape
    ``fail_with_json`` always emits.
    """
    decoder = _json.JSONDecoder()
    offset = 0
    for line in stderr.splitlines(keepends=True):
        lstripped = line.lstrip()
        if lstripped.startswith("{"):
            try:
                parsed, _consumed_until = decoder.raw_decode(stderr, offset + len(line) - len(lstripped))
            except _json.JSONDecodeError as exc:
                # Some other output line merely started with a brace; keep
                # scanning for the real error body.
                logger.warning("Skipping a brace-prefixed non-JSON stderr line while locating the error body: {}", exc)
                parsed = None
            if isinstance(parsed, dict) and isinstance(parsed.get("error"), str):
                return parsed
        offset += len(line)
    return None


def is_plugin_auth_failure(exc: ImbueCloudCliError) -> bool:
    """Whether the plugin failed with its plain auth error, such as an access token the connector rejected.

    Unlike the session-expired error, this proves nothing about the session: a
    forced refresh (``auth_refresh_outcome``) tells a revoked session from a
    token that only needed rotating.
    """
    body = _parse_stderr_error_body(exc.stderr)
    return body is not None and body.get("error_class") == IMBUE_CLOUD_AUTH_ERROR_CLASS


def _number_or_none(value: object) -> float | None:
    """A JSON number from an error body as a float; None for anything else (a bool is not a number here)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _parse_stderr_error_message(stderr: str) -> str | None:
    """Extract the ``error`` message from the plugin's JSON stderr body, if present."""
    body = _parse_stderr_error_body(stderr)
    return None if body is None else str(body["error"])


@pure
def classify_incomplete_web_login(result: MngrCallResult) -> WebLoginIncompleteReason | None:
    """Why an ``auth login`` run ended without signing in, or None if it signed in or failed some other way."""
    if result.is_timed_out:
        return WebLoginIncompleteReason.TIMED_OUT
    error_body = _parse_stderr_error_body(result.stderr) if result.returncode != 0 else None
    error_class = None if error_body is None else error_body.get("error_class")
    return _WEB_LOGIN_INCOMPLETE_REASON_BY_ERROR_CLASS.get(error_class) if isinstance(error_class, str) else None


def is_session_rejected_cli_error(exc: ImbueCloudCliError) -> bool:
    """Whether the call failed because the account's Imbue Cloud sign-in is no longer accepted."""
    return isinstance(exc, ImbueCloudSessionExpiredCliError) or is_plugin_auth_failure(exc)


def _parse_auth_failure_body(stderr: str) -> dict[str, Any] | None:
    """Return the plugin's structured auth-rejection body, or None if this isn't one."""
    body = _parse_stderr_error_body(stderr)
    if body is None or body.get("error_class") != _AUTH_FAILED_ERROR_CLASS:
        return None
    return body


def _describe_body_shape(body: Any) -> str:
    """Name only a body's shape, never its contents, which may carry a token."""
    return f"dict with keys {sorted(body)}" if isinstance(body, dict) else type(body).__name__


def _parse_stdout_json(stdout: str, command_repr: str, is_stdout_secret: bool = False) -> Any:
    """Parse the JSON document the plugin emits on a successful invocation.

    The plugin always writes a single trailing-newline-terminated JSON document
    (object or list) on stdout for success. With ``is_stdout_secret``, a
    document that does not parse is quoted nowhere: not in the error's
    message, not on its ``stdout``, and not through the decode error, which
    holds the text it could not read.
    """
    text = stdout.strip()
    if not text:
        empty_exc = ImbueCloudCliError(f"{command_repr}: empty stdout from plugin")
        empty_exc.exit_code = 0
        empty_exc.stdout = stdout
        raise empty_exc
    try:
        return _json.loads(text)
    except _json.JSONDecodeError as exc:
        logger.error("Failed to parse JSON from {}: {}", command_repr, exc)
        if is_stdout_secret:
            secret_json_exc = ImbueCloudCliError(f"{command_repr}: stdout was not JSON")
            secret_json_exc.exit_code = 0
            raise secret_json_exc from None
        bad_json_exc = ImbueCloudCliError(f"{command_repr}: stdout was not JSON: {_short(text)}")
        bad_json_exc.exit_code = 0
        bad_json_exc.stdout = stdout
        raise bad_json_exc from exc


def _short(text: str, limit: int = 400) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[:limit] + "…"
