"""The backend's client for a workspace's own routes (``/api/workspace/...`` on its shell, ``system_interface``).

A workspace on a template with the routes serves the state it owns over HTTP: its sharing grants, its profile
snapshot and timezone, its backups, and its updates. The front end calls most of them from the window
(``frontend/src/platform/workspace/routes.ts``). The backend calls the ones its own work still needs: the
sharing state and grants while it gives a workspace web access, the update routes that start, arm, cancel and
skip an update for a workspace whose row it still hands the front end, the read of the update state for any
workspace whose update it follows, and the backup routes, which it reads to keep its copy of a workspace's
backup credentials current and writes when a create it ran has storage to hand over. It keeps the command it
ran through ``mngr exec`` for a workspace on a template from before the routes.

A workspace names the operations it serves in its status route, which the client asks before the first
operation it sends that workspace and keeps for ten minutes at most. The front end reads the same status in
TypeScript, and ``frontend/workspace-status-cases.json`` holds both readers to one reading of every answer
(``workspace_status_cases_test.py``). Every call answers one of five things, which a caller must tell apart
(``WorkspaceRouteReach``):

- **SERVED**: the route answered, with a 2xx or with a refusal of its own. The caller uses the answer.
- **NOT_SERVED**: the workspace does not name the operation; a route that answers 404 has the status asked
  again, and is read by what the workspace then names. The caller runs its command for a workspace on a
  template from before the route.
- **NOT_REACHED**: the forward answered for itself (its ``X-Mngr-Forward-Reason`` header marks that), no
  answer came, or the status was answered with anything but a 200 or a 404. The caller does what it does when
  its command cannot reach the workspace.
- **FAILED**: the route answered with something that is neither a 2xx this app can read nor a refusal of its
  own (a 4xx): a 5xx, a 2xx in another shape, or a 404 from a workspace that still names the operation when
  its status is asked again. The caller reports the failure and does not fall back to the command: a workspace
  that names an operation and fails it has a fault to report, and running the older code against it could hide
  the fault or act twice.
- **NEWER_WORKSPACE**: the workspace's compatibility number is higher than this build knows
  (``SUPPORTED_WORKSPACE_COMPATIBILITY``). Nothing was sent. The caller refuses with
  ``NEWER_WORKSPACE_SENTENCE`` and never runs the command: an operation such a workspace does not name is
  missing because the template moved on, not because it is too old to have it.

The same rule holds for everything else the backend would run inside a workspace: a command or a program of its
own is run only where ``is_workspace_too_new`` answers no.

Requests go through ``WorkspaceServiceForwardRoute``: the
forward stamps the owner's identity, and the client adds no credential. Every route can be sent again safely, so
a caller that got no answer sends its request again, as it would run its command again.

The template checks in a description of the routes (``system/apps/system_interface/workspace_routes_api.json``);
``test_workspace_routes_alignment.py`` holds ``WORKSPACE_ROUTE_SPECS`` and the models here to it.
"""

import json
import math
import threading
import time
from collections.abc import Callable
from collections.abc import Mapping
from enum import auto
from typing import Final
from typing import Generic
from typing import TypeGuard
from typing import TypeVar

import httpx2
from loguru import logger
from pydantic import BaseModel
from pydantic import ConfigDict
from pydantic import Field
from pydantic import PrivateAttr
from pydantic import ValidationError
from pydantic import ValidatorFunctionWrapHandler
from pydantic import field_validator

from imbue.imbue_common.enums import UpperCaseStrEnum
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.mutable_model import MutableModel
from imbue.imbue_common.pure import pure
from imbue.minds.desktop_client.update_status import UpdateActivity
from imbue.minds.desktop_client.update_status import UpdateSkipReason
from imbue.minds.desktop_client.update_status import UpdateStartedBy
from imbue.minds.desktop_client.update_status import UpdateVerdict
from imbue.minds.desktop_client.workspace_service_route import FORWARD_REQUEST_TIMEOUT_SECONDS
from imbue.minds.desktop_client.workspace_service_route import WorkspaceServiceForwardRoute
from imbue.minds.desktop_client.workspace_service_route import describe_forward_transport_failure
from imbue.minds.desktop_client.workspace_service_route import forward_answer_detail
from imbue.minds.desktop_client.workspace_service_route import service_forward_host
from imbue.mngr.primitives import AgentId
from imbue.mngr_forward.primitives import ServiceLabel
from imbue.mngr_forward.proxy_pages import PROXY_REASON_HEADER
from imbue.mngr_imbue_cloud.wire import WireModel
from imbue.mngr_imbue_cloud.wire import describe_problems_without_values
from imbue.mngr_imbue_cloud.wire import validate_wire

# The shell's registered service name. Its origin through ``mngr forward`` is
# ``system_interface.<workspace id>.localhost``: the forward resolves an origin label it holds no mapping for
# as the service name itself.
SYSTEM_INTERFACE_SERVICE_NAME: Final[ServiceLabel] = ServiceLabel("system_interface")

WORKSPACE_STATUS_PATH: Final[str] = "/api/workspace/status"
# The one shape of the status document this client reads.
WORKSPACE_STATUS_SCHEMA: Final[int] = 1
# How long a workspace's status is kept: a workspace can be updated from inside, by an agent, and this bounds
# how long the backend then keeps running commands the workspace no longer needs.
STATUS_KEPT_SECONDS: Final[float] = 600.0

_HTTP_NOT_FOUND: Final[int] = 404

# The highest compatibility number this build can work with. The front end holds the same number
# (``SUPPORTED_WORKSPACE_COMPATIBILITY`` in ``frontend/src/platform/workspace/routes.ts``), and
# ``test_workspace_compatibility_alignment.py`` keeps the two equal.
SUPPORTED_WORKSPACE_COMPATIBILITY: Final[int] = 1
# What a status without the field means: a template from before the number.
_COMPATIBILITY_OF_A_STATUS_WITHOUT_ONE: Final[int] = 1

# The operation a workspace names once it holds its own update settings, and so arms its own updates. The
# backend calls no route for it, since the front end writes those settings: it reads the name alone, to leave
# such a workspace's updates to the workspace.
UPDATE_SETTINGS_OPERATION_NAME: Final[str] = "update.settings.write"

