"""HTTP client for the remote_service_connector.

One client wraps all the connector concerns (auth, hosts, keys, shares, ...)
so the CLI commands and provider can share a single httpx2 instance per
account.

Authentication semantics:
- Methods explicitly named ``*_auth_*`` (signin/signup/refresh, the browser
  login's device-token exchange) take no bearer token and are intended for
  unauthenticated callers.
- All other methods take an ``access_token`` (a SecretStr).
- The session store handles persistence; this client never reads or writes
  session files itself.
"""

import os
import threading
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from functools import cache
from importlib import metadata
from typing import Any
from typing import Final
from urllib.parse import quote
from urllib.parse import urlsplit

import httpx2
from loguru import logger
from pydantic import AnyUrl
from pydantic import ConfigDict
from pydantic import Field
from pydantic import SecretStr
from pydantic import ValidationError
from tenacity import RetryCallState
from tenacity import Retrying
from tenacity import retry_if_exception
from tenacity import stop_after_attempt
from tenacity import stop_after_delay
from tenacity import wait_exponential
from tenacity import wait_random_exponential

from imbue.imbue_common.errors import SwitchError
from imbue.imbue_common.mutable_model import MutableModel
from imbue.imbue_common.profiling import get_profiler
from imbue.imbue_common.profiling import render_traceparent
from imbue.imbue_common.pure import pure
from imbue.imbue_common.suspension import ClockReading
from imbue.imbue_common.suspension import read_clocks
from imbue.imbue_common.suspension import was_suspended_since
from imbue.mngr.primitives import PublishedPortDeclaration
from imbue.mngr_imbue_cloud.connector.session_store import decode_jwt_exp
from imbue.mngr_imbue_cloud.data_types import LeaseAttributes
from imbue.mngr_imbue_cloud.data_types import SyncRekeyRequest
from imbue.mngr_imbue_cloud.data_types import VerificationEmailSendResult
from imbue.mngr_imbue_cloud.errors import CLIENT_TOO_OLD_FALLBACK_MESSAGE
from imbue.mngr_imbue_cloud.errors import ImbueCloudAccountDeletedError
from imbue.mngr_imbue_cloud.errors import ImbueCloudAccountError
from imbue.mngr_imbue_cloud.errors import ImbueCloudAccountSuspendedError
from imbue.mngr_imbue_cloud.errors import ImbueCloudAuthError
from imbue.mngr_imbue_cloud.errors import ImbueCloudBackupRepositoryDeleteTimeoutError
from imbue.mngr_imbue_cloud.errors import ImbueCloudBackupRepositoryError
from imbue.mngr_imbue_cloud.errors import ImbueCloudBackupRepositoryNotFoundError
from imbue.mngr_imbue_cloud.errors import ImbueCloudBackupStoreUnavailableError
from imbue.mngr_imbue_cloud.errors import ImbueCloudBucketError
from imbue.mngr_imbue_cloud.errors import ImbueCloudBucketExistsError
from imbue.mngr_imbue_cloud.errors import ImbueCloudBucketLimitError
from imbue.mngr_imbue_cloud.errors import ImbueCloudBucketNotEmptyError
from imbue.mngr_imbue_cloud.errors import ImbueCloudBucketNotFoundError
from imbue.mngr_imbue_cloud.errors import ImbueCloudCleanupGrantBudgetError
from imbue.mngr_imbue_cloud.errors import ImbueCloudClientTooOldError
from imbue.mngr_imbue_cloud.errors import ImbueCloudConnectorError
from imbue.mngr_imbue_cloud.errors import ImbueCloudDefaultKeyRotationNotInProgressError
from imbue.mngr_imbue_cloud.errors import ImbueCloudDefaultKeyUnavailableError
from imbue.mngr_imbue_cloud.errors import ImbueCloudDeviceCodeRefusedError
from imbue.mngr_imbue_cloud.errors import ImbueCloudDocumentLimitError
from imbue.mngr_imbue_cloud.errors import ImbueCloudDocumentNotFoundError
from imbue.mngr_imbue_cloud.errors import ImbueCloudEmailNotVerifiedError
from imbue.mngr_imbue_cloud.errors import ImbueCloudError
from imbue.mngr_imbue_cloud.errors import ImbueCloudKeyBundleChangedError
from imbue.mngr_imbue_cloud.errors import ImbueCloudKeyBundleExistsError
from imbue.mngr_imbue_cloud.errors import ImbueCloudKeyError
from imbue.mngr_imbue_cloud.errors import ImbueCloudKeyNotCurrentError
from imbue.mngr_imbue_cloud.errors import ImbueCloudLeaseUnavailableError
from imbue.mngr_imbue_cloud.errors import ImbueCloudMasterPasswordRequiredError
from imbue.mngr_imbue_cloud.errors import ImbueCloudPaidListError
from imbue.mngr_imbue_cloud.errors import ImbueCloudPlanRefusedError
from imbue.mngr_imbue_cloud.errors import ImbueCloudQuotaExceededError
from imbue.mngr_imbue_cloud.errors import ImbueCloudRateLimitedError
from imbue.mngr_imbue_cloud.errors import ImbueCloudRecordFormatTooNewError
from imbue.mngr_imbue_cloud.errors import ImbueCloudSealedBlobsChangedError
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
from imbue.mngr_imbue_cloud.errors import SHARED_WITH_ME_UNAVAILABLE_CODE
from imbue.mngr_imbue_cloud.errors import SHARE_NOT_FOUND_CODE
from imbue.mngr_imbue_cloud.errors import WorkspaceHasNoStopError
from imbue.mngr_imbue_cloud.errors import WorkspaceStopKindRouteUnavailableError
from imbue.mngr_imbue_cloud.errors import WorkspacesEndpointUnavailableError
from imbue.mngr_imbue_cloud.primitives import MAX_SUPPORTED_BOX_GENERATION
from imbue.mngr_imbue_cloud.wire import WireModelT
from imbue.mngr_imbue_cloud.wire import describe_problems_without_values
from imbue.mngr_imbue_cloud.wire import parse_wire_entries
from imbue.mngr_imbue_cloud.wire import validate_wire
from imbue.mngr_imbue_cloud.wire_types import AccountInfo
from imbue.mngr_imbue_cloud.wire_types import AdminAccountInfo
from imbue.mngr_imbue_cloud.wire_types import AuthRawResponse
from imbue.mngr_imbue_cloud.wire_types import BackupRepositoryCredentials
from imbue.mngr_imbue_cloud.wire_types import BackupRepositoryInfo
from imbue.mngr_imbue_cloud.wire_types import BackupStorageUsage
from imbue.mngr_imbue_cloud.wire_types import BrowserSessionCode
from imbue.mngr_imbue_cloud.wire_types import ContactEntry
from imbue.mngr_imbue_cloud.wire_types import DefaultKeyRotationSweepBatch
from imbue.mngr_imbue_cloud.wire_types import InvitationOutcomeEntry
from imbue.mngr_imbue_cloud.wire_types import InvitationResult
from imbue.mngr_imbue_cloud.wire_types import LeaseResult
from imbue.mngr_imbue_cloud.wire_types import LeasedHostInfo
from imbue.mngr_imbue_cloud.wire_types import LiteLLMKeyInfo
from imbue.mngr_imbue_cloud.wire_types import LiteLLMKeyMaterial
from imbue.mngr_imbue_cloud.wire_types import MobileAccessLinkResult
from imbue.mngr_imbue_cloud.wire_types import NotificationPreferencesInfo
from imbue.mngr_imbue_cloud.wire_types import PaidListEntry
from imbue.mngr_imbue_cloud.wire_types import PublicProfile
from imbue.mngr_imbue_cloud.wire_types import R2BucketCreateResult
from imbue.mngr_imbue_cloud.wire_types import R2BucketInfo
from imbue.mngr_imbue_cloud.wire_types import R2KeyInfo
from imbue.mngr_imbue_cloud.wire_types import R2KeyMaterial
from imbue.mngr_imbue_cloud.wire_types import ReferralCandidatePage
from imbue.mngr_imbue_cloud.wire_types import ReferralGrant
from imbue.mngr_imbue_cloud.wire_types import ReferralLinkInfo
from imbue.mngr_imbue_cloud.wire_types import ReferralLinkPage
from imbue.mngr_imbue_cloud.wire_types import ReferralRequestPage
from imbue.mngr_imbue_cloud.wire_types import ReferralSignupPage
from imbue.mngr_imbue_cloud.wire_types import RelayAdminInfo
from imbue.mngr_imbue_cloud.wire_types import ShareGrantsPushResult
from imbue.mngr_imbue_cloud.wire_types import ShareInfo
from imbue.mngr_imbue_cloud.wire_types import ShareRelayEndpoint
from imbue.mngr_imbue_cloud.wire_types import ShareRelayLogin
from imbue.mngr_imbue_cloud.wire_types import ShareRelayMap
from imbue.mngr_imbue_cloud.wire_types import ShareResponseKind
from imbue.mngr_imbue_cloud.wire_types import ShareResponseResult
from imbue.mngr_imbue_cloud.wire_types import SharedWithMeListing
from imbue.mngr_imbue_cloud.wire_types import SharedWithMeMatch
from imbue.mngr_imbue_cloud.wire_types import SharedWithMeMatches
from imbue.mngr_imbue_cloud.wire_types import SharedWithMeShare
from imbue.mngr_imbue_cloud.wire_types import SignupCodeCreated
from imbue.mngr_imbue_cloud.wire_types import SignupCodeInfo
from imbue.mngr_imbue_cloud.wire_types import StorageCleanupGrant
from imbue.mngr_imbue_cloud.wire_types import StorageRecheckResult
from imbue.mngr_imbue_cloud.wire_types import SyncDefaultKey
from imbue.mngr_imbue_cloud.wire_types import SyncDocument
from imbue.mngr_imbue_cloud.wire_types import SyncKeyBundle
from imbue.mngr_imbue_cloud.wire_types import SyncRecordsListing
from imbue.mngr_imbue_cloud.wire_types import SyncRekeyResult
from imbue.mngr_imbue_cloud.wire_types import SyncSealedBlobs
from imbue.mngr_imbue_cloud.wire_types import SyncWorkspaceRecord
from imbue.mngr_imbue_cloud.wire_types import UserIdentity
from imbue.mngr_imbue_cloud.wire_types import WorkspaceInfo
from imbue.mngr_imbue_cloud.wire_types import WorkspaceStatus
from imbue.mngr_imbue_cloud.wire_types import WorkspaceStopKind

DEFAULT_TIMEOUT_SECONDS = 30.0
KEY_OP_TIMEOUT_SECONDS = 90.0

# A repository destroy is bounded per connector call (the store deletes a
# budget of objects and reports whether any remain), so the client loops; the
# cap keeps a pathological repository from looping forever.
_REPOSITORY_DESTROY_MAX_CALLS = 500
_REPOSITORY_DESTROY_WAIT_SECONDS = 0.5
# Operator release: the connector deletes the stop artifacts and tears the
# slice VM down synchronously before answering.
ADMIN_RELEASE_TIMEOUT_SECONDS = 300.0
# One sweep pass releases up to its per-pass budget of leases synchronously.
ADMIN_SWEEP_TIMEOUT_SECONDS = 900.0

# What a user should do when their connector predates the hosted accounts
# surface (browser sign-in). Shared by the login command's up-front probe and
# the device-token exchange's 404 safety net.
CONNECTOR_TOO_OLD_REMEDY = (
    "If this is your own dev/CI env, update it by running `minds-admin env deploy` (Imbue-internal); "
    "otherwise sign in headlessly with `mngr imbue_cloud auth signin --account <email>`."
)

# Transient-transport retry policy for connector calls. The connector is a
# Modal app that scales to zero, so a call hitting a cold/scaling instance can
# fail at the transport layer (DNS "Name or service not known" -> ConnectError,
# "Connection reset by peer" -> ReadError/ConnectError, ConnectTimeout) before
# any HTTP response; a short bounded retry rides those blips out. HTTP *status*
# errors (4xx/5xx) are NOT transport errors and are never retried here -- they
# flow through ``_check``/``_check_bucket`` unchanged.
_TRANSPORT_RETRY_ATTEMPTS = 3
_TRANSPORT_RETRY_BASE_SLEEP_SECONDS = 0.5
# Total wall-clock cap across one ``_send`` call's attempts: no new attempt
# starts past this point, so slow failures (per-request timeouts stacking up)
# cannot multiply the caller's wait.
_TRANSPORT_RETRY_TOTAL_SECONDS_CAP = 60.0
# The sign-in listener lease is renewed every few seconds, so each call is kept short.
_DEVICE_LOGIN_ATTEMPT_TIMEOUT_SECONDS = 5.0

# Transport errors raised before the request was put on the wire: the server
# never saw it, so retrying is safe even for a non-idempotent call. Used to gate
# retries on the create/lease POSTs, where a blanket retry on a post-send error
# (e.g. a read error after the server already acted) could double-allocate.
_CONNECT_PHASE_TRANSPORT_ERRORS = (httpx2.ConnectError, httpx2.ConnectTimeout)

# Canonical client-identification header. Every connector call carries it (the
# Python client mirrors the same string into User-Agent), so the connector's
# access log can attribute traffic to shipped client versions -- the input for
# support-window decisions and, later, deprecation-by-date enforcement.
CLIENT_ID_HEADER = "X-Imbue-Client"

TRACEPARENT_HEADER: Final[str] = "traceparent"

# Set by the minds desktop launcher; when present the identifier carries the
# product version ahead of the plugin package version.
_MINDS_RELEASE_ID_ENV_VAR = "MINDS_RELEASE_ID"


@cache
def get_client_identifier() -> str:
    """The ``X-Imbue-Client`` value: ``minds/<release> imbue-cloud-plugin/<version>`` (product half optional)."""
    try:
        plugin_version = metadata.version("imbue-mngr-imbue-cloud")
    except metadata.PackageNotFoundError:
        plugin_version = "unknown"
    plugin_part = f"imbue-cloud-plugin/{plugin_version}"
    minds_release = os.environ.get(_MINDS_RELEASE_ID_ENV_VAR, "")
    return f"minds/{minds_release} {plugin_part}" if minds_release else plugin_part


def _client_id_headers() -> dict[str, str]:
    identifier = get_client_identifier()
    return {CLIENT_ID_HEADER: identifier, "User-Agent": identifier}


def _is_retryable_transport_error(exc: BaseException, idempotent: bool) -> bool:
    """Whether ``_send`` may safely re-send the request after ``exc``."""
    return isinstance(exc, httpx2.TransportError) and (idempotent or isinstance(exc, _CONNECT_PHASE_TRANSPORT_ERRORS))


def _warn_before_retry_sleep(retry_state: RetryCallState, method: str, url: str) -> None:
    """``_send``'s tenacity before_sleep hook: log each transport failure being retried."""
    assert retry_state.outcome is not None
    logger.warning(
        "imbue_cloud connector {} {} transport error (attempt {}/{}); retrying: {}",
        method,
        url,
        retry_state.attempt_number,
        _TRANSPORT_RETRY_ATTEMPTS,
        retry_state.outcome.exception(),
    )


def _bearer_seconds_left(headers: Mapping[str, str] | None, at: ClockReading) -> float | None:
    """Seconds from ``at`` until the request's bearer token expires (negative once past), or None when unknown."""
    authorization = (headers or {}).get("Authorization", "")
    if not authorization.startswith("Bearer "):
        return None
    expires_at = decode_jwt_exp(authorization.removeprefix("Bearer "))
    if expires_at is None:
        return None
    return expires_at.timestamp() - at.wall_seconds


def _format_seconds_left(seconds_left: float | None) -> str:
    return "unknown" if seconds_left is None else f"{seconds_left:+.0f}s"


def _log_unauthenticated_response(
    method: str,
    url: str,
    headers: Mapping[str, str] | None,
    attempt_number: int,
    # Both clocks at the start of each attempt ``_send`` made, in order
    attempt_clocks: Sequence[ClockReading],
) -> None:
    """Log the evidence that tells a token which expired mid-``_send`` from one the connector refused outright.

    A transport retry re-sends the token captured before the first attempt, so
    the line names the attempt that drew the 401, the token's validity left at
    the first attempt and at the refused one, and whether the machine was
    suspended between them, which is when a token can expire under a hung
    first attempt.
    """
    first_attempt = attempt_clocks[0]
    refused_attempt = attempt_clocks[-1]
    logger.info(
        "imbue_cloud connector {} {} answered 401 on attempt {}/{}; access token validity left at the first "
        "attempt: {}, at the refused attempt: {}; machine suspended between the two: {}",
        method,
        urlsplit(url).path,
        attempt_number,
        _TRANSPORT_RETRY_ATTEMPTS,
        _format_seconds_left(_bearer_seconds_left(headers, first_attempt)),
        _format_seconds_left(_bearer_seconds_left(headers, refused_attempt)),
        "yes" if was_suspended_since(first_attempt, now=refused_attempt) else "no",
    )


