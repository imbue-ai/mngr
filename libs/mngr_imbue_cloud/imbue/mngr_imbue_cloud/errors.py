from collections.abc import Mapping
from collections.abc import Sequence
from typing import Final

from imbue.mngr.errors import HostAuthenticationError
from imbue.mngr.errors import MngrError
from imbue.mngr_imbue_cloud.primitives import ImbueCloudAccount


class ImbueCloudError(MngrError):
    """Base class for all imbue_cloud plugin errors."""


class ImbueCloudConnectorError(ImbueCloudError):
    """Raised when the remote_service_connector returns an unexpected response."""


class ImbueCloudUnreachableError(ImbueCloudConnectorError):
    """Raised when the connector gave no usable answer: unreachable at the transport level, or its auth upstream down.

    Covers a transport failure after bounded retries (DNS failure,
    connect/read timeout -- the flaky-network case) and the connector's
    structured ``auth_upstream_unavailable`` 503 (its SuperTokens core failed
    the session check). Distinct from its parent so callers can tell
    "temporarily unavailable, retry" (worth surfacing as
    ProviderUnavailableError) apart from "the connector answered with an
    error status about this request".
    """


class SliceBakeTerminatedError(ImbueCloudError):
    """Raised in the bake's main thread when a SIGTERM/SIGINT arrives, to trigger cleanup."""


class ImbueCloudAuthError(ImbueCloudError, HostAuthenticationError):
    """Raised when authentication is missing or refresh fails."""

    def __init__(self, message: str) -> None:
        ImbueCloudError.__init__(self, message)


class ImbueCloudSessionExpiredError(ImbueCloudAuthError):
    """Raised when an account's stored session can no longer be used, so the account must sign in again.

    The session is missing, holds no refresh token, or the connector refused
    its refresh token (expired, revoked, or unknown to the auth backend).
    Distinct from its parent so callers can prompt a fresh sign-in without
    reading the message: an access token the connector rejected says nothing
    about the refresh token, so that stays a plain ``ImbueCloudAuthError``.
    """

    def __init__(self, message: str, account: ImbueCloudAccount) -> None:
        super().__init__(message)
        self.account = account


class ImbueCloudDeviceCodeRefusedError(ImbueCloudAuthError):
    """Raised when the connector refuses a browser-login code exchange (expired, reused, or PKCE mismatch)."""


class ImbueCloudLeaseUnavailableError(ImbueCloudError):
    """Raised when the connector returns 503 (no matching pool host)."""


class FastPathUnavailableError(ImbueCloudError):
    """Raised when ``fast_mode=require`` finds no exact-attribute pool match.

    Distinct from ``ImbueCloudLeaseUnavailableError`` (which means the pool is
    genuinely empty): this signals that the fast/adopt path specifically could
    not be satisfied, so a caller (e.g. minds) can fall back to the slow path
    by re-running with ``fast_mode=prevent``.
    """


class ImbueCloudKeyError(ImbueCloudError):
    """Raised when a LiteLLM key operation fails."""


class ImbueCloudShareError(ImbueCloudError):
    """Raised when a self-hosted share operation fails."""


# The refusal code of a shared-with-me listing against a connector that does not serve it yet.
SHARED_WITH_ME_UNAVAILABLE_CODE: Final[str] = "shared_with_me_unavailable"
# The refusal code of a share response on a share that names no identity of the caller (any more).
SHARE_NOT_FOUND_CODE: Final[str] = "share_not_found"
# The refusal code of a request past the caller's rolling rate limit (HTTP 429).
RATE_LIMITED_CODE: Final[str] = "rate_limited"
# The connector refused a grants push because of what it adds (a domain grant the rules forbid), naming each entry.
GRANTS_REFUSED_CODE: Final[str] = "grants_refused"