# The code and the sentence of every refusal to act inside a workspace whose compatibility number this build
# does not know.
NEWER_WORKSPACE_CODE: Final[str] = "NEWER_WORKSPACE"
NEWER_WORKSPACE_SENTENCE: Final[str] = (
    "This workspace is on a newer version than this copy of Imbue Studio can work with. "
    "Update Imbue Studio, then try again."
)


class WorkspaceOperation(UpperCaseStrEnum):
    """An operation a workspace may serve a route for; its name on the wire is ``workspace_operation_name``.

    The backend calls a route for each but ``PROFILE_WRITE`` and ``TIMEZONE_WRITE``, which the front end
    writes: it reads those two names alone, to leave a workspace that serves them to the front end
    (``workspace_profile_writer``). ``BACKUPS_DESTINATION_WRITE`` is also the name of a workspace that sets
    up its own backups (``is_workspace_setting_up_its_own_backups``).
    """

    SHARING_READ = auto()
    SHARING_GRANTS_WRITE = auto()
    PROFILE_WRITE = auto()
    TIMEZONE_WRITE = auto()
    UPDATE_READ = auto()
    UPDATE_START = auto()
    UPDATE_SCHEDULE_WRITE = auto()
    UPDATE_SCHEDULE_CANCEL = auto()
    UPDATE_SKIP = auto()
    BACKUPS_READ = auto()
    BACKUPS_DESTINATION_WRITE = auto()
    BACKUPS_CREDENTIALS_READ = auto()


@pure
def workspace_operation_name(operation: WorkspaceOperation) -> str:
    """The fixed string a workspace's status names the operation by (``sharing.grants.write``)."""
    return operation.value.lower().replace("_", ".")


class WorkspaceRouteReach(UpperCaseStrEnum):
    """How far one call of a workspace route got; see the module docstring for what a caller does with each."""

    SERVED = auto()
    NOT_SERVED = auto()
    NOT_REACHED = auto()
    FAILED = auto()
    NEWER_WORKSPACE = auto()


# Answers


class WorkspaceInitialDataState(UpperCaseStrEnum):
    """How the document a workspace was handed when it was created stands."""

    NONE = auto()
    APPLIED = auto()
    FAILED = auto()


class WorkspaceInitialDataStatus(WireModel):
    """A workspace's own account of the document it was handed when it was created."""

    # Text, not the enum: a state this build does not know must read as one that is not APPLIED, and must not
    # make the whole status unreadable, which would read as a workspace from before the routes.
    state: str = Field(
        description="A ``WorkspaceInitialDataState`` (NONE when the workspace found no document and has applied "
        "none), or a state of a later template"
    )
    detail: str = Field(description="Why, for FAILED; '' otherwise")
    applied_at: float | None = Field(description="When it was applied, seconds since the epoch; None unless APPLIED")


class WorkspaceStatusDocument(WireModel):
    """What a workspace serves: the version of its checkout, the operations it has a route for, and how its
    initial data stands."""

    model_config = ConfigDict(populate_by_name=True)

    status_schema: int = Field(alias="schema", description="The shape of the answer")
    template_ref: str = Field(default="", description="The version of the workspace's checkout; '' when unnamed")
    operations: tuple[str, ...] = Field(description="The name of every operation the workspace serves a route for")
    compatibility: int = Field(
        default=_COMPATIBILITY_OF_A_STATUS_WITHOUT_ONE,
        description="The template's compatibility number, raised only by a change an older client could not work with",
    )
    initial_data: WorkspaceInitialDataStatus | None = Field(
        default=None,
        description="How the document the workspace was handed at create stands; None for a template from before "
        "the initial data, which ignores the document",
    )


class WorkspaceGrantList(WireModel):
    """One sharing scope's allow-list as the workspace answers it."""

    users: tuple[str, ...] = Field(default=(), description="User ids granted access")
    emails: tuple[str, ...] = Field(default=(), description="Exact email addresses granted access")
    email_domains: tuple[str, ...] = Field(default=(), description="Whole email domains granted access")


class WorkspaceGrants(WireModel):
    """A workspace's whole grants document as the workspace answers it."""

    workspace: WorkspaceGrantList = Field(default_factory=WorkspaceGrantList, description="Workspace-level grants")
    services: dict[str, WorkspaceGrantList] = Field(default_factory=dict, description="Per-app grants, by app")


class WorkspaceSharingState(WireModel):
    """Whether the workspace holds share materials, and its grants."""

    is_shared: bool = Field(description="Whether share.env exists, the share stack's on-switch")
    grants: WorkspaceGrants | None = Field(
        default=None, description="The grants document; None when the workspace holds none it can read as one"
    )
    grants_error: str = Field(default="", description="'UNREADABLE' when the grants file is there and unreadable")


class WorkspaceGrantsStored(WireModel):
    """The grants document as the workspace stored it."""

    grants: WorkspaceGrants = Field(description="The stored document")


class WorkspaceUpdateStartAttempt(WireModel):
    """The last attempt at starting an update now, and how creating its chat went."""

    attempt_id: str = Field(description="The attempt's id")
    outcome: str | None = Field(default=None, description="The attempt's outcome; None while its chat is created")
    detail: str = Field(default="", description="One line about the outcome")
    chat_agent_name: str = Field(default="", description="The update's chat, once created")
    chat_id: str = Field(default="", description="That chat's id; '' when unknown")
    started_at: float | None = Field(default=None, description="When the attempt began")
    finished_at: float | None = Field(default=None, description="When it ended; None while it runs")


class WorkspaceUpdateAction(UpperCaseStrEnum):
    """Something a client may ask of a workspace's updates as they stand."""

    START = auto()
    SCHEDULE = auto()
    CANCEL_SCHEDULE = auto()
    SKIP = auto()
    DISMISS_OUTCOME = auto()
    DISMISS_NOTE = auto()


