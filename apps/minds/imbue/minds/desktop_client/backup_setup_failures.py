"""Telling the user that backups could not be set up for a workspace created on an older template.

A workspace on a template from before workspaces set up their own backups has them set up by this app, on a
detached thread once its create has ended, with nobody watching. When that gives up, the notification feed says
so. The workspace's Backups page offers the backups again.

CLEANUP: remove this module, with ``AgentCreator._provision_backups`` and what it is wired to, once
SECURITY_FLOOR_VERSION reaches the first template release in which a workspace applies its own initial data.
"""

from enum import auto
from typing import assert_never

from pydantic import Field

from imbue.imbue_common.enums import UpperCaseStrEnum
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.pure import pure
from imbue.minds.desktop_client.backend_resolver import BackendResolverInterface
from imbue.minds.desktop_client.notification_feed import NotificationFeed
from imbue.minds.desktop_client.workspace_event_card import build_workspace_system_event_card
from imbue.mngr.primitives import AgentId


class BackupSetupFailureKind(UpperCaseStrEnum):
    """What kind of failure stopped a new workspace's backup setup."""

    # The account's Imbue Cloud plan has no room for another backup repository.
    STORAGE_QUOTA = auto()
    # Anything else (most often a workspace that never became reachable).
    OTHER = auto()


@pure
def backup_setup_failure_body(kind: BackupSetupFailureKind) -> str:
    """The notification's body: what is true for the workspace, never the failure's raw text."""
    match kind:
        case BackupSetupFailureKind.STORAGE_QUOTA:
            return "Your Imbue Cloud plan has no room for this workspace's backups."
        case BackupSetupFailureKind.OTHER:
            return "Backups aren't set up for this workspace yet."
        case _ as unreachable:
            assert_never(unreachable)


class BackupSetupFailureReporter(FrozenModel):
    """Lands a detached backup setup's final failure for a workspace in the notification feed.

    The workspace's display name and accent are resolved at report time (the creator does not hold the
    resolver), so the entry reads like every other workspace-scoped one.
    """

    model_config = {"arbitrary_types_allowed": True, "frozen": True, "extra": "forbid"}

    notification_feed: NotificationFeed = Field(frozen=True, description="The feed the event is appended to")
    backend_resolver: BackendResolverInterface = Field(frozen=True, description="Resolves the workspace's display")

    def __call__(self, agent_id: AgentId, kind: BackupSetupFailureKind) -> None:
        self.notification_feed.append_system_event(
            build_workspace_system_event_card(
                agent_id=agent_id,
                title="Backup setup failed",
                body=backup_setup_failure_body(kind),
                link_path="",
                backend_resolver=self.backend_resolver,
            )
        )