class ImbueCloudConnectorClient(MutableModel):
    """Thin synchronous HTTP wrapper over the connector endpoints."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    base_url: AnyUrl = Field(description="Base URL of the remote_service_connector")
    timeout_seconds: float = Field(default=DEFAULT_TIMEOUT_SECONDS, description="Default per-request timeout")
    transport: httpx2.BaseTransport | None = Field(
        default=None,
        description=(
            "Optional httpx2 transport override. Tests inject an httpx2.MockTransport here so "
            "requests never leave the process; production leaves it None (module-level httpx2 calls)."
        ),
    )
    clock_fn: Callable[[], ClockReading] = Field(
        default=read_clocks,
        description=(
            "Injectable pair-of-clocks sampler, read at the start of each request attempt; "
            "overridden in tests to pose a suspension."
        ),
    )

    # URL + header helpers

    def _url(self, path: str) -> str:
        return str(self.base_url).rstrip("/") + path

    def _bearer(self, access_token: SecretStr) -> dict[str, str]:
        return {**_client_id_headers(), "Authorization": f"Bearer {access_token.get_secret_value()}"}

    def _raise_if_client_too_old(self, response: httpx2.Response) -> None:
        """Raise the typed client-too-old error on the connector's structured HTTP 426 refusal."""
        if response.status_code != 426:
            return
        detail = _detail_dict_from_response(response)
        if detail is not None and detail.get("code") == "client_too_old":
            min_version = detail.get("min_version")
            sunset_date = detail.get("sunset_date")
            raise ImbueCloudClientTooOldError(
                str(detail.get("message", CLIENT_TOO_OLD_FALLBACK_MESSAGE)),
                min_version=min_version if isinstance(min_version, str) else None,
                sunset_date=sunset_date if isinstance(sunset_date, str) else None,
            )
        raise ImbueCloudClientTooOldError(CLIENT_TOO_OLD_FALLBACK_MESSAGE, min_version=None, sunset_date=None)

    def _raise_if_quota_exceeded(self, response: httpx2.Response) -> None:
        """Raise the typed quota error when a 403 carries the connector's structured detail."""
        if response.status_code != 403:
            return
        try:
            payload = response.json()
        except ValueError:
            return
        detail = payload.get("detail") if isinstance(payload, dict) else None
        if isinstance(detail, dict) and detail.get("code") == "quota_exceeded":
            raise ImbueCloudQuotaExceededError(
                str(detail.get("message", "Quota exceeded")),
                entitlement=str(detail.get("entitlement", "")),
                limit=float(detail.get("limit", 0)),
                current=float(detail.get("current", 0)),
            )

    def _raise_if_rate_limited(self, response: httpx2.Response) -> None:
        """Raise the typed rate-limit error on a 429, with the connector's message when it carries one."""
        if response.status_code != 429:
            return
        detail = _detail_dict_from_response(response)
        message = str(detail.get("message", "rate limited")) if detail else "rate limited"
        raise ImbueCloudRateLimitedError(message)

    def _raise_if_email_not_verified(self, response: httpx2.Response) -> None:
        """Raise the typed verification error when a 403 carries the connector's structured detail."""
        if response.status_code != 403:
            return
        try:
            payload = response.json()
        except ValueError:
            return
        detail = payload.get("detail") if isinstance(payload, dict) else None
        if isinstance(detail, dict) and detail.get("code") == "email_not_verified":
            email = detail.get("email")
            raise ImbueCloudEmailNotVerifiedError(
                str(detail.get("message", "This action requires a verified email address")),
                email=email if isinstance(email, str) else None,
            )

    def _raise_if_account_suspended(self, response: httpx2.Response) -> None:
        """Raise the typed suspension error when a 403 carries the connector's structured detail."""
        if response.status_code != 403:
            return
        detail = _detail_dict_from_response(response)
        if detail is not None and detail.get("code") == "account_suspended":
            raise ImbueCloudAccountSuspendedError(
                str(detail.get("message", "This account is suspended. Contact support@imbue.com."))
            )

    def _raise_if_account_deleted(self, response: httpx2.Response) -> None:
        """Raise the typed deletion error when a 403 carries the connector's structured detail."""
        if response.status_code != 403:
            return
        detail = _detail_dict_from_response(response)
        if detail is not None and detail.get("code") == "account_deleted":
            raise ImbueCloudAccountDeletedError(
                str(detail.get("message", "This account has been deleted. Contact support@imbue.com."))
            )

    def _raise_if_workspaces_present(self, response: httpx2.Response) -> None:
        """Raise the typed refusal when a 403 carries the connector's ``workspaces_present`` detail."""
        if response.status_code != 403:
            return
        detail = _detail_dict_from_response(response)
        if detail is not None and detail.get("code") == "workspaces_present":
            workspace_count = detail.get("workspace_count")
            raise ImbueCloudWorkspacesPresentError(
                str(detail.get("message", "The account still holds Imbue Cloud workspaces.")),
                workspace_count=workspace_count if isinstance(workspace_count, int) else 0,
            )

    def _raise_if_auth_upstream_unavailable(self, response: httpx2.Response) -> None:
        """Raise the transport-style unreachable error when a 503 carries the connector's ``auth_upstream_unavailable`` detail.

        The connector answers it when its SuperTokens core is down mid-session
        check: nothing about the account or the request is wrong, so callers
        treat it exactly like not reaching the connector at all (a retryable
        ``ProviderUnavailableError`` in the provider, never a sign-out).
        """
        if response.status_code != 503:
            return
        detail = _detail_dict_from_response(response)
        if detail is not None and detail.get("code") == "auth_upstream_unavailable":
            raise ImbueCloudUnreachableError(
                str(detail.get("message", "The Imbue Cloud authentication service is temporarily unavailable."))
            )

    def _raise_if_workspace_held(self, response: httpx2.Response) -> None:
        """Raise the typed hold error when a 409 carries the connector's ``workspace_under_maintenance`` or ``workspace_retired`` detail.

        The owner start's mapping only: the admin start answers the same detail
        for a parked row, but to the operator that is a plain connector refusal
        (the user-facing sentence is not theirs to show).
        """
        if response.status_code != 409:
            return
        detail = _detail_dict_from_response(response)
        if detail is not None and detail.get("code") == "workspace_retired":
            raise ImbueCloudWorkspaceRetiredError(str(detail.get("message", "")))
        if detail is not None and detail.get("code") == "workspace_under_maintenance":
            raise ImbueCloudWorkspaceHeldError(str(detail.get("message", "")))

    def _raise_if_grant_budget_exhausted(self, response: httpx2.Response) -> None:
        """Raise the typed grant-budget error when a 403 carries the connector's structured detail."""
        if response.status_code != 403:
            return
        try:
            payload = response.json()
        except ValueError:
            return
        detail = payload.get("detail") if isinstance(payload, dict) else None
        if isinstance(detail, dict) and detail.get("code") == "cleanup_grant_budget_exhausted":
            raise ImbueCloudCleanupGrantBudgetError(
                str(detail.get("message", "Cleanup-grant budget exhausted")),
                limit=int(detail.get("limit", 0)),
                current=int(detail.get("current", 0)),
                window_hours=int(detail.get("window_hours", 0)),
            )

    def _check(self, response: httpx2.Response, exc_cls: type[Exception]) -> dict[str, Any]:
        """Raise ``exc_cls`` on non-2xx, otherwise return parsed JSON.

        The connector's structured refusals (the ``_raise_if_*`` helpers) are
        mapped to their typed errors first, then 401/403 -> ImbueCloudAuthError,
        so callers can treat them uniformly across all endpoints.
        """
        self._raise_if_client_too_old(response)
        self._raise_if_quota_exceeded(response)
        self._raise_if_grant_budget_exhausted(response)
        self._raise_if_email_not_verified(response)
        self._raise_if_account_suspended(response)
        self._raise_if_account_deleted(response)
        self._raise_if_auth_upstream_unavailable(response)
        if response.status_code in (401, 403):
            raise ImbueCloudAuthError(f"Unauthenticated ({response.status_code}): {response.text[:300]}")
        if response.status_code in (200, 201, 202, 204):
            if not response.content:
                return {}
            try:
                return response.json()
            except ValueError as exc:
                raise exc_cls(f"Connector returned non-JSON response: {response.text[:200]}") from exc
        raise exc_cls(f"Connector error {response.status_code}: {response.text[:300]}")

    def _http_call(self, method: str, url: str, **kwargs: Any) -> httpx2.Response:
        """Dispatch one HTTP call to the matching module-level ``httpx2`` function.

        Calls ``httpx2.get``/``post``/``put``/``delete`` by name at call time (not a
        cached reference) so tests that monkeypatch those functions still
        intercept the request. When an explicit ``transport`` is injected
        (the preferred test seam), the call goes through it instead.

        Redirects are always followed: the connector is a Modal web function,
        and when a synchronous request runs long Modal answers ``303 See
        Other`` pointing at an attempt-token URL the client must GET to fetch
        the eventual result (``curl -L`` semantics). Without following it, a
        slow-but-successful operation reads as a failure.
        """
        if self.transport is not None:
            with httpx2.Client(transport=self.transport) as injected_client:
                return injected_client.request(method, url, follow_redirects=True, **kwargs)
        if method == "GET":
            return httpx2.get(url, follow_redirects=True, **kwargs)
        if method == "POST":
            return httpx2.post(url, follow_redirects=True, **kwargs)
        if method == "PUT":
            return httpx2.put(url, follow_redirects=True, **kwargs)
        if method == "DELETE":
            return httpx2.delete(url, follow_redirects=True, **kwargs)
        raise SwitchError(f"Unsupported HTTP method: {method}")

    def _http_call_in_span(self, method: str, url: str, attempt_number: int, **kwargs: Any) -> httpx2.Response:
        """Make one attempt of a connector request inside a ``connector.request`` span.

        While a profiling mode is enabled the request also carries the span's own
        ids as its ``traceparent`` header, so the connector's access log line for
        this exact attempt can be found from the trace. The path is recorded
        without its query string, and the status (or the transport error's class)
        once the attempt ends. Off, this is the plain call.
        """
        profiler = get_profiler()
        if not profiler.is_enabled:
            return self._http_call(method, url, **kwargs)
        with profiler.span(
            "connector.request", method=method, path=urlsplit(url).path, attempt=attempt_number
        ) as span:
            span.add_args(trace_id=span.context.trace_id, span_id=span.context.span_id)
            headers = {**kwargs.get("headers", {}), TRACEPARENT_HEADER: render_traceparent(span.context)}
            try:
                response = self._http_call(method, url, **{**kwargs, "headers": headers})
            except httpx2.TransportError as exc:
                span.add_args(error=type(exc).__name__)
                raise
            span.add_args(status=response.status_code)
            return response

    def _send(
        self,
        method: str,
        url: str,
        *,
        exc_cls: type[Exception],
        idempotent: bool = True,
        **kwargs: Any,
    ) -> httpx2.Response:
        """Make one connector request, retrying transient transport failures.

        Returns the raw ``httpx2.Response`` (the caller still runs it through
        ``_check``/``_check_bucket`` for HTTP-status handling). On a transport
        error -- the connector was unreachable, reset, or timed out before a
        response -- this retries with bounded exponential backoff and, if it
        still fails, raises ``exc_cls`` with a concise message (never the raw
        httpx2 traceback). ``idempotent`` (default ``True``) controls retry
        breadth: idempotent calls (every GET/PUT/DELETE and the upsert-style
        POSTs) retry on any ``httpx2.TransportError``; non-idempotent POSTs pass
        ``idempotent=False`` so only
        connect-phase errors -- where the request never reached the server --
        are retried, avoiding a double-allocation on a post-send blip. Each
        attempt is its own ``connector.request`` span (see ``_http_call_in_span``).

        A 401 response is also logged (``_log_unauthenticated_response``).
        """
        attempt_clocks: list[ClockReading] = []
        retrying = Retrying(
            retry=retry_if_exception(lambda exc: _is_retryable_transport_error(exc, idempotent=idempotent)),
            stop=stop_after_attempt(_TRANSPORT_RETRY_ATTEMPTS) | stop_after_delay(_TRANSPORT_RETRY_TOTAL_SECONDS_CAP),
            # Equal jitter: the deterministic half keeps a floor under the wait
            # (a scaling-up connector gets breathing room) and the random half
            # keeps synchronized clients from re-arriving in lockstep.
            wait=wait_exponential(multiplier=_TRANSPORT_RETRY_BASE_SLEEP_SECONDS / 2)
            + wait_random_exponential(multiplier=_TRANSPORT_RETRY_BASE_SLEEP_SECONDS / 2),
            before=lambda _retry_state: attempt_clocks.append(self.clock_fn()),
            before_sleep=lambda retry_state: _warn_before_retry_sleep(retry_state, method=method, url=url),
            reraise=True,
        )
        try:
            # tenacity's statistics name the attempt in flight, which is what the span records.
            response = retrying(
                lambda: self._http_call_in_span(method, url, retrying.statistics["attempt_number"], **kwargs)
            )
        except httpx2.TransportError as exc:
            attempt_count = retrying.statistics["attempt_number"]
            raise exc_cls(
                f"could not reach the imbue_cloud connector at {url} after {attempt_count} attempt(s): {exc}"
            ) from exc
        if response.status_code == 401:
            _log_unauthenticated_response(
                method, url, kwargs.get("headers"), retrying.statistics["attempt_number"], attempt_clocks
            )
        return response

    # Auth (no bearer token required)

    def auth_signup(self, email: str, password: str) -> AuthRawResponse:
        # A post-send retry could create a duplicate account.
        response = self._send(
            "POST",
            self._url("/auth/signup"),
            exc_cls=ImbueCloudAuthError,
            idempotent=False,
            headers=_client_id_headers(),
            json={"email": email, "password": password},
            timeout=self.timeout_seconds,
        )
        return validate_wire(AuthRawResponse, self._check(response, ImbueCloudAuthError))

    def auth_signin(self, email: str, password: str) -> AuthRawResponse:
        # Sign-in mints a session; a post-send retry could create a second.
        response = self._send(
            "POST",
            self._url("/auth/signin"),
            exc_cls=ImbueCloudAuthError,
            idempotent=False,
            headers=_client_id_headers(),
            json={"email": email, "password": password},
            timeout=self.timeout_seconds,
        )
        return validate_wire(AuthRawResponse, self._check(response, ImbueCloudAuthError))

    def supports_browser_login(self) -> bool:
        """Whether the connector serves the hosted accounts surface (the browser login flow).

        Probes the unauthenticated accounts-config endpoint; a 404 means the
        connector predates the hosted accounts pages (a stale dev/CI env).
        """
        response = self._send(
            "GET",
            self._url("/accounts/api/config"),
            exc_cls=ImbueCloudAuthError,
            headers=_client_id_headers(),
            timeout=self.timeout_seconds,
        )
        if response.status_code == 404:
            return False
        self._check(response, ImbueCloudAuthError)
        return True

    def auth_device_token(self, code: str, code_verifier: str, redirect_uri: str) -> AuthRawResponse:
        """Exchange a browser-login one-time code (+ PKCE verifier) for a fresh device session.

        The code is single-use, so only connect-phase transport errors are
        retried (a post-send retry would present an already-consumed code).
        """
        response = self._send(
            "POST",
            self._url("/auth/device/token"),
            exc_cls=ImbueCloudAuthError,
            idempotent=False,
            headers=_client_id_headers(),
            json={"code": code, "code_verifier": code_verifier, "redirect_uri": redirect_uri},
            timeout=self.timeout_seconds,
        )
        if response.status_code == 400:
            detail = _detail_from_response(response)
            raise ImbueCloudDeviceCodeRefusedError(f"Device code exchange refused: {detail}")
        if response.status_code == 404:
            raise ImbueCloudAuthError(
                "The connector does not serve the browser-login code exchange (it is too old). "
                + CONNECTOR_TOO_OLD_REMEDY
            )
        return validate_wire(AuthRawResponse, self._check(response, ImbueCloudAuthError))

    def auth_refresh_session(self, refresh_token: SecretStr) -> dict[str, Any]:
        """Returns ``{status, access_token, refresh_token}``.

        Not idempotent: SuperTokens rotates the refresh token, and re-sending
        an already-consumed one trips its token-theft detection, so only
        connect-phase transport errors (request never reached the server) are
        retried.

        ``ImbueCloudAuthError`` is reserved for the connector refusing the
        refresh (401/403): the refresh helper turns it into
        ``ImbueCloudSessionExpiredError``, which callers such as minds sign the
        account out on, so an unreachable connector raises
        ``ImbueCloudUnreachableError`` and any other status
        ``ImbueCloudConnectorError`` instead.
        """
        response = self._send(
            "POST",
            self._url("/auth/session/refresh"),
            exc_cls=ImbueCloudUnreachableError,
            idempotent=False,
            headers=_client_id_headers(),
            json={"refresh_token": refresh_token.get_secret_value()},
            timeout=self.timeout_seconds,
        )
        return self._check(response, ImbueCloudConnectorError)

    def auth_revoke_session(self, access_token: SecretStr) -> None:
        """Revoke EVERY session for the caller's user (all devices + browser).

        Kept for the explicit sign-out-everywhere action; regular device
        sign-out uses :meth:`auth_revoke_current_session`.
        """
        response = self._send(
            "POST",
            self._url("/auth/session/revoke"),
            exc_cls=ImbueCloudAuthError,
            headers=self._bearer(access_token),
            timeout=self.timeout_seconds,
        )
        # Treat 401 as "already revoked" (idempotent).
        if response.status_code in (200, 204, 401):
            return
        raise ImbueCloudAuthError(f"Revoke failed ({response.status_code}): {response.text[:200]}")

    def renew_device_login_attempt(self, code_challenge: str) -> None:
        """Tell the connector this machine is still listening for the browser sign-in keyed by ``code_challenge``.

        Any answer is accepted: a connector that predates listener leases
        (404/405) hands the browser to the loopback unconditionally, which is
        what the lease would have told it anyway.
        """
        self._send_device_login_attempt_update("PUT", code_challenge)

    def release_device_login_attempt(self, code_challenge: str) -> None:
        """Tell the connector this machine stopped listening for the browser sign-in keyed by ``code_challenge``."""
        self._send_device_login_attempt_update("DELETE", code_challenge)

    def _send_device_login_attempt_update(self, method: str, code_challenge: str) -> None:
        response = self._send(
            method,
            self._url(f"/auth/device/attempts/{code_challenge}"),
            exc_cls=ImbueCloudAuthError,
            headers=_client_id_headers(),
            timeout=_DEVICE_LOGIN_ATTEMPT_TIMEOUT_SECONDS,
        )
        if response.status_code not in (200, 204):
            logger.debug("Connector answered {} to a {} of the sign-in listener lease", response.status_code, method)

    def auth_revoke_current_session(self, access_token: SecretStr) -> None:
        """Revoke only the presented session (this device's sign-out).

        Falls back to the revoke-all endpoint against a connector too old to
        serve the device-scoped route, so sign-out never silently leaves the
        token live. A 401 counts as already revoked (idempotent).
        """
        response = self._send(
            "POST",
            self._url("/auth/session/revoke-current"),
            exc_cls=ImbueCloudAuthError,
            headers=self._bearer(access_token),
            timeout=self.timeout_seconds,
        )
        if response.status_code in (200, 204, 401):
            return
        if response.status_code in (404, 405):
            logger.debug("Connector lacks /auth/session/revoke-current; falling back to revoke-all")
            self.auth_revoke_session(access_token)
            return
        raise ImbueCloudAuthError(f"Revoke failed ({response.status_code}): {response.text[:200]}")

    def auth_send_verification_email(self, access_token: SecretStr, email: str) -> VerificationEmailSendResult:
        """(Re)send the caller's verification email and report what became of it.

        Authenticated by the caller's own access token (unverified sessions are
        deliberately accepted server-side -- resending is exactly what an
        unverified user needs to do). Not idempotent (a retried send could
        deliver twice), so only connect-phase transport errors are retried.
        """
        response = self._send(
            "POST",
            self._url("/auth/email/send-verification"),
            exc_cls=ImbueCloudAuthError,
            idempotent=False,
            headers=self._bearer(access_token),
            json={"email": email},
            timeout=self.timeout_seconds,
        )
        body = self._check(response, ImbueCloudAuthError)
        sent = body.get("sent")
        if not isinstance(sent, bool):
            # A missing/non-bool ``sent`` is a broken contract; raising (rather
            # than defaulting to False) keeps callers from claiming the send
            # was "suppressed by the cooldown" when nothing of the sort is known.
            raise ImbueCloudAuthError(
                f"Malformed send-verification response: expected a 'sent' bool, got keys {sorted(body)}"
            )
        # CLEANUP: require this field once every connector tier answers it.
        return VerificationEmailSendResult(is_sent=sent, is_already_verified=body.get("already_verified") is True)

    def auth_is_email_verified(self, access_token: SecretStr, email: str) -> bool:
        """Return whether the caller's ``email`` is verified, authenticated by their access token."""
        response = self._send(
            "POST",
            self._url("/auth/email/is-verified"),
            exc_cls=ImbueCloudAuthError,
            headers=self._bearer(access_token),
            json={"email": email},
            timeout=self.timeout_seconds,
        )
        body = self._check(response, ImbueCloudAuthError)
        verified = body.get("verified")
        if not isinstance(verified, bool):
            # A missing/non-bool ``verified`` is a broken contract; raising
            # (rather than defaulting to False) keeps the verification poll
            # from spinning forever on a "not verified" that was never known.
            raise ImbueCloudAuthError(
                f"Malformed is-verified response: expected a 'verified' bool, got keys {sorted(body)}"
            )
        return verified

    def auth_forgot_password(self, email: str) -> None:
        # A post-send retry could send the reset email twice.
        response = self._send(
            "POST",
            self._url("/auth/password/forgot"),
            exc_cls=ImbueCloudAuthError,
            idempotent=False,
            headers=_client_id_headers(),
            json={"email": email},
            timeout=self.timeout_seconds,
        )
        self._check(response, ImbueCloudAuthError)

    def auth_reset_password(self, token: str, new_password: str) -> None:
        # The reset token is single-use; a post-send retry would replay it.
        response = self._send(
            "POST",
            self._url("/auth/password/reset"),
            exc_cls=ImbueCloudAuthError,
            idempotent=False,
            headers=_client_id_headers(),
            json={"token": token, "new_password": new_password},
            timeout=self.timeout_seconds,
        )
        self._check(response, ImbueCloudAuthError)

    # Hosts (lease pool)

    def lease_host(
        self,
        access_token: SecretStr,
        attributes: LeaseAttributes,
        ssh_public_key: str,
        host_name: str,
        # Hard datacenter requirement: only a host in this region is eligible.
        region: str | None = None,
        # The create's declared ports (specs/published-ports): the connector
        # leases only a host baked with exactly this set.
        published_ports: Sequence[PublishedPortDeclaration] = (),
    ) -> LeaseResult:
        body: dict[str, object] = {
            "attributes": attributes.to_request_dict(),
            "ssh_public_key": ssh_public_key,
            "host_name": host_name,
            # Declared on every lease (fast and slow): the slow path drops the
            # template tag from its attributes, so this field is what keeps a
            # generation-capped connector from handing this client a row it
            # cannot operate -- and what admits this client to gen-2 rows.
            "max_box_generation": MAX_SUPPORTED_BOX_GENERATION,
        }
        # Only send region when set so the connector treats an absent field as
        # unconstrained.
        if region is not None:
            body["region"] = region
        # Only sent when declared, so a create without declarations keeps the
        # body an older connector already accepts.
        if published_ports:
            body["published_ports"] = [
                {"guest_port": declaration.guest_port, "protocol": declaration.protocol.value.lower()}
                for declaration in published_ports
            ]
        # A post-send retry could double-lease the pool host.
        response = self._send(
            "POST",
            self._url("/hosts/lease"),
            exc_cls=ImbueCloudUnreachableError,
            idempotent=False,
            headers=self._bearer(access_token),
            json=body,
            timeout=self.timeout_seconds,
        )
        # The lease route's own 503 means the pool is exhausted; the
        # connector's structured auth-outage 503 must not read that way (it
        # would send the provider down the slow path for nothing).
        self._raise_if_auth_upstream_unavailable(response)
        if response.status_code == 503:
            try:
                detail = response.json().get("detail", "No matching pool host available.")
            except ValueError:
                detail = "No matching pool host available."
            raise ImbueCloudLeaseUnavailableError(detail)
        body_json = self._check(response, ImbueCloudConnectorError)
        return validate_wire(LeaseResult, body_json)

    def release_host(self, access_token: SecretStr, host_db_id: str) -> None:
        """Release a leased host. Raises ``ImbueCloudConnectorError`` on any failure.

        Returns normally only on a 2xx (including the idempotent
        ``already_released``). A transport error (couldn't reach the connector)
        or a non-2xx response -- e.g. the synchronous release returning 5xx
        because the OVH cancel failed -- raises. A failed release must never
        look like success, or the caller silently drops a host whose VPS is
        still running. Callers that want best-effort semantics (e.g. the
        create-rollback path) catch this explicitly.
        """
        try:
            response = self._http_call(
                "POST",
                self._url(f"/hosts/{host_db_id}/release"),
                headers=self._bearer(access_token),
                timeout=self.timeout_seconds,
            )
        except httpx2.HTTPError as exc:
            raise ImbueCloudConnectorError(
                f"release request for host {host_db_id} could not reach the connector: {exc}"
            ) from exc
        if response.status_code in (200, 204):
            return
        raise ImbueCloudConnectorError(
            f"release of host {host_db_id} returned {response.status_code}: {response.text[:200]}"
        )

    def rename_host(self, access_token: SecretStr, host_db_id: str, host_name: str) -> None:
        """Rename a leased host (update its mutable ``host_name``). Raises ``ImbueCloudConnectorError`` on any failure.

        The lease's ``host_db_id`` is the durable identity; only the friendly
        name changes. Reachable whether or not the leased container is running,
        since the connector owns the name.
        """
        try:
            response = httpx2.post(
                self._url(f"/hosts/{host_db_id}/rename"),
                headers=self._bearer(access_token),
                json={"host_name": host_name},
                timeout=self.timeout_seconds,
                follow_redirects=True,
            )
        except httpx2.HTTPError as exc:
            raise ImbueCloudConnectorError(
                f"rename request for host {host_db_id} could not reach the connector: {exc}"
            ) from exc
        self._check(response, ImbueCloudConnectorError)

    def enable_host_sharing(self, access_token: SecretStr, host_db_id: str) -> dict[str, Any]:
        """Bring sharing up for a leased host server-side (POST /hosts/{id}/enable-sharing).

        The connector creates/rotates the share record and injects the share
        materials (including the web chrome origin) into the container with
        the pool key -- the primitive behind "enable web access". Idempotent;
        returns the connector's ``{host_id, workspace_domain, region}`` body.
        """
        try:
            response = httpx2.post(
                self._url(f"/hosts/{host_db_id}/enable-sharing"),
                headers=self._bearer(access_token),
                timeout=self.timeout_seconds,
                follow_redirects=True,
            )
        except httpx2.HTTPError as exc:
            raise ImbueCloudConnectorError(
                f"enable-sharing request for host {host_db_id} could not reach the connector: {exc}"
            ) from exc
        return self._check(response, ImbueCloudConnectorError)

    def list_hosts(self, access_token: SecretStr) -> list[LeasedHostInfo]:
        """List the account's leased hosts (the discovery read behind ``mngr list``/``mngr create``)."""
        response = self._send(
            "GET",
            self._url("/hosts"),
            exc_cls=ImbueCloudUnreachableError,
            headers=self._bearer(access_token),
            timeout=self.timeout_seconds,
        )
        body = self._check(response, ImbueCloudConnectorError)
        items = body.get("hosts") if isinstance(body, dict) else body
        return parse_wire_entries(LeasedHostInfo, items, "GET /hosts", ImbueCloudConnectorError)

    # Workspaces (full-lifecycle listing + stop/start)

    def _check_workspaces_supported(self, response: httpx2.Response) -> None:
        # An old connector has no /workspaces routes. Surface that as its own
        # type so callers can fall back to the deprecated leased-only /hosts
        # listing.
        if _is_route_not_served(response):
            raise WorkspacesEndpointUnavailableError(
                "This connector does not serve /workspaces yet; redeploy it (Imbue-internal: `minds-admin env deploy`) "
                "or fall back to the leased-only listing."
            )

    def list_workspaces(self, access_token: SecretStr) -> list[WorkspaceInfo]:
        """List the account's workspaces in every lifecycle state.

        Raises ``WorkspacesEndpointUnavailableError`` against a connector that
        predates the endpoint (callers fall back to ``list_hosts``).
        """
        response = self._send(
            "GET",
            self._url("/workspaces"),
            exc_cls=ImbueCloudUnreachableError,
            headers=self._bearer(access_token),
            timeout=self.timeout_seconds,
        )
        self._check_workspaces_supported(response)
        body = self._check(response, ImbueCloudConnectorError)
        return parse_wire_entries(WorkspaceInfo, body, "GET /workspaces", ImbueCloudConnectorError)

    def get_workspace(self, access_token: SecretStr, host_db_id: str) -> WorkspaceInfo:
        """One workspace's lifecycle view (the poll target during stop/start).

        Routed through ``_send`` so a transient transport blip during the
        minutes-long start poll is retried instead of aborting the wait.
        """
        response = self._send(
            "GET",
            self._url(f"/workspaces/{host_db_id}"),
            exc_cls=ImbueCloudConnectorError,
            headers=self._bearer(access_token),
            timeout=self.timeout_seconds,
        )
        body = self._check(response, ImbueCloudConnectorError)
        return validate_wire(WorkspaceInfo, body)

    def stop_workspace(self, access_token: SecretStr, host_db_id: str) -> WorkspaceStatus:
        """Begin stopping a workspace (VM halt + upload, slot freed after retention); returns its status.

        Asynchronous and idempotent server-side (a retried POST joins the
        in-flight stop): the returned status is ``stopping`` when the request
        initiated (or joined) a stop, or the workspace's current status when
        it was already past ``running``.
        """
        response = self._send(
            "POST",
            self._url(f"/workspaces/{host_db_id}/stop"),
            exc_cls=ImbueCloudConnectorError,
            headers=self._bearer(access_token),
            timeout=self.timeout_seconds,
        )
        self._check_workspaces_supported(response)
        body = self._check(response, ImbueCloudConnectorError)
        return WorkspaceStatus(str(body.get("status", "")))

    def start_workspace(self, access_token: SecretStr, host_db_id: str) -> WorkspaceStatus:
        """Begin starting a stopped workspace; returns its status (poll ``get_workspace``).

        Idempotent server-side (a retried POST joins the in-flight start).
        """
        response = self._send(
            "POST",
            self._url(f"/workspaces/{host_db_id}/start"),
            exc_cls=ImbueCloudConnectorError,
            headers=self._bearer(access_token),
            timeout=self.timeout_seconds,
        )
        self._check_workspaces_supported(response)
        self._raise_if_quota_exceeded(response)
        self._raise_if_workspace_held(response)
        body = self._check(response, ImbueCloudConnectorError)
        return WorkspaceStatus(str(body.get("status", "")))

    def resize_machine(
        self,
        access_token: SecretStr,
        host_db_id: str,
        target_memory_units: int | None,
        target_disk_gb: int | None,
    ) -> dict[str, Any]:
        """Record a machine resize (applied at the machine's next start); returns the recorded sizes.

        The response is the connector's recorded state: current/target units
        and disk. Raises the structured quota error on a 403, and on a 400/409
        a connector error whose message is the connector's own sentence for the
        refusal (the allowed-size set, a disk shrink, the ``starting`` state):
        the connector alone knows which sizes it offers, so its words are what
        a caller shows.
        """
        response = self._send(
            "POST",
            self._url(f"/machines/{host_db_id}/resize"),
            exc_cls=ImbueCloudConnectorError,
            headers=self._bearer(access_token),
            json=_resize_request_body(target_memory_units, target_disk_gb),
            timeout=self.timeout_seconds,
        )
        # An old connector has no /machines routes.
        if _is_route_not_served(response):
            raise ImbueCloudConnectorError(
                "This connector does not serve machine resizing yet; redeploy it "
                "(Imbue-internal: `minds-admin env deploy`)."
            )
        self._raise_if_quota_exceeded(response)
        if response.status_code in (400, 409):
            raise ImbueCloudConnectorError(_detail_from_response(response))
        return self._check(response, ImbueCloudConnectorError)

    def admin_release_workspace(self, admin_key: SecretStr, host_db_id: str) -> str:
        """Operator release of one workspace regardless of owner (admin-key authenticated).

        The owner's exact release chain -- artifacts deleted, slice VM
        destroyed, record retired, row dropped -- returning ``released`` or
        ``already_released``. Idempotent, so transport retries are safe.
        """
        response = self._send(
            "POST",
            self._url(f"/admin/workspaces/{host_db_id}/release"),
            exc_cls=ImbueCloudConnectorError,
            headers=self._bearer(admin_key),
            timeout=ADMIN_RELEASE_TIMEOUT_SECONDS,
        )
        body = self._check(response, ImbueCloudConnectorError)
        return str(body.get("status", ""))

    def admin_abandon_workspace(self, admin_key: SecretStr, host_db_id: str, reason: str) -> None:
        """Operator escape hatch: mark a workspace crashed (admin-key authenticated, idempotent)."""
        response = self._send(
            "POST",
            self._url(f"/admin/workspaces/{host_db_id}/abandon"),
            exc_cls=ImbueCloudConnectorError,
            headers=self._bearer(admin_key),
            json={"reason": reason},
            timeout=self.timeout_seconds,
        )
        self._check(response, ImbueCloudConnectorError)

    # Keys (LiteLLM)

    def create_litellm_key(
        self,
        access_token: SecretStr,
        key_alias: str | None,
        max_budget: float | None,
        budget_duration: str | None,
        metadata: dict[str, str] | None,
    ) -> LiteLLMKeyMaterial:
        body: dict[str, Any] = {}
        if key_alias is not None:
            body["key_alias"] = key_alias
        if max_budget is not None:
            body["max_budget"] = max_budget
        if budget_duration is not None:
            body["budget_duration"] = budget_duration
        if metadata is not None:
            body["metadata"] = metadata
        try:
            response = httpx2.post(
                self._url("/keys/create"),
                headers=self._bearer(access_token),
                json=body,
                timeout=KEY_OP_TIMEOUT_SECONDS,
                follow_redirects=True,
            )
        except httpx2.HTTPError as exc:
            raise ImbueCloudKeyError(f"Key creation HTTP request failed: {exc}") from exc
        body_json = self._check(response, ImbueCloudKeyError)
        return validate_wire(LiteLLMKeyMaterial, body_json)

    def list_litellm_keys(self, access_token: SecretStr) -> list[LiteLLMKeyInfo]:
        try:
            response = httpx2.get(
                self._url("/keys"),
                headers=self._bearer(access_token),
                timeout=KEY_OP_TIMEOUT_SECONDS,
                follow_redirects=True,
            )
        except httpx2.HTTPError as exc:
            raise ImbueCloudKeyError(f"Key list HTTP request failed: {exc}") from exc
        body = self._check(response, ImbueCloudKeyError)
        return parse_wire_entries(LiteLLMKeyInfo, body, "GET /keys", ImbueCloudKeyError)

    def get_litellm_key_info(self, access_token: SecretStr, key_id: str) -> LiteLLMKeyInfo:
        response = httpx2.get(
            self._url(f"/keys/{key_id}"),
            headers=self._bearer(access_token),
            timeout=KEY_OP_TIMEOUT_SECONDS,
            follow_redirects=True,
        )
        body = self._check(response, ImbueCloudKeyError)
        return validate_wire(LiteLLMKeyInfo, body)

    def update_litellm_key_budget(
        self,
        access_token: SecretStr,
        key_id: str,
        max_budget: float | None,
        budget_duration: str | None,
    ) -> None:
        body: dict[str, Any] = {"max_budget": max_budget}
        if budget_duration is not None:
            body["budget_duration"] = budget_duration
        response = httpx2.put(
            self._url(f"/keys/{key_id}/budget"),
            headers=self._bearer(access_token),
            json=body,
            timeout=KEY_OP_TIMEOUT_SECONDS,
            follow_redirects=True,
        )
        self._check(response, ImbueCloudKeyError)

    def delete_litellm_key(self, access_token: SecretStr, key_id: str) -> None:
        response = httpx2.delete(
            self._url(f"/keys/{key_id}"),
            headers=self._bearer(access_token),
            timeout=KEY_OP_TIMEOUT_SECONDS,
            follow_redirects=True,
        )
        self._check(response, ImbueCloudKeyError)

    # Shares (self-hosted relays)

    def create_share(
        self,
        access_token: SecretStr,
        host_id: str,
        entry_label: str | None = None,
        preferred_region: str | None = None,
        workspace_id: str | None = None,
    ) -> ShareInfo:
        """Enable sharing for one workspace; the returned relay token is only ever returned here.

        ``entry_label`` is the workspace's shell-service origin label -- the
        routable origin the hosted web chrome enters and health-probes the
        workspace at (the bare share domain is unrouted on the relay).
        Omitting it keeps any label a previous bring-up recorded.
        ``preferred_region`` steers a first-time share of a local workspace
        (a host the connector has no datacenter record of) to a specific
        relay region; the connector ignores it for pool hosts and always
        keeps an existing share's region.
        """
        body_json: dict[str, str] = {"host_id": host_id}
        if workspace_id:
            # Workspace-keyed sharing: the connector mints (and persists) the
            # share label so the domain follows the workspace, not the machine.
            body_json["workspace_id"] = workspace_id
        if entry_label:
            body_json["entry_label"] = entry_label
        if preferred_region:
            body_json["preferred_region"] = preferred_region
        response = self._send(
            "POST",
            self._url("/shares"),
            exc_cls=ImbueCloudShareError,
            headers=self._bearer(access_token),
            json=body_json,
            timeout=self.timeout_seconds,
        )
        body = self._check(response, ImbueCloudShareError)
        return _parse_share_info(body, state="active")

    def delete_share(self, access_token: SecretStr, host_id: str) -> None:
        response = self._send(
            "DELETE",
            self._url(f"/shares/{host_id}"),
            exc_cls=ImbueCloudShareError,
            headers=self._bearer(access_token),
            timeout=self.timeout_seconds,
        )
        self._check(response, ImbueCloudShareError)

    def get_share_status(self, access_token: SecretStr, host_id: str) -> ShareInfo | None:
        """The share's status document, or None when this workspace has never been shared."""
        response = self._send(
            "GET",
            self._url(f"/shares/{host_id}/status"),
            exc_cls=ImbueCloudShareError,
            headers=self._bearer(access_token),
            timeout=self.timeout_seconds,
        )
        if response.status_code == 404:
            return None
        body = self._check(response, ImbueCloudShareError)
        return _parse_share_info(body, state=str(body.get("state", "")))

    def list_shares(self, access_token: SecretStr) -> list[ShareInfo]:
        response = self._send(
            "GET",
            self._url("/shares"),
            exc_cls=ImbueCloudShareError,
            headers=self._bearer(access_token),
            timeout=self.timeout_seconds,
        )
        body = self._check(response, ImbueCloudShareError)
        return [_parse_share_info(entry, state=str(entry.get("state", ""))) for entry in body.get("shares", [])]

    def list_share_relays(self, access_token: SecretStr) -> ShareRelayMap:
        """The relay fleet: every active relay's tunnel-control endpoint per region."""
        response = self._send(
            "GET",
            self._url("/shares/relays"),
            exc_cls=ImbueCloudShareError,
            headers=self._bearer(access_token),
            timeout=self.timeout_seconds,
        )
        body = self._check(response, ImbueCloudShareError)
        relays = body.get("relays")
        # Strict: a malformed body must not degrade to an empty (or partial)
        # relay map -- the desktop's region picker would silently skip its
        # latency measurement and the misbehaving connector would go unnoticed.
        if not isinstance(relays, dict) or not all(isinstance(endpoints, list) for endpoints in relays.values()):
            raise ImbueCloudShareError(f"Connector returned a malformed relays response: {str(body)[:200]}")
        return ShareRelayMap(
            relay_endpoints_by_region={
                str(region): tuple(str(endpoint) for endpoint in endpoints) for region, endpoints in relays.items()
            },
        )

    def set_share_grantees(self, access_token: SecretStr, host_id: str, grantee_user_ids: list[str]) -> int:
        """Replace the share's desktop-written grantee index with ``grantee_user_ids``; returns the row count.

        Discovery only: the workspace's grants file remains the sole
        authority over who may visit. Idempotent (a whole-set replace), so
        transport retries are safe.
        """
        response = self._send(
            "PUT",
            self._url(f"/shares/{host_id}/grantees"),
            exc_cls=ImbueCloudShareError,
            headers=self._bearer(access_token),
            json={"grantee_user_ids": grantee_user_ids},
            timeout=self.timeout_seconds,
        )
        body = self._check(response, ImbueCloudShareError)
        count = body.get("count")
        return int(count) if isinstance(count, int) else len(grantee_user_ids)

    def _raise_if_share_refused(self, response: httpx2.Response) -> None:
        """Map the connector's structured 409 refusals of the grants push and invitation routes."""
        if response.status_code != 409:
            return
        detail = _detail_dict_from_response(response)
        code = detail.get("code") if detail is not None else None
        if isinstance(code, str) and code:
            raise ImbueCloudShareRefusedError(
                code, str(detail.get("message", code)) if detail else code, _refusal_entries_of(detail)
            )

    def _raise_if_share_not_named(self, response: httpx2.Response) -> None:
        """Map a response route's 404: the share names no identity of the caller (any more), so there is nothing to respond to.

        A connector from before the routes answers the same status with
        FastAPI's fixed detail; that is the absent feature, reported as the
        listing reports it.
        """
        _raise_if_shared_with_me_unavailable(response)
        if response.status_code != 404:
            return
        raise ImbueCloudShareRefusedError(
            SHARE_NOT_FOUND_CODE, _detail_from_response(response) or "The share does not name this account"
        )

    def push_share_grants(
        self, access_token: SecretStr, host_id: str, document: Mapping[str, Any]
    ) -> ShareGrantsPushResult:
        """Record the workspace's parsed grants document in the centralized grants table; idempotent.

        The answer carries the share's status, the invitation outcomes, and the
        granted accounts' identity records beside the appended count (None
        each against a connector that predates them), so a desktop that pushed
        needs no further read.
        """
        response = self._send(
            "PUT",
            self._url(f"/shares/{host_id}/grants"),
            exc_cls=ImbueCloudShareError,
            headers=self._bearer(access_token),
            json=dict(document),
            timeout=self.timeout_seconds,
        )
        self._raise_if_share_refused(response)
        return validate_wire(ShareGrantsPushResult, self._check(response, ImbueCloudShareError))

    def invite_grantee(
        self,
        access_token: SecretStr,
        host_id: str,
        user_id: str | None,
        email: str | None,
        app: str | None,
        link: str | None,
        workspace_name: str | None,
        app_display_name: str | None,
    ) -> InvitationResult:
        """Invite the grantee of one user grant or email grant; raises ImbueCloudShareRefusedError on a 409."""
        body: dict[str, str] = {}
        if user_id:
            body["user_id"] = user_id
        if email:
            body["email"] = email
        if app:
            body["app"] = app
        if link:
            body["link"] = link
        if workspace_name:
            body["workspace_name"] = workspace_name
        if app_display_name:
            body["app_display_name"] = app_display_name
        response = self._send(
            "POST",
            self._url(f"/shares/{host_id}/invitations"),
            exc_cls=ImbueCloudShareError,
            # A retried POST after a lost response could send a second email.
            idempotent=False,
            headers=self._bearer(access_token),
            json=body,
            timeout=self.timeout_seconds,
        )
        self._raise_if_share_refused(response)
        return validate_wire(InvitationResult, self._check(response, ImbueCloudShareError))

    def send_mobile_access_link(
        self,
        access_token: SecretStr,
        host_id: str,
        link: str | None,
        workspace_name: str | None,
        app_name: str | None,
    ) -> MobileAccessLinkResult:
        """Have the connector email the caller their own workspace's link, or one app's; raises ImbueCloudShareRefusedError on a 409.

        The recipient is the caller's own account address, which the connector
        reads from the session rather than from this request. ``app_name`` makes
        the message about that one app, whose own address ``link`` then is.
        """
        body: dict[str, str] = {}
        if link:
            body["link"] = link
        if workspace_name:
            body["workspace_name"] = workspace_name
        if app_name:
            body["app_name"] = app_name
        response = self._send(
            "POST",
            self._url(f"/shares/{host_id}/mobile-access-link"),
            exc_cls=ImbueCloudShareError,
            # A retried POST after a lost response could send a second email.
            idempotent=False,
            headers=self._bearer(access_token),
            json=body,
            timeout=self.timeout_seconds,
        )
        self._raise_if_share_refused(response)
        return validate_wire(MobileAccessLinkResult, self._check(response, ImbueCloudShareError))

    def list_invitation_outcomes(self, access_token: SecretStr, host_id: str) -> list[InvitationOutcomeEntry]:
        """The granter-visible outcome of every open user or email grant of the share."""
        response = self._send(
            "GET",
            self._url(f"/shares/{host_id}/invitation-outcomes"),
            exc_cls=ImbueCloudShareError,
            headers=self._bearer(access_token),
            timeout=self.timeout_seconds,
        )
        self._raise_if_share_refused(response)
        body = self._check(response, ImbueCloudShareError)
        return parse_wire_entries(
            InvitationOutcomeEntry,
            body.get("outcomes"),
            "GET /shares/{host_id}/invitation-outcomes",
            ImbueCloudShareError,
        )

    def get_notification_preferences(self, access_token: SecretStr) -> NotificationPreferencesInfo:
        response = self._send(
            "GET",
            self._url("/accounts/me/notification-preferences"),
            exc_cls=ImbueCloudAccountError,
            headers=self._bearer(access_token),
            timeout=self.timeout_seconds,
        )
        return validate_wire(NotificationPreferencesInfo, self._check(response, ImbueCloudAccountError))

    def set_notification_preferences(
        self, access_token: SecretStr, email_enabled: bool, in_app_enabled: bool
    ) -> NotificationPreferencesInfo:
        response = self._send(
            "PUT",
            self._url("/accounts/me/notification-preferences"),
            exc_cls=ImbueCloudAccountError,
            headers=self._bearer(access_token),
            json={"email_enabled": email_enabled, "in_app_enabled": in_app_enabled},
            timeout=self.timeout_seconds,
        )
        return validate_wire(NotificationPreferencesInfo, self._check(response, ImbueCloudAccountError))

    # The recipient's side of sharing (specs/shared-with-me/spec.md).

    def list_shared_with_me(self, access_token: SecretStr) -> SharedWithMeListing:
        """Every active share whose grants name the caller, with what they may open and where each stands.

        Raises ImbueCloudShareRefusedError with code ``shared_with_me_unavailable``
        against a connector that does not serve the listing yet (spec section 7).
        """
        response = self._send(
            "GET",
            self._url("/shares/shared-with-me"),
            exc_cls=ImbueCloudShareError,
            headers=self._bearer(access_token),
            timeout=self.timeout_seconds,
        )
        _raise_if_shared_with_me_unavailable(response)
        body = self._check(response, ImbueCloudShareError)
        matches = _parse_shared_with_me_matches(
            body.get("matches"), "GET /shares/shared-with-me", ImbueCloudShareError
        )
        shares = parse_wire_entries(
            SharedWithMeShare, body.get("shares", []), "GET /shares/shared-with-me", ImbueCloudShareError
        )
        return SharedWithMeListing(matches=matches, shares=tuple(shares))

    def list_shared_with_me_matches(self, access_token: SecretStr) -> tuple[SharedWithMeMatch, ...]:
        """The match set alone, for polling for change without fetching the listing.

        Raises ImbueCloudShareRefusedError with code ``shared_with_me_unavailable``
        against a connector that does not serve the listing yet, as the listing does.
        """
        response = self._send(
            "GET",
            self._url("/shares/shared-with-me/matches"),
            exc_cls=ImbueCloudShareError,
            headers=self._bearer(access_token),
            timeout=self.timeout_seconds,
        )
        _raise_if_shared_with_me_unavailable(response)
        return validate_wire(SharedWithMeMatches, self._check(response, ImbueCloudShareError)).matches

    def set_share_response(
        self, access_token: SecretStr, host_id: str, response_kind: ShareResponseKind
    ) -> ShareResponseResult:
        """Record the caller's response to a share naming them.

        Raises ImbueCloudShareRefusedError on a 404 (``share_not_found``, or
        ``shared_with_me_unavailable`` from a connector without the route) or
        a 409 (``already_reported``), and ImbueCloudRateLimitedError on the
        429 of the daily report allowance. ``UNKNOWN`` is the wire enum's
        coercion member, never a response, and is refused before any request.
        """
        if response_kind is ShareResponseKind.UNKNOWN:
            raise ImbueCloudShareError("a share response must be accepted, declined, or reported")
        response = self._send(
            "PUT",
            self._url(f"/shares/shared-with-me/{host_id}/response"),
            exc_cls=ImbueCloudShareError,
            headers=self._bearer(access_token),
            json={"response": response_kind.value},
            timeout=self.timeout_seconds,
        )
        self._raise_if_share_not_named(response)
        self._raise_if_share_refused(response)
        self._raise_if_rate_limited(response)
        return validate_wire(ShareResponseResult, self._check(response, ImbueCloudShareError))

    def clear_share_response(self, access_token: SecretStr, host_id: str) -> ShareResponseResult:
        """Remove the caller's response to a share (a declined one reads invited again, or accepted once visited); never a report."""
        response = self._send(
            "DELETE",
            self._url(f"/shares/shared-with-me/{host_id}/response"),
            exc_cls=ImbueCloudShareError,
            headers=self._bearer(access_token),
            timeout=self.timeout_seconds,
        )
        self._raise_if_share_not_named(response)
        self._raise_if_share_refused(response)
        return validate_wire(ShareResponseResult, self._check(response, ImbueCloudShareError))

    def mint_browser_session_code(self, access_token: SecretStr) -> BrowserSessionCode:
        """Mint the single-use code the desktop's embedded browser redeems for a session on the accounts origin.

        Raises ImbueCloudRateLimitedError on the 429 of the per-minute mint allowance.
        """
        response = self._send(
            "POST",
            self._url("/auth/browser-session-code"),
            exc_cls=ImbueCloudAuthError,
            # A retried POST after a lost response would mint a second code against the per-minute allowance.
            idempotent=False,
            headers=self._bearer(access_token),
            timeout=self.timeout_seconds,
        )
        self._raise_if_rate_limited(response)
        return validate_wire(BrowserSessionCode, self._check(response, ImbueCloudAuthError))

    def _check_bucket(self, response: httpx2.Response) -> Any:
        """Validate a bucket-route response, mapping status codes to typed errors."""
        self._raise_if_client_too_old(response)
        self._raise_if_quota_exceeded(response)
        self._raise_if_auth_upstream_unavailable(response)
        if response.status_code in (200, 201, 204):
            if not response.content:
                return {}
            try:
                return response.json()
            except ValueError as exc:
                raise ImbueCloudBucketError(f"Connector returned non-JSON response: {response.text[:200]}") from exc
        if response.status_code in (401, 403):
            raise ImbueCloudAuthError(f"Unauthenticated ({response.status_code}): {response.text[:300]}")
        detail = _detail_from_response(response)
        if response.status_code == 404:
            raise ImbueCloudBucketNotFoundError(detail)
        if response.status_code == 409:
            lowered = detail.lower()
            if "not empty" in lowered:
                raise ImbueCloudBucketNotEmptyError(detail)
            if "maximum" in lowered:
                raise ImbueCloudBucketLimitError(detail)
            if "already exists" in lowered:
                raise ImbueCloudBucketExistsError(detail)
            raise ImbueCloudBucketError(detail)
        raise ImbueCloudBucketError(f"Connector error {response.status_code}: {detail}")

    def create_bucket(self, access_token: SecretStr, name: str, access: str) -> R2BucketCreateResult:
        response = httpx2.post(
            self._url("/buckets"),
            headers=self._bearer(access_token),
            json={"name": name, "access": access},
            timeout=KEY_OP_TIMEOUT_SECONDS,
            follow_redirects=True,
        )
        return validate_wire(R2BucketCreateResult, self._check_bucket(response))

    def list_buckets(self, access_token: SecretStr) -> list[R2BucketInfo]:
        response = httpx2.get(
            self._url("/buckets"),
            headers=self._bearer(access_token),
            timeout=self.timeout_seconds,
            follow_redirects=True,
        )
        body = self._check_bucket(response)
        return parse_wire_entries(R2BucketInfo, body, "GET /buckets", ImbueCloudBucketError)

    def get_bucket_info(self, access_token: SecretStr, name: str) -> R2BucketInfo:
        response = httpx2.get(
            self._url(f"/buckets/{name}"),
            headers=self._bearer(access_token),
            timeout=self.timeout_seconds,
            follow_redirects=True,
        )
        return validate_wire(R2BucketInfo, self._check_bucket(response))

    def destroy_bucket(self, access_token: SecretStr, name: str) -> None:
        response = httpx2.delete(
            self._url(f"/buckets/{name}"),
            headers=self._bearer(access_token),
            timeout=KEY_OP_TIMEOUT_SECONDS,
            follow_redirects=True,
        )
        self._check_bucket(response)

    def roll_bucket_key(self, access_token: SecretStr, name: str) -> R2KeyMaterial:
        """Return fresh credentials for a bucket's single key (same Access Key ID, new secret)."""
        response = httpx2.post(
            self._url(f"/buckets/{name}/roll-key"),
            headers=self._bearer(access_token),
            timeout=KEY_OP_TIMEOUT_SECONDS,
            follow_redirects=True,
        )
        return validate_wire(R2KeyMaterial, self._check_bucket(response))

    def list_bucket_keys(self, access_token: SecretStr, name: str | None) -> list[R2KeyInfo]:
        """List keys for one bucket (``name`` set) or across all the caller's buckets (``name`` None)."""
        path = "/bucket-keys" if name is None else f"/buckets/{name}/keys"
        response = httpx2.get(
            self._url(path),
            headers=self._bearer(access_token),
            timeout=self.timeout_seconds,
            follow_redirects=True,
        )
        body = self._check_bucket(response)
        return parse_wire_entries(R2KeyInfo, body, f"GET {path}", ImbueCloudBucketError)

    # Backup repositories (the backup store; specs/backup-store/spec.md)

    def _check_backup_repository(self, response: httpx2.Response) -> Any:
        """Validate a ``/backups/*`` response, mapping status codes to typed errors."""
        self._raise_if_client_too_old(response)
        self._raise_if_quota_exceeded(response)
        self._raise_if_email_not_verified(response)
        self._raise_if_account_suspended(response)
        self._raise_if_account_deleted(response)
        self._raise_if_auth_upstream_unavailable(response)
        if response.status_code in (200, 202):
            if not response.content:
                return {}
            try:
                return response.json()
            except ValueError:
                # The answer may be a repository's credentials cut short, so none of it is quoted.
                raise ImbueCloudBackupRepositoryError(
                    f"Connector returned a non-JSON response ({len(response.content)} bytes)"
                ) from None
        if response.status_code in (401, 403):
            raise ImbueCloudAuthError(f"Unauthenticated ({response.status_code}): {response.text[:300]}")
        detail = _detail_from_response(response)
        structured = _detail_dict_from_response(response)
        code = structured.get("code") if structured is not None else None
        # The structured refusals carry the user-facing sentence in `message`;
        # the detail text of such a body is the repr of the whole dict.
        structured_message = structured.get("message") if structured is not None else None
        message = structured_message if isinstance(structured_message, str) else detail
        if response.status_code == 404:
            raise ImbueCloudBackupRepositoryNotFoundError(message)
        if response.status_code == 409 and code == "workspace_active":
            raise ImbueCloudWorkspaceActiveError(message)
        if response.status_code == 503 and code == "backup_store_unavailable":
            raise ImbueCloudBackupStoreUnavailableError(message)
        raise ImbueCloudBackupRepositoryError(f"Connector error {response.status_code}: {detail}")

    def create_backup_repository(self, access_token: SecretStr, workspace_id: str) -> BackupRepositoryCredentials:
        """Create the workspace's backup repository (idempotent: an existing one gets a fresh token)."""
        response = self._send(
            "POST",
            self._url("/backups/repositories"),
            exc_cls=ImbueCloudBackupRepositoryError,
            headers=self._bearer(access_token),
            json={"workspace_id": workspace_id},
            timeout=KEY_OP_TIMEOUT_SECONDS,
        )
        return _parse_backup_repository_credentials(self._check_backup_repository(response))

    def list_backup_repositories(self, access_token: SecretStr) -> list[BackupRepositoryInfo]:
        response = self._send(
            "GET",
            self._url("/backups/repositories"),
            exc_cls=ImbueCloudBackupRepositoryError,
            headers=self._bearer(access_token),
            timeout=self.timeout_seconds,
        )
        body = self._check_backup_repository(response)
        return parse_wire_entries(
            BackupRepositoryInfo, body, "GET /backups/repositories", ImbueCloudBackupRepositoryError
        )

    def roll_backup_repository_token(self, access_token: SecretStr, workspace_id: str) -> BackupRepositoryCredentials:
        """Mint a fresh token for the repository; the previous token stops working at once."""
        response = self._send(
            "POST",
            self._url(f"/backups/repositories/{quote(workspace_id, safe='')}/roll-token"),
            exc_cls=ImbueCloudBackupRepositoryError,
            headers=self._bearer(access_token),
            timeout=KEY_OP_TIMEOUT_SECONDS,
        )
        return _parse_backup_repository_credentials(self._check_backup_repository(response))

    def destroy_backup_repository(
        self,
        access_token: SecretStr,
        workspace_id: str,
        # Substitutable wait between the bounded delete calls (tests pass a no-op).
        wait_between_calls: Callable[[float], None] | None = None,
    ) -> None:
        """Delete the repository and everything in it, looping while the connector reports objects remaining.

        Raises :class:`ImbueCloudWorkspaceActiveError` while the workspace record is
        ACTIVE and :class:`ImbueCloudBackupRepositoryDeleteTimeoutError` when the
        bounded number of calls still leaves objects behind.
        """
        wait = wait_between_calls if wait_between_calls is not None else _wait_between_destroy_calls
        for _ in range(_REPOSITORY_DESTROY_MAX_CALLS):
            response = self._send(
                "DELETE",
                self._url(f"/backups/repositories/{quote(workspace_id, safe='')}"),
                exc_cls=ImbueCloudBackupRepositoryError,
                headers=self._bearer(access_token),
                timeout=KEY_OP_TIMEOUT_SECONDS,
            )
            body = self._check_backup_repository(response)
            if response.status_code == 200 or not bool(body.get("remaining", False)):
                return
            wait(_REPOSITORY_DESTROY_WAIT_SECONDS)
        raise ImbueCloudBackupRepositoryDeleteTimeoutError(
            f"Repository of workspace {workspace_id} still had objects after {_REPOSITORY_DESTROY_MAX_CALLS} delete calls"
        )

    def get_backup_storage_usage(self, access_token: SecretStr) -> BackupStorageUsage:
        response = self._send(
            "GET",
            self._url("/backups/usage"),
            exc_cls=ImbueCloudBackupRepositoryError,
            headers=self._bearer(access_token),
            timeout=self.timeout_seconds,
        )
        return validate_wire(BackupStorageUsage, self._check_backup_repository(response))

    def freeze_bucket(self, access_token: SecretStr, name: str) -> None:
        """Rewrite a legacy bucket's S3 key read-only (the migration's freeze; POST /buckets/{name}/freeze).

        CLEANUP: remove with the bucket routes once the legacy bucket reap has run on production.
        """
        response = self._send(
            "POST",
            self._url(f"/buckets/{name}/freeze"),
            exc_cls=ImbueCloudBucketError,
            headers=self._bearer(access_token),
            timeout=KEY_OP_TIMEOUT_SECONDS,
        )
        self._check_bucket(response)

    # Account (plan + entitlements + usage)

    def get_account(self, access_token: SecretStr) -> AccountInfo:
        """Fetch the account's plan, entitlement values, and live usage."""
        response = self._send(
            "GET",
            self._url("/account"),
            exc_cls=ImbueCloudAccountError,
            headers=self._bearer(access_token),
            # Live usage fans out to Cloudflare + LiteLLM server-side; allow
            # the same generous budget as the other multi-upstream calls.
            timeout=KEY_OP_TIMEOUT_SECONDS,
        )
        return validate_wire(AccountInfo, self._check(response, ImbueCloudAccountError))

    # Users + contacts (identity records)

    def get_user(self, access_token: SecretStr, user_id: str) -> UserIdentity:
        """Fetch one user's identity record by id; raises ImbueCloudUserNotFoundError for an unknown id."""
        response = self._send(
            "GET",
            self._url(f"/users/{quote(user_id, safe='')}"),
            exc_cls=ImbueCloudAccountError,
            headers=self._bearer(access_token),
            timeout=self.timeout_seconds,
        )
        if response.status_code == 404:
            raise ImbueCloudUserNotFoundError(f"No user with id {user_id}")
        return validate_wire(UserIdentity, self._check(response, ImbueCloudAccountError))

    def get_public_profile(self, user_id: str) -> PublicProfile:
        """Fetch a user's public profile (display name + profile picture URL) with no credentials.

        The connector answers nulls, never 404, for an id it has no profile
        row for, so this cannot tell an unknown user from one with an empty
        profile -- use :meth:`get_user` when existence matters.
        """
        response = self._send(
            "GET",
            self._url(f"/users/{quote(user_id, safe='')}/profile"),
            exc_cls=ImbueCloudAccountError,
            headers=_client_id_headers(),
            timeout=self.timeout_seconds,
        )
        return validate_wire(PublicProfile, self._check(response, ImbueCloudAccountError))

    def resolve_user_by_email(self, access_token: SecretStr, email: str) -> UserIdentity:
        """Resolve a verified email to its identity record.

        Raises ImbueCloudUserNotFoundError when no account carries that
        verified email, and ImbueCloudRateLimitedError when the caller's
        rolling lookup budget is spent (existing contacts never count).
        """
        response = self._send(
            "GET",
            self._url("/users/resolve"),
            exc_cls=ImbueCloudAccountError,
            headers=self._bearer(access_token),
            params={"email": email},
            timeout=self.timeout_seconds,
        )
        if response.status_code == 404:
            raise ImbueCloudUserNotFoundError(f"No verified account matches {email}")
        self._raise_if_rate_limited(response)
        return validate_wire(UserIdentity, self._check(response, ImbueCloudAccountError))

    def list_contacts(self, access_token: SecretStr) -> list[ContactEntry]:
        response = self._send(
            "GET",
            self._url("/contacts"),
            exc_cls=ImbueCloudAccountError,
            headers=self._bearer(access_token),
            timeout=self.timeout_seconds,
        )
        body = self._check(response, ImbueCloudAccountError)
        return parse_wire_entries(ContactEntry, body.get("contacts"), "GET /contacts", ImbueCloudAccountError)

    def add_contact(self, access_token: SecretStr, contact_user_id: str) -> ContactEntry:
        """Upsert ``contact_user_id`` into the caller's contacts; raises ImbueCloudUserNotFoundError for an unknown id."""
        response = self._send(
            "PUT",
            self._url(f"/contacts/{quote(contact_user_id, safe='')}"),
            exc_cls=ImbueCloudAccountError,
            headers=self._bearer(access_token),
            json={},
            timeout=self.timeout_seconds,
        )
        if response.status_code == 404:
            raise ImbueCloudUserNotFoundError(f"No user with id {contact_user_id}")
        return validate_wire(ContactEntry, self._check(response, ImbueCloudAccountError))

    def remove_contact(self, access_token: SecretStr, contact_user_id: str) -> None:
        response = self._send(
            "DELETE",
            self._url(f"/contacts/{quote(contact_user_id, safe='')}"),
            exc_cls=ImbueCloudAccountError,
            headers=self._bearer(access_token),
            timeout=self.timeout_seconds,
        )
        self._check(response, ImbueCloudAccountError)

    def set_account_plan(self, access_token: SecretStr, plan: str) -> dict[str, Any]:
        """Switch the account's plan; returns ``{plan_name, entitlements}``.

        Idempotent server-side (re-selecting the current plan is a no-op), so
        transport-level retries are safe.
        """
        response = self._send(
            "POST",
            self._url("/account/plan"),
            exc_cls=ImbueCloudAccountError,
            headers=self._bearer(access_token),
            json={"plan": plan},
            timeout=self.timeout_seconds,
        )
        # A 403 here is a refusal with a stated reason (the ally plan requires
        # a paid-listed email, as a plain-string detail; a guest can't switch
        # while the signup-code waitlist is on, as a structured ``waitlisted``
        # detail), not an
        # authentication failure, so surface the reason instead of letting
        # ``_check`` wrap it as "Unauthenticated". Structured quota 403s still
        # get the typed quota error first.
        if response.status_code == 403:
            self._raise_if_quota_exceeded(response)
            self._raise_if_email_not_verified(response)
            structured_detail = _detail_dict_from_response(response)
            # 'waitlisted' and 'waitlist' here are legacy synonyms for 'is a guest account'.
            if structured_detail is not None and structured_detail.get("code") == "waitlisted":
                raise ImbueCloudPlanRefusedError(
                    str(structured_detail.get("message", "This account is on the waitlist."))
                )
            try:
                detail = response.json().get("detail")
            except ValueError:
                detail = None
            if isinstance(detail, str) and detail:
                raise ImbueCloudPlanRefusedError(detail)
        return self._check(response, ImbueCloudAccountError)

    def create_storage_cleanup_grant(self, access_token: SecretStr) -> StorageCleanupGrant:
        """Request a temporary readwrite restore of storage-downgraded keys for client-side cleanup.

        Idempotent server-side (an active grant is returned as-is; an account
        with nothing downgraded gets a 'not_needed' no-op), so transport-level
        retries are safe. Raises :class:`ImbueCloudCleanupGrantBudgetError`
        when the account's failed-grant budget is exhausted.
        """
        response = self._send(
            "POST",
            self._url("/account/storage-cleanup-grant"),
            exc_cls=ImbueCloudAccountError,
            headers=self._bearer(access_token),
            # The grant measures live usage server-side (one Cloudflare call
            # per bucket), like the other multi-upstream calls.
            timeout=KEY_OP_TIMEOUT_SECONDS,
        )
        return validate_wire(StorageCleanupGrant, self._check(response, ImbueCloudAccountError))

    def recheck_storage(self, access_token: SecretStr) -> StorageRecheckResult:
        """Re-measure live storage usage and apply enforcement immediately (settling any grant).

        Idempotent server-side (re-measuring converges to the same state), so
        transport-level retries are safe.
        """
        response = self._send(
            "POST",
            self._url("/account/storage-recheck"),
            exc_cls=ImbueCloudAccountError,
            headers=self._bearer(access_token),
            timeout=KEY_OP_TIMEOUT_SECONDS,
        )
        return validate_wire(StorageRecheckResult, self._check(response, ImbueCloudAccountError))

    # Relay fleet admin (MINDS_ADMIN_KEY authenticated)

    def admin_list_relays(self, admin_api_key: SecretStr) -> list[RelayAdminInfo]:
        response = self._send(
            "GET",
            self._url("/admin/relays"),
            exc_cls=ImbueCloudShareError,
            headers=self._bearer(admin_api_key),
            timeout=self.timeout_seconds,
        )
        body = self._check(response, ImbueCloudShareError)
        relays = body.get("relays", []) if isinstance(body, dict) else body
        return parse_wire_entries(RelayAdminInfo, relays, "GET /admin/relays", ImbueCloudShareError)

    def admin_register_relay(
        self,
        admin_api_key: SecretStr,
        # None registers a fresh relay (the connector mints the id); a value
        # re-registers / revives that relay in place.
        relay_id: str | None,
        region: str,
        tunnel_endpoint: str,
        ip_address: str,
        instance_name: str,
    ) -> RelayAdminInfo:
        """Register (or update) one relay row; an idempotent upsert, safe to retry."""
        body_json: dict[str, str] = {
            "region": region,
            "tunnel_endpoint": tunnel_endpoint,
            "ip_address": ip_address,
            "instance_name": instance_name,
        }
        if relay_id:
            body_json["relay_id"] = relay_id
        response = self._send(
            "POST",
            self._url("/admin/relays"),
            exc_cls=ImbueCloudShareError,
            headers=self._bearer(admin_api_key),
            json=body_json,
            timeout=self.timeout_seconds,
        )
        return validate_wire(RelayAdminInfo, self._check(response, ImbueCloudShareError))

    def admin_retire_relay(self, admin_api_key: SecretStr, relay_id: str) -> dict[str, Any]:
        """Retire one relay (it leaves assignment, DNS, and frps auth); idempotent."""
        response = self._send(
            "DELETE",
            self._url(f"/admin/relays/{relay_id}"),
            exc_cls=ImbueCloudShareError,
            headers=self._bearer(admin_api_key),
            timeout=self.timeout_seconds,
        )
        return self._check(response, ImbueCloudShareError)

    # Account admin (email-addressed, MINDS_ADMIN_KEY authenticated)

    @staticmethod
    def _admin_account_path(email: str) -> str:
        """The /admin/accounts path segment for an email, percent-encoded.

        Email local parts may legally contain URL-reserved characters like
        ``?`` or ``#``; encoding (keeping ``@`` literal) stops them from
        splitting the URL. FastAPI decodes the path param server-side.
        """
        return f"/admin/accounts/{quote(email, safe='@')}"

    def _check_admin_account(self, response: httpx2.Response, email: str) -> dict[str, Any]:
        """``_check`` for the email-addressed account routes, with their own answers typed first.

        A 404 is the connector finding no account for the email (a finalized
        account has no identity left, so it answers this too) and maps to
        ``ImbueCloudUserNotFoundError``; a 403 ``workspaces_present`` maps to
        ``ImbueCloudWorkspacesPresentError`` before ``_check`` would read the
        403 as an authentication failure. FastAPI's bare 404 for a route this
        connector does not serve stays a connector error, so an old connector
        never reads as "no such account".
        """
        if _is_route_not_served(response):
            raise ImbueCloudConnectorError(
                "This connector does not serve this account route yet; redeploy it "
                "(Imbue-internal: `minds-admin env deploy`)."
            )
        if response.status_code == 404:
            raise ImbueCloudUserNotFoundError(f"No account found for {email}")
        self._raise_if_workspaces_present(response)
        return self._check(response, ImbueCloudAccountError)

    def admin_get_account(self, admin_api_key: SecretStr, email: str) -> AdminAccountInfo:
        response = self._send(
            "GET",
            self._url(self._admin_account_path(email)),
            exc_cls=ImbueCloudAccountError,
            headers=self._bearer(admin_api_key),
            timeout=KEY_OP_TIMEOUT_SECONDS,
        )
        return validate_wire(AdminAccountInfo, self._check_admin_account(response, email))

    def admin_set_account_plan(self, admin_api_key: SecretStr, email: str, plan: str) -> dict[str, Any]:
        # Always resets to the plan's defaults, so a retried request lands in
        # the same state (safe to retry on transport errors).
        response = self._send(
            "POST",
            self._url(f"{self._admin_account_path(email)}/plan"),
            exc_cls=ImbueCloudAccountError,
            headers=self._bearer(admin_api_key),
            json={"plan": plan},
            timeout=self.timeout_seconds,
        )
        return self._check(response, ImbueCloudAccountError)

    def admin_set_account_quota(
        self, admin_api_key: SecretStr, email: str, entitlement: str, value: float
    ) -> dict[str, Any]:
        # A plain overwrite of one entitlement value (safe to retry on
        # transport errors).
        response = self._send(
            "POST",
            self._url(f"{self._admin_account_path(email)}/quota"),
            exc_cls=ImbueCloudAccountError,
            headers=self._bearer(admin_api_key),
            json={"entitlement": entitlement, "value": value},
            timeout=self.timeout_seconds,
        )
        return self._check(response, ImbueCloudAccountError)

    # Signup codes (specs/minds-waitlist-signup-codes/spec.md)

    def admin_create_signup_code(
        self,
        admin_api_key: SecretStr,
        email: str,
        plan: str | None,
        expires_in_days: int | None,
        note: str | None,
    ) -> SignupCodeCreated:
        """Mint a signup code for the email (revoking its older active codes); the plaintext comes back once."""
        response = self._send(
            "POST",
            self._url("/admin/signup-codes"),
            exc_cls=ImbueCloudAccountError,
            headers=self._bearer(admin_api_key),
            json={"email": email, "plan": plan, "expires_in_days": expires_in_days, "note": note},
            timeout=self.timeout_seconds,
        )
        return validate_wire(SignupCodeCreated, self._check(response, ImbueCloudAccountError))

    def admin_list_signup_codes(self, admin_api_key: SecretStr, email: str | None) -> list[SignupCodeInfo]:
        """List signup codes, newest first: one email's, or every one when ``email`` is None."""
        response = self._send(
            "GET",
            self._url("/admin/signup-codes"),
            exc_cls=ImbueCloudAccountError,
            headers=self._bearer(admin_api_key),
            params={"email": email} if email else None,
            timeout=self.timeout_seconds,
        )
        return parse_wire_entries(
            SignupCodeInfo,
            self._check(response, ImbueCloudAccountError),
            "GET /admin/signup-codes",
            ImbueCloudAccountError,
        )

    def admin_revoke_signup_code(self, admin_api_key: SecretStr, code_id: str) -> dict[str, Any]:
        """Revoke one signup code by id (safe to retry: a spent code answers ``already_inactive``)."""
        response = self._send(
            "POST",
            self._url(f"/admin/signup-codes/{quote(code_id, safe='')}/revoke"),
            exc_cls=ImbueCloudAccountError,
            headers=self._bearer(admin_api_key),
            timeout=self.timeout_seconds,
        )
        return self._check(response, ImbueCloudAccountError)

    def admin_referrals_post(self, admin_api_key: SecretStr, action: str, body: dict[str, Any]) -> dict[str, Any]:
        """POST one staff referral action (its path under ``/admin/referrals/``) with its JSON body."""
        response = self._send(
            "POST",
            self._url(f"/admin/referrals/{action}"),
            exc_cls=ImbueCloudAccountError,
            headers=self._bearer(admin_api_key),
            json=body,
            timeout=self.timeout_seconds,
        )
        return self._check(response, ImbueCloudAccountError)

    def admin_get_referrals_status(self, admin_api_key: SecretStr) -> dict[str, Any]:
        """Whether referrals are paused for the tier, and the accounts and links they are paused for."""
        response = self._send(
            "GET",
            self._url("/admin/referrals/status"),
            exc_cls=ImbueCloudAccountError,
            headers=self._bearer(admin_api_key),
            timeout=self.timeout_seconds,
        )
        return self._check(response, ImbueCloudAccountError)

    def admin_list_referral_candidates(
        self, admin_api_key: SecretStr, limit: int, offset: int = 0
    ) -> ReferralCandidatePage:
        """One page of the accounts that could be granted referrals, oldest account first."""
        response = self._send(
            "GET",
            self._url("/admin/referrals/candidates"),
            exc_cls=ImbueCloudAccountError,
            headers=self._bearer(admin_api_key),
            params={"limit": limit, "offset": offset},
            timeout=self.timeout_seconds,
        )
        return validate_wire(ReferralCandidatePage, self._check(response, ImbueCloudAccountError))

    def admin_grant_referrals(self, admin_api_key: SecretStr, email: str, uses: int) -> ReferralGrant:
        """Add referrals to the account's own link (creating it), answering its open request."""
        response = self._send(
            "POST",
            self._url("/admin/referrals/grants"),
            exc_cls=ImbueCloudAccountError,
            headers=self._bearer(admin_api_key),
            json={"email": email, "uses": uses},
            timeout=self.timeout_seconds,
        )
        return validate_wire(ReferralGrant, self._check(response, ImbueCloudAccountError))

    def admin_create_referral_link(
        self, admin_api_key: SecretStr, max_uses: int, label: str | None, owner_email: str | None
    ) -> ReferralLinkInfo:
        """Create an extra referral link, owned by an account or by no one (a campaign)."""
        response = self._send(
            "POST",
            self._url("/admin/referrals/links"),
            exc_cls=ImbueCloudAccountError,
            headers=self._bearer(admin_api_key),
            json={"max_uses": max_uses, "label": label, "owner_email": owner_email},
            timeout=self.timeout_seconds,
        )
        return validate_wire(ReferralLinkInfo, self._check(response, ImbueCloudAccountError))

    def admin_list_referral_links(
        self,
        admin_api_key: SecretStr,
        email: str | None,
        query: str | None = None,
        limit: int = 50,
        before: str | None = None,
    ) -> ReferralLinkPage:
        """One page of referral links, newest first (``before`` = the previous page's ``next_cursor``)."""
        params: dict[str, str | int] = {"limit": limit}
        for key, value in (("email", email), ("q", query), ("before", before)):
            if value:
                params[key] = value
        response = self._send(
            "GET",
            self._url("/admin/referrals/links"),
            exc_cls=ImbueCloudAccountError,
            headers=self._bearer(admin_api_key),
            params=params,
            timeout=self.timeout_seconds,
        )
        return validate_wire(ReferralLinkPage, self._check(response, ImbueCloudAccountError))

    def admin_revoke_referral_link(self, admin_api_key: SecretStr, link_id: str) -> dict[str, Any]:
        """Stop a referral link admitting signups (safe to retry: answers ``already_revoked``)."""
        response = self._send(
            "POST",
            self._url(f"/admin/referrals/links/{quote(link_id, safe='')}/revoke"),
            exc_cls=ImbueCloudAccountError,
            headers=self._bearer(admin_api_key),
            timeout=self.timeout_seconds,
        )
        return self._check(response, ImbueCloudAccountError)

    def admin_list_referral_signups(
        self,
        admin_api_key: SecretStr,
        link_id: str | None,
        query: str | None = None,
        limit: int = 50,
        before: str | None = None,
    ) -> ReferralSignupPage:
        """One page of who signed up through which referral link, newest first."""
        params: dict[str, str | int] = {"limit": limit}
        for key, value in (("link_id", link_id), ("q", query), ("before", before)):
            if value:
                params[key] = value
        response = self._send(
            "GET",
            self._url("/admin/referrals/signups"),
            exc_cls=ImbueCloudAccountError,
            headers=self._bearer(admin_api_key),
            params=params,
            timeout=self.timeout_seconds,
        )
        return validate_wire(ReferralSignupPage, self._check(response, ImbueCloudAccountError))

    def admin_list_referral_requests(
        self,
        admin_api_key: SecretStr,
        include_resolved: bool,
        query: str | None = None,
        limit: int = 50,
        before: str | None = None,
        status: str | None = None,
    ) -> ReferralRequestPage:
        """One page of requests for referrals, newest first (open ones only unless ``include_resolved``)."""
        params: dict[str, str | int] = {"include_resolved": "true" if include_resolved else "false", "limit": limit}
        for key, value in (("q", query), ("before", before), ("status", status)):
            if value:
                params[key] = value
        response = self._send(
            "GET",
            self._url("/admin/referrals/requests"),
            exc_cls=ImbueCloudAccountError,
            headers=self._bearer(admin_api_key),
            params=params,
            timeout=self.timeout_seconds,
        )
        return validate_wire(ReferralRequestPage, self._check(response, ImbueCloudAccountError))

    def admin_decline_referral_request(self, admin_api_key: SecretStr, request_id: str) -> dict[str, Any]:
        """Close an open request for referrals without granting."""
        response = self._send(
            "POST",
            self._url(f"/admin/referrals/requests/{quote(request_id, safe='')}/decline"),
            exc_cls=ImbueCloudAccountError,
            headers=self._bearer(admin_api_key),
            timeout=self.timeout_seconds,
        )
        return self._check(response, ImbueCloudAccountError)

    def admin_ignore_referral_request(self, admin_api_key: SecretStr, request_id: str) -> dict[str, Any]:
        """Set an open request aside as ignored: out of the new list, neither granted nor declined."""
        response = self._send(
            "POST",
            self._url(f"/admin/referrals/requests/{quote(request_id, safe='')}/ignore"),
            exc_cls=ImbueCloudAccountError,
            headers=self._bearer(admin_api_key),
            timeout=self.timeout_seconds,
        )
        return self._check(response, ImbueCloudAccountError)

    def admin_revoke_sessions(self, admin_api_key: SecretStr, email: str) -> dict[str, Any]:
        """Revoke every SuperTokens session of the addressed account (safe to retry)."""
        response = self._send(
            "POST",
            self._url(f"{self._admin_account_path(email)}/revoke-sessions"),
            exc_cls=ImbueCloudAccountError,
            headers=self._bearer(admin_api_key),
            timeout=self.timeout_seconds,
        )
        return self._check(response, ImbueCloudAccountError)

    def admin_suspend_account(
        self, admin_api_key: SecretStr, email: str, reason: str, block_storage: bool
    ) -> dict[str, Any]:
        """Suspend the account (idempotent fan-out; re-running converges / escalates)."""
        response = self._send(
            "POST",
            self._url(f"{self._admin_account_path(email)}/suspend"),
            exc_cls=ImbueCloudAccountError,
            headers=self._bearer(admin_api_key),
            json={"reason": reason, "block_storage": block_storage},
            timeout=KEY_OP_TIMEOUT_SECONDS,
        )
        return self._check(response, ImbueCloudAccountError)

    def admin_unsuspend_account(self, admin_api_key: SecretStr, email: str) -> dict[str, Any]:
        """Lift the account's suspension (idempotent restore fan-out)."""
        response = self._send(
            "POST",
            self._url(f"{self._admin_account_path(email)}/unsuspend"),
            exc_cls=ImbueCloudAccountError,
            headers=self._bearer(admin_api_key),
            timeout=KEY_OP_TIMEOUT_SECONDS,
        )
        return self._check(response, ImbueCloudAccountError)

    def admin_delete_account(self, admin_api_key: SecretStr, email: str) -> dict[str, Any]:
        """The delete step for the addressed account (idempotent); the reaper finalizes it after the grace period."""
        response = self._send(
            "POST",
            self._url(f"{self._admin_account_path(email)}/delete"),
            exc_cls=ImbueCloudAccountError,
            headers=self._bearer(admin_api_key),
            timeout=KEY_OP_TIMEOUT_SECONDS,
        )
        return self._check_admin_account(response, email)

    def admin_finalize_account(self, admin_api_key: SecretStr, email: str) -> dict[str, Any]:
        """The finalize step, now, for an account already deleted (a 409 ``not_deleted`` otherwise)."""
        response = self._send(
            "POST",
            self._url(f"{self._admin_account_path(email)}/finalize"),
            exc_cls=ImbueCloudAccountError,
            headers=self._bearer(admin_api_key),
            timeout=KEY_OP_TIMEOUT_SECONDS,
        )
        return self._check_admin_account(response, email)

    def admin_reset_master_password(self, admin_api_key: SecretStr, email: str) -> dict[str, Any]:
        """Support's reset of a lost master password: delete the account's key bundle and strip its sealed blobs.

        Answers what was discarded (``bundle_deleted``, ``records_stripped``,
        ``documents_stripped``). A repeat answers zeros, so the request is
        not sent again after a transport error that may have followed its
        arrival: the retry's zeros would hide what the first attempt discarded.
        """
        response = self._send(
            "POST",
            self._url(f"{self._admin_account_path(email)}/reset-master-password"),
            exc_cls=ImbueCloudAccountError,
            idempotent=False,
            headers=self._bearer(admin_api_key),
            timeout=KEY_OP_TIMEOUT_SECONDS,
        )
        return self._check_admin_account(response, email)

    def admin_start_workspace(self, admin_api_key: SecretStr, host_db_id: str) -> dict[str, Any]:
        """Operator start of one stopped workspace (idempotent, like the owner start; no quota check)."""
        response = self._send(
            "POST",
            self._url(f"/admin/workspaces/{host_db_id}/start"),
            exc_cls=ImbueCloudConnectorError,
            headers=self._bearer(admin_api_key),
            timeout=self.timeout_seconds,
        )
        return self._check(response, ImbueCloudConnectorError)

    def admin_resize_machine(
        self,
        admin_api_key: SecretStr,
        host_db_id: str,
        target_memory_units: int | None,
        target_disk_gb: int | None,
    ) -> dict[str, Any]:
        """Operator resize of any machine (applied at its next start); returns the recorded sizes.

        The owner route's validation without its ownership and quota checks,
        refused on a 400/409 as :meth:`resize_machine` is: with the connector's
        own sentence.
        """
        response = self._send(
            "POST",
            self._url(f"/admin/machines/{host_db_id}/resize"),
            exc_cls=ImbueCloudConnectorError,
            headers=self._bearer(admin_api_key),
            json=_resize_request_body(target_memory_units, target_disk_gb),
            timeout=self.timeout_seconds,
        )
        if _is_route_not_served(response):
            raise ImbueCloudConnectorError(
                "This connector does not serve machine resizing yet; redeploy it "
                "(Imbue-internal: `minds-admin env deploy`)."
            )
        if response.status_code in (400, 409):
            raise ImbueCloudConnectorError(_detail_from_response(response))
        return self._check(response, ImbueCloudConnectorError)

    def admin_stop_workspace(
        self, admin_api_key: SecretStr, host_db_id: str, kind: WorkspaceStopKind
    ) -> dict[str, Any]:
        """Operator force-stop of one workspace with the given stop kind (idempotent on the transition).

        ``kind`` is ``maintenance`` (an operator hold), ``idle`` (the user may
        start it), ``suspension`` or ``retired`` (never started again); a row
        already stopping or stopped takes the kind without a new transition.
        """
        response = self._send(
            "POST",
            self._url(f"/admin/workspaces/{host_db_id}/stop"),
            exc_cls=ImbueCloudConnectorError,
            headers=self._bearer(admin_api_key),
            json={"kind": kind.value},
            timeout=self.timeout_seconds,
        )
        return self._check(response, ImbueCloudConnectorError)

    def admin_set_workspace_stop_kind(
        self, admin_api_key: SecretStr, host_db_id: str, kind: WorkspaceStopKind
    ) -> dict[str, Any]:
        """Change the kind of a stopping or stopped workspace's stop.

        Raises ``WorkspaceStopKindRouteUnavailableError`` against a connector
        that predates stop kinds (it has no such route) and
        ``WorkspaceHasNoStopError`` for a workspace that is not stopping or
        stopped (the connector's 409: nothing to describe). Both are the
        answers a caller probing the connector for stop-kind support reads.
        """
        response = self._send(
            "POST",
            self._url(f"/admin/workspaces/{host_db_id}/stop-kind"),
            exc_cls=ImbueCloudConnectorError,
            headers=self._bearer(admin_api_key),
            json={"kind": kind.value},
            timeout=self.timeout_seconds,
        )
        if _is_route_not_served(response):
            raise WorkspaceStopKindRouteUnavailableError(
                "This connector does not serve workspace stop kinds yet (migration 042); redeploy it "
                "(Imbue-internal: `minds-admin env deploy`)."
            )
        if response.status_code == 409:
            raise WorkspaceHasNoStopError(_detail_from_response(response))
        return self._check(response, ImbueCloudConnectorError)

    def admin_run_r2_sweep(self, admin_api_key: SecretStr, email: str | None) -> dict[str, Any]:
        """Run one R2 storage-quota sweep pass on demand; ``email`` scopes it to one account.

        The sweep converges to the same state however often it runs, so
        transport-level retries are safe.
        """
        params = {"email": email} if email else None
        response = self._send(
            "POST",
            self._url("/admin/sweep/r2"),
            exc_cls=ImbueCloudAccountError,
            headers=self._bearer(admin_api_key),
            params=params,
            # A full pass fans out to Cloudflare per over-quota account.
            timeout=KEY_OP_TIMEOUT_SECONDS,
        )
        return self._check(response, ImbueCloudAccountError)

    def admin_run_share_retirement_sweep(self, admin_api_key: SecretStr, dry_run: bool) -> dict[str, Any]:
        """Run one share retirement sweep pass on demand (operator tool + deployment tests).

        ``dry_run`` lists every active share with the verdict it would get
        (``live``, ``retired``, ``unmatched``) and retires nothing.
        """
        response = self._send(
            "POST",
            self._url("/admin/sweep/share-retirement"),
            exc_cls=ImbueCloudAccountError,
            headers=self._bearer(admin_api_key),
            params={"dry_run": "1"} if dry_run else None,
            timeout=ADMIN_SWEEP_TIMEOUT_SECONDS,
        )
        return self._check(response, ImbueCloudAccountError)

    def admin_push_backup_entitlements(self, admin_api_key: SecretStr, email: str) -> dict[str, Any]:
        """Re-push one account's storage quota and mode to the backup store (operator repair for a missed push)."""
        response = self._send(
            "POST",
            self._url(f"{self._admin_account_path(email)}/backup-entitlements"),
            exc_cls=ImbueCloudAccountError,
            headers=self._bearer(admin_api_key),
            timeout=KEY_OP_TIMEOUT_SECONDS,
        )
        return self._check(response, ImbueCloudAccountError)

    def admin_run_legacy_bucket_sweep(self, admin_api_key: SecretStr, dry_run: bool) -> dict[str, Any]:
        """Run one legacy-bucket reap pass on demand (operator tool; specs/backup-store section 5).

        ``dry_run`` lists every legacy bucket with the action a pass would take
        and deletes nothing. A real pass empties buckets through Cloudflare and
        can run long, hence the sweep timeout.
        """
        response = self._send(
            "POST",
            self._url("/admin/sweep/legacy-buckets"),
            exc_cls=ImbueCloudAccountError,
            headers=self._bearer(admin_api_key),
            params={"dry_run": "1"} if dry_run else None,
            timeout=ADMIN_SWEEP_TIMEOUT_SECONDS,
        )
        return self._check(response, ImbueCloudAccountError)

    def admin_run_lease_record_sweep(
        self, admin_api_key: SecretStr, dry_run: bool, grace_seconds: float | None
    ) -> dict[str, Any]:
        """Run one lease-vs-record sweep pass on demand (operator tool + deployment tests).

        ``dry_run`` reports the verdicts and reap candidates without releasing
        anything; ``grace_seconds`` overrides the tombstone grace window.
        """
        params: dict[str, str] = {}
        if dry_run:
            params["dry_run"] = "1"
        if grace_seconds is not None:
            params["grace_seconds"] = str(grace_seconds)
        response = self._send(
            "POST",
            self._url("/admin/sweep/lease-records"),
            exc_cls=ImbueCloudAccountError,
            headers=self._bearer(admin_api_key),
            params=params or None,
            timeout=ADMIN_SWEEP_TIMEOUT_SECONDS,
        )
        return self._check(response, ImbueCloudAccountError)

    def admin_run_default_key_rotation_sweep(
        self,
        admin_api_key: SecretStr,
        # The ``next_after_user_id`` of the batch before; None for the first batch.
        after_user_id: str | None,
        # How many accounts the batch takes up; None for the connector's default.
        limit: int | None,
    ) -> DefaultKeyRotationSweepBatch:
        """Run one batch of the default-key rotation sweep (operator tool).

        The connector seals again, under each account's current default key,
        every record part that is under its previous one. A batch that is
        repeated seals nothing again, so transport-level retries are safe.
        Raises :class:`ImbueCloudDefaultKeyRotationNotInProgressError` when
        the connector is not between two secrets.
        """
        params: dict[str, str] = {}
        if after_user_id is not None:
            params["after_user_id"] = after_user_id
        if limit is not None:
            params["limit"] = str(limit)
        response = self._send(
            "POST",
            self._url("/admin/sweep/default-key-rotation"),
            exc_cls=ImbueCloudSyncError,
            headers=self._bearer(admin_api_key),
            params=params or None,
            timeout=ADMIN_SWEEP_TIMEOUT_SECONDS,
        )
        if _is_route_not_served(response):
            raise ImbueCloudConnectorError(
                "This connector does not serve the default-key rotation sweep yet; redeploy it "
                "(Imbue-internal: `minds-admin env deploy`)."
            )
        if response.status_code == 409:
            code, message, _detail = _structured_conflict_detail(response)
            if code == ImbueCloudDefaultKeyRotationNotInProgressError.code:
                raise ImbueCloudDefaultKeyRotationNotInProgressError(message)
        return validate_wire(DefaultKeyRotationSweepBatch, self._check(response, ImbueCloudSyncError))

    # Workspace sync (records + account key bundle + the account's data key)

    def list_sync_records(self, access_token: SecretStr) -> list[SyncWorkspaceRecord]:
        return list(self.list_sync_records_with_shares(access_token).records)

    def list_sync_records_with_shares(self, access_token: SecretStr) -> SyncRecordsListing:
        """The caller's records plus the workspace ids of their active shares (empty against an older connector)."""
        response = self._send(
            "GET",
            self._url("/sync/records"),
            exc_cls=ImbueCloudSyncError,
            headers=self._bearer(access_token),
            timeout=self.timeout_seconds,
        )
        body = self._check(response, ImbueCloudSyncError)
        records = body.get("records", []) if isinstance(body, dict) else body
        raw_shared_agent_ids = body.get("shared_agent_ids", []) if isinstance(body, dict) else []
        if not isinstance(raw_shared_agent_ids, list):
            raise ImbueCloudSyncError(
                f"GET /sync/records: expected shared_agent_ids to be a JSON list, got {type(raw_shared_agent_ids).__name__}"
            )
        # Absent (an older connector) or null (the connector could not compute it) both mean no match set.
        raw_matches = body.get("shared_with_me_matches") if isinstance(body, dict) else None
        return SyncRecordsListing(
            records=tuple(parse_wire_entries(SyncWorkspaceRecord, records, "GET /sync/records", ImbueCloudSyncError)),
            shared_agent_ids=tuple(str(agent_id) for agent_id in raw_shared_agent_ids),
            shared_with_me_matches=(
                _parse_shared_with_me_matches(raw_matches, "GET /sync/records", ImbueCloudSyncError)
                if raw_matches is not None
                else None
            ),
        )

    def put_sync_record(self, access_token: SecretStr, record: SyncWorkspaceRecord) -> SyncWorkspaceRecord:
        """Push one record (CAS on revision); returns the stored row after the write.

        Only the fields ``record`` was given are sent, so the connector keeps
        its stored value for every other one (a field given as null is cleared).

        A :class:`SyncWorkspaceRecordPush` also sends the ``sealing_key_check``
        it names.

        A 409 raises a typed error: the structured ``record_format_too_new``
        refusal raises :class:`ImbueCloudRecordFormatTooNewError` (terminal --
        the stored row was written at a newer record format, so retrying
        cannot succeed until the client updates), carrying the stored row;
        ``key_not_current`` raises :class:`ImbueCloudKeyNotCurrentError` and
        ``master_password_required`` raises
        :class:`ImbueCloudMasterPasswordRequiredError` (the encrypted part
        does not fit the account's data key); any other 409 raises
        :class:`ImbueCloudSyncConflictError`, carrying the server's current
        row for a revision conflict so the caller can merge and retry.
        """
        body_json = record.model_dump(mode="json", exclude_unset=True)
        response = self._send(
            "PUT",
            self._url(f"/sync/records/by-workspace/{record.agent_id}"),
            exc_cls=ImbueCloudSyncError,
            headers=self._bearer(access_token),
            json=body_json,
            timeout=self.timeout_seconds,
        )
        if response.status_code == 404:
            # CLEANUP: drop this fallback once every supported connector serves
            # the workspace-keyed sync routes (a 404 here can only be a server
            # from before they existed -- the route itself never 404s).
            response = self._send(
                "PUT",
                self._url(f"/sync/records/{record.host_id}"),
                exc_cls=ImbueCloudSyncError,
                headers=self._bearer(access_token),
                json=body_json,
                timeout=self.timeout_seconds,
            )
        if response.status_code == 409:
            _raise_if_data_key_refused(response)
            code, message, detail = _structured_conflict_detail(response)
            stored_record = _stored_row_of(detail)
            if code == "record_format_too_new":
                raise ImbueCloudRecordFormatTooNewError(message, stored_record)
            raise ImbueCloudSyncConflictError(message, stored_record)
        body = self._check(response, ImbueCloudSyncError)
        return validate_wire(SyncWorkspaceRecord, body)

    def delete_sync_record(self, access_token: SecretStr, host_id: str) -> None:
        """Remove one workspace record by its current host id (disassociation; idempotent).

        Refused with 409 ``lease_active`` while the workspace still holds a
        pool lease; destroying the workspace is what releases the lease.
        """
        response = self._send(
            "DELETE",
            self._url(f"/sync/records/{host_id}"),
            exc_cls=ImbueCloudSyncError,
            headers=self._bearer(access_token),
            timeout=self.timeout_seconds,
        )
        self._check(response, ImbueCloudSyncError)

    def delete_sync_record_by_workspace(self, access_token: SecretStr, workspace_id: str) -> None:
        """Remove one workspace record by its workspace id (disassociation; idempotent).

        Refused with 409 ``lease_active`` while the workspace still holds a
        pool lease; destroying the workspace is what releases the lease.
        Against a connector from before the workspace-keyed routes, resolves
        the workspace's current host id through the record listing and deletes
        by host instead.
        """
        response = self._send(
            "DELETE",
            self._url(f"/sync/records/by-workspace/{workspace_id}"),
            exc_cls=ImbueCloudSyncError,
            headers=self._bearer(access_token),
            timeout=self.timeout_seconds,
        )
        if response.status_code == 404:
            # CLEANUP: drop this fallback once every supported connector serves
            # the workspace-keyed sync routes. The listing round-trip is the
            # only way to recover the host coordinate the old route needs.
            for record in self.list_sync_records(access_token):
                if record.agent_id == workspace_id:
                    self.delete_sync_record(access_token, record.host_id)
                    return
            return
        self._check(response, ImbueCloudSyncError)

    def retire_sync_record_by_workspace(self, access_token: SecretStr, workspace_id: str) -> bool:
        """Retire one workspace record the way a lease release does; returns whether it was kept as a tombstone.

        A record holding anything to recover becomes a tombstone (backups stay
        restorable through the retention window); an untouched stub is deleted.
        Refused with 409 ``lease_active`` while the workspace still holds a
        pool lease. A connector without the route answers 404, which raises:
        the record is never deleted in its place.
        """
        response = self._send(
            "POST",
            self._url(f"/sync/records/by-workspace/{workspace_id}/retire"),
            exc_cls=ImbueCloudSyncError,
            headers=self._bearer(access_token),
            timeout=self.timeout_seconds,
        )
        return self._check(response, ImbueCloudSyncError).get("status") == "retired"

    def scrub_sync_secrets(self, access_token: SecretStr) -> int:
        """Strip every client-encrypted blob of the account server-side; returns how many records were scrubbed.

        The connector clears the records' ``encrypted_secrets`` and the
        account documents' ``encrypted_payload`` in one call; the count covers
        the records only.
        """
        response = self._send(
            "POST",
            self._url("/sync/scrub-secrets"),
            exc_cls=ImbueCloudSyncError,
            headers=self._bearer(access_token),
            timeout=self.timeout_seconds,
        )
        body = self._check(response, ImbueCloudSyncError)
        return int(body.get("scrubbed", 0))

    def get_key_bundle(self, access_token: SecretStr) -> SyncKeyBundle | None:
        """Fetch the account's password-wrapped key bundle, or None when none is stored."""
        response = self._send(
            "GET",
            self._url("/sync/bundle"),
            exc_cls=ImbueCloudSyncError,
            headers=self._bearer(access_token),
            timeout=self.timeout_seconds,
        )
        if response.status_code == 404:
            return None
        body = self._check(response, ImbueCloudSyncError)
        return validate_wire(SyncKeyBundle, body)

    def put_key_bundle(
        self,
        access_token: SecretStr,
        bundle: SyncKeyBundle,
        # Store the bundle only when the account has none yet.
        is_create_only: bool = False,
        # Base64 of the wrapped key the stored bundle must still hold for this one to replace it.
        expected_wrapped_dek: str | None = None,
    ) -> None:
        """Store the account's key bundle: replace it outright, or only under one of the two conditions.

        ``is_create_only`` raises :class:`ImbueCloudKeyBundleExistsError` when
        a bundle is already stored. ``expected_wrapped_dek`` raises
        :class:`ImbueCloudKeyBundleChangedError` when the stored bundle wraps
        another key, or none is stored. The connector refuses a request that
        gives both conditions.

        A conditional write is not sent again after a transport error that
        may have followed its arrival: the retry would meet what its own first
        attempt stored and be refused.
        """
        params: dict[str, str] = {}
        if is_create_only:
            params["if_absent"] = "true"
        if expected_wrapped_dek is not None:
            params["if_wrapped_dek"] = expected_wrapped_dek
        response = self._send(
            "PUT",
            self._url("/sync/bundle"),
            exc_cls=ImbueCloudSyncError,
            idempotent=not params,
            headers=self._bearer(access_token),
            params=params or None,
            json=bundle.model_dump(mode="json"),
            timeout=self.timeout_seconds,
        )
        _raise_if_data_key_refused(response)
        self._check(response, ImbueCloudSyncError)

    def delete_key_bundle(self, access_token: SecretStr) -> None:
        response = self._send(
            "DELETE",
            self._url("/sync/bundle"),
            exc_cls=ImbueCloudSyncError,
            headers=self._bearer(access_token),
            timeout=self.timeout_seconds,
        )
        self._check(response, ImbueCloudSyncError)

    def get_default_key(self, access_token: SecretStr) -> SyncDefaultKey:
        """Fetch the account's default key: its data key while it has no master password.

        The connector answers it whether or not the account has a key bundle.
        Raises :class:`ImbueCloudDefaultKeyUnavailableError` when the
        connector holds no secret to derive the key from.
        """
        response = self._send(
            "GET",
            self._url("/sync/default-key"),
            exc_cls=ImbueCloudSyncError,
            headers=self._bearer(access_token),
            timeout=self.timeout_seconds,
        )
        if response.status_code == 503:
            detail = _detail_dict_from_response(response)
            if detail is not None and detail.get("code") == ImbueCloudDefaultKeyUnavailableError.code:
                raise ImbueCloudDefaultKeyUnavailableError(
                    str(detail.get("message", "The connector cannot derive the account's default key."))
                )
        body = self._check(response, ImbueCloudSyncError)
        return _parse_sync_answer(SyncDefaultKey, body, "GET /sync/default-key")

    def list_sealed_blobs(self, access_token: SecretStr) -> SyncSealedBlobs:
        """Every record and every document of the account that holds a sealed blob, which is what a rekey must list."""
        response = self._send(
            "GET",
            self._url("/sync/sealed-blobs"),
            exc_cls=ImbueCloudSyncError,
            headers=self._bearer(access_token),
            timeout=self.timeout_seconds,
        )
        body = self._check(response, ImbueCloudSyncError)
        return _parse_sync_answer(SyncSealedBlobs, body, "GET /sync/sealed-blobs")

    def rekey_account(self, access_token: SecretStr, request: SyncRekeyRequest) -> SyncRekeyResult:
        """Change the account's data key: replace its bundle and every sealed blob together, or change nothing.

        Returns the rows whose blob was replaced, each at its new revision.
        A 409 raises a typed error, in the order the connector judges them:
        :class:`ImbueCloudKeyBundleChangedError` (the stored bundle is not the
        one ``expected_wrapped_dek`` names),
        :class:`ImbueCloudKeyNotCurrentError` (``sealing_key_check`` names a
        key other than the one the request leaves the account with),
        :class:`ImbueCloudSealedBlobsChangedError` (the request does not list
        the account's sealed blobs at their stored revisions; it names the
        rows that differ), and :class:`ImbueCloudMasterPasswordRequiredError`
        (the request leaves the account with no bundle while it holds what
        only a master password may protect; it names those rows).

        ``sealing_key_check`` is sent only when the request names a key; the
        connector compares nothing for a request that names none.

        The request is not sent again after a transport error that may have
        followed its arrival: the retry would meet what its own first attempt
        stored and be refused as if another client had changed the key.
        """
        response = self._send(
            "POST",
            self._url("/sync/rekey"),
            exc_cls=ImbueCloudSyncError,
            idempotent=False,
            headers=self._bearer(access_token),
            json=request.model_dump(
                mode="json", exclude={"sealing_key_check"} if request.sealing_key_check is None else None
            ),
            timeout=KEY_OP_TIMEOUT_SECONDS,
        )
        _raise_if_data_key_refused(response)
        body = self._check(response, ImbueCloudSyncError)
        return _parse_sync_answer(SyncRekeyResult, body, "POST /sync/rekey")

    # Account documents (per-account synced documents, e.g. connections)

    def list_sync_documents(self, access_token: SecretStr, kind: str) -> list[SyncDocument]:
        """Every document of one kind for the account, tombstones included."""
        response = self._send(
            "GET",
            self._url(f"/sync/documents/{quote(kind, safe='')}"),
            exc_cls=ImbueCloudSyncError,
            headers=self._bearer(access_token),
            timeout=self.timeout_seconds,
        )
        body = self._check(response, ImbueCloudSyncError)
        return parse_wire_entries(
            SyncDocument, body.get("documents", []), f"GET /sync/documents/{kind}", ImbueCloudSyncError
        )

    def put_sync_document(self, access_token: SecretStr, document: SyncDocument) -> SyncDocument:
        """Push one document (insert at revision 1, else CAS on revision); returns the stored row.

        Only the fields explicitly set on ``document`` ride the request, so an
        ``encrypted_payload`` that was never set gets the server's
        preserve-on-absent behavior while an explicit ``None`` clears it. A
        :class:`SyncDocumentPush` also sends the ``sealing_key_check`` it
        names. A 409 raises a typed error: ``document_format_too_new``
        raises :class:`ImbueCloudRecordFormatTooNewError` (terminal until the
        client updates), carrying the stored row; ``document_limit_exceeded``
        raises :class:`ImbueCloudDocumentLimitError`; ``key_not_current``
        raises :class:`ImbueCloudKeyNotCurrentError` and
        ``master_password_required`` raises
        :class:`ImbueCloudMasterPasswordRequiredError` (the payload does not
        fit the account's data key); and a revision conflict raises
        :class:`ImbueCloudSyncConflictError` carrying the server's current row
        (``None`` when the push tried to insert at a revision other than 1).
        """
        response = self._send(
            "PUT",
            self._url(f"/sync/documents/{quote(document.kind, safe='')}/{quote(document.doc_id, safe='')}"),
            exc_cls=ImbueCloudSyncError,
            headers=self._bearer(access_token),
            json=document.model_dump(mode="json", exclude_unset=True),
            timeout=self.timeout_seconds,
        )
        if response.status_code == 409:
            _raise_if_data_key_refused(response)
            code, message, detail = _structured_conflict_detail(response)
            stored_record = _stored_row_of(detail)
            if code == "document_format_too_new":
                raise ImbueCloudRecordFormatTooNewError(message, stored_record)
            if code == "document_limit_exceeded":
                limit = detail.get("limit") if detail is not None else None
                raise ImbueCloudDocumentLimitError(message, limit=limit if isinstance(limit, int) else None)
            raise ImbueCloudSyncConflictError(message, stored_record)
        body = self._check(response, ImbueCloudSyncError)
        return validate_wire(SyncDocument, body)

    def delete_sync_document(self, access_token: SecretStr, kind: str, doc_id: str) -> SyncDocument:
        """Tombstone one document (idempotent) and return the stored tombstone.

        Raises :class:`ImbueCloudDocumentNotFoundError` when the account holds
        no such document (a structured 404); a bare 404 means a connector too
        old for the documents routes and raises :class:`ImbueCloudSyncError`.
        """
        response = self._send(
            "DELETE",
            self._url(f"/sync/documents/{quote(kind, safe='')}/{quote(doc_id, safe='')}"),
            exc_cls=ImbueCloudSyncError,
            headers=self._bearer(access_token),
            timeout=self.timeout_seconds,
        )
        if response.status_code == 404:
            detail = _detail_dict_from_response(response)
            if detail is not None and detail.get("code") == "document_not_found":
                structured_message = detail.get("message")
                raise ImbueCloudDocumentNotFoundError(
                    structured_message if isinstance(structured_message, str) else f"no document {kind}/{doc_id}"
                )
        body = self._check(response, ImbueCloudSyncError)
        return validate_wire(SyncDocument, body)

    # Paid lists (admin-key authenticated)
    #
    # These take the fixed admin API key (NOT a SuperTokens
    # session token); the connector authenticates them against
    # ``MINDS_ADMIN_KEY`` and rejects user tokens.

    def _list_paid_entries(
        self, admin_api_key: SecretStr, path: str, value_key: str, paid_only: bool
    ) -> list[PaidListEntry]:
        response = httpx2.get(
            self._url(path),
            headers=self._bearer(admin_api_key),
            params={"paid_only": "true" if paid_only else "false"},
            timeout=self.timeout_seconds,
            follow_redirects=True,
        )
        body = self._check(response, ImbueCloudPaidListError)
        if not isinstance(body, list):
            raise ImbueCloudPaidListError(f"GET {path}: expected a JSON list, got {type(body).__name__}")
        entries: list[PaidListEntry] = []
        for entry in body:
            if not isinstance(entry, dict):
                logger.warning("Skipped a non-object paid-list entry from GET {}: {!r}", path, entry)
                continue
            entries.append(_parse_paid_list_entry(entry, value_key))
        return entries

    def _post_paid_entry(self, admin_api_key: SecretStr, path: str, value: str) -> dict[str, Any]:
        response = httpx2.post(
            self._url(path),
            headers=self._bearer(admin_api_key),
            json={"value": value},
            timeout=self.timeout_seconds,
            follow_redirects=True,
        )
        return self._check(response, ImbueCloudPaidListError)

    def list_paid_domains(self, admin_api_key: SecretStr, paid_only: bool) -> list[PaidListEntry]:
        return self._list_paid_entries(admin_api_key, "/paid/domains", "domain", paid_only)

    def add_paid_domain(self, admin_api_key: SecretStr, domain: str) -> dict[str, Any]:
        return self._post_paid_entry(admin_api_key, "/paid/domains/add", domain)

    def remove_paid_domain(self, admin_api_key: SecretStr, domain: str) -> dict[str, Any]:
        return self._post_paid_entry(admin_api_key, "/paid/domains/remove", domain)

    def list_paid_emails(self, admin_api_key: SecretStr, paid_only: bool) -> list[PaidListEntry]:
        return self._list_paid_entries(admin_api_key, "/paid/emails", "email", paid_only)

    def add_paid_email(self, admin_api_key: SecretStr, email: str) -> dict[str, Any]:
        return self._post_paid_entry(admin_api_key, "/paid/emails/add", email)

    def remove_paid_email(self, admin_api_key: SecretStr, email: str) -> dict[str, Any]:
        return self._post_paid_entry(admin_api_key, "/paid/emails/remove", email)