class WorkspaceUpdateSettings(WireModel):
    """The update settings a workspace holds."""

    channel: str = Field(description="The release channel the workspace follows")
    feed_base_url: str = Field(description="Where that channel's file is read from")
    is_auto_update_enabled: bool = Field(description="Whether the account's workspaces arm their own updates")
    is_auto_update_enabled_here: bool | None = Field(
        default=None, description="The workspace's own answer, which wins over the account's"
    )
    window_start_hour: int = Field(description="The hour of the owner's day an armed update may start from")
    window_end_hour: int = Field(description="The hour it may no longer start at")
    window_start_hour_here: int | None = Field(default=None, description="The workspace's own start hour")
    window_end_hour_here: int | None = Field(default=None, description="The workspace's own end hour")


class WorkspaceUpdateChannelVersion(WireModel):
    """The version the workspace's release channel is on, as the workspace last read it."""

    channel: str = Field(description="The channel that was read")
    template_ref: str = Field(description="The version the channel's file named; '' when no read has succeeded")
    read_at: float | None = Field(default=None, description="When that version was read")
    checked_at: float | None = Field(default=None, description="When the channel's file was last asked for")
    error: str = Field(default="", description="Why the last read failed; '' when it succeeded")


class WorkspaceUpdateRun(WireModel):
    """The run a client shows: the one under way, or the last one while its outcome or note is not dismissed."""

    started_at: float | None = Field(description="The run's start, which is the name a dismissal gives the run")
    chat_agent_name: str = Field(description="The name of the run's chat; '' while it is being created")
    chat_id: str = Field(description="That chat's id, for opening it; '' when unknown or the chat is gone")
    is_chat_gone: bool = Field(description="Whether the run's chat was deleted")
    started_by: UpdateStartedBy | None = Field(description="Whether a schedule or a start now began the run")
    target_ref: str = Field(description="The version the run aims at; '' for a run nothing of the workspace began")
    override_ref: str = Field(description="The version the user named for the run; '' when none")
    is_holding: bool = Field(description="Whether the run waits on a hold its lead recorded")
    hold_detail: str = Field(description="One line naming what a recorded hold waits on; '' otherwise")
    verdict: UpdateVerdict | None = Field(description="How the run ended; None while it goes or once dismissed")
    verdict_detail: str = Field(description="One line about the verdict; '' when there is none")
    in_place_compatible_ref: str = Field(description="The newest version that could still be applied in place")
    updated_to: str = Field(description="The version a run that landed left the workspace on, until dismissed")
    # CLEANUP: drop the default once ``OLDEST_IN_PLACE_UPDATABLE_VERSION`` is a template whose update read reports
    # the run's recurrence id.
    recurrence_id: str = Field(
        default="",
        description="The recurrence of the Updates chat the run is; '' for a run outside a recurring chat, and from a "
        "template that does not say",
    )


class WorkspaceUpdateStartFailure(WireModel):
    """The last accepted start that made no chat."""

    attempt_id: str = Field(description="The attempt, which a dismissal names")
    code: str = Field(description="Why no chat was made")
    detail: str = Field(description="What the create said, or ''")


class WorkspaceUpdateSchedule(WireModel):
    """The armed schedule."""

    target_ref: str = Field(description="The version the scheduled update goes to")
    override_ref: str = Field(description="The version the user named; '' when the schedule follows the channel's")
    is_auto_armed: bool = Field(description="Whether auto-update armed it, rather than the user")
    window_opens_at: float | None = Field(
        description="When the window the update may start in opens: the one open now, else the next"
    )
    window_closes_at: float | None = Field(description="When that window closes")
    last_skip_reason: UpdateSkipReason | None = Field(
        description="Why the last window closed without the update starting, when it is one of a closed list"
    )
    last_skip_code: str = Field(
        default="",
        description="Why the last window closed without the update starting, as recorded, whether or not this build "
        "knows it; '' for none, and from a template that does not say",
    )


class WorkspaceUpdateState(WireModel):
    """Everything a workspace answers about its updates, as it works them out when asked."""

    as_of: float = Field(description="When the workspace worked this answer out, by its own clock")
    installed_version: str = Field(description="The version of the workspace's checkout; '' when it names none")
    settings: WorkspaceUpdateSettings | None = Field(description="The update settings the workspace holds")
    channel_version: WorkspaceUpdateChannelVersion | None = Field(
        description="The version the settings' channel is on, as the workspace last read it"
    )
    activity: UpdateActivity = Field(description="What an update run is doing")
    run: WorkspaceUpdateRun | None = Field(description="The run on show; None when there is nothing of one")
    start_failure: WorkspaceUpdateStartFailure | None = Field(description="The last accepted start that made no chat")
    schedule: WorkspaceUpdateSchedule | None = Field(description="The armed schedule; None when none is armed")
    needs_sign_in: bool = Field(description="Whether a start or an arm found no AI account signed in")
    is_update_skipped: bool = Field(description="Whether the user skipped the version the channel is on")
    will_self_arm: bool = Field(description="Whether the update is armed without anyone asking, at the next look")
    is_backup_configured: bool = Field(description="Whether the workspace has backups to fall back on")
    allowed_actions: tuple[WorkspaceUpdateAction, ...] = Field(description="What a client may ask as things stand")
    run_record: dict[str, object] | None = Field(description="The latest run's own record, as it is on disk")
    last_start: WorkspaceUpdateStartAttempt | None = Field(description="The last start attempt")


class WorkspaceUpdateOutcome(WireModel):
    """What starting an update or arming a schedule came to."""

    outcome: str = Field(description="The outcome's name; one this build does not know reads as unknown")
    detail: str = Field(default="", description="One line about it")
    attempt_id: str = Field(default="", description="The start attempt a STARTING began")
    state: WorkspaceUpdateState = Field(description="The workspace's updates as the request left them")


class WorkspaceUpdateScheduleCancelled(WireModel):
    """What cancelling a workspace's schedule answered."""

    is_cancelled: bool = Field(description="Whether there was a schedule to cancel")


class WorkspaceUpdateSkipped(WireModel):
    """What skipping a version answered."""

    is_cancelled: bool = Field(description="Whether there was a schedule to cancel")


class WorkspaceBackupDestination(UpperCaseStrEnum):
    """Where a workspace's backups go."""

    NONE = auto()
    IMBUE_CLOUD = auto()
    OWN_STORAGE = auto()


class WorkspaceBackupSetupState(UpperCaseStrEnum):
    """How a workspace's own setup of its backups stands."""

    NONE = auto()
    AWAITING_STORAGE = auto()
    INITIALIZING = auto()
    READY = auto()
    FAILED = auto()


