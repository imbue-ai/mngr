"""Pydantic models for the ``/api/v1`` surface -- the single source of truth.

These models describe the request bodies, query params, and responses of the
Imbue Studio API. They live in this low module (no imports from ``api_v1`` or
``api_schema``) so that both the route handlers (which validate against them) and
the schema endpoint (which publishes them) can import them without an import
cycle.

This is the foundation of the spectree conversion (see
``blueprint/minds-api-spectree/plan-minds-api-spectree.md``): today the schema
endpoint reads these for documentation; the in-progress conversion wires the
same models into the handlers as spectree request/response validators so the
documented contract and the enforced contract can never drift.
"""

from typing import Annotated
from typing import Any
from typing import Literal

from pydantic import ConfigDict
from pydantic import Field
from pydantic import RootModel
from pydantic import SerializerFunctionWrapHandler
from pydantic import StrictBool
from pydantic import model_serializer

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.minds.desktop_client.connections.data_types import DEFAULT_CREDENTIAL_SOURCE_NAME
from imbue.minds.desktop_client.connections.primitives import MODAL_SANDBOX_TIMEOUT_SECONDS_MAX
from imbue.minds.desktop_client.create_progress import OperationProgressSnapshot
from imbue.minds.desktop_client.data_types import CreateAttemptQuotaRefusal
from imbue.minds.desktop_client.data_types import NotificationDestination
from imbue.minds.desktop_client.data_types import ShareGatewayState
from imbue.minds.desktop_client.data_types import ShareRemovalOutcome
from imbue.minds.desktop_client.folder_sync_settings import FolderSyncActivity
from imbue.minds.desktop_client.folder_sync_settings import FolderSyncConflict
from imbue.minds.desktop_client.folder_sync_settings import FolderSyncDirection
from imbue.minds.desktop_client.folder_sync_settings import FolderSyncState
from imbue.minds.primitives import BackupProvider
from imbue.minds.primitives import DockerRuntime
from imbue.minds.primitives import LaunchMode
from imbue.mngr.primitives import PortProtocol


class ApiRequestModel(FrozenModel):
    """Base for request-body models.

    Unlike :class:`FrozenModel` (which forbids extra keys), request bodies must
    *ignore* unknown keys: several handlers accept a superset of the validated
    fields and pass the raw body straight through (e.g. the bug-report route
    forwards arbitrary extra fields to the collector). Forbidding extras would
    turn those previously-accepted requests into a spurious 422, a regression.
    Only the structural shape of the *known* fields is validated here; semantic
    checks stay in the handlers.
    """

    model_config = ConfigDict(extra="ignore")


class ApiErrorResponse(FrozenModel):
    """A JSON error body returned by Imbue Studio API routes on failure."""

    error: str = Field(description="Human-readable error message")
    field: str | None = Field(default=None, description="Offending request field, when the error is field-specific")
    redirect_url: str | None = Field(default=None, description="Where to send the user, for flows that need sign-in")


class ApiValidationErrorItem(FrozenModel):
    """A single field-level validation failure."""

    field: str = Field(description="Dotted path to the offending field (pydantic ``loc`` joined by '.')")
    message: str = Field(description="Why the field failed validation")


class ApiValidationErrorResponse(FrozenModel):
    """The 422 body returned when a request fails structural/type validation."""

    errors: tuple[ApiValidationErrorItem, ...] = Field(description="One entry per failed field")


class OperationHandleResponse(FrozenModel):
    """A handle to poll for a long-running operation: a workspace create, destroy, or recovery, or a connection add or update."""

    operation_id: str = Field(
        description=(
            "Poll at /api/v1/workspaces/operations/<kind>/<operation_id> for a workspace operation, or at "
            "/api/v1/desktop/cloud-accounts/operations/<operation_id> for a connection one"
        )
    )
    kind: str = Field(
        description=(
            "Operation kind: create, destroy, or restart (the host recovery, whichever kind it runs), or "
            "connection_add / connection_update"
        )
    )


class AppInstallStatus(FrozenModel):
    """What installing an app into a workspace came to, as a create operation reports it."""

    result: str = Field(
        description=(
            "INSTALLED, or why not: COLLISION, NOT_AN_APP, NEEDS_GITHUB_ACCESS, UNREACHABLE, REFUSED "
            "(the installer's own refusals), INSTALLER_MISSING (the workspace's template predates apps), "
            "WORKSPACE_UNREACHABLE, or FAILED"
        )
    )
    message: str = Field(description="A sentence saying what the install came to")
    detail: str = Field(description="The installer's own words on anything short of an install; empty when none")


class CreateOperationStatusResponse(FrozenModel):
    """Status of a create operation (polled at /operations/create/<id>)."""

    operation_id: str = Field(description="The create attempt id being polled")
    kind: str = Field(description="Always 'create'")
    status: str = Field(description="Raw create attempt status")
    status_text: str = Field(description="Human-readable, mode-aware stage caption for the creating page")
    is_done: bool = Field(description="Whether the create attempt has finished successfully")
    agent_id: str | None = Field(default=None, description="The created workspace agent id, once known")
    redirect_url: str | None = Field(default=None, description="Absolute /goto/<agent>/ URL to navigate to when done")
    error: str | None = Field(default=None, description="Failure message, when the create attempt failed")
    error_kind: str | None = Field(
        default=None,
        description=(
            "Machine-readable failure classification (e.g. GITHUB_AUTH_REQUIRED), set when the "
            "failure is recognized; the creating page words the failure from it"
        ),
    )
    quota_refusal: CreateAttemptQuotaRefusal | None = Field(
        default=None, description="The Imbue Cloud plan limit that refused the create, when that is why it failed"
    )
    provider_remediation: str | None = Field(
        default=None,
        description="The next step the provider named when it could not be reached, when that is why it failed",
    )
    progress: OperationProgressSnapshot | None = Field(
        default=None,
        description="The attempt's progress (percent, rate, remaining time, step list), once it is tracked",
    )
    app_install: AppInstallStatus | None = Field(
        default=None,
        description=(
            "What installing the create's app came to, once that step has finished; null for a create "
            "without an app. The workspace is created whatever it says."
        ),
    )


class DestroyOperationStatusResponse(FrozenModel):
    """Status of a destroy operation (polled at /operations/destroy/<id>)."""

    operation_id: str = Field(description="The workspace agent id being destroyed")
    kind: str = Field(description="Always 'destroy'")
    status: str = Field(description="Raw destroy status (RUNNING/CONFIRMING/DONE/FAILED)")
    is_done: bool = Field(description="Whether the host is fully gone")
    agent_id: str = Field(description="The workspace agent id (same as operation_id)")


class CreateAttemptDiscardStatusResponse(FrozenModel):
    """Status of a create attempt discard (polled at /operations/create-attempt-discard/<id>)."""

    operation_id: str = Field(description="The create attempt id being discarded")
    kind: str = Field(description="Always 'create_attempt_discard'")
    status: str = Field(description="Raw discard status: RUNNING / DONE / FAILED")
    is_done: bool = Field(description="Whether the discard finished and the pending record was removed")
    log: str = Field(default="", description="The discard's output, carried once it has FAILED")