class ImbueCloudShareRefusedError(ImbueCloudShareError):
    """Raised when the connector refuses a grants push, an invitation, a mobile access link, or a share response.

    ``code`` is the connector's reason: ``not_published``, ``grants_out_of_date``
    (the panel pushes its document and retries once), ``not_invitable``,
    ``no_workspace_link`` (the share's shell has registered no address yet),
    ``already_reported`` (a report is never withdrawn), ``share_not_found``
    (the share names no identity of the caller, so there is nothing to respond
    to), ``shared_with_me_unavailable`` (the connector predates the listing),
    or ``grants_refused`` (the push adds a domain grant the rules forbid;
    ``refusals`` names each entry by scope, kind, value, and message).
    """

    def __init__(self, code: str, message: str, refusals: Sequence[Mapping[str, str]] = ()) -> None:
        self.code = code
        self.refusals = tuple(dict(refusal) for refusal in refusals)
        super().__init__(message)


class ImbueCloudPaidListError(ImbueCloudError):
    """Raised when a paid-list (paid domains / emails) admin operation fails."""


class ImbueCloudQuotaExceededError(ImbueCloudError):
    """Raised when the connector refuses an operation because a quota entitlement is exhausted.

    Carries the structured detail from the connector's 403 (``code:
    quota_exceeded``) so callers can render "N of M used" without parsing
    the message text.
    """

    def __init__(self, message: str, entitlement: str, limit: float, current: float) -> None:
        super().__init__(message)
        self.entitlement = entitlement
        self.limit = limit
        self.current = current

    def event_details(self) -> Mapping[str, str | float]:
        return {"entitlement": self.entitlement, "limit": self.limit, "current": self.current}


class ImbueCloudEmailNotVerifiedError(ImbueCloudError):
    """Raised when the connector refuses an action because the account's email is unverified.

    Carries the structured detail from the connector's 403 (``code:
    email_not_verified``) so callers (e.g. the minds desktop client) can
    respond with a contextual "verify your email" prompt instead of a
    generic failure.
    """

    def __init__(self, message: str, email: str | None) -> None:
        super().__init__(message)
        self.email = email


class ImbueCloudAccountSuspendedError(ImbueCloudError):
    """Raised when the connector refuses an action because the account is suspended.

    Carries the connector's user-facing message from the structured 403
    (``code: account_suspended``), which includes the support contact --
    the operator-recorded reason is never sent to clients.
    """


class ImbueCloudAccountDeletedError(ImbueCloudError):
    """Raised when the connector refuses an action because the account is deleted.

    Carries the connector's user-facing message from the structured 403
    (``code: account_deleted``), which says the account has been deleted and
    includes the support contact for the case where the holder did not do it.
    """


class ImbueCloudAccountError(ImbueCloudError):
    """Raised when an account (plan / entitlements / usage) operation fails."""


class ImbueCloudUserNotFoundError(ImbueCloudAccountError):
    """The connector knows no user for the given id, or no verified account for the given email."""


class ImbueCloudPlanRefusedError(ImbueCloudAccountError):
    """The connector refused a plan switch with a stated reason (e.g. the ally plan needs a paid-listed email).

    The message is the connector's reason. Retrying cannot change the answer.
    """


class ImbueCloudRateLimitedError(ImbueCloudAccountError):
    """The connector refused a request because the caller's rolling rate limit is exhausted (HTTP 429)."""


class ImbueCloudWorkspacesPresentError(ImbueCloudAccountError):
    """The connector refused to delete or finalize an account that still holds Imbue Cloud hosts.

    Carries the structured detail from the connector's 403 (``code:
    workspaces_present``): ``workspace_count`` is how many hosts, running or
    stopped, the account still holds. Typed so an operator tool can report
    the refusal as a skip instead of reading the 403 as a bad admin key.
    """

    def __init__(self, message: str, workspace_count: int) -> None:
        super().__init__(message)
        self.workspace_count = workspace_count