def create_litellm_key_rotating_on_exists(
    client: ImbueCloudConnectorClient,
    access_token: SecretStr,
    key_alias: str,
    max_budget: float | None,
    budget_duration: str | None,
    metadata: dict[str, str] | None,
) -> LiteLLMKeyMaterial:
    """Create a LiteLLM key, rotating (delete + re-create) when ``key_alias`` is taken.

    LiteLLM enforces globally-unique aliases and never re-reveals a minted
    secret, so a caller with a deterministic alias (e.g. one key per
    workspace) would otherwise dead-end forever once the alias exists -- for
    example after a create whose response was lost in flight. The whole
    list -> delete -> re-create fallback runs inside this one process, so a
    caller shelling out to the CLI pays a single process boot for the entire
    rotation. Rotation invalidates the key previously issued for the alias.
    """
    try:
        return client.create_litellm_key(
            access_token=access_token,
            key_alias=key_alias,
            max_budget=max_budget,
            budget_duration=budget_duration,
            metadata=metadata,
        )
    except ImbueCloudKeyError as exc:
        # Substring-matched against LiteLLM's unique-alias rejection; any
        # other create failure propagates untouched.
        if f"alias '{key_alias}' already exists" not in str(exc):
            raise
        logger.debug("Key alias {} already exists; rotating it", key_alias)
    existing_keys = client.list_litellm_keys(access_token)
    matching_tokens = [key.token for key in existing_keys if key.key_alias == key_alias and key.token]
    if not matching_tokens:
        raise ImbueCloudKeyError(
            f"Key alias '{key_alias}' is already taken, but no key with that alias is listable under this account"
        )
    for existing_token in matching_tokens:
        client.delete_litellm_key(access_token, existing_token)
    return client.create_litellm_key(
        access_token=access_token,
        key_alias=key_alias,
        max_budget=max_budget,
        budget_duration=budget_duration,
        metadata=metadata,
    )