class WorkspaceBackupSetup(WireModel):
    """How the setup of a workspace's backup destination stands."""

    state: WorkspaceBackupSetupState = Field(description="How the setup stands")
    detail: str = Field(default="", description="What failed, or why storage is awaited; '' otherwise")
    retry_at: float | None = Field(default=None, description="When the workspace tries a failed setup again")


class WorkspaceBackupLease(WireModel):
    """Who holds a workspace's backup lease, which keeps two backup operations apart."""

    holder: str = Field(description="The holder's name: 'setup', or one of the desktop's programs")
    taken_at: float = Field(description="When it was taken, seconds since the epoch")
    expires_at: float = Field(description="When it runs out unless renewed, seconds since the epoch")


class WorkspaceBackupRunState(UpperCaseStrEnum):
    """How a workspace's backup runs stand."""

    RUNNING = auto()
    OUT_OF_STORAGE = auto()
    FAILING = auto()
    NONE_YET = auto()
    UP_TO_DATE = auto()
    STALE = auto()


class WorkspaceBackupRuns(WireModel):
    """What the backend reads of how a workspace's backup runs stand."""

    state: WorkspaceBackupRunState = Field(description="How the runs stand")


class WorkspaceBackupState(WireModel):
    """Everything a workspace answers about its backups."""

    destination: WorkspaceBackupDestination = Field(description="Where the backups go")
    setup: WorkspaceBackupSetup = Field(description="How the setup of that destination stands")
    is_configured: bool = Field(description="Whether restic.env is in place, which the backup service runs on")
    is_verification_enabled: bool = Field(description="Whether a client checks the workspace's backups")
    repository: str = Field(description="The repository's address with no credential in it; '' when there is none")
    credentials_digest: str = Field(
        description="The SHA-256, in hex, of the text of the restic.env in use; '' when there is none"
    )
    lease: WorkspaceBackupLease | None = Field(description="Who holds the backup lease; None when nobody does")
    runs: WorkspaceBackupRuns | None = Field(
        default=None,
        description=(
            "How the backup runs stand; None when the workspace says nothing of them, which one on a template "
            "from before them never does, and when it names a state this build does not know"
        ),
    )

    @field_validator("runs", mode="wrap")
    @classmethod
    def _read_runs_this_build_cannot_read_as_none(
        cls, value: object, validate_runs: ValidatorFunctionWrapHandler
    ) -> WorkspaceBackupRuns | None:
        """A workspace may come to name a run state this build does not know, and its backup state is still one
        this build reads: the credentials mirror runs on it."""
        try:
            return validate_runs(value)
        except ValidationError as e:
            logger.trace("Reading a workspace's backup runs as absent: {}", describe_problems_without_values(e))
            return None


class WorkspaceBackupCredentials(WireModel):
    """The credentials a workspace backs up with, as it answers them to its owner alone."""

    env_text: str = Field(description="The whole text of the restic.env in use; '' when there is none")
    digest: str = Field(description="The SHA-256, in hex, of that text; '' when there is none")


# Requests


class WorkspaceGrantedIdentity(FrozenModel):
    """What this desktop knows of one granted account."""

    email: str | None = Field(description="The account's email, or None when unverified")
    display_name: str | None = Field(description="The account's display name, or None when it has none")


class WorkspaceGrantListRequest(FrozenModel):
    """One sharing scope's allow-list to store."""

    users: tuple[str, ...] = Field(description="User ids granted access")
    emails: tuple[str, ...] = Field(description="Exact email addresses granted access")
    email_domains: tuple[str, ...] = Field(description="Whole email domains granted access")


class WorkspaceGrantsRequest(FrozenModel):
    """A whole grants document to store."""

    workspace: WorkspaceGrantListRequest = Field(description="Workspace-level grants")
    services: dict[str, WorkspaceGrantListRequest] = Field(description="Per-app grants, by app")


class ReplaceWorkspaceGrantsRequest(FrozenModel):
    """The grants to store, whole, with what this desktop knows of each granted account."""

    grants: WorkspaceGrantsRequest = Field(description="The whole grants document")
    identities: dict[str, WorkspaceGrantedIdentity] = Field(description="Each granted account, by user id")


class WorkspaceUpdateStartRequest(FrozenModel):
    """The values an update started now runs with."""

    ceiling: str = Field(description="The newest template version this app knows")
    override_ref: str = Field(description="A version the user typed, or ''")
    is_backup_configured: bool = Field(description="Whether this app holds backup credentials for the workspace")


class WorkspaceUpdateScheduleRequest(FrozenModel):
    """Everything a schedule is armed with."""

    ceiling: str = Field(description="The newest template version this app knows")
    window_start_minute_utc: int = Field(description="Minutes past UTC midnight the update window opens at")
    window_length_minutes: int = Field(description="How long the window stays open")
    is_backup_configured: bool = Field(description="Whether this app holds backup credentials for the workspace")
    override_ref: str = Field(description="A version the user typed, or ''")
    is_auto_armed: bool = Field(description="Whether the app armed the schedule by itself")


class WorkspaceUpdateSkipRequest(FrozenModel):
    """The version the user chose to skip for the workspace."""

    target_ref: str = Field(description="The version skipped")
    skipped_at: float = Field(description="When the user chose it, seconds since the epoch")


class WorkspaceImbueCloudStorage(FrozenModel):
    """The storage Imbue Cloud issued for a workspace: what the connector's ``POST /backups/repositories`` answers.

    The token is a plain string here because this model is the request's body, which is sent as it is dumped.
    """

    repository_url: str = Field(description="The repository's address at the backup store")
    rest_username: str = Field(description="The user name restic signs in to the store with")
    rest_password: str = Field(description="The store's token for the repository")


class WorkspaceOwnStorage(FrozenModel):
    """Storage of the user's own, as they typed it. The repository's password is never among the variables."""

    repository: str = Field(description="The repository's address, as restic takes one")
    backend_env: dict[str, str] = Field(description="The variables of the storage (its access keys and the like)")