class ImbueCloudCleanupGrantBudgetError(ImbueCloudError):
    """Raised when the connector refuses a storage-cleanup grant: the failed-grant budget is exhausted.

    Carries the structured detail from the connector's 403 (``code:
    cleanup_grant_budget_exhausted``). Grants that actually reduced usage
    never count against the budget, so this only fires after repeated grants
    that freed nothing.
    """

    def __init__(self, message: str, limit: int, current: int, window_hours: int) -> None:
        super().__init__(message)
        self.limit = limit
        self.current = current
        self.window_hours = window_hours


class PoolHostNotMatchedError(ImbueCloudError):
    """Raised when create_agent is invoked on a leased host that has no pre-baked agent or has more than one."""


class AccountNotConfiguredError(ImbueCloudError):
    """Raised when the requested account has no provider instance entry."""


class ImbueCloudBucketError(ImbueCloudError):
    """Raised when an R2 bucket or bucket-key operation fails."""


class ImbueCloudBucketNotEmptyError(ImbueCloudBucketError):
    """Raised when destroying a bucket that still contains objects."""


class ImbueCloudBucketExistsError(ImbueCloudBucketError):
    """Raised when creating a bucket whose derived name already exists."""


class ImbueCloudBucketNotFoundError(ImbueCloudBucketError):
    """Raised when referencing a bucket that does not exist (or is not the caller's)."""


class ImbueCloudBucketLimitError(ImbueCloudBucketError):
    """Raised when the account is already at the per-account bucket cap."""


class ImbueCloudBackupRepositoryError(ImbueCloudError):
    """Raised when a backup-repository operation against the backup store fails."""


class ImbueCloudBackupRepositoryNotFoundError(ImbueCloudBackupRepositoryError):
    """Raised when referencing a backup repository the account does not have."""


class ImbueCloudBackupStoreUnavailableError(ImbueCloudBackupRepositoryError):
    """Raised when the connector could not reach the backup store (503 ``backup_store_unavailable``)."""


class ImbueCloudWorkspaceActiveError(ImbueCloudBackupRepositoryError):
    """Raised when destroying a backup repository whose record is still ACTIVE (409 ``workspace_active``)."""


class ImbueCloudBackupRepositoryDeleteTimeoutError(ImbueCloudBackupRepositoryError):
    """Raised when a repository destroy still reports objects remaining after the bounded number of calls."""


class ImbueCloudSyncError(ImbueCloudError):
    """Raised when a workspace-record, key-bundle, or account-document sync operation fails."""


class ImbueCloudSyncConflictError(ImbueCloudSyncError):
    """Raised on a 409 from a record or account-document push (revision CAS or active-agent conflict).

    ``stored_record`` carries the server's current row (as a plain dict) when
    the conflict was a revision CAS failure, so the caller can merge and retry;
    it is None for an active-agent uniqueness conflict and for a document push
    that tried to insert a new row at a revision other than 1.
    """

    def __init__(self, message: str, stored_record: dict[str, object] | None) -> None:
        super().__init__(message)
        self.stored_record = stored_record


class OvhCatalogPricingError(ImbueCloudError):
    """Raised when an OVH catalog plan or add-on cannot be priced (missing entry or no month-to-month price)."""


class BareMetalConfigError(ImbueCloudError, ValueError):
    """Raised when a bare-metal server / slice has an invalid configuration (bad size, disk count, etc.)."""


class SliceCapacityError(ImbueCloudError):
    """Raised when no bare-metal server has free slots (or ports) to allocate a new slice."""


class BareMetalProvisioningError(ImbueCloudError):
    """Raised when ordering, installing, or carving a bare-metal server / slice fails."""


class SliceCommandError(ImbueCloudError):
    """Raised when a box-side slice management command (over SSH) fails."""

    def __init__(self, command: str, returncode: int | None, stderr: str, stdout: str = "") -> None:
        self.command = command
        self.returncode = returncode
        self.stderr = stderr
        self.stdout = stdout
        message = f"slice {command} failed (exit code {returncode}): {stderr}"
        if stdout:
            message += f"\nstdout: {stdout}"
        super().__init__(message)