def _raise_if_shared_with_me_unavailable(response: httpx2.Response) -> None:
    """A connector from before the recipient's side of sharing: the feature is absent, not failing."""
    if _is_route_not_served(response):
        raise ImbueCloudShareRefusedError(
            SHARED_WITH_ME_UNAVAILABLE_CODE, "The connector does not list what is shared with the account yet"
        )


@pure
def _resize_request_body(target_memory_units: int | None, target_disk_gb: int | None) -> dict[str, int]:
    """The resize body, holding only the dimensions being changed (an omitted one stays as it is)."""
    body: dict[str, int] = {}
    if target_memory_units is not None:
        body["target_memory_units"] = target_memory_units
    if target_disk_gb is not None:
        body["target_disk_gb"] = target_disk_gb
    return body


def _is_route_not_served(response: httpx2.Response) -> bool:
    """Whether ``response`` is FastAPI's fixed answer for a route this connector does not have.

    An older connector answers an unknown path with 404 "Not Found" (or 405
    "Method Not Allowed" for a method mismatch) and no other detail. A modern
    connector's own 404 carries a specific detail (e.g. "No such workspace"
    when the row was released concurrently) and is not this shape, so it
    falls through to the caller's normal error mapping instead of
    masquerading as a missing endpoint.
    """
    if response.status_code not in (404, 405):
        return False
    try:
        body = response.json()
    except ValueError:
        body = None
    detail = body.get("detail") if isinstance(body, dict) else None
    return detail is None or detail in ("Not Found", "Method Not Allowed")