class WorkspaceBackupDestinationRequest(FrozenModel):
    """Where a workspace's backups are to go, with the storage that destination needs where the caller has some."""

    destination: WorkspaceBackupDestination = Field(description="NONE turns backups off")
    imbue_cloud_storage: WorkspaceImbueCloudStorage | None = Field(
        description="With IMBUE_CLOUD: the storage the connector issued; None has the workspace use what it kept"
    )
    own_storage: WorkspaceOwnStorage | None = Field(
        description="With OWN_STORAGE: the repository and its variables; None has the workspace use what it kept"
    )


# The calls

_AnswerT = TypeVar("_AnswerT", bound=WireModel)


class WorkspaceRouteSpec(FrozenModel, Generic[_AnswerT]):
    """One route of a workspace: the operation it serves, where it is, and what it exchanges."""

    operation: WorkspaceOperation = Field(description="The operation the route serves")
    method: str = Field(description="The HTTP method")
    path: str = Field(description="The route's path on the workspace's shell")
    request_model: type[BaseModel] | None = Field(
        description="The JSON body's model; None for a route that takes no body"
    )
    answer_model: type[_AnswerT] = Field(description="The model of the route's 2xx answer")


READ_SHARING: Final = WorkspaceRouteSpec[WorkspaceSharingState](
    operation=WorkspaceOperation.SHARING_READ,
    method="GET",
    path="/api/workspace/sharing",
    request_model=None,
    answer_model=WorkspaceSharingState,
)
REPLACE_GRANTS: Final = WorkspaceRouteSpec[WorkspaceGrantsStored](
    operation=WorkspaceOperation.SHARING_GRANTS_WRITE,
    method="PUT",
    path="/api/workspace/sharing/grants",
    request_model=ReplaceWorkspaceGrantsRequest,
    answer_model=WorkspaceGrantsStored,
)
READ_UPDATE: Final = WorkspaceRouteSpec[WorkspaceUpdateState](
    operation=WorkspaceOperation.UPDATE_READ,
    method="GET",
    path="/api/workspace/update",
    request_model=None,
    answer_model=WorkspaceUpdateState,
)
START_UPDATE: Final = WorkspaceRouteSpec[WorkspaceUpdateOutcome](
    operation=WorkspaceOperation.UPDATE_START,
    method="POST",
    path="/api/workspace/update/start",
    request_model=WorkspaceUpdateStartRequest,
    answer_model=WorkspaceUpdateOutcome,
)
ARM_UPDATE_SCHEDULE: Final = WorkspaceRouteSpec[WorkspaceUpdateOutcome](
    operation=WorkspaceOperation.UPDATE_SCHEDULE_WRITE,
    method="PUT",
    path="/api/workspace/update/schedule",
    request_model=WorkspaceUpdateScheduleRequest,
    answer_model=WorkspaceUpdateOutcome,
)
CANCEL_UPDATE_SCHEDULE: Final = WorkspaceRouteSpec[WorkspaceUpdateScheduleCancelled](
    operation=WorkspaceOperation.UPDATE_SCHEDULE_CANCEL,
    method="DELETE",
    path="/api/workspace/update/schedule",
    request_model=None,
    answer_model=WorkspaceUpdateScheduleCancelled,
)
SKIP_UPDATE: Final = WorkspaceRouteSpec[WorkspaceUpdateSkipped](
    operation=WorkspaceOperation.UPDATE_SKIP,
    method="POST",
    path="/api/workspace/update/skip",
    request_model=WorkspaceUpdateSkipRequest,
    answer_model=WorkspaceUpdateSkipped,
)
READ_BACKUPS: Final = WorkspaceRouteSpec[WorkspaceBackupState](
    operation=WorkspaceOperation.BACKUPS_READ,
    method="GET",
    path="/api/workspace/backups",
    request_model=None,
    answer_model=WorkspaceBackupState,
)
WRITE_BACKUP_DESTINATION: Final = WorkspaceRouteSpec[WorkspaceBackupState](
    operation=WorkspaceOperation.BACKUPS_DESTINATION_WRITE,
    method="PUT",
    path="/api/workspace/backups/destination",
    request_model=WorkspaceBackupDestinationRequest,
    answer_model=WorkspaceBackupState,
)
READ_BACKUP_CREDENTIALS: Final = WorkspaceRouteSpec[WorkspaceBackupCredentials](
    operation=WorkspaceOperation.BACKUPS_CREDENTIALS_READ,
    method="GET",
    path="/api/workspace/backups/credentials",
    request_model=None,
    answer_model=WorkspaceBackupCredentials,
)

WORKSPACE_ROUTE_SPECS: Final[tuple[WorkspaceRouteSpec, ...]] = (
    READ_SHARING,
    REPLACE_GRANTS,
    READ_UPDATE,
    START_UPDATE,
    ARM_UPDATE_SCHEDULE,
    CANCEL_UPDATE_SCHEDULE,
    SKIP_UPDATE,
    READ_BACKUPS,
    WRITE_BACKUP_DESTINATION,
    READ_BACKUP_CREDENTIALS,
)


class WorkspaceRouteRefusal(FrozenModel):
    """A route's own refusal of a request (a 4xx): its status, its code, its words, and its whole body."""

    status_code: int = Field(description="The HTTP status the route refused under")
    code: str = Field(description="The route's upper-case code for the refusal; '' when it gave none")
    detail: str = Field(description="The route's sentence about it")
    body: dict[str, object] = Field(description="The whole JSON body, for a refusal that carries more")


class WorkspaceRouteCall(FrozenModel, Generic[_AnswerT]):
    """What one call of a workspace route came to."""

    reach: WorkspaceRouteReach = Field(description="How far the call got")
    answer: _AnswerT | None = Field(default=None, description="The route's 2xx answer; None unless it gave one")
    status_code: int | None = Field(default=None, description="The HTTP status of a served answer")
    refusal: WorkspaceRouteRefusal | None = Field(
        default=None, description="The route's own refusal; None unless SERVED with a 4xx"
    )
    failure_detail: str = Field(default="", description="Why the call was not reached, or how it failed")


