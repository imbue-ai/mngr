"""The handler of one kind of permission request for a computer's own feature.

A request for something of the user's computers or of the app (``file-sharing``,
``remote-execution``, ``workspace``, ``accounts``) is decided on the computer it
concerns, and what approving one writes depends on that computer. Each kind is
shown, granted and denied through its own ``RequestEventHandler``, so the route
layer stays a thin dispatcher: it authenticates, looks up the pending request
by id, picks the handler that claims the request's wire ``request_type``, and
forwards the rest of the work.

A request for a third-party service has no handler here: the front end shows
and approves it as a sequence of the owner's operations.
"""

from abc import ABC
from abc import abstractmethod
from collections.abc import Sequence
from typing import Literal

from flask import Request
from flask import Response
from pydantic import Field

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.mutable_model import MutableModel
from imbue.minds.desktop_client.backend_resolver import BackendResolverInterface
from imbue.minds.desktop_client.folder_sync_settings import FolderSyncConflict
from imbue.minds.desktop_client.latchkey.gateway_client import StreamedPermissionRequest


class UiWorkspaceVerbChoice(FrozenModel):
    """One grantable minds-workspaces verb in the workspace-permission detail payload."""

    permission: str = Field(description="Detent permission-schema name submitted by the form")
    display_name: str = Field(description="Human-readable label")
    description: str = Field(description="Plain-English summary of what the verb allows")
    is_targeted: bool = Field(description="Whether the verb is scoped to a target workspace id")


class UiFileSharingPermissionDetail(FrozenModel):
    """Inbox detail payload for a file-sharing permission request."""

    kind: Literal["file_sharing"] = "file_sharing"
    request_id: str = Field(description="Request event id")
    agent_id: str = Field(description="Requesting agent id")
    ws_name: str = Field(description="Workspace display name")
    rationale: str = Field(description="Agent's stated reason for the request")
    file_path: str = Field(description="Absolute path the agent asked for")
    access: str = Field(description="Requested access mode (READ or WRITE), verbatim")
    access_human_label: str = Field(description="Human rendering of the access mode ('read-only' / 'read & write')")
    allowed_roots: tuple[str, ...] = Field(description="Absolute WebDAV mount roots a shareable path must be under")
    home_dir: str = Field(description="Absolute home directory used to expand a leading '~'")
    is_sync_supported: bool = Field(
        default=False,
        description="Whether this build can keep a shared folder synced at all; false hides the option",
    )
    is_sync_requested: bool = Field(
        default=False, description="Whether the agent asked for a synchronized copy alongside the access"
    )
    sync_conflict: FolderSyncConflict = Field(
        default=FolderSyncConflict.NEWER,
        description="The clash rule the agent asked for (or the default), which the dialog's dropdown starts on",
    )
    is_edited_path_shareable: bool = Field(
        description="False on a desktop with no device id, which can share only the path the agent asked for"
    )
    sync_unavailable_reason: str = Field(
        default="",
        description="Why the requested path cannot be synced; empty when it can. Greys the option out",
    )


class UiWorkspacePermissionDetail(FrozenModel):
    """Inbox detail payload for a cross-workspace (minds-workspaces) permission request."""

    kind: Literal["workspace"] = "workspace"
    request_id: str = Field(description="Request event id")
    agent_id: str = Field(description="Requesting agent id")
    ws_name: str = Field(description="Workspace display name")
    rationale: str = Field(description="Agent's stated reason for the request")
    verbs: tuple[UiWorkspaceVerbChoice, ...] = Field(description="The grantable verbs, in dialog order")
    checked_permissions: tuple[str, ...] = Field(description="Verb schemas to pre-check")
    target_workspace_id: str | None = Field(description="Workspace the targeted verbs act on, when named")
    target_workspace_name: str | None = Field(description="Display name of the target workspace, when resolvable")
    show_target_choice: bool = Field(description="Whether to offer the all-vs-selected target radio")


class UiAccountsPermissionDetail(FrozenModel):
    """Inbox detail payload for an accounts permission request (all-or-nothing approve)."""

    kind: Literal["accounts"] = "accounts"
    request_id: str = Field(description="Request event id")
    agent_id: str = Field(description="Requesting agent id")
    ws_name: str = Field(description="Workspace display name")
    rationale: str = Field(description="Agent's stated reason for the request")


class UiRemoteExecutionPermissionDetail(FrozenModel):
    """Inbox detail payload for a remote-execution request: letting the workspace's agents run commands here."""

    kind: Literal["remote_execution"] = "remote_execution"
    request_id: str = Field(description="Request event id")
    agent_id: str = Field(description="Requesting agent id")
    ws_name: str = Field(description="Workspace display name")
    rationale: str = Field(description="Agent's stated reason for the request")
    device_hostname: str = Field(description="This computer's hostname, so the dialog can name where commands run")
    program: str | None = Field(
        description=(
            "The one program the grant would admit (a bare name or a '~'-rooted or absolute path), or None when "
            "the request is for any command"
        )
    )
    resolved_program_path: str | None = Field(
        description=(
            "Where the program resolves on this computer right now (a bare name through the user's login-shell "
            "PATH, a path as itself), or None when it resolves to nothing yet; always None for any-command requests"
        )
    )
    is_program_interpreter: bool = Field(
        description=(
            "Whether the program is a shell, a language runtime, or a package runner, which can run anything and "
            "so earns the any-command warning"
        )
    )
    is_setting_enabled: bool = Field(
        description=(
            "Whether this device's master switch (Settings > This computer) is on; while it is off the dialog "
            "offers no Approve and points at the switch"
        )
    )
    is_workspace_shared: bool = Field(
        description=(
            "Whether the asking workspace is shared with other people, as far as this device can tell without "
            "a round trip; the dialog warns, and nothing is refused"
        )
    )