def _wait_between_destroy_calls(seconds: float) -> None:
    threading.Event().wait(timeout=seconds)


def _parse_backup_repository_credentials(body: object) -> BackupRepositoryCredentials:
    """Parse a repository's credentials, raising an error that quotes nothing of an answer it cannot read.

    The answer holds the repository's token, and pydantic's own error quotes what it was given.
    """
    try:
        return validate_wire(BackupRepositoryCredentials, body)
    except ValidationError as e:
        raise ImbueCloudBackupRepositoryError(
            "Connector answered no backup repository credentials this client can read: "
            f"{describe_problems_without_values(e)}"
        ) from None


def _detail_from_response(response: httpx2.Response) -> str:
    """Extract the connector's ``detail`` error message, falling back to the raw body."""
    try:
        body = response.json()
    except ValueError:
        return response.text[:300]
    if isinstance(body, dict):
        detail = body.get("detail")
        if isinstance(detail, str):
            return detail
        if detail is not None:
            return str(detail)
    return response.text[:300]


def _parse_shared_with_me_matches(
    raw_matches: object, route: str, error_cls: type[ImbueCloudError]
) -> tuple[SharedWithMeMatch, ...]:
    """The match set a listing or the records pull carries; a schema break never reads as an empty set."""
    if not isinstance(raw_matches, list):
        raise error_cls(f"{route}: expected a JSON list of shared-with-me matches")
    return tuple(parse_wire_entries(SharedWithMeMatch, raw_matches, route, error_cls))