class RestartOperationStatusResponse(FrozenModel):
    """Status of a host-recovery operation (polled at /operations/restart/<id>).

    Named for the route, which agents inside workspaces call. The operation it
    reports on covers both recoveries: a ``start_only`` start, and a restart.
    """

    operation_id: str = Field(description="The workspace agent id being recovered")
    kind: str = Field(description="Always 'restart'")
    status: str = Field(description="Raw operation status")
    is_done: bool = Field(description="Whether the operation finished successfully (status DONE)")
    error: str | None = Field(default=None, description="Failure message, when the operation failed")
    warning: str | None = Field(
        default=None,
        description=(
            "A DONE operation's non-fatal caveat, or the reason a DECLINED one was refused before it mutated "
            "anything (an operator holds the machine); None otherwise"
        ),
    )


class BackupServiceUpdateRequest(ApiRequestModel):
    """Body for the one idempotent 'Update backup service' action."""

    stop_chats: bool = Field(
        default=False,
        description=(
            "Stop RUNNING chat agents, UNKNOWN ones (state unreadable), and idle ones busy with a pending "
            "background task, first, ending those tasks (the 'Stop all chats and retry' flow)"
        ),
    )


class BackupRestoreRequest(ApiRequestModel):
    """Body for the in-place restore of one workspace to one snapshot."""

    repository: str | None = Field(
        default=None,
        description=(
            "An archive id from the backups listing's previous_repositories to restore a snapshot from one of "
            "the workspace's previous backup destinations; absent restores from its current backups"
        ),
    )
    stop_chats: bool = Field(
        default=False,
        description=(
            "Stop RUNNING chat agents, UNKNOWN ones (state unreadable), and idle ones busy with a pending "
            "background task, first, ending those tasks (the 'Stop chats and try again' flow)"
        ),
    )
    update_after: bool = Field(
        default=True,
        description=(
            "Converge the backup-service code after a successful restore (the restored snapshot may carry "
            "arbitrarily old code). On by default; an update failure downgrades to a completion warning."
        ),
    )
    skip_safety_snapshot: bool = Field(
        default=False,
        description=(
            "Skip the pre-restore safety snapshot ('Restore without backing up first') -- only set by the "
            "explicit retry offered after the safety snapshot failed"
        ),
    )
    skip_chat_gate: bool = Field(
        default=False,
        description=(
            "Skip the in-workspace running-chats check ('Force restore') -- only set by the explicit retry "
            "offered when the workspace can no longer answer the chat gate"
        ),
    )


class BackupServiceConfigureRequest(ApiRequestModel):
    """Body for enabling backups or changing a workspace's backup destination."""

    backup_provider: str = Field(description="'IMBUE_CLOUD' or 'API_KEY'")
    api_key_env: str = Field(default="", description="For API_KEY: KEY=VALUE block (RESTIC_REPOSITORY + creds)")


class BackupVerificationToggleRequest(ApiRequestModel):
    """Body for enabling/disabling backup verification on a workspace."""

    enabled: bool = Field(description="Whether verification (and the warning badge) is enabled")


class EmptyResponse(FrozenModel):
    """An empty ``{}`` success body (e.g. an idempotent dismissal)."""


class TimezoneResponse(FrozenModel):
    """The host machine's timezone, for callers that need the user's local time."""

    timezone: str = Field(
        description=(
            "IANA timezone of the machine the desktop client runs on (e.g. America/Los_Angeles); "
            "empty string when it cannot be determined"
        )
    )


class AgentNotificationRequest(ApiRequestModel):
    """Body for notifying the user from a workspace agent (lands in the app's notification feed)."""

    message: str = Field(description="Free-text notification body")
    title: str | None = Field(
        default=None,
        description=(
            "Optional title. From a chat agent it is shown as a prefix on the body; from the workspace's primary "
            "agent, which is not a chat, it heads the entry in place of the agent's name"
        ),
    )
    watched_by: tuple[str, ...] = Field(
        default=(),
        description=(
            "Ids of the chat page instances showing this chat to a focused reader; non-empty means the "
            "notification is recorded as read and not shown. Absent when the workspace does not know."
        ),
    )
    destination: NotificationDestination | None = Field(
        default=None,
        description=(
            'Where opening the notification lands: a workspace message, ``{"type": "<prefix:kebab-name>", '
            '...string fields}`` (for example ``{"type": "minds:show-routine", "routine_id": "inbox-digest"}``), '
            "posted into the workspace frame for the app whose manifest registers the type to show its page. "
            "The type is lowercase ``prefix:kebab-name`` and never ``shell:``. Absent, the click lands in the "
            "sending agent's chat (or just raises the workspace when the sender is its primary agent, not a chat)."
        ),
    )


class AgentNotificationReadRequest(ApiRequestModel):
    """Body for marking a chat's notifications read (the chat is being watched); carries no fields."""


class EstablishSshRequest(ApiRequestModel):
    """Body for requesting temporary SSH access into a target workspace."""

    public_key: str = Field(
        description="The caller's OpenSSH public key (single line); the private key never leaves the caller"
    )
    requester_workspace_id: str = Field(description="The calling workspace's own agent id (self-reported)")


class RemoteExecutionRequest(ApiRequestModel):
    """Body for running one command on the user's computer, as the user.

    The program itself is not in the body but in the route's ``program``
    query parameter (``?program=<bare name, or a '~/'-rooted or absolute
    path>``), which the gateway pins for a program grant; the body carries the
    rest of the argv. The response is not a JSON document but an
    ``application/x-ndjson`` stream of one object per line: ``{"type":
    "stdout"|"stderr", "data": "<text>"}`` chunks as they arrive, ``{"type":
    "keepalive"}`` while the command is silent, and a final ``{"type": "exit",
    "code": <int or null>, "timed_out": <bool>}``. A command that cannot be
    started is reported on the stream too (its OS error on ``stderr``, exit
    code 127 or 126), never as an HTTP error.
    """

    args: tuple[str, ...] = Field(
        default=(),
        description=(
            "The arguments after the program, executed directly (no shell of the desktop's own); a shell "
            "command is program 'bash' with args ['-lc', '<command>']. The program named by the URL is resolved "
            "on the user's login-shell PATH when bare and expanded when '~/'-rooted."
        ),
    )
    cwd: str | None = Field(
        default=None,
        description="Working directory, absolute or '~'-rooted; must exist. Defaults to the user's home directory.",
    )
    timeout_seconds: float | None = Field(
        default=None,
        gt=0,
        description=(
            "Seconds the command may run before it is killed (the exit event then carries timed_out=true). "
            "Defaults to 600; there is no maximum."
        ),
    )


class SshConnectionResponse(FrozenModel):
    """Connection info for SSHing into a target workspace."""

    agent_id: str = Field(description="The target workspace agent id")
    user: str = Field(description="SSH username on the target")
    host: str = Field(description="Reachable host (a remote address, or 127.0.0.1 for a hub-brokered local target)")
    port: int = Field(description="SSH port (the brokered loopback port for a local target)")
    expires_at: str = Field(description="UTC ISO 8601 expiry of the key grant")


