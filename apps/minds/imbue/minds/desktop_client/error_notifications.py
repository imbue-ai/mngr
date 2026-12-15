"""Notification-feed entries for error states the user would otherwise miss while the app is out of sight.

Each reporter turns an edge some existing detector already fires into a
system event on the notification feed, so the entry gets everything a feed
entry gets: the bell, the in-app toast, the OS banner when no focused main
window can show the toast, the master toggle and delivery style from
Settings, and the click routing. Nothing here polls.

A detector can re-report a condition it is still in, and a flapping one can
leave and re-enter it, so a reporter for such a condition passes each report
through an :class:`ErrorNotificationGate` first: one entry per episode of a
condition, and none for the same condition again within a cooldown.
"""

import threading
import time
from collections.abc import Callable
from typing import Final
from typing import assert_never

from pydantic import ConfigDict
from pydantic import Field
from pydantic import PrivateAttr

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.mutable_model import MutableModel
from imbue.minds.desktop_client.backend_resolver import BackendResolverInterface
from imbue.minds.desktop_client.environment_signals import ConnectivityDetector
from imbue.minds.desktop_client.environment_signals import EnvironmentBlock
from imbue.minds.desktop_client.folder_sync import FolderSyncSpec
from imbue.minds.desktop_client.home_path import collapse_home
from imbue.minds.desktop_client.notification_feed import NotificationFeed
from imbue.minds.desktop_client.notification_feed import SystemEventCard
from imbue.minds.desktop_client.system_interface_health import AgentHealth
from imbue.minds.desktop_client.system_interface_health import RecoveryFailureCause
from imbue.minds.desktop_client.system_interface_health import SystemInterfaceHealthTracker
from imbue.minds.desktop_client.workspace_color import DEFAULT_WORKSPACE_COLOR
from imbue.minds.desktop_client.workspace_event_card import build_workspace_system_event_card
from imbue.minds.desktop_client.workspace_recovery import read_environment_block
from imbue.mngr.primitives import AgentId

# The shortest time between two entries about the same condition.
ERROR_NOTIFICATION_COOLDOWN_SECONDS: Final[float] = 30 * 60.0

ACCOUNT_SIGNED_OUT_TITLE: Final[str] = "Signed out"

FOLDER_SYNC_LARGE_GROWTH_TITLE: Final[str] = "Synced folder grew"

FOLDER_SYNC_LOW_WORKSPACE_ROOM_TITLE: Final[str] = "Workspace disk nearly full"

WORKSPACE_RECOVERY_FAILED_TITLE: Final[str] = "Workspace isn't responding"

_WORKSPACE_RECOVERY_FAILED_BODY: Final[str] = "Studio couldn't start it again. Open it to restart it."

# A restart cannot fix a host key this device does not trust, so this body offers none.
_HOST_KEY_MISMATCH_RECOVERY_FAILED_BODY: Final[str] = (
    "Studio can't connect to it from this device. Open it to report a bug."
)


class ErrorNotificationGate(MutableModel):
    """Decides which reports of an error condition become feed entries.

    A condition is named by a key. An *episode* is the span from the condition
    being reported to it ending; only its first report is admitted, and not
    even that one when the same key was admitted less than
    ``cooldown_seconds`` ago.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True, extra="forbid")

    cooldown_seconds: float = Field(
        default=ERROR_NOTIFICATION_COOLDOWN_SECONDS,
        frozen=True,
        description="Shortest time between two admitted reports of the same key",
    )
    get_now_seconds: Callable[[], float] = Field(
        default=time.time,
        frozen=True,
        description=(
            "Clock the cooldown is measured on. The wall one, because a suspend does not advance the "
            "monotonic clock, so a cooldown measured on it would outlast its length by every sleep it spans"
        ),
    )
    _lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)
    _open_episode_keys: set[str] = PrivateAttr(default_factory=set)
    _last_admitted_at_by_key: dict[str, float] = PrivateAttr(default_factory=dict)

    def admit_episode_start(self, key: str) -> bool:
        """Report the condition ``key`` names; True only for the first report of an episode outside the cooldown."""
        with self._lock:
            if key in self._open_episode_keys:
                return False
            self._open_episode_keys.add(key)
            now = self.get_now_seconds()
            last_admitted_at = self._last_admitted_at_by_key.get(key)
            if last_admitted_at is not None and now - last_admitted_at < self.cooldown_seconds:
                return False
            self._last_admitted_at_by_key[key] = now
            return True

    def end_episode(self, key: str) -> None:
        """The condition ``key`` names is over; its next report starts a new episode."""
        with self._lock:
            self._open_episode_keys.discard(key)


class AccountSignedOutReporter(FrozenModel):
    """The sync loop's report that it signed out an account whose session could not be refreshed.

    Account-level: the entry reaches that account's windows and lands on
    Settings' Account tab, where the account can sign in again. Every report is news:
    the loop stops refreshing an account it signed out, so it can only report
    the same account again after the user has signed it back in.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True, extra="forbid")

    notification_feed: NotificationFeed = Field(frozen=True, description="The feed the entry is appended to")

    def __call__(self, user_id: str, account_email: str) -> None:
        self.notification_feed.append_system_event(
            SystemEventCard(
                title=ACCOUNT_SIGNED_OUT_TITLE,
                body=(
                    f"Your session for {account_email} expired. Sign in again to keep its workspaces syncing "
                    "and reachable."
                ),
                workspace_agent_id="",
                account_id=user_id,
                workspace_name=account_email,
                workspace_accent=DEFAULT_WORKSPACE_COLOR,
            )
        )