def _refusal_entries_of(detail: Mapping[str, Any] | None) -> list[dict[str, str]]:
    """The ``refusals`` a ``grants_refused`` detail carries: one string-valued object per refused entry."""
    raw = detail.get("refusals") if detail is not None else None
    if not isinstance(raw, list):
        return []
    return [{str(key): str(value) for key, value in entry.items()} for entry in raw if isinstance(entry, dict)]


def _detail_dict_from_response(response: httpx2.Response) -> dict[str, Any] | None:
    """Extract the connector's structured ``detail`` dict, or None when the body has no such shape."""
    try:
        payload = response.json()
    except ValueError as exc:
        logger.debug("Response body of {} is not JSON: {}", response.status_code, exc)
        return None
    detail = payload.get("detail") if isinstance(payload, dict) else None
    return detail if isinstance(detail, dict) else None


def _structured_conflict_detail(response: httpx2.Response) -> tuple[str | None, str, dict[str, Any] | None]:
    """The ``(code, message, detail)`` of a sync push's 409.

    ``message`` prefers the detail's structured ``message`` over the raw
    detail text, which for a dict detail is the repr of the whole payload
    (embedded stored row included). ``code`` is None for a 409 that carries
    no structured code; ``detail`` is the whole dict for callers that need
    more of it (``stored``, ``limit``).
    """
    detail_message = _detail_from_response(response)
    detail = _detail_dict_from_response(response)
    code = detail.get("code") if detail is not None else None
    structured_message = detail.get("message") if detail is not None else None
    message = structured_message if isinstance(structured_message, str) else detail_message
    return (code if isinstance(code, str) else None), message, detail