class CreateWorkspaceRequest(ApiRequestModel):
    """Body for creating a new peer workspace."""

    git_url: str = Field(description="Template repository URL or local path (required)")
    host_name: str | None = Field(
        default=None, description="Workspace name; named for the account owner automatically when omitted"
    )
    branch: str | None = Field(default=None, description="Branch/tag to create from")
    color: str | None = Field(default=None, description="Hex color for the workspace tile")
    launch_mode: LaunchMode | None = Field(default=None, description="Compute provider (default DOCKER)")
    runtime: DockerRuntime | None = Field(
        default=None,
        description="Docker container runtime for DOCKER launch mode (runc vs gVisor's runsc); "
        "defaults to runc, with runsc an explicit opt-in",
    )
    account_id: str | None = Field(default=None, description="imbue_cloud account id (required for imbue_cloud modes)")
    region: str | None = Field(default=None, description="Provider region")
    instance_type: str | None = Field(
        default=None,
        description="Machine size for the cloud-VM modes (AWS/GCP/Azure); must be one of the form's offered types",
    )
    cpu_count: int | None = Field(
        default=None,
        ge=1,
        description="Whole CPUs for the DOCKER / LIMA / MODAL modes; ignored by the other modes, which size themselves",
    )
    memory_gb: int | None = Field(
        default=None,
        ge=1,
        description="Memory in whole GB for the DOCKER / LIMA / MODAL modes; ignored by the other modes",
    )
    disk_gb: int | None = Field(
        default=None,
        ge=1,
        description=(
            "Disk in whole GB: the root disk of the VM for the AWS / GCP / AZURE modes (the workspace's data "
            "volume is carved from it, about 20 GB smaller), the btrfs data disk for the LIMA mode; ignored elsewhere"
        ),
    )
    modal_sandbox_timeout_seconds: int | None = Field(
        default=None,
        ge=1,
        le=MODAL_SANDBOX_TIMEOUT_SECONDS_MAX,
        description=(
            "Sandbox lifetime in seconds for the MODAL mode, overriding the connection block's default "
            "(about a day, the most Modal allows and this field's cap) for this one create; ignored by the other modes"
        ),
    )
    cloud_account: str | None = Field(
        default=None,
        description=(
            "Cloud connection to create on: the ``<backend>_<hex>`` connection instance name "
            "(the ``name`` GET /workspaces/cloud-accounts lists). When set, launch_mode must match the "
            "connection's backend and the create targets that provider instance."
        ),
    )
    backup_provider: BackupProvider | None = Field(
        default=None,
        description=(
            "Restic backup provider. Left out, a create under an account gets IMBUE_CLOUD backups (a repository "
            "of the workspace's own in the account's backup store) and one under no account CONFIGURE_LATER."
        ),
    )
    backup_api_key_env: str | None = Field(default=None, description="KEY=VALUE block for an API_KEY backup provider")
    enable_web_access: bool | None = Field(
        default=None,
        description=(
            "Publish the workspace right after its create, as the share panel's 'Enable sharing "
            "and web access' switch would (default off). Requires an account: every row -- "
            "imbue_cloud and local docker/lima alike -- runs the desktop publish flow, which "
            "grants nobody."
        ),
    )
    use_doorway: StrictBool | None = Field(
        default=None,
        description=(
            "Run the workspace's machine on the doorway instead of the latchkey gateway. True only for a launch "
            "mode whose workspace has a machine of its own -- VULTR, AWS, GCP, AZURE, IMBUE_CLOUD -- and only "
            "where the env offers it and the app has the doorway's package to install; a 400 otherwise. Left "
            "out, a create follows the env's default: on for such a launch mode where the app has the package, "
            "off everywhere else."
        ),
    )
    app_git_url: str | None = Field(
        default=None,
        description=(
            "https URL of a published app's repository to install into the workspace once it is ready. "
            "The workspace is still created from ``git_url`` (the workspace template), and the install is a "
            "step of its own whose result the create operation reports as ``app_install``; an install that "
            "fails leaves the workspace created."
        ),
    )
    app_branch: str | None = Field(
        default=None,
        description="Tag or branch of the app to install; left out, its latest version. Needs ``app_git_url``.",
    )


class MachineSizeChangeRequest(ApiRequestModel):
    """Body for resizing a workspace's machine; a dimension left out keeps its current value."""

    cpu_count: int | None = Field(
        default=None,
        ge=1,
        description=(
            "Whole CPUs to give the machine (docker and lima only; an Imbue Cloud machine's CPUs scale with its RAM)"
        ),
    )
    memory_gb: int | None = Field(default=None, ge=1, description="Memory in whole GB to give the machine")
    disk_gb: int | None = Field(
        default=None,
        ge=1,
        description="Data disk in whole GB to grow the machine's disk to (lima and Imbue Cloud only; never shrinks)",
    )


class MachineSizeChangeResponse(FrozenModel):
    """Result of a machine resize: the size is recorded, and the restart that applies it was dispatched or not."""

    is_restart_dispatched: bool = Field(
        description=(
            "True when a local machine was running and its restart was dispatched to apply the size; False when it "
            "was stopped (the recorded size applies on its next start) or is an Imbue Cloud machine (the size is "
            "only recorded; the restart that applies it is asked for separately)"
        )
    )
    operation_id: str | None = Field(
        default=None,
        description="The restart operation to poll at /api/v1/workspaces/operations/restart/<id>, when dispatched",
    )


class PatchWorkspaceRequest(ApiRequestModel):
    """Body for partially updating a workspace's metadata."""

    color: str | None = Field(default=None, description="New hex color")
    account_id: str | None = Field(
        default=None,
        description=(
            "Signed-in account to associate -- either the account id or its email; "
            "null/empty to disassociate. An id/email that matches no signed-in account is rejected (404)."
        ),
    )
    timezone: str | None = Field(
        default=None,
        description=(
            "An IANA zone the user chose for the workspace, which Imbue Studio then stops offering to change; "
            "null to have the workspace follow this computer's zone again (set to it now, and offered again "
            "whenever the two differ). Applied to the running workspace, so it must be running (409 otherwise)."
        ),
    )


class AccountKeybindingsPutRequest(ApiRequestModel):
    """Body for saving a workspace's keybinding changes to its owning account."""

    keybindings: dict[str, dict[str, tuple[str, ...]]] = Field(
        description=(
            "The account's full keybinding assignments, by app name then action id; "
            "each chord in the canonical grammar (spec section 10.1). Replaces the stored value whole."
        )
    )


class AccountKeybindingsResponse(FrozenModel):
    """The applied keybindings of a workspace's owning account."""

    account_id: str = Field(description="The owning account the value was applied to")
    keybindings: dict[str, dict[str, tuple[str, ...]]] = Field(
        description="The account's keybinding assignments as stored, by app name then action id"
    )


class RestartWorkspaceRequest(ApiRequestModel):
    """Body for recovering a workspace's host.

    Named for the route. Without ``start_only`` this really does restart the
    host (stop, then start); with it, only the start runs.
    """

    # ``scope`` is structurally a required string; the route validates that its
    # value is 'host' (a value-semantic check kept in the handler, since the
    # lowercase wire value can't be a standard UpperCaseStrEnum). The former
    # 'services' scope (in-place system-services restart) was removed; it is
    # rejected with a 400.
    scope: str = Field(description="Must be 'host' (act on the whole host); no other scope is supported")
    start_only: bool | None = Field(
        default=None,
        description=(
            "Skip the stop step and run only the idempotent ``mngr start`` -- safe to dispatch "
            "with no knowledge of the host's state (a live host makes it a no-op). Omitted or "
            "false restarts the host instead, which is the only recovery that stops it"
        ),
    )


class SharingGrantList(FrozenModel):
    """One sharing scope's allow-list: user ids, exact emails (invites), and whole email domains."""

    users: tuple[str, ...] = Field(default=(), description="User ids granted access (matched before emails)")
    emails: tuple[str, ...] = Field(
        default=(),
        description="Exact email addresses granted access; each is an invite the gateway upgrades to a user id",
    )
    email_domains: tuple[str, ...] = Field(default=(), description="Whole email domains granted access")


class IdentityRecordResponse(FrozenModel):
    """One user's identity record as the connector serves it (email only when verified)."""

    user_id: str = Field(description="SuperTokens user id")
    email: str | None = Field(default=None, description="Verified email, or None when unverified")
    display_name: str | None = Field(default=None, description="User-editable display name")
    profile_picture_url: str | None = Field(default=None, description="Public URL of the profile picture")