class SliceReserveOutputError(BareMetalProvisioningError):
    """Raised when the on-box slice reservation script produces no/garbled port output."""


class BoxImageCacheError(ImbueCloudError):
    """Raised when a box-local cached-default-workspace-template-image operation (lock, save, load, disk) fails."""


class InvalidBuildArgError(ImbueCloudError, ValueError):
    """Raised when a recognized imbue_cloud build arg has a malformed value."""


class RepoIdentityError(ImbueCloudError, ValueError):
    """Raised when a repository's canonical identity cannot be established.

    Covers an empty/malformed URL, a local path whose ``origin`` remote is
    missing, and a local checkout on a detached HEAD. Callers decide how to
    surface it: the fast path wraps it as ``FastPathUnavailableError`` (so it
    falls back to the slow path); the bake tooling lets it fail the command.
    """


class FixedAgentIdError(ImbueCloudError, ValueError):
    """Raised when a caller requests an agent id that conflicts with the lease's pre-baked id."""


class ClaudeConfigPatchError(ImbueCloudError, RuntimeError):
    """Raised when patching the claude config on a leased imbue_cloud host fails."""


class AdoptionError(ImbueCloudError):
    """Raised when adopting a leased slice (reconciler install / key rotation / verification) fails."""


class HostKeyDriftError(AdoptionError):
    """Raised when an adopted endpoint serves a key that matches neither its pin nor a pending rotation.

    Somebody other than this user's devices re-keyed the host (e.g. an operator
    re-key, or a rebuild this device has not recorded). The device correctly
    refuses to trust the new key; the user re-adopts (or re-syncs) to recover.
    """


class WireEnumMissingUnknownMemberError(ImbueCloudError, TypeError):
    """Raised when a WireEnum subclass fails to define the UNKNOWN member its coercion contract requires."""


# The standard remedy text for the client-too-old refusal, shown when neither
# the connector's HTTP 426 detail nor the plugin's stderr carries a message of
# its own. Shared so the plugin and the desktop wrapper can never diverge.
CLIENT_TOO_OLD_FALLBACK_MESSAGE = "This app version is no longer supported; please update it."


class ImbueCloudClientTooOldError(ImbueCloudError):
    """Raised when the connector refuses a request because this client version is no longer supported.

    Carries the structured detail from the connector's HTTP 426 (``code:
    client_too_old``). Deterministic -- retrying cannot succeed until the
    client updates -- so callers surface an "update the app" prompt instead
    of a generic failure. ``min_version`` / ``sunset_date`` are None when the
    server's refusal did not carry them.
    """

    def __init__(self, message: str, min_version: str | None, sunset_date: str | None) -> None:
        super().__init__(message)
        self.min_version = min_version
        self.sunset_date = sunset_date


class ImbueCloudRecordFormatTooNewError(ImbueCloudSyncError):
    """Raised when a push is refused because the stored row's format is newer than the client's.

    The connector's structured 409 (``code: record_format_too_new`` for a
    synced record, ``code: document_format_too_new`` for an account
    document): the stored row's semantics postdate this client, so modifying
    it could corrupt meaning the client cannot see. The row stays readable;
    the remedy is updating the app.

    ``stored_record`` carries the server's current row (as a plain dict), from
    which a caller marks its own copy as too new; it is None when the refusal
    carried none.
    """

    def __init__(self, message: str, stored_record: dict[str, object] | None) -> None:
        super().__init__(message)
        self.stored_record = stored_record