class WorkspaceStatusRead(FrozenModel):
    """What asking a workspace for its status came to."""

    reach: WorkspaceRouteReach = Field(
        description="SERVED with a status document, NOT_SERVED for a 200 or a 404 that is no status, NOT_REACHED "
        "when no answer came, the forward answered for itself, or the status was answered with any other HTTP status"
    )
    status: WorkspaceStatusDocument | None = Field(default=None, description="The document; None unless SERVED")
    failure_detail: str = Field(default="", description="Why the workspace could not be asked")

    def is_serving(self, operation: WorkspaceOperation) -> bool:
        return self.status is not None and workspace_operation_name(operation) in self.status.operations

    @property
    def is_holding_update_settings(self) -> bool:
        """Whether the workspace holds its own update settings, and so arms its own updates."""
        return self.status is not None and UPDATE_SETTINGS_OPERATION_NAME in self.status.operations

    @property
    def is_too_new(self) -> bool:
        """Whether the workspace's compatibility number is higher than this build knows."""
        return self.status is not None and self.status.compatibility > SUPPORTED_WORKSPACE_COMPATIBILITY


_NOT_CONFIGURED_DETAIL: Final[str] = "this app has no forward to reach a workspace's routes through"

# What a status in a shape this build does not read stands for: a workspace too new for it. Reading it as a
# shell that serves nothing would run the older commands in the workspace, the one thing the number is there
# to stop.
_STATUS_THIS_BUILD_CANNOT_READ: Final[WorkspaceStatusDocument] = WorkspaceStatusDocument(
    status_schema=WORKSPACE_STATUS_SCHEMA, operations=(), compatibility=SUPPORTED_WORKSPACE_COMPATIBILITY + 1
)


def _is_a_whole_number(value: object) -> TypeGuard[int | float]:
    """Whether a JSON value is a number with no fraction, which is all a schema or a compatibility number may be.

    JSON has one kind of number, so ``1.0`` is the whole number one. A string, a boolean, a fraction and a number
    too large to be finite are not whole numbers.
    """
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    return isinstance(value, float) and math.isfinite(value) and value.is_integer()


def _initial_data_of(member: object) -> WorkspaceInitialDataStatus | None:
    """A status's account of the initial data; None for a member that is not one.

    Any text is a state: one this build does not know is kept as it is, for a caller to read as not applied.
    """
    if not isinstance(member, dict):
        return None
    state, detail = member.get("state"), member.get("detail")
    if not isinstance(state, str) or not isinstance(detail, str) or "applied_at" not in member:
        return None
    applied_at = member["applied_at"]
    if applied_at is not None and (isinstance(applied_at, bool) or not isinstance(applied_at, (int, float))):
        return None
    return WorkspaceInitialDataStatus(state=state, detail=detail, applied_at=applied_at)


def _status_document_of(body: Mapping[str, object]) -> WorkspaceStatusDocument | None:
    """A status out of a 200's JSON object; None for anything that is not one.

    Each member is checked by hand, with no coercion, so that this reader and the front end's read every answer
    alike. A schema above the one this build knows, and a schema or a compatibility number that is no whole
    number, is a shape this build cannot read.
    """
    if "schema" not in body:
        return None
    status_schema = body["schema"]
    if not _is_a_whole_number(status_schema) or status_schema > WORKSPACE_STATUS_SCHEMA:
        return _STATUS_THIS_BUILD_CANNOT_READ
    if status_schema != WORKSPACE_STATUS_SCHEMA:
        return None
    compatibility = body["compatibility"] if "compatibility" in body else _COMPATIBILITY_OF_A_STATUS_WITHOUT_ONE
    if not _is_a_whole_number(compatibility):
        return _STATUS_THIS_BUILD_CANNOT_READ
    # A higher number decides whatever else the status holds: a template that raised it may have changed the
    # shape of the rest.
    unread = _STATUS_THIS_BUILD_CANNOT_READ if compatibility > SUPPORTED_WORKSPACE_COMPATIBILITY else None
    operations = body.get("operations")
    if not isinstance(operations, list) or not all(isinstance(name, str) for name in operations):
        return unread
    template_ref = body.get("template_ref", "")
    if not isinstance(template_ref, str):
        return unread
    initial_data_member = body.get("initial_data")
    initial_data = _initial_data_of(initial_data_member) if initial_data_member is not None else None
    if initial_data_member is not None and initial_data is None:
        return unread
    return WorkspaceStatusDocument(
        status_schema=WORKSPACE_STATUS_SCHEMA,
        template_ref=template_ref,
        operations=tuple(operations),
        compatibility=int(compatibility),
        initial_data=initial_data,
    )


def _refuse_json_constant(name: str) -> object:
    raise json.JSONDecodeError(f"{name} is not JSON", name, 0)


def _json_object(response: httpx2.Response) -> dict[str, object] | None:
    """A response's body as a JSON object; None for anything else, a bare ``NaN`` or ``Infinity`` included,
    which ``json`` would read and no other JSON reader does."""
    try:
        body = json.loads(response.text, parse_constant=_refuse_json_constant)
    except ValueError:
        return None
    return {str(key): value for key, value in body.items()} if isinstance(body, dict) else None


def _request_json(body: BaseModel | Mapping[str, object] | None) -> dict[str, object] | None:
    if body is None:
        return None
    if not isinstance(body, BaseModel):
        return dict(body)
    return body.model_dump(mode="json")