class SharingGrantsDocument(FrozenModel):
    """A machine's full grants document: workspace-level plus per-service scopes."""

    workspace: SharingGrantList = Field(default=SharingGrantList(), description="Workspace-level grants")
    services: dict[str, SharingGrantList] = Field(
        default_factory=dict, description="Per-service grants, keyed by registered service name"
    )


class MachineSharingRequest(ApiRequestModel):
    """Body of the host-keyed compat shim: publish the machine, then save this grants document.

    ``workspace`` grants admit every service; ``services`` entries admit only
    that one service's origin. A document that grants nobody is accepted.
    """

    workspace: SharingGrantList = Field(default=SharingGrantList(), description="Workspace-level grants")
    services: dict[str, SharingGrantList] = Field(
        default_factory=dict, description="Per-service grants, keyed by registered service name"
    )


class WorkspaceGrantsRequest(ApiRequestModel):
    """Body for replacing a workspace's grants document, published or not."""

    grants: SharingGrantsDocument = Field(description="The whole document to store, replacing the current one")


class InviteGranteeRequest(ApiRequestModel):
    """Body for inviting one grant's grantee: exactly one of the account id and the address, and the app the row is on."""

    user_id: str | None = Field(default=None, description="The account of a user grant")
    email: str | None = Field(default=None, description="The address of an email grant")
    app: str | None = Field(
        default=None, description="The share target the invitation is for; the whole workspace when absent"
    )


class InvitationResultResponse(FrozenModel):
    """What the granter may learn about one invitation attempt."""

    outcome: str = Field(description="invited, could_not_invite, over_allowance, or too_soon")
    invited_at: str | None = Field(default=None, description="When the delivery was sent, for an invited outcome")


class InvitationOutcomeEntryResponse(FrozenModel):
    """One open user or email grant of the workspace with what the granter may learn about it."""

    kind: str = Field(description="'user' or 'email'")
    value: str = Field(description="The account id or the address")
    app: str = Field(description="The share target the grant is on (system_interface for the whole workspace)")
    outcome: str | None = Field(
        default=None, description="invited, could_not_invite, or joined; None when nothing to say"
    )
    invited_at: str | None = Field(default=None, description="When the last delivery that left Imbue was sent")
    joined_at: str | None = Field(default=None, description="The grantee's first authorized visit")
    last_visited_at: str | None = Field(default=None, description="The grantee's latest authorized visit")


class InvitationOutcomesResponse(FrozenModel):
    """Every open user or email grant's granter-visible outcome."""

    outcomes: tuple[InvitationOutcomeEntryResponse, ...] = Field(description="One entry per open user or email grant")


class MobileAccessLinkRequest(ApiRequestModel):
    """Body for being emailed a link: which of the workspace's share targets the link opens."""

    app: str | None = Field(
        default=None, description="The share target whose link to email; the whole workspace when absent"
    )


class MobileAccessLinkResponse(FrozenModel):
    """How the request to be emailed a workspace's link, or one of its apps', ended."""

    outcome: str = Field(description="sent or failed")
    recipient_email: str = Field(default="", description="The signed-in account's own address the message went to")
    sent_at: str | None = Field(default=None, description="When the message went out, for a sent outcome")


class VisitingAgentInviteRequest(ApiRequestModel):
    """Body for minting a visiting agent's one-time code: the scope the grant will have, and optional expiry and name."""

    scope: str | list[str] = Field(
        default="workspace", description="'workspace' (every origin, exec authority) or the app names to admit"
    )
    expires_in_days: float | None = Field(
        default=None, description="Expire the grant after this many days; never when absent"
    )
    name_hint: str = Field(default="", description="A suggested name for the agent, shown in the instructions")


class VisitingAgentInviteResponse(FrozenModel):
    """The minted code and the instruction block the inviter hands the agent."""

    invite_id: str = Field(
        default="",
        description="The id the invite is listed and cancelled by (vi-<hex>); '' from a workspace whose template "
        "gives invites none",
    )
    code: str = Field(description="The one-time code (consumed by one join, valid until expires_at)")
    expires_at: str = Field(description="When the code expires (ISO 8601)")
    scope: str | list[str] = Field(description="'workspace', or the app names the grant will admit")
    auth_origin: str = Field(description="The workspace's auth origin the agent joins at")
    instructions: str = Field(description="The instruction block to copy to the agent")


class VisitingAgentEntryResponse(FrozenModel):
    """One visiting agent's grant as the workspace reports it."""

    agent_id: str = Field(description="The grant's id (va-<hex>)")
    name: str = Field(description="The name the agent gave itself")
    fingerprint: str = Field(description="The SHA256 fingerprint of the agent's key")
    scope: str | list[str] = Field(description="'workspace', or the app names the grant admits")
    granter: str = Field(description="Who invited it: user:<id> or agent:<id>")
    created_at: str = Field(description="When the grant was made (ISO 8601)")
    expires_at: str | None = Field(default=None, description="When the grant expires, if ever")
    last_seen_at: str | None = Field(default=None, description="When the agent last made a request, if ever")


class VisitingAgentsResponse(FrozenModel):
    """The workspace's visiting agents."""

    agents: tuple[VisitingAgentEntryResponse, ...] = Field(description="Every unexpired grant")
    operations: tuple[str, ...] = Field(
        default=(),
        description="What the workspace's agent access can do beyond inviting, listing and revoking, by the name "
        "its template gives each ('grants.apps.write', 'invites.read', 'invites.cancel'); empty for a workspace "
        "whose template is from before them. A route below is offered only for an operation named here",
    )


class VisitingAgentRevokeResponse(FrozenModel):
    """Which visiting agent was revoked."""

    revoked: str = Field(description="The revoked grant's id")


class VisitingAgentEditRequest(ApiRequestModel):
    """Body for changing the apps of a visiting agent that has named apps."""

    add_apps: list[str] = Field(default_factory=list, description="The app names to give the agent")
    remove_apps: list[str] = Field(
        default_factory=list,
        description="The app names to take from the agent; taking its last app removes the agent",
    )


class VisitingAgentEditResponse(FrozenModel):
    """What changing a visiting agent's apps came to."""

    agent: VisitingAgentEntryResponse | None = Field(
        description="The grant as it now stands; null when its last app was removed, and the grant with it"
    )
    revoked: str | None = Field(description="The id of the grant removed with its last app; null otherwise")


class VisitingAgentPendingInviteResponse(FrozenModel):
    """One invite still waiting to be joined with (never its code)."""

    invite_id: str = Field(description="The invite's id (vi-<hex>)")
    scope: str | list[str] = Field(description="'workspace', or the app names the grant will admit")
    granter: str = Field(description="Who minted it: user:<id> or agent:<id>")
    name_hint: str = Field(default="", description="The name the inviter suggested for the agent, if any")
    created_at: str = Field(description="When the invite was minted (ISO 8601)")
    expires_at: str = Field(description="When the code stops working (ISO 8601)")
    grant_expires_at: str | None = Field(default=None, description="When the grant it makes will expire, if ever")


class VisitingAgentPendingInvitesResponse(FrozenModel):
    """The invites still waiting to be joined with."""

    invites: tuple[VisitingAgentPendingInviteResponse, ...] = Field(
        description="Every invite not yet used, cancelled or expired"
    )


class VisitingAgentInviteCancelResponse(FrozenModel):
    """Which waiting invite was cancelled."""

    cancelled: str = Field(description="The cancelled invite's id")