# The connector's refusal of an owner start of a machine an operator holds
# (``code: workspace_under_maintenance``). The message leads with this sentence
# so an embedder that runs ``mngr start`` as a subprocess (the minds desktop)
# can recognize the refusal in stderr, the way it matches mngr's
# HOST_SHUTDOWN_NOT_SUPPORTED_MESSAGE.
WORKSPACE_HELD_MESSAGE = "This workspace is undergoing maintenance and will be back shortly."
# The connector's refusal of any start of a retired machine (``code:
# workspace_retired``). Leads the message for the same stderr-matching reason
# as WORKSPACE_HELD_MESSAGE.
WORKSPACE_RETIRED_MESSAGE = (
    "This workspace has been retired and cannot be started again. "
    "Download its data from its backups, or contact support if it has none."
)


class ImbueCloudWorkspaceHeldError(ImbueCloudError):
    """Raised when a start targets a workspace whose stop an operator holds (maintenance or suspension).

    Deterministic for the owner: only an operator start ends the hold, so
    callers show the message rather than retrying.
    """

    # The sentence the message leads with; a subclass swaps in its own verdict.
    lead_sentence: str = WORKSPACE_HELD_MESSAGE
    # CLEANUP: drop once every tier's connector has been redeployed with the
    # current sentences; until then an older connector's "This machine ..."
    # sentence is read as this one rather than shown twice.
    legacy_lead_sentence: str = "This machine is undergoing maintenance and will be back shortly."

    def __init__(self, message: str) -> None:
        detail = message.strip()
        if detail.startswith(self.legacy_lead_sentence):
            detail = self.lead_sentence + detail[len(self.legacy_lead_sentence) :]
        if not detail or detail.startswith(self.lead_sentence):
            super().__init__(detail or self.lead_sentence)
        else:
            super().__init__(f"{self.lead_sentence} ({detail})")


class ImbueCloudWorkspaceRetiredError(ImbueCloudWorkspaceHeldError):
    """Raised when a start targets a retired machine: one that never runs again (its data is archived).

    A hold like its parent, so every caller that stands down for a held
    machine stands down for a retired one, with the retired sentence.
    """

    lead_sentence: str = WORKSPACE_RETIRED_MESSAGE
    legacy_lead_sentence: str = (
        "This machine has been retired and cannot be started again. "
        "Download its data from its backups, or contact support if it has none."
    )


# The hold sentences a refused start's stderr can carry, for embedders that run
# ``mngr start`` as a subprocess: the retired sentence is
# checked first since it is the more specific verdict.
WORKSPACE_HOLD_MESSAGES: tuple[str, ...] = (WORKSPACE_RETIRED_MESSAGE, WORKSPACE_HELD_MESSAGE)


def workspace_hold_message_in(text: str) -> str | None:
    """The hold sentence ``text`` carries (a refused start's stderr), or None when it carries none."""
    for message in WORKSPACE_HOLD_MESSAGES:
        if message in text:
            return message
    return None


class ImbueCloudDocumentLimitError(ImbueCloudSyncError):
    """Raised when the connector refuses a new account document at the per-kind cap (409 ``document_limit_exceeded``)."""

    def __init__(self, message: str, limit: int | None) -> None:
        super().__init__(message)
        self.limit = limit


class ImbueCloudDocumentNotFoundError(ImbueCloudSyncError):
    """Raised when deleting an account document the connector holds no row for (404 ``document_not_found``)."""


class ImbueCloudDataKeyError(ImbueCloudSyncError):
    """Raised when the connector refuses a sync request over the account's data key.

    The data key is what an account's sealed blobs (a record's
    ``encrypted_secrets``, a document's ``encrypted_payload``) are sealed
    under: the key its bundle wraps, or its default key while it has no
    bundle (``specs/master-password/spec.md``). ``code`` is the connector's
    reason, fixed by each subclass, and the CLI's error output repeats it.
    """

    code: str


class ImbueCloudKeyBundleChangedError(ImbueCloudDataKeyError):
    """Raised when the stored key bundle is not the one a request expects (409 ``bundle_changed``).

    Answered to a conditional bundle write and to a rekey. Another client
    replaced, set or removed the bundle since the caller read it, so the
    caller checks which key is the account's before it tries again.
    """

    code = "bundle_changed"