class WorkspaceRoutesClient(MutableModel):
    """Calls a workspace's routes through ``mngr forward``, and remembers which operations each workspace serves."""

    model_config = ConfigDict(arbitrary_types_allowed=True, extra="forbid")

    route: WorkspaceServiceForwardRoute = Field(frozen=True, description="How a workspace's shell is reached")
    # The wall clock, as the front end's reader uses: it goes on while the computer sleeps, which a workspace
    # can be updated during.
    clock: Callable[[], float] = Field(
        default=time.time, frozen=True, description="The clock a kept status is aged by, in seconds"
    )

    _lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)
    # agent_id_str -> (when it was read, the document, or None for a shell that serves no operation).
    _status_by_agent: dict[str, tuple[float, WorkspaceStatusDocument | None]] = PrivateAttr(default_factory=dict)
    # The workspaces whose last status that could be read named a compatibility number this build does not
    # know. Kept past the status itself: such a workspace that stops answering its status, or answers it with
    # something that is no status, is still too new.
    _too_new_agent_ids: set[str] = PrivateAttr(default_factory=set)

    def forget_status(self, agent_id: AgentId) -> None:
        """Drop what is kept of a workspace's status: its update finished, so it may serve more than it did."""
        with self._lock:
            self._status_by_agent.pop(str(agent_id), None)

    def _send(
        self,
        agent_id: AgentId,
        method: str,
        path: str,
        json_body: dict[str, object] | None,
        timeout_seconds: float,
    ) -> httpx2.Response | str:
        """One request to the workspace's shell; the response, or why none came."""
        try:
            client = self.route.make_client()
        except OSError as e:
            # The proxy's CA certificate could not be read.
            return f"the forward's client could not be built: {e}"
        with client:
            try:
                return client.request(
                    method,
                    self.route.service_url(path),
                    headers={"Host": service_forward_host(SYSTEM_INTERFACE_SERVICE_NAME, agent_id)},
                    json=json_body,
                    timeout=timeout_seconds,
                )
            except httpx2.RequestError as e:
                return describe_forward_transport_failure(e)

    def read_status(self, agent_id: AgentId, *, is_fresh: bool = False) -> WorkspaceStatusRead:
        """Which operations the workspace serves, asked of it unless a kept answer is young enough.

        A shell from before the routes answers a 404, and one from before that answers the workspace's page with
        a 200: either means the workspace serves no operation. Any other status is a fault of the shell's or of
        what carried the request, which says nothing of what the workspace serves, so the workspace was not
        reached. ``is_fresh`` asks the workspace whatever is kept, for a caller that reads the version the
        status names.
        """
        aid_str = str(agent_id)
        if not is_fresh:
            with self._lock:
                kept = self._status_by_agent.get(aid_str)
            # An age below zero is a clock that was set back, which says nothing of how long ago the status
            # was read.
            if kept is not None and 0 <= self.clock() - kept[0] < STATUS_KEPT_SECONDS:
                return WorkspaceStatusRead(
                    reach=WorkspaceRouteReach.SERVED if kept[1] is not None else WorkspaceRouteReach.NOT_SERVED,
                    status=kept[1],
                )
        answered = self._send(agent_id, "GET", WORKSPACE_STATUS_PATH, None, FORWARD_REQUEST_TIMEOUT_SECONDS)
        if isinstance(answered, str):
            return WorkspaceStatusRead(reach=WorkspaceRouteReach.NOT_REACHED, failure_detail=answered)
        if PROXY_REASON_HEADER in answered.headers:
            return WorkspaceStatusRead(
                reach=WorkspaceRouteReach.NOT_REACHED,
                failure_detail=f"the forward answered {answered.headers[PROXY_REASON_HEADER]}",
            )
        if answered.status_code not in (200, _HTTP_NOT_FOUND):
            return WorkspaceStatusRead(
                reach=WorkspaceRouteReach.NOT_REACHED,
                failure_detail=f"the workspace answered its status with HTTP {answered.status_code}",
            )
        status = self._status_document(answered)
        read = WorkspaceStatusRead(
            reach=WorkspaceRouteReach.SERVED if status is not None else WorkspaceRouteReach.NOT_SERVED, status=status
        )
        with self._lock:
            self._status_by_agent[aid_str] = (self.clock(), status)
            if read.is_too_new:
                self._too_new_agent_ids.add(aid_str)
            elif status is not None:
                self._too_new_agent_ids.discard(aid_str)
            else:
                # An answer that is no status says nothing of the template, so what was last read of it stands.
                pass
        return read

    def is_too_new(self, agent_id: AgentId) -> bool:
        """Whether this build must do nothing inside the workspace beyond opening it and running its lifecycle.

        The one place the backend asks. The status is asked unless a kept answer is young enough, and a
        workspace that cannot be asked keeps the last answer it gave: one never read is not too new.
        """
        return self.is_status_too_new(agent_id, self.read_status(agent_id))

    def is_status_too_new(self, agent_id: AgentId, status: WorkspaceStatusRead) -> bool:
        """``is_too_new`` for a caller that has just read ``status`` and goes on to read more of it."""
        if status.is_too_new:
            return True
        with self._lock:
            return str(agent_id) in self._too_new_agent_ids

    def _status_document(self, response: httpx2.Response) -> WorkspaceStatusDocument | None:
        if response.status_code != 200:
            return None
        body = _json_object(response)
        return _status_document_of(body) if body is not None else None

    def call(
        self,
        agent_id: AgentId,
        spec: WorkspaceRouteSpec[_AnswerT],
        body: BaseModel | Mapping[str, object] | None,
        timeout_seconds: float,
    ) -> WorkspaceRouteCall[_AnswerT]:
        """Call ``spec``'s route in the workspace when the workspace serves its operation."""
        status = self.read_status(agent_id)
        # Asked before anything else: a workspace that is too new must never be read as one too old to have
        # the route, whether or not it answered its status this time.
        if self.is_status_too_new(agent_id, status):
            return WorkspaceRouteCall(
                reach=WorkspaceRouteReach.NEWER_WORKSPACE, failure_detail=NEWER_WORKSPACE_SENTENCE
            )
        if status.reach is WorkspaceRouteReach.NOT_REACHED:
            return WorkspaceRouteCall(reach=WorkspaceRouteReach.NOT_REACHED, failure_detail=status.failure_detail)
        if not status.is_serving(spec.operation):
            return WorkspaceRouteCall(reach=WorkspaceRouteReach.NOT_SERVED)
        answered = self._send(agent_id, spec.method, spec.path, _request_json(body), timeout_seconds)
        where = f"{spec.method} {spec.path}"
        if isinstance(answered, str):
            logger.debug("The workspace route {} of {} was not reached: {}", where, agent_id, answered)
            return WorkspaceRouteCall(reach=WorkspaceRouteReach.NOT_REACHED, failure_detail=answered)
        if PROXY_REASON_HEADER in answered.headers:
            detail = f"the forward answered {answered.headers[PROXY_REASON_HEADER]}"
            logger.debug("The workspace route {} of {} was not reached: {}", where, agent_id, detail)
            return WorkspaceRouteCall(reach=WorkspaceRouteReach.NOT_REACHED, failure_detail=detail)
        status_code = answered.status_code
        if status_code == _HTTP_NOT_FOUND:
            return self._call_of_a_named_route_that_answered_404(agent_id, spec)
        if 200 <= status_code < 300:
            return self._served_answer(agent_id, spec, answered)
        if 400 <= status_code < 500:
            body_object = _json_object(answered) or {}
            code = body_object.get("code")
            return WorkspaceRouteCall(
                reach=WorkspaceRouteReach.SERVED,
                status_code=status_code,
                refusal=WorkspaceRouteRefusal(
                    status_code=status_code,
                    code=code if isinstance(code, str) else "",
                    detail=forward_answer_detail(answered),
                    body=body_object,
                ),
            )
        detail = forward_answer_detail(answered)
        logger.warning("The workspace route {} of {} failed (HTTP {}): {}", where, agent_id, status_code, detail)
        return WorkspaceRouteCall(reach=WorkspaceRouteReach.FAILED, status_code=status_code, failure_detail=detail)

    def _call_of_a_named_route_that_answered_404(
        self, agent_id: AgentId, spec: WorkspaceRouteSpec[_AnswerT]
    ) -> WorkspaceRouteCall[_AnswerT]:
        """What a 404 of a route the kept status named comes to, by what the workspace's status says when asked again.

        What is kept is stale, so it is dropped first. The workspace may have become too new for this build,
        which no older command may be run for, and neither may one be for a workspace that cannot say what it
        serves. One that still names the operation has a fault to report.
        """
        self.forget_status(agent_id)
        fresh = self.read_status(agent_id)
        if self.is_status_too_new(agent_id, fresh):
            return WorkspaceRouteCall(
                reach=WorkspaceRouteReach.NEWER_WORKSPACE, failure_detail=NEWER_WORKSPACE_SENTENCE
            )
        if fresh.reach is WorkspaceRouteReach.NOT_REACHED:
            return WorkspaceRouteCall(reach=WorkspaceRouteReach.NOT_REACHED, failure_detail=fresh.failure_detail)
        where = f"{spec.method} {spec.path}"
        if fresh.is_serving(spec.operation):
            detail = (
                f"the workspace names {workspace_operation_name(spec.operation)} and answered {where} "
                f"with HTTP {_HTTP_NOT_FOUND}"
            )
            logger.warning("The workspace route {} of {} failed: {}", where, agent_id, detail)
            return WorkspaceRouteCall(
                reach=WorkspaceRouteReach.FAILED, status_code=_HTTP_NOT_FOUND, failure_detail=detail
            )
        logger.info("The workspace route {} of {} answered 404; running its command instead", where, agent_id)
        return WorkspaceRouteCall(reach=WorkspaceRouteReach.NOT_SERVED)

    def _served_answer(
        self, agent_id: AgentId, spec: WorkspaceRouteSpec[_AnswerT], response: httpx2.Response
    ) -> WorkspaceRouteCall[_AnswerT]:
        body = _json_object(response)
        try:
            answer = validate_wire(spec.answer_model, body)
        except ValidationError as e:
            detail = (
                f"the workspace answered {spec.method} {spec.path} with something this app cannot read: "
                f"{describe_problems_without_values(e)}"
            )
            logger.warning("Could not read a workspace route's answer from {}: {}", agent_id, detail)
            return WorkspaceRouteCall(
                reach=WorkspaceRouteReach.FAILED, status_code=response.status_code, failure_detail=detail
            )
        return WorkspaceRouteCall(reach=WorkspaceRouteReach.SERVED, status_code=response.status_code, answer=answer)