class BugReportRequest(ApiRequestModel):
    """Body for submitting a bug report on behalf of an in-workspace agent.

    Only ``description`` is part of the validated contract; the handler forwards
    the full (extra-field-bearing) body to the shared report collector, so extra
    keys are ignored here rather than rejected.
    """

    description: str = Field(min_length=1, description="What went wrong (required, non-empty)")


class _CloudAccountCreateBase(ApiRequestModel):
    """Fields shared by every backend's cloud-connection registration."""

    alias: str = Field(min_length=1, description="Display name for the connection")
    credential_source: str | None = Field(
        default=None,
        description=(
            "'pasted' (the default: the backend's keys are in the body) or 'local_profile' (no keys; the body names "
            "a login installed on this machine: aws_profile, the Azure tenant and subscription of an `az login`, "
            "or modal_profile). GCP has no local-profile form."
        ),
    )
    owner: str | None = Field(
        default=None,
        description=(
            "Who owns the connection: an imbue cloud account's user id (the connection syncs to every device "
            "that unlocks the account) or 'local' (this device only). Omitted: the default account."
        ),
    )


class _PlacedCloudAccountCreateBase(_CloudAccountCreateBase):
    """The VPS clouds pin a placement per connection."""

    region: str = Field(
        min_length=1,
        description="Default placement for machines created on this connection (an AWS/Azure region, or a GCE zone)",
    )


class _AwsCredentialFields(ApiRequestModel):
    """A pasted AWS access-key pair."""

    backend: Literal["aws"] = Field(description="Cloud backend discriminator")
    aws_access_key_id: str | None = Field(default=None, description="AWS access key id")
    aws_secret_access_key: str | None = Field(default=None, description="AWS secret access key")
    aws_profile: str | None = Field(
        default=None, description="The ~/.aws/config profile to authenticate with (credential_source local_profile)"
    )


class _GcpCredentialFields(ApiRequestModel):
    """A pasted GCP service-account key."""

    backend: Literal["gcp"] = Field(description="Cloud backend discriminator")
    gcp_service_account_key_json: str | None = Field(
        default=None, description="Full JSON contents of a GCP service-account key"
    )


class _AzureCredentialFields(ApiRequestModel):
    """An Azure service-principal, or (credential_source local_profile) the tenant and subscription of an `az login`."""

    backend: Literal["azure"] = Field(description="Cloud backend discriminator")
    azure_subscription_id: str | None = Field(default=None, description="Azure subscription id")
    azure_tenant_id: str | None = Field(default=None, description="Entra tenant id")
    azure_client_id: str | None = Field(default=None, description="Service-principal client id")
    azure_client_secret: str | None = Field(default=None, description="Service-principal client secret")


class _ModalCredentialFields(ApiRequestModel):
    """A Modal token pair."""

    backend: Literal["modal"] = Field(description="Cloud backend discriminator")
    modal_token_id: str | None = Field(default=None, description="Modal token id")
    modal_token_secret: str | None = Field(default=None, description="Modal token secret")
    modal_profile: str | None = Field(
        default=None, description="The ~/.modal.toml profile to authenticate with (credential_source local_profile)"
    )


class AwsCloudAccountCreateRequest(_PlacedCloudAccountCreateBase, _AwsCredentialFields):
    """Register an AWS connection from a pasted access-key pair."""


class GcpCloudAccountCreateRequest(_PlacedCloudAccountCreateBase, _GcpCredentialFields):
    """Register a GCP connection from a pasted service-account key."""


class AzureCloudAccountCreateRequest(_PlacedCloudAccountCreateBase, _AzureCredentialFields):
    """Register an Azure connection from a service-principal."""


class ModalCloudAccountCreateRequest(_CloudAccountCreateBase, _ModalCredentialFields):
    """Register a Modal connection from a token pair (no placement)."""

    modal_user_id: str | None = Field(
        default=None,
        description=(
            "Names the connection's Modal namespace (the environment is <prefix><modal_user_id>) instead of "
            "deriving it from the connection id; this-device-only connections only, matching "
            "[A-Za-z0-9][A-Za-z0-9_-]{0,47}"
        ),
    )


class CloudAccountCreateRequest(
    RootModel[
        Annotated[
            AwsCloudAccountCreateRequest
            | GcpCloudAccountCreateRequest
            | AzureCloudAccountCreateRequest
            | ModalCloudAccountCreateRequest,
            Field(discriminator="backend"),
        ]
    ]
):
    """Body for registering a cloud connection (pasted credentials).

    A discriminated union on ``backend``: each cloud's credential fields live on
    its own variant instead of being splatted flat across one model. The wire
    shape stays flat (a variant's fields sit at the top level of the body).
    Which fields are actually *required* per backend, and the GCP key's
    structure, are semantic checks that stay in the handler, per
    :class:`ApiRequestModel`.
    """


class _CloudAccountUpdateBase(ApiRequestModel):
    """Fields shared by every backend's in-place credential update: no owner, no region, no backend change."""

    alias: str | None = Field(default=None, description="New display name; omitted keeps the current one")
    credential_source: str | None = Field(
        default=None,
        description="'pasted' (default) or 'local_profile'; an update may switch the connection between the two",
    )


class AwsCloudAccountUpdateRequest(_CloudAccountUpdateBase, _AwsCredentialFields):
    """Replace an AWS connection's access-key pair."""


class GcpCloudAccountUpdateRequest(_CloudAccountUpdateBase, _GcpCredentialFields):
    """Replace a GCP connection's service-account key."""


class AzureCloudAccountUpdateRequest(_CloudAccountUpdateBase, _AzureCredentialFields):
    """Replace an Azure connection's service-principal."""


class ModalCloudAccountUpdateRequest(_CloudAccountUpdateBase, _ModalCredentialFields):
    """Replace a Modal connection's token pair."""


class CloudAccountUpdateRequest(
    RootModel[
        Annotated[
            AwsCloudAccountUpdateRequest
            | GcpCloudAccountUpdateRequest
            | AzureCloudAccountUpdateRequest
            | ModalCloudAccountUpdateRequest,
            Field(discriminator="backend"),
        ]
    ]
):
    """Body for updating a cloud connection's credentials in place (``PUT .../cloud-accounts/<instance>``).

    The ``backend`` discriminator must name the connection's own backend; the
    connection keeps its id, instance name, owner, and placement. Every
    credential field of the backend is required, as on registration.
    """


class CloudAccountSummary(FrozenModel):
    """One cloud connection whose credentials are available on this device."""

    name: str = Field(description="Connection instance name (<backend>_<hex>) -- the stable id")
    alias: str = Field(description="Display alias")
    backend: str = Field(description="Cloud backend (e.g. 'aws')")
    region: str = Field(description="The connection's pinned placement (empty for modal)")
    identifier: str = Field(description="Masked credential hint (e.g. 'AKIA…F5X2'); never the secret")
    owner_user_id: str = Field(description="The owning account's user id, or 'local' for this device's profile")
    is_region_pinned: bool = Field(
        description="Whether the backend fixes the region on the connection (aws, gcp, azure)"
    )
    credential_source: str = Field(
        default=DEFAULT_CREDENTIAL_SOURCE_NAME,
        description="'pasted' or 'local_profile': whether the connection names a local login",
    )


class CloudAccountsResponse(FrozenModel):
    """The cloud connections a workspace can be created on from this device (``GET /workspaces/cloud-accounts``)."""

    cloud_accounts: tuple[CloudAccountSummary, ...] = Field(
        description="Connections whose credentials are usable here, in the create form's order"
    )