class ImbueCloudKeyBundleExistsError(ImbueCloudDataKeyError):
    """Raised when a create-only bundle write finds a bundle already stored (409 ``bundle_exists``)."""

    code = "bundle_exists"


class ImbueCloudKeyNotCurrentError(ImbueCloudDataKeyError):
    """Raised when a request names a sealing key that is not the account's (409 ``key_not_current``).

    Answered to a record or document write whose blob was sealed under a key
    that has been replaced, and to a rekey whose blobs are sealed under a key
    other than the one it leaves the account with. The caller checks which
    key is the account's and seals again.
    """

    code = "key_not_current"


class ImbueCloudDefaultKeyUnavailableError(ImbueCloudDataKeyError):
    """Raised when the connector cannot derive the account's default key (503 ``default_key_unavailable``)."""

    code = "default_key_unavailable"


class ImbueCloudDefaultKeyRotationNotInProgressError(ImbueCloudDataKeyError):
    """Raised when the default-key rotation sweep is asked of a connector that is not rotating (409 ``rotation_not_in_progress``).

    The connector holds no previous default-key secret, no current one, or
    the same one as both, so it sealed nothing again. The message says which.
    """

    code = "rotation_not_in_progress"


class ImbueCloudSealedBlobsRefusedError(ImbueCloudDataKeyError):
    """Raised when the connector refuses a request over rows of the account that hold a sealed blob.

    ``workspace_ids`` names the workspace records and ``document_keys`` the
    account documents, each as ``(kind, doc_id)``. Both are empty when the
    refusal named none.
    """

    def __init__(self, message: str, workspace_ids: Sequence[str], document_keys: Sequence[tuple[str, str]]) -> None:
        super().__init__(message)
        self.workspace_ids = tuple(workspace_ids)
        self.document_keys = tuple(document_keys)


class ImbueCloudSealedBlobsChangedError(ImbueCloudSealedBlobsRefusedError):
    """Raised when a rekey does not list the account's sealed blobs as they are stored (409 ``blobs_changed``).

    The rows named are the ones that differ: listed at another revision,
    listed but holding no sealed blob any more, or holding one and left out.
    The caller reads the sealed blobs and builds the rekey again.
    """

    code = "blobs_changed"


class ImbueCloudMasterPasswordRequiredError(ImbueCloudSealedBlobsRefusedError):
    """Raised when an account with no key bundle would hold protected material (409 ``master_password_required``).

    Protected material is a sealed blob only a master password may protect: a
    document's payload, and the encrypted part of a record that is not an
    Imbue Cloud record. A rekey that removes the bundle names every row that
    stands in the way. A record or document write that carries such a blob
    names none, since it is the row being written.
    """

    code = "master_password_required"


class UnrecognizedWorkspaceStatusError(ImbueCloudError):
    """Raised when a state-changing operation targets a workspace whose status this client cannot interpret.

    The wire status coerced to ``WorkspaceStatus.UNKNOWN`` (a newer server's
    vocabulary). Observation stays available, but driving a lifecycle
    transition from an unintelligible state would act blindly, so the client
    refuses with an "update the app" message instead.
    """


class WorkspacesEndpointUnavailableError(ImbueCloudConnectorError):
    """Raised when the connector predates the /workspaces lifecycle endpoints."""


class WorkspaceStopKindRouteUnavailableError(ImbueCloudConnectorError):
    """Raised when the connector predates the workspace stop-kind route (migration 042 and its routes)."""


class WorkspaceHasNoStopError(ImbueCloudConnectorError):
    """Raised when a stop-kind change targets a workspace that is not stopping or stopped (the connector's 409)."""


class WorkspaceStartFailedError(ImbueCloudError):
    """Raised when a workspace start ended in failure server-side (row back on stopped)."""


class WorkspaceStartTimeoutError(ImbueCloudError):
    """Raised when a workspace start did not reach running within the client's poll window."""