class WorkspaceRecoveryFailureReporter(FrozenModel):
    """Health-tracker on-change callback that reports a workspace whose recovery failed.

    A suppressed connection failure leaves later failed attempts eligible to notify
    in the same outage. Only a return to HEALTHY ends the episode.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True, extra="forbid")

    notification_feed: NotificationFeed = Field(frozen=True, description="The feed the entry is appended to")
    backend_resolver: BackendResolverInterface = Field(frozen=True, description="Resolves the workspace's display")
    tracker: SystemInterfaceHealthTracker = Field(frozen=True, description="Supplies the cause of the failed recovery")
    connectivity_detector: ConnectivityDetector | None = Field(frozen=True, description="This device's network status")
    gate: ErrorNotificationGate = Field(frozen=True, description="Dedupes repeated failures of one workspace")

    def __call__(self, agent_id: AgentId, health: AgentHealth) -> None:
        key = str(agent_id)
        match health:
            case AgentHealth.HEALTHY:
                self.gate.end_episode(key)
            case AgentHealth.STUCK | AgentHealth.RECOVERING:
                pass
            case AgentHealth.RECOVERY_FAILED:
                cause = self.tracker.get_last_recovery_failure_cause(agent_id)
                if cause is None or cause is RecoveryFailureCause.PROVIDER_UNREACHABLE:
                    return
                if (
                    read_environment_block(self.connectivity_detector, self.backend_resolver, agent_id)
                    is not EnvironmentBlock.NONE
                ):
                    return
                if self.gate.admit_episode_start(key):
                    self._report(agent_id, cause)
            case _ as unreachable:
                assert_never(unreachable)

    def _report(self, agent_id: AgentId, cause: RecoveryFailureCause) -> None:
        body = (
            _HOST_KEY_MISMATCH_RECOVERY_FAILED_BODY
            if cause is RecoveryFailureCause.HOST_KEY_MISMATCH
            else _WORKSPACE_RECOVERY_FAILED_BODY
        )
        self.notification_feed.append_system_event(
            build_workspace_system_event_card(
                agent_id=agent_id,
                title=WORKSPACE_RECOVERY_FAILED_TITLE,
                body=body,
                link_path=f"/workspace/{agent_id}",
                backend_resolver=self.backend_resolver,
            )
        )


class FolderSyncLargeGrowthReporter(FrozenModel):
    """Record a large addition to a synced folder, or its low-disk warning, in the activity feed, already read."""

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True, extra="forbid")

    notification_feed: NotificationFeed = Field(frozen=True, description="The feed the entry is appended to")
    backend_resolver: BackendResolverInterface = Field(frozen=True, description="Resolves the workspace's display")
    home_dir: str = Field(frozen=True, description="Written as ``~`` at the start of the folder's path")
    title: str = Field(default=FOLDER_SYNC_LARGE_GROWTH_TITLE, frozen=True, description="The entry's title")

    def __call__(self, spec: FolderSyncSpec, notice: str) -> None:
        path = collapse_home(spec.local_path, self.home_dir.rstrip("/"))
        agent_id = AgentId(spec.agent_id)
        self.notification_feed.append_system_event(
            build_workspace_system_event_card(
                agent_id=agent_id,
                title=self.title,
                body=f"{path}: {notice}",
                link_path=f"/workspace/{agent_id}/options?tab=permissions",
                backend_resolver=self.backend_resolver,
            ),
            is_feed_only=True,
        )