class LocalCredentialProfileResponse(FrozenModel):
    """One login on this machine a local-profile connection can name."""

    name: str = Field(description="What the connection names: the AWS or Modal profile, or the Azure subscription id")
    label: str = Field(description="Display label")
    region: str | None = Field(default=None, description="The AWS profile's own region, when it sets one")
    tenant_id: str | None = Field(default=None, description="The Azure subscription's tenant")
    subscription_id: str | None = Field(default=None, description="The Azure subscription id")
    unusable_reason: str = Field(default="", description="Why a connection cannot use this login; empty when it can")


class LocalCredentialProfilesResponse(FrozenModel):
    """The logins on this machine a connection of one backend can name (``GET .../cloud-accounts/local-profiles``)."""

    backend: str = Field(description="The backend the profiles were listed for")
    profiles: tuple[LocalCredentialProfileResponse, ...] = Field(description="The usable and unusable logins found")


class CloudAccountOperationStatusResponse(FrozenModel):
    """Status of a connection registration or credential update (polled at /desktop/cloud-accounts/operations/<id>)."""

    operation_id: str = Field(description="The connection's instance name, as the 202 handle carried it")
    kind: str = Field(description="connection_add or connection_update")
    status: str = Field(description="RUNNING, DONE, or FAILED")
    is_done: bool = Field(description="Whether the operation finished successfully")
    account: CloudAccountSummary | None = Field(default=None, description="The connection, once the operation is done")
    error: str | None = Field(default=None, description="The failure message, once the operation failed")
    code: str | None = Field(
        default=None,
        description=(
            "The failure code a client branches on (credentials_rejected, sync_failed, connection_removed_elsewhere, "
            "...), when one applies"
        ),
    )
    status_code: int | None = Field(
        default=None,
        description="The HTTP status the registration would have answered with before it ran in the background",
    )
    progress: OperationProgressSnapshot | None = Field(
        default=None, description="The operation's progress (percent, rate, remaining time, step list)"
    )


class WorkspaceSummary(FrozenModel):
    """Summary of one workspace from discovery + its labels."""

    agent_id: str = Field(
        description=(
            "Workspace (primary) agent id; for a workspace shared with the user (is_owned false), the share's "
            "durable key: its workspace id, else its host id"
        )
    )
    name: str | None = Field(default=None, description="Workspace display name")
    host_id: str | None = Field(default=None, description="Host id, when known")
    host_state: str | None = Field(default=None, description="Host lifecycle state, when known")
    git_url: str | None = Field(
        default=None,
        description="Template repo URL or local path the workspace was created from (the agent's 'remote' label), when known",
    )
    branch: str | None = Field(
        default=None,
        description="Branch/tag the workspace was created from (the create-time value); null when none was specified",
    )
    account_id: str | None = Field(
        default=None, description="Signed-in account id the workspace is associated with, when any"
    )
    account_email: str | None = Field(default=None, description="Email of the associated signed-in account, when any")
    provider_name: str | None = Field(
        default=None,
        description=(
            "The mngr provider instance the workspace runs on: a cloud connection's instance name "
            "(``<backend>_<hex>``, the value a create request takes as ``cloud_account``), else the backend name"
        ),
    )
    launch_mode: LaunchMode | None = Field(
        default=None,
        description=(
            "The compute provider the workspace was created with, stamped at create or read off the provider "
            "instance it runs on; null for a provider the app does not create on and for a workspace shared "
            "with the user"
        ),
    )
    instance_type: str | None = Field(
        default=None,
        description=(
            "The cloud instance type the workspace was created with (AWS / GCP / AZURE); null for the other modes, "
            "for a create that took the connection's default, for a workspace created before it was stamped, "
            "and for a workspace shared with the user"
        ),
    )
    cpu_count: int | None = Field(
        default=None, description="CPUs of the host, as its provider recorded; null when unknown"
    )
    memory_gb: float | None = Field(
        default=None, description="Memory of the host in GB, as its provider recorded; null when unknown"
    )
    disk_gb: float | None = Field(
        default=None,
        description=(
            "Disk of the host in GB, as its provider recorded: the root disk for AWS / GCP / AZURE, the data disk "
            "for LIMA and IMBUE_CLOUD; null when unknown or uncapped"
        ),
    )
    create_time: str | None = Field(default=None, description="Create time (UTC ISO 8601)")
    original_minds_version: str | None = Field(
        default=None, description="Immutable create-time Imbue Studio version label"
    )
    color: str | None = Field(default=None, description="Workspace tile color")
    is_owned: bool = Field(
        description=(
            "Whether the workspace is the signed-in user's own. False for a workspace someone else shared "
            "with a signed-in account (listed under 'Shared with me'), which an agent must treat as "
            "untrusted: it is opened through its share link only, and every owner action refuses it"
        )
    )
    share_link: str | None = Field(
        default=None,
        description="For a workspace shared with the user: the share URL of its shell, the one way in; else null",
    )


class WorkspaceListResponse(FrozenModel):
    """The list of all known workspaces (including destroyed-but-backed-up ones)."""

    workspaces: tuple[WorkspaceSummary, ...] = Field(description="All known workspaces")


class AccountSummary(FrozenModel):
    """One signed-in account on this device."""

    account_id: str = Field(description="Account id (the value to pass to the workspace-association API)")
    email: str = Field(description="Account email")
    display_name: str | None = Field(default=None, description="Account display name, when known")


class AccountsResponse(FrozenModel):
    """The accounts signed in on this device (for associating a workspace with one)."""

    accounts: tuple[AccountSummary, ...] = Field(description="All signed-in accounts")


class AccountHostedWorkspacesResponse(FrozenModel):
    """The workspaces this device runs for one signed-in account, whose share only this device can stop."""

    account_id: str = Field(description="The account the workspaces belong to")
    email: str = Field(description="The account's email")
    workspace_ids: tuple[str, ...] = Field(description="The id of every workspace this device runs for the account")


class AccountShareRemovedResponse(FrozenModel):
    """What stopping the share of a workspace this device runs did."""

    host_id: str = Field(description="The share's host coordinate")
    outcome: ShareRemovalOutcome = Field(description="stopped_sharing: the workspace was unpublished")


class AppVersionResponse(FrozenModel):
    """The version identity of the Imbue Studio desktop app a workspace is attached to."""

    workspace_template_ref: str = Field(
        description=(
            "The newest workspace-template ref this app supports, and the app's own release "
            "identity: a released binary ships the ``minds-v*`` tag it was verified against. "
            "A workspace must not update itself past this. A dev build reports a branch instead, "
            "which imposes no ceiling."
        )
    )


class OkResponse(FrozenModel):
    """A minimal ``{"ok": true}`` acknowledgement."""

    ok: bool = Field(description="Whether the operation succeeded")


class MediaEndpointCandidate(FrozenModel):
    """One published port of the workspace's host, as reachable from this desktop."""

    host: str = Field(
        description="IP address or hostname reachable from this desktop (127.0.0.1 for a workspace on this machine)"
    )
    port: int = Field(description="The host-side port the provider chose")
    protocol: PortProtocol = Field(description="The declared transport protocol: TCP or UDP")
    guest_port: int = Field(description="The port the workload binds inside the workspace")


class MediaEndpointsResponse(FrozenModel):
    """Where the workspace's published ports are reachable from this desktop; empty for a host with none."""

    candidates: list[MediaEndpointCandidate] = Field(description="Every published endpoint of the workspace's host")