class UiUnsupportedDetail(FrozenModel):
    """Fallback detail when a handler is asked about an event type it does not own."""

    kind: Literal["unsupported"] = "unsupported"
    message: str = Field(description="Short explanation for the UI")


# The content of the dialog of a request for a computer's own feature: one shape per kind, and the
# fallback for a handler asked about a kind it does not own.
RequestDetailPayload = (
    UiFileSharingPermissionDetail
    | UiWorkspacePermissionDetail
    | UiAccountsPermissionDetail
    | UiRemoteExecutionPermissionDetail
    | UiUnsupportedDetail
)


class RequestEventHandler(MutableModel, ABC):
    """Per-request-kind handler for the request inbox flow.

    Each implementation owns building the typed request detail payload,
    applying a grant, applying a deny, and providing the human-readable
    labels the inbox list uses to describe pending requests of its
    kind. The route layer guarantees that ``permission_request.request_type``
    matches ``handles_request_type()`` before calling any of the
    methods below, so subclasses may safely narrow ``permission_request.payload``
    to their concrete payload type.
    """

    @abstractmethod
    def handles_request_type(self) -> str:
        """Return the wire ``request_type`` this handler claims (e.g. ``"predefined"``)."""

    @abstractmethod
    def kind_label(self) -> str:
        """Short, lower-case label shown on inbox list cards (e.g. ``"sharing"``)."""

    @abstractmethod
    def display_name_for_event(self, permission_request: StreamedPermissionRequest) -> str:
        """Human-readable secondary label for the inbox list card.

        Typically the friendly service name (e.g. ``"Slack"`` rather than
        ``"slack"``). Falls back to whatever raw identifier the event
        carries when no nicer label is available.
        """

    @abstractmethod
    def build_request_detail_payload(
        self,
        permission_request: StreamedPermissionRequest,
        backend_resolver: BackendResolverInterface,
        # The agent everything the desktop keeps for the request's workspace is keyed by; empty when none is
        # known. The workspace is the one the request was filed from, whatever agent it names.
        workspace_agent_id: str,
        workspace_name: str,
    ) -> RequestDetailPayload:
        """Build the typed inbox-detail payload for the SPA's right pane.

        The SPA renders the dialog client-side and submits the same form
        fields to the grant/deny routes, so the values here must stay in
        lockstep with what :meth:`apply_grant_request` parses.
        """

    @abstractmethod
    def apply_grant_request(
        self,
        request: Request,
        permission_request: StreamedPermissionRequest,
        # Whether the request's machine keeps it and records its verdict, as decided once for this verdict.
        is_kept_on_machine: bool,
        # The agent everything the desktop keeps for the request's workspace is keyed by; empty when none is
        # known. The workspace is the one the request was filed from, whatever agent it names.
        workspace_agent_id: str,
    ) -> Response:
        """Apply a grant from ``POST /requests/{id}/grant`` and return the response.

        Implementations are responsible for parsing any form body, doing
        the underlying work (rewriting permission files, enabling
        sharing, ...), appending the corresponding response event to the
        inbox, and producing whatever response shape the originating UI
        expects (JSON for JS-driven dialogs, 303 redirects for plain
        form posts -- the route layer is agnostic).

        A request its machine keeps (``is_kept_on_machine``) has its
        verdict recorded by that machine: the handler does the underlying
        work, records nothing, and answers the notice for the page to send.
        """

    @abstractmethod
    def apply_deny_request(
        self,
        request: Request,
        permission_request: StreamedPermissionRequest,
        # Whether the request's machine keeps it and records its verdict, as decided once for this verdict.
        is_kept_on_machine: bool,
    ) -> Response:
        """Apply a deny from ``POST /requests/{id}/deny`` and return the response.

        Same contract as :meth:`apply_grant_request`, minus the underlying
        grant work: for a request this computer's gateway keeps, the handler
        still appends the ``DENIED`` response event so the request stops
        appearing as pending.
        """


def find_handler_for_event(
    handlers: Sequence[RequestEventHandler],
    permission_request: StreamedPermissionRequest,
) -> RequestEventHandler | None:
    """Return the handler that claims ``permission_request.request_type``, or ``None``.

    There is at most one handler per request type by construction (the
    desktop client builds the tuple from a fixed set of handlers); if
    two ever claimed the same type, the first registered one wins.
    """
    for handler in handlers:
        if handler.handles_request_type() == permission_request.request_type:
            return handler
    return None