def _stored_row_of(detail: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """The server's current row a sync push's 409 carries under ``stored``, or None when it carries none."""
    stored = detail.get("stored") if detail is not None else None
    return stored if isinstance(stored, dict) else None


def _named_sealed_blobs_of(detail: Mapping[str, Any] | None) -> tuple[list[str], list[tuple[str, str]]]:
    """The rows a sealed-blob refusal names: workspace ids under ``records``, ``(kind, doc_id)`` pairs under ``documents``.

    A refusal of a record or document write names none and has neither
    member. An entry of another shape is skipped with a warning.
    """
    raw_records = detail.get("records") if detail is not None else None
    raw_documents = detail.get("documents") if detail is not None else None
    workspace_ids: list[str] = []
    for record_entry in raw_records if isinstance(raw_records, list) else []:
        workspace_id = record_entry.get("workspace_id") if isinstance(record_entry, dict) else None
        if isinstance(workspace_id, str):
            workspace_ids.append(workspace_id)
        else:
            logger.warning("Skipped an unreadable record entry of a sealed-blob refusal: {!r}", record_entry)
    document_keys: list[tuple[str, str]] = []
    for document_entry in raw_documents if isinstance(raw_documents, list) else []:
        kind = document_entry.get("kind") if isinstance(document_entry, dict) else None
        doc_id = document_entry.get("doc_id") if isinstance(document_entry, dict) else None
        if isinstance(kind, str) and isinstance(doc_id, str):
            document_keys.append((kind, doc_id))
        else:
            logger.warning("Skipped an unreadable document entry of a sealed-blob refusal: {!r}", document_entry)
    return workspace_ids, document_keys


def _raise_if_data_key_refused(response: httpx2.Response) -> None:
    """Raise the typed error of a 409 the connector answers over the account's data key; return for any other answer.

    Shared by every sync write that can meet one: a record or document push
    (``key_not_current``, ``master_password_required``), a conditional bundle
    write (``bundle_exists``, ``bundle_changed``), and a rekey
    (``bundle_changed``, ``key_not_current``, ``blobs_changed``,
    ``master_password_required``).
    """
    if response.status_code != 409:
        return
    code, message, detail = _structured_conflict_detail(response)
    match code:
        case ImbueCloudKeyBundleChangedError.code:
            raise ImbueCloudKeyBundleChangedError(message)
        case ImbueCloudKeyBundleExistsError.code:
            raise ImbueCloudKeyBundleExistsError(message)
        case ImbueCloudKeyNotCurrentError.code:
            raise ImbueCloudKeyNotCurrentError(message)
        case ImbueCloudSealedBlobsChangedError.code:
            workspace_ids, document_keys = _named_sealed_blobs_of(detail)
            raise ImbueCloudSealedBlobsChangedError(message, workspace_ids, document_keys)
        case ImbueCloudMasterPasswordRequiredError.code:
            workspace_ids, document_keys = _named_sealed_blobs_of(detail)
            raise ImbueCloudMasterPasswordRequiredError(message, workspace_ids, document_keys)
        case _:
            return


def _parse_sync_answer(model_cls: type[WireModelT], body: object, route: str) -> WireModelT:
    """Parse the answer of a sync route about the account's data key, quoting nothing of one it cannot read.

    These answers hold a key or sealed blobs, and pydantic's own error quotes what it was given.
    """
    try:
        return validate_wire(model_cls, body)
    except ValidationError as e:
        raise ImbueCloudSyncError(
            f"{route}: the connector accepted the request, and answered what this client cannot read: "
            f"{describe_problems_without_values(e)}"
        ) from None


def _parse_paid_list_entry(raw: dict[str, Any], value_key: str) -> PaidListEntry:
    """Coerce a connector paid-list row into a ``PaidListEntry``.

    ``value_key`` is ``"domain"`` or ``"email"`` -- the connector names the
    value column differently for each table; this maps it onto the generic
    ``value`` field.
    """
    return PaidListEntry(
        value=str(raw.get(value_key, "")),
        is_paid=bool(raw.get("is_paid", False)),
        created_at=str(raw.get("created_at", "")),
        updated_at=str(raw.get("updated_at", "")),
    )


def _parse_share_info(body: dict[str, Any], state: str) -> ShareInfo:
    """Build a ShareInfo from a connector share payload (create/status/list shapes)."""
    relay_token = body.get("relay_token")
    raw_endpoints = body.get("relay_endpoints")
    relay_endpoints = tuple(
        ShareRelayEndpoint(relay_id=str(entry.get("relay_id", "")), endpoint=str(entry.get("endpoint", "")))
        for entry in (raw_endpoints if isinstance(raw_endpoints, list) else [])
        if isinstance(entry, dict)
    )
    # Per-relay tunnel login stamps; only the status document carries them.
    raw_relay_logins = body.get("relays")
    relay_logins = tuple(
        ShareRelayLogin(relay_id=str(entry.get("relay_id", "")), last_login_at=entry.get("last_login_at"))
        for entry in (raw_relay_logins if isinstance(raw_relay_logins, list) else [])
        if isinstance(entry, dict)
    )
    raw_chrome_origin = body.get("chrome_origin")
    raw_workspace_id = body.get("workspace_id")
    raw_media_port = body.get("media_port")
    return ShareInfo(
        host_id=str(body.get("host_id", "")),
        workspace_id=str(raw_workspace_id) if raw_workspace_id else None,
        workspace_domain=str(body.get("workspace_domain", "")),
        region=str(body.get("region", "")),
        state=state or "active",
        relay_endpoints=relay_endpoints,
        relays=relay_logins,
        relay_token=SecretStr(relay_token) if relay_token else None,
        last_tunnel_login_at=body.get("last_tunnel_login_at"),
        last_seen_at=body.get("last_seen_at"),
        created_at=body.get("created_at"),
        updated_at=body.get("updated_at"),
        entry_label=body.get("entry_label"),
        share_label=body.get("share_label"),
        cert_not_after=body.get("cert_not_after"),
        chrome_origin=str(raw_chrome_origin) if raw_chrome_origin else None,
        needs_reshare=body.get("needs_reshare") is True,
        media_port=raw_media_port if isinstance(raw_media_port, int) else None,
    )