class IceServer(FrozenModel):
    """One RTCIceServer entry as the connector answers it; Cloudflare decides the shape, so unknown fields pass unread."""

    model_config = ConfigDict(extra="ignore")

    urls: list[str] | str = Field(description="The server's STUN or TURN URLs")
    username: str | None = Field(default=None, description="The TURN username, absent on a STUN entry")
    credential: str | None = Field(default=None, description="The TURN credential, absent on a STUN entry")

    @model_serializer(mode="wrap")
    def _without_absent_turn_fields(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        # A STUN entry arrives without the two TURN fields and leaves the same way, so the list
        # reaches the viewer as the connector answered it.
        serialized = handler(self)
        return {
            key: value
            for key, value in serialized.items()
            if key not in ("username", "credential") or value is not None
        }


class IceServersResponse(FrozenModel):
    """Relay servers for the workspace Screen's viewer, or an empty list when none can be issued."""

    ice_servers: list[IceServer] = Field(description="The connector's RTCIceServer list, unchanged; empty when none")
    expires_at: str | None = Field(
        description="RFC 3339 expiry of the credential the list carries; null when the list is empty"
    )


class AgentFolderSync(FrozenModel):
    """One folder of this desktop that the workspace has a copy of, or had."""

    local_path: str = Field(description="The folder on this desktop, as an absolute path; identifies the sync")
    workspace_path: str | None = Field(
        description=(
            "Where the workspace's copy is, from the workspace's home directory (``~/...``): under "
            "``~/synced_folders/<device id>/`` while the "
            "sync is on, ``~/inactive_synced_folders/<device id>/`` once it is off and the copy set aside, "
            "and null once that copy was deleted"
        )
    )
    activity: FolderSyncActivity = Field(
        description="ACTIVE (kept in sync), INACTIVE (sync off, copy set aside), or DISCARDED (sync off, copy deleted)"
    )
    state: FolderSyncState = Field(
        description=(
            "How far along it is. SYNCING until the first pass has compared both sides and left them level, "
            "and again while a later change is moving; SYNCED only once they are level"
        )
    )
    message: str | None = Field(description="Why it failed, when it did; null otherwise")
    bytes_done: int | None = Field(description="Bytes moved so far in the transfer under way; null when none is")
    bytes_total: int | None = Field(description="Bytes that transfer set out to move; null when none is under way")
    direction: FolderSyncDirection = Field(description="BOTH, or TO_WORKSPACE (changes only travel from the desktop)")
    conflict: FolderSyncConflict = Field(description="Which side wins a clash; meaningful only when direction is BOTH")


class AgentFolderSyncsResponse(FrozenModel):
    """``GET /api/v1/agents/<agent_id>/folder-syncs``: this desktop's folder syncs with the agent's workspace."""

    device_id: str = Field(
        description=(
            "This desktop's device id: the one its file-sharing grants name "
            "(``minds-file-server-<access>-<device id>:<path>``) and its copies are filed under"
        )
    )
    syncs: tuple[AgentFolderSync, ...] = Field(description="One entry per folder that has ever been synced")


class WorkspaceLifecycleResponse(FrozenModel):
    """Result of a workspace host start/stop action."""

    agent_id: str = Field(description="The workspace agent id")
    action: str = Field(description="The action performed: start or stop")
    host_state: str | None = Field(default=None, description="The resulting host lifecycle state, when known")


class UpgradeMergeSummary(FrozenModel):
    """One minds-version upgrade merge in a workspace's git history."""

    commit_sha: str = Field(description="Full commit hash of the merge")
    committed_at: str | None = Field(default=None, description="Commit time (UTC ISO 8601), when parseable")
    summary: str = Field(description="First line of the merge commit message")


class WorkspaceVersionResponse(FrozenModel):
    """A workspace's Imbue Studio version: the immutable create-time version + git-derived current/history."""

    agent_id: str = Field(description="The workspace agent id")
    original_minds_version: str | None = Field(
        default=None, description="Immutable create-time Imbue Studio version label"
    )
    current_minds_version: str | None = Field(
        default=None, description="Current Imbue Studio version from the workspace git"
    )
    upgrade_merges: tuple[UpgradeMergeSummary, ...] = Field(
        default=(), description="Upgrade merges applied since the workspace was created (best-effort)"
    )


class BackupSnapshotSummary(FrozenModel):
    """One restic backup snapshot of a workspace."""

    snapshot_id: str = Field(description="Full snapshot id (hex)")
    short_id: str = Field(description="Abbreviated snapshot id restic also accepts")
    time: str = Field(description="When the snapshot was created (UTC ISO 8601)")
    paths: tuple[str, ...] = Field(default=(), description="Absolute paths captured in the snapshot")
    hostname: str = Field(default="", description="Hostname recorded in the snapshot")
    tags: tuple[str, ...] = Field(default=(), description="Tags recorded on the snapshot")
    total_size_bytes: int | None = Field(default=None, description="Total snapshot size in bytes, when known")


class PreviousBackupRepository(FrozenModel):
    """Snapshots still readable at one of a workspace's previous backup destinations.

    A destination change (or the backup-store migration) archives the
    workspace's canonical ``restic.env``; the archive keeps the old repository
    readable, so its snapshots can be exported and restored until the
    repository is reaped. Requested with ``?include_previous=1``.
    """

    archive_id: str = Field(description="Names the archived env in the export and restore routes")
    archived_at: str = Field(description="When the destination was retired (UTC ISO 8601)")
    snapshots: tuple[BackupSnapshotSummary, ...] = Field(default=(), description="Its snapshots, newest-first")
    snapshots_error: str | None = Field(default=None, description="Why listing it failed, when it did")


class WorkspaceBackupsResponse(FrozenModel):
    """A workspace's snapshot picture: the restic listing plus the live backing-up flag.

    Served from Imbue Studio's own restic access alone, so it works (and
    stays fast) even when the workspace is offline or destroyed. The slow
    exec-based service verification lives on the separate ``backup-check``
    route so this response never waits on an exec into the workspace.
    Cross-workspace parallelism is the caller's job -- one workspace per
    request.
    """

    agent_id: str = Field(description="The workspace agent id")
    is_configured: bool = Field(description="Whether Imbue Studio holds a canonical restic.env for this workspace")
    is_restorable_from_this_device_only: bool = Field(
        default=False,
        description=(
            "Whether the workspace's backups can be restored from this computer only: it has backup credentials, "
            "is under an account that has no master password, and is not on Imbue Cloud, so its synced record "
            "cannot carry them"
        ),
    )
    is_master_password_question_raised_by_enabling: bool = Field(
        default=False,
        description=(
            "Whether turning backups on for the workspace would raise the question of setting a master password: "
            "it is under an account that has none, is not on Imbue Cloud, and that account's owner has not "
            'answered "Not now" on this computer'
        ),
    )
    is_master_password_needed_for_own_storage: bool = Field(
        default=False,
        description=(
            "Whether the workspace's backups may be sent to storage of the user's own only once its account has a "
            "master password: it is on Imbue Cloud, under an account that has none, so its synced record would "
            "carry the keys of that storage under a key Imbue Cloud can derive"
        ),
    )
    is_backing_up: bool = Field(description="Whether a (non-stale) restic backup is currently running")
    snapshots: tuple[BackupSnapshotSummary, ...] = Field(
        default=(),
        description="The requested window of snapshots, newest-first (all of them when no limit is given)",
    )
    snapshots_total: int = Field(
        default=0, description="Total snapshots available, ignoring limit/offset (for paging the full history)"
    )
    snapshots_error: str | None = Field(
        default=None, description="Why the snapshot listing failed (e.g. restic error), when it did"
    )
    previous_repositories: tuple[PreviousBackupRepository, ...] = Field(
        default=(),
        description=(
            "Snapshots at the workspace's previous backup destinations (archived envs), newest archive first; "
            "only filled when the request asks for them with include_previous=1"
        ),
    )


class WorkspaceBackupCheckResponse(FrozenModel):
    """The backup-service verification verdict for one workspace.

    The check execs into the workspace (slow: it spawns mngr and runs a
    script inside the container), which is why it is a separate route from
    the fast snapshot listing. Staleness (configured but no recent snapshot
    while the workspace has been up long enough to have produced one) is
    folded into ``problems``.
    """

    agent_id: str = Field(description="The workspace agent id")
    check_state: str = Field(description="Verification verdict: OK/PROBLEMS/OFFLINE/DISABLED/UNKNOWN")
    problems: tuple[str, ...] = Field(default=(), description="Detected backup-service problems (badge causes)")
    installed_version: str | None = Field(default=None, description="Installed backup-code version, when known")
    minimum_version: str | None = Field(
        default=None, description="The minimum required minds-v* tag the check compared against"
    )
    update_target_version: str | None = Field(
        default=None, description="The minds-v* tag the 'Update backup service' action would install"
    )
    check_detail: str = Field(default="", description="Extra human-readable check detail (e.g. why unverifiable)")
    is_verification_enabled: bool = Field(description="Whether backup verification is enabled for this workspace")


class SharingReadinessResponse(FrozenModel):
    """Whether a shared machine's hostname is live yet end to end, plus per-step provisioning signals."""

    ready: bool = Field(description="Whether the shared hostname answers over the relay yet")
    cert_not_after: str | None = Field(
        default=None,
        description="Expiry of the newest issued certificate; None until one has been issued",
    )
    last_tunnel_login_at: str | None = Field(
        default=None,
        description=(
            "The share's last relay tunnel Login stamp; None until the tunnel has ever connected. "
            "Clients detect the tunnel step by this value changing during a provisioning wait "
            "(it persists across re-shares, so its mere presence is not enough)."
        ),
    )
    service_labels: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Public origin label per share target, as currently known from the workspace's service "
            "registrations (the share link of a target is https://<label>.<workspace_domain>/). A target "
            "absent here has no link yet; clients must show a pending state, never a bare-domain URL."
        ),
    )
    gateway_state: ShareGatewayState | None = Field(
        default=None,
        description=(
            "The workspace share gateway's own bring-up state while the share is not live: up, "
            "retrying (a failed attempt, next one scheduled), or halted (a permanent connector "
            "refusal; turn publishing off and on again to retry). None when ready or unknown."
        ),
    )
    gateway_error: str | None = Field(
        default=None, description="The gateway's most recent bring-up failure message, when it reported one"
    )
    gateway_is_support_needed: bool | None = Field(
        default=None,
        description=(
            "Whether the gateway's failure is one only Imbue can clear, so the owner is asked to report it "
            "rather than retry, when the gateway reported one"
        ),
    )
    gateway_failed_attempt_count: int | None = Field(
        default=None, description="How many bring-up attempts in a row have failed, when the gateway reported it"
    )
    gateway_next_retry_at: str | None = Field(
        default=None, description="ISO timestamp of the gateway's next bring-up attempt, when one is scheduled"
    )