class BoundWorkspaceRoutes(FrozenModel):
    """The routes of one workspace: the client, and the workspace its calls go to."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    client: WorkspaceRoutesClient = Field(description="Calls the routes")
    agent_id: AgentId = Field(description="The workspace whose routes are called")


def bind_workspace_routes(client: WorkspaceRoutesClient | None, agent_id: AgentId) -> BoundWorkspaceRoutes | None:
    """``client`` bound to one workspace; None where this app has no client."""
    return BoundWorkspaceRoutes(client=client, agent_id=agent_id) if client is not None else None


def call_bound_workspace_route(
    routes: BoundWorkspaceRoutes | None,
    spec: WorkspaceRouteSpec[_AnswerT],
    body: BaseModel | Mapping[str, object] | None,
    timeout_seconds: float,
) -> WorkspaceRouteCall[_AnswerT]:
    """``call_workspace_route`` for a client already bound to its workspace."""
    if routes is None:
        return WorkspaceRouteCall(reach=WorkspaceRouteReach.NOT_SERVED, failure_detail=_NOT_CONFIGURED_DETAIL)
    return routes.client.call(routes.agent_id, spec, body, timeout_seconds)


def call_workspace_route(
    client: WorkspaceRoutesClient | None,
    agent_id: AgentId,
    spec: WorkspaceRouteSpec[_AnswerT],
    body: BaseModel | Mapping[str, object] | None,
    timeout_seconds: float,
) -> WorkspaceRouteCall[_AnswerT]:
    """``client.call``, or NOT_SERVED where this app has no client (no forward), so the caller runs its command."""
    if client is None:
        return WorkspaceRouteCall(reach=WorkspaceRouteReach.NOT_SERVED, failure_detail=_NOT_CONFIGURED_DETAIL)
    return client.call(agent_id, spec, body, timeout_seconds)


def is_workspace_setting_up_its_own_backups(client: WorkspaceRoutesClient | None, agent_id: AgentId) -> bool | None:
    """Whether the workspace's status names the route a backup destination is written through; None for a
    workspace that could not be asked.

    Such a workspace makes its repository's password and installs its own ``restic.env``, so its copy of the
    credentials is the one that is right. No where this app has no client: what the backend does for a
    workspace on a template from before that route is then what runs. A caller must not read None as no: a
    workspace that could not be asked may be either kind.
    """
    if client is None:
        return False
    status = client.read_status(agent_id)
    if status.reach is WorkspaceRouteReach.NOT_REACHED:
        return None
    return status.is_serving(WorkspaceOperation.BACKUPS_DESTINATION_WRITE)


def is_workspace_too_new(client: WorkspaceRoutesClient | None, agent_id: AgentId) -> bool:
    """``client.is_too_new``, or no where this app has no client and so cannot ask a workspace for its status."""
    return client is not None and client.is_too_new(agent_id)