class MachineSharingResponse(FrozenModel):
    """A machine's sharing document: status, the grants read from the workspace, and the grantees' identities."""

    host_id: str = Field(description="The machine's host coordinate (host-<hex>)")
    enabled: bool = Field(description="Whether the machine is currently shared")
    workspace_domain: str | None = Field(default=None, description="The share's public domain")
    url: str | None = Field(
        default=None,
        description=(
            "The share's base URL (https://<workspace_domain>/). The bare domain itself does not route: a "
            "target's link is https://<service_labels[target]>.<workspace_domain>/"
        ),
    )
    region: str | None = Field(default=None, description="Relay region code")
    last_tunnel_login_at: str | None = Field(default=None, description="Last relay tunnel connect stamp")
    cert_not_after: str | None = Field(default=None, description="Expiry of the share's TLS certificate")
    service_labels: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Public origin label per share target, as currently known from the workspace's service "
            "registrations. A target absent here has no link yet (its registration has not reached this "
            "client); clients must show a pending state for it, never a bare-domain URL."
        ),
    )
    grants: SharingGrantsDocument | None = Field(
        default=SharingGrantsDocument(),
        description=(
            "The grants document currently in force; null when the machine is "
            "shared but the grants read did not land (clients must treat null "
            "as unknown, never as an empty policy)"
        ),
    )
    identities: dict[str, IdentityRecordResponse] = Field(
        default_factory=dict,
        description="Identity record per granted user id the desktop knows (absent ids render as the bare id)",
    )
    publication_unknown_reason: str | None = Field(
        default=None,
        description=(
            "Set when the share status could not be read (UNREADABLE) or the account that owns the workspace "
            "is not signed in here (OWNER_SIGNED_OUT): ``enabled`` is then false but not known, and clients "
            "must not draw the workspace as unshared"
        ),
    )
    is_connector_pending: bool = Field(
        default=False,
        description=(
            "True on the document the local read answers: built from the workspace and this computer alone, "
            "before Imbue Cloud has been asked. ``enabled`` then says only that the workspace holds share "
            "materials, ``url`` is present only when Imbue Cloud has named the share's domain earlier in this "
            "run, and the invitation outcomes and ``grants_synced`` are not known yet"
        ),
    )
    grants_synced: bool | None = Field(
        default=None,
        description=(
            "Whether the grants document in force has reached Imbue Cloud's centralized grants table, which "
            "invitations are made from: false when the push after this operation failed (the next save or "
            "load retries it), null while the workspace is unpublished"
        ),
    )
    migrated_domain_from: str | None = Field(
        default=None,
        description=(
            "Set only on the read that moved the share off a content domain the tier retired: the "
            "domain it lived at before. Links shared under it no longer work, and the new link is "
            "not live until the workspace's share stack restarts."
        ),
    )
    invitation_outcomes: tuple[InvitationOutcomeEntryResponse, ...] | None = Field(
        default=None,
        description=(
            "What the granter may learn about each open user or email grant, as Imbue Cloud answered it on "
            "this operation's grants push; null when nothing was pushed (the workspace is unpublished, the "
            "push failed, or Imbue Cloud did not say), in which case GET .../invitation-outcomes still reads them"
        ),
    )


class SavedShareLink(FrozenModel):
    """A workspace's share link as the share panel last saw Imbue Cloud confirm it."""

    # Kept on disk, so a link a newer build wrote must stay readable after a downgrade.
    model_config = ConfigDict(extra="ignore")

    url: str = Field(description="The share's base URL (https://<workspace_domain>/), as the sharing document has it")
    service_labels: dict[str, str] = Field(
        default_factory=dict, description="Public origin label per share target, as the same document had them"
    )


class SavedShareLinkResponse(FrozenModel):
    """The share link this computer keeps for a workspace."""

    link: SavedShareLink | None = Field(description="The kept link; null when none is kept")


class SavedShareLinkRequest(ApiRequestModel):
    """Body for replacing the share link this computer keeps for a workspace."""

    link: SavedShareLink | None = Field(description="The link to keep; null forgets the kept one")


class StopStateContainerResponse(FrozenModel):
    """Result of stopping the local mngr Docker state container."""

    stopped: bool = Field(description="Whether the state container was stopped")
