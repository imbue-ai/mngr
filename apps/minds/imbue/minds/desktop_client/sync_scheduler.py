"""Background scheduler for workspace-record and connection sync.

Runs the reconcile (pull + legacy migration + metadata refresh + dirty pushes
+ definitively-absent tombstoning), then the mirror of each reachable
workspace's backup credentials, event-driven: once after the session's
first complete discovery snapshot, then on a slow periodic tick, and
immediately whenever :meth:`WorkspaceSyncScheduler.kick` is called (sign-in /
sign-out, password changes). A periodic pass that falls due while a workspace
create is in flight is held until the create finishes and settles, so its cold
``mngr imbue_cloud`` subprocesses never compete with the create; kicks are never
held. The legacy password-file conversion runs at the
start of every pass (a no-op once converted). Each pass also pulls every
account's cloud connections, re-materializes the provider blocks, and retires accounts whose imbue_cloud session discovery
reports as expired (one forced refresh; a definitive refusal signs the
account out locally, a transient failure never does). Each pass also asserts,
once for each host while the app runs, that the doorway serving each workspace
the connector lists as shared holds its signed listener open.

One daemon thread; every pass is wrapped so an expected failure (a connector
outage, or any sync / crypto / file error) can never kill the loop.
"""

import threading
import time
import tomllib
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from datetime import datetime
from datetime import timezone
from enum import auto
from typing import Final
from typing import assert_never

from loguru import logger
from pydantic import Field
from pydantic import PrivateAttr
from tomlkit.exceptions import TOMLKitError

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.imbue_common.enums import UpperCaseStrEnum
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.model_update import to_update
from imbue.imbue_common.mutable_model import MutableModel
from imbue.imbue_common.secret_wrapping import SecretWrappingError
from imbue.minds.desktop_client.account_settings_store import AccountSettingsStore
from imbue.minds.desktop_client.agent_creator import AgentCreator
from imbue.minds.desktop_client.backend_resolver import BackendResolverInterface
from imbue.minds.desktop_client.backup_reaper import BackupReaperManager
from imbue.minds.desktop_client.connections.account_lifecycle import has_live_create_on_account
from imbue.minds.desktop_client.connections.connection_store import ConnectionStore
from imbue.minds.desktop_client.connections.primitives import imbue_cloud_provider_name_for_user
from imbue.minds.desktop_client.connections.provider_settings import ProviderSettingsMaterializer
from imbue.minds.desktop_client.dek_store import convert_legacy_password_files
from imbue.minds.desktop_client.forward_identity import ForwardIdentityPublisher
from imbue.minds.desktop_client.imbue_cloud_cli import AuthRefreshOutcome
from imbue.minds.desktop_client.imbue_cloud_cli import IMBUE_CLOUD_AUTH_ERROR_CLASS
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudCli
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudCliError
from imbue.minds.desktop_client.imbue_cloud_cli import SharedWithMeMatchCliInfo
from imbue.minds.desktop_client.latchkey.machine_operations import MachineOperationError
from imbue.minds.desktop_client.latchkey.machine_operations import MachineOperator
from imbue.minds.desktop_client.latchkey.machine_operations import WebAccessOutcome
from imbue.minds.desktop_client.latchkey.permission_overview import resolve_workspace_host_id
from imbue.minds.desktop_client.latchkey_auto_register import DOWN_HOST_STATES
from imbue.minds.desktop_client.session_store import MultiAccountSessionStore
from imbue.minds.desktop_client.shared_with_me_store import SharedWithMeStore
from imbue.minds.desktop_client.workspace_profile_writer import WorkspaceProfileWriter
from imbue.minds.desktop_client.workspace_record_store import RECORD_STATE_ACTIVE
from imbue.minds.desktop_client.workspace_record_store import WorkspaceRecordStore
from imbue.minds.errors import SyncCryptoError
from imbue.minds.errors import WorkspaceSyncError
from imbue.minds.mngr_settings.errors import MindsSettingsError
from imbue.mngr.errors import PROVIDER_AUTHORIZATION_ERROR_TYPE_NAMES
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import ProviderInstanceName

# How often the loop re-reconciles when nothing kicks it. Records change
# rarely; this bounds how stale another device's view can get.
_SYNC_TICK_SECONDS = 60.0
# How often a held periodic pass re-checks whether the create is still in flight.
_CREATE_HOLD_POLL_SECONDS = 1.0
# How long a held periodic pass keeps waiting after the last create finished:
# the welcome-chat seed and the workspace page load run right after DONE.
_POST_CREATE_SETTLE_SECONDS = 15.0
# The longest one periodic pass is held for, so a create that runs long (a Lima
# build inside the VM) still lets the records sync every few minutes.
_MAX_CREATE_HOLD_SECONDS = 120.0
# How often the loop re-checks for the first complete discovery snapshot
# before the first reconcile can run.
_DISCOVERY_POLL_SECONDS = 2.0
# How long :meth:`WorkspaceSyncScheduler.stop` waits for an in-flight pass to
# finish before giving up. Shutdown stops this loop before it tears down the
# shared mngr caller, so a pass that is mid-``mngr`` call must be allowed to
# complete (otherwise its next call would race the caller's teardown). Bounded
# so a wedged pass cannot stall shutdown indefinitely; it matches the root
# concurrency group's own shutdown budget.
_STOP_WAIT_TIMEOUT_SECONDS = 10.0
# Discovery error type names that mean an account instance's session no longer
# authenticates: the plugin's own auth error (what its discovery raises on an
# expired or revoked session) and mngr's not-authorized provider errors.
SESSION_EXPIRED_ERROR_TYPE_NAMES: Final[frozenset[str]] = frozenset(
    {IMBUE_CLOUD_AUTH_ERROR_CLASS, *PROVIDER_AUTHORIZATION_ERROR_TYPE_NAMES}
)
# A refresh that succeeded leaves the errored snapshot in place until the
# bounced observe child reports again, so the same account is not re-refreshed
# on every pass in between; the stamp is taken before the outcome is known, so
# it also spaces out retries after a transient refresh failure.
_SESSION_REFRESH_COOLDOWN_SECONDS: Final[float] = 600.0


class InitialSyncState(UpperCaseStrEnum):
    """Progress of the first record fetch for a just-signed-in account."""

    PENDING = auto()
    FAILED = auto()
    DONE = auto()


class InitialSyncStatus(FrozenModel):
    """First-fetch progress for an account that signed in with no locally synced records.

    Backs the post-signin banner: the landing decision runs before the first
    record pull completes, so a returning user can land on the create form
    while their remote workspaces are still in flight. Tracking that window
    explicitly lets the UI say "fetching..." / "found N" instead of silently
    looking like the account has no workspaces.
    """

    user_id: str = Field(description="SuperTokens user id of the signed-in account")
    email: str = Field(description="Account email, for the banner text")
    state: InitialSyncState = Field(description="PENDING (fetch in flight), FAILED (last pass errored), or DONE")
    workspace_count: int = Field(default=0, description="Active synced workspaces found (DONE only)")
    error: str | None = Field(default=None, description="The last pass's failure description (FAILED only)")


class SyncLoopTiming(FrozenModel):
    """The sync loop's waits, overridable so tests can run the loop in milliseconds."""

    tick_seconds: float = Field(default=_SYNC_TICK_SECONDS, description="Wait between passes when nothing kicks")
    create_hold_poll_seconds: float = Field(
        default=_CREATE_HOLD_POLL_SECONDS, description="Re-check interval while a periodic pass is held for a create"
    )
    post_create_settle_seconds: float = Field(
        default=_POST_CREATE_SETTLE_SECONDS,
        description="How long a held pass keeps waiting after the last create ends",
    )
    max_create_hold_seconds: float = Field(
        default=_MAX_CREATE_HOLD_SECONDS, description="The longest one periodic pass is held for"
    )


def _close_web_access_of_workspace_shared_no_more(machine_operator: MachineOperator, agent_id: str) -> None:
    """Close the signed listener a sync pass opened for a workspace that is listed as shared no more.

    A failure is logged and not tried again: the operator no longer counts the
    host as asserted once it has been told anything, and a listener left open
    serves nobody but the workspace's owner.
    """
    try:
        machine_operator.set_web_access(agent_id, False)
    except MachineOperationError as e:
        logger.warning("Could not close the signed listener of workspace {}, which is shared no more: {}", agent_id, e)


class WorkspaceSyncScheduler(MutableModel):
    """Owns the background sync loop: each pass reconciles workspace records, pulls every
    account's cloud connections (re-materializing the provider blocks afterwards),
    and retires accounts whose imbue_cloud session discovery proves dead."""

    record_store: WorkspaceRecordStore = Field(frozen=True, description="The sync engine the loop drives")
    session_store: MultiAccountSessionStore = Field(frozen=True, description="Source of the signed-in account list")
    resolver: BackendResolverInterface = Field(frozen=True, description="Discovery view records are built from")
    on_discovery_bounce_needed: Callable[[], None] | None = Field(
        default=None,
        frozen=True,
        description=(
            "Invoked after a pass changes something a running discovery observer only reads at launch "
            "(new/changed SSH material, a refreshed account session), so the app can bounce it instead of "
            "waiting for the next poll"
        ),
    )
    backup_reaper: BackupReaperManager | None = Field(
        default=None,
        frozen=True,
        description=(
            "Reaps destroyed workspaces' backups past the retention window. Ticked at the "
            "end of every pass; it runs on its own (much longer) cadence internally"
        ),
    )
    on_shares_retired_elsewhere: Callable[[Mapping[str, Sequence[str]]], None] | None = Field(
        default=None,
        description=(
            "Given user_id -> the workspaces a pass found no longer shared, clears the share materials of the "
            "ones this device hosts (a share retired from another device or by the connector leaves a workspace "
            "whose gateway would otherwise retry its tunnel forever); None skips it"
        ),
    )
    forward_identity: ForwardIdentityPublisher | None = Field(
        default=None,
        frozen=True,
        description=(
            "Handed each pass's shared-workspace listing, so the proxy's request-headers file "
            "follows shares enabled or disabled from another device or the web chrome"
        ),
    )
    connection_store: ConnectionStore | None = Field(
        default=None, frozen=True, description="Cloud connection replicas pulled every pass; None disables"
    )
    settings_store: AccountSettingsStore | None = Field(
        default=None,
        frozen=True,
        description="Per-account settings replicas pulled and pushed every pass, after the connections; None disables",
    )
    on_account_settings_changed: Callable[[], None] | None = Field(
        default=None,
        description=(
            "Invoked after a pass's pull changed any account's settings record, so the change lands like a "
            "local edit (the updates frame republishes, the armed windows re-resolve); wired post-construction, "
            "once the app holding those surfaces exists"
        ),
    )
    workspace_profile_writer: WorkspaceProfileWriter | None = Field(
        default=None,
        frozen=True,
        description=(
            "Rewrites the profile snapshot of every running workspace from before the workspace routes whose "
            "resolved content moved (spec section 8.2), at the end of each pass; None disables"
        ),
    )
    flush_workspace_fact_writes: Callable[[], None] | None = Field(
        default=None,
        frozen=True,
        description=(
            "Writes queued per-workspace facts (today the backup-verification flag) into reachable "
            "workspaces at the end of each pass; None disables"
        ),
    )
    write_records_to_labels: Callable[[Sequence[str]], None] | None = Field(
        default=None,
        description=(
            "Given the user ids of the accounts whose records this pass read from the connector, writes each "
            "of their records' display name and colour into the labels of its workspace where they differ, "
            "after every reconcile: the record is the truth for both, and a rename made by another client "
            "reaches this device's labels here. An account whose records could not be read is left out, "
            "since this device's copy of them may be an old one. Wired post-construction, once the app "
            "holding the colour writes exists; None leaves the labels alone"
        ),
    )
    mirror_backup_credentials: Callable[[], None] | None = Field(
        default=None,
        description=(
            "Brings this device's copy of each reachable workspace's backup credentials, and its record, in "
            "line with what the workspace says it uses (``backup_credentials_mirror``), after every "
            "reconcile and before the records' secrets are applied to this device, so a record that is "
            "behind its workspace is corrected and not applied. Wired post-construction, once the app "
            "holding the notification feed exists; None leaves the copies to follow their records"
        ),
    )
    provider_materializer: ProviderSettingsMaterializer | None = Field(
        default=None,
        frozen=True,
        description="Re-run on every pass, after the connection pulls; None disables",
    )
    imbue_cloud_cli: ImbueCloudCli | None = Field(
        default=None, frozen=True, description="Used to force a session refresh when discovery reports auth errors"
    )
    agent_creator: AgentCreator | None = Field(
        default=None,
        frozen=True,
        description=(
            "Source of the creates in flight: an account with one on its providers is not retired, since "
            "the create's later mngr calls need the account's blocks, and a periodic pass is held while any "
            "create runs; None never defers a retirement or holds a pass"
        ),
    )
    timing: SyncLoopTiming = Field(default_factory=SyncLoopTiming, frozen=True, description="The loop's waits")
    on_account_session_dead: Callable[[str], None] | None = Field(
        default=None,
        frozen=True,
        description="Invoked with a user id whose refresh the connector refused (the local signout)",
    )
    on_account_signed_out: Callable[[str, str], None] | None = Field(
        default=None,
        description=(
            "Told the user id and email of each account the pass signed out for a dead session, after the "
            "signout, so the user hears of it; wired post-construction, once the notification feed exists"
        ),
    )
    shared_with_me_store: SharedWithMeStore | None = Field(
        default=None,
        frozen=True,
        description=(
            "What is shared with each account (specs/shared-with-me, 4.7): its documents are pulled and pushed "
            "every pass, and its listing refetched when the records pull's match set moved, the cache is absent "
            "or stale, or the pass was kicked; None disables"
        ),
    )
    machine_operator: MachineOperator | None = Field(
        default=None,
        frozen=True,
        description=(
            "Tells the doorway that serves each shared workspace that it has web access, once for each host "
            "while the app runs: what opens the signed listener of a workspace published by a build from before "
            "that listener, or before its machine ran a doorway. It is also told to close a listener a pass "
            "opened for a workspace that is listed as shared no more; None disables"
        ),
    )
    # The hosts whose doorway has taken this run's assertion that their workspace has web access, each with
    # that workspace, by the account whose listing named the workspace as shared. Only the loop's thread
    # touches it.
    _web_access_asserted_agent_id_by_host_id_by_user_id: dict[str, dict[HostId, str]] = PrivateAttr(
        default_factory=dict
    )
    _last_session_refresh_at_by_user_id: dict[str, float] = PrivateAttr(default_factory=dict)
    _kick_event: threading.Event = PrivateAttr(default_factory=threading.Event)
    # Set by every kick and cleared by the pass that serves it: a kicked pass
    # refetches the shared-with-me listing whether or not its match set moved.
    _shared_refresh_forced_event: threading.Event = PrivateAttr(default_factory=threading.Event)
    _stop_event: threading.Event = PrivateAttr(default_factory=threading.Event)
    _exited_event: threading.Event = PrivateAttr(default_factory=threading.Event)
    _initial_sync_lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)
    _initial_sync_by_user_id: dict[str, InitialSyncStatus] = PrivateAttr(default_factory=dict)

    def kick(self) -> None:
        """Request an immediate sync pass (sign-in/out, password change, association, a sharing change).

        The pass it wakes also refetches every account's shared-with-me listing, whether or not its match set moved.
        """
        self._shared_refresh_forced_event.set()
        self._kick_event.set()

    def stop(self, wait_timeout_seconds: float = _STOP_WAIT_TIMEOUT_SECONDS) -> None:
        """Signal the loop to exit and block until the in-flight pass (if any) finishes.

        Setting ``_stop_event`` wakes the loop from its inter-pass wait, but it
        cannot interrupt a pass already running. Callers rely on this method to
        establish an ordering guarantee at shutdown: once it returns (barring a
        wedged pass that exceeds ``wait_timeout_seconds``), no ``run_one_pass``
        is in flight, so the shared mngr caller can be torn down without a pass
        racing it. Safe to call before :meth:`start` (the wait returns
        immediately since no loop has run).
        """
        self._stop_event.set()
        self._kick_event.set()
        if not self._exited_event.wait(timeout=wait_timeout_seconds):
            logger.warning("workspace-record sync loop did not stop within {}s", wait_timeout_seconds)

    def note_account_signin(self, user_id: str, email: str) -> None:
        """Track a just-signed-in account whose records are not local yet, then kick a pass.

        Accounts that already have locally synced records render their tiles
        instantly, so only a record-less account (fresh install, amnesia
        restore, or a brand-new account) gets a PENDING entry for the banner.
        """
        if not self.record_store.list_records(user_id):
            status = InitialSyncStatus(
                user_id=user_id,
                email=email,
                state=InitialSyncState.PENDING,
                workspace_count=0,
                error=None,
            )
            with self._initial_sync_lock:
                self._initial_sync_by_user_id[user_id] = status
        self.kick()

    def list_initial_sync_statuses(self) -> list[InitialSyncStatus]:
        with self._initial_sync_lock:
            return list(self._initial_sync_by_user_id.values())

    def run_one_pass(self) -> None:
        """One full sync pass: legacy conversion + reconcile for every signed-in account."""
        # Snapshot BEFORE the reconcile: an account marked mid-pass may not
        # have been included in it, and its signin kick guarantees the next
        # pass covers (and then resolves) it.
        with self._initial_sync_lock:
            tracked_user_ids = tuple(self._initial_sync_by_user_id.keys())
        accounts = {str(account.user_id): str(account.email) for account in self.session_store.list_accounts()}
        # An account whose session discovery proves dead is retired before its
        # records and connections are synced: every later step would fail on
        # its auth anyway, and the retirement re-materializes the providers.
        for user_id in self._retire_accounts_with_dead_sessions(accounts):
            accounts.pop(user_id, None)
        convert_legacy_password_files(self.record_store.paths, list(accounts.keys()))
        is_shared_refresh_forced = self._shared_refresh_forced_event.is_set()
        # Cleared only once seen: a kick landing after a False read keeps its
        # force for the next pass instead of being wiped here.
        if is_shared_refresh_forced:
            self._shared_refresh_forced_event.clear()
        outcome = self.record_store.reconcile(accounts, self.resolver)
        if self.write_records_to_labels is not None:
            self.write_records_to_labels(
                tuple(user_id for user_id in accounts if outcome.is_pull_ok_by_user_id.get(user_id, False))
            )
        if self.mirror_backup_credentials is not None:
            self.mirror_backup_credentials()
        self._sync_connections(accounts)
        self._sync_account_settings(accounts)
        self._sync_shared_with_me(accounts, outcome.shared_with_me_matches_by_user_id, is_shared_refresh_forced)
        self._resolve_initial_syncs(tracked_user_ids, accounts, outcome.is_pull_ok_by_user_id)
        if self.forward_identity is not None:
            no_longer_shared = self.forward_identity.apply_sync_results(outcome.shared_agent_ids_by_user_id)
            if no_longer_shared and self.on_shares_retired_elsewhere is not None:
                self.on_shares_retired_elsewhere(no_longer_shared)
        self._assert_web_access_of_shared_workspaces(outcome.shared_agent_ids_by_user_id)
        # Materialize synced secrets (backup envs + cloud-row SSH material)
        # into their local consumers for every unlocked account. The SSH
        # application (key files + known_hosts pins, applied through the
        # host-key store) is gated on the record revision, with missing-file
        # escape hatches: a key pair or known_hosts file that has gone
        # missing is re-applied even when the revision has not advanced.
        is_ssh_material_written = False
        for user_id, account_email in accounts.items():
            is_ssh_material_written = (
                self.record_store.materialize_account_synced_secrets(user_id, account_email) or is_ssh_material_written
            )
        if is_ssh_material_written and self.on_discovery_bounce_needed is not None:
            self.on_discovery_bounce_needed()
        if self.backup_reaper is not None:
            self.backup_reaper.maybe_start_reap_pass(accounts)
        if self.workspace_profile_writer is not None:
            self.workspace_profile_writer.sync_profiles()
        if self.flush_workspace_fact_writes is not None:
            self.flush_workspace_fact_writes()

    def _assert_web_access_of_shared_workspaces(
        self, shared_agent_ids_by_user_id: Mapping[str, Sequence[str]]
    ) -> None:
        """Have the doorway that serves each shared workspace hold its signed listener open.

        A publish opens that listener itself, so this is for the workspaces
        no publish of this build reached: one published before the listener
        existed, or before its machine ran a doorway that names the operation,
        or from another device. A host is asserted once while the app runs:
        only a doorway that took the assertion is remembered, so a failure is
        tried again on the next pass, and so is a machine that names no such
        operation yet, which costs no remote call until it does. A host whose
        doorway took a publish's open is remembered as it is. A host whose
        workspace is listed as shared no more is forgotten, and asserted
        afresh when it is listed again. So is one whose doorway this app has
        told anything else since: an unpublish closed its listener, or a
        publish could not open it.

        A listing is read early in a pass and may be older than an unpublish
        that ran since, so a pass can open a listener the unpublish had just
        closed. The pass that finds the workspace listed no more therefore
        closes the listener of a host it remembers, when this app's last word
        to that doorway was an open: an unpublish from here has closed it
        already, and so costs no call.

        Only the accounts whose pull reached the connector are in the listing,
        so what is remembered for any other account is kept as it is. A host
        that discovery reports as down is left for a pass that finds it up: its
        machine is not there to be told.
        """
        machine_operator = self.machine_operator
        if machine_operator is None:
            return
        for user_id, agent_ids in shared_agent_ids_by_user_id.items():
            host_id_by_agent_id = {
                agent_id: host_id
                for agent_id in agent_ids
                if (host_id := resolve_workspace_host_id(self.resolver, agent_id)) is not None
            }
            listed_host_ids = set(host_id_by_agent_id.values())
            asserted_agent_id_by_host_id: dict[HostId, str] = {}
            remembered = self._web_access_asserted_agent_id_by_host_id_by_user_id.get(user_id, {})
            for host_id, agent_id in remembered.items():
                if host_id in listed_host_ids:
                    asserted_agent_id_by_host_id[host_id] = agent_id
                    continue
                # Forgotten: still listed, on that host no more (destroyed, say), or closed already.
                if (
                    agent_id in agent_ids
                    or resolve_workspace_host_id(self.resolver, agent_id) != host_id
                    or not machine_operator.is_web_access_asserted(host_id)
                ):
                    continue
                if self.resolver.get_host_state(host_id) in DOWN_HOST_STATES:
                    asserted_agent_id_by_host_id[host_id] = agent_id
                else:
                    _close_web_access_of_workspace_shared_no_more(machine_operator, agent_id)
            for agent_id, host_id in host_id_by_agent_id.items():
                if machine_operator.is_web_access_asserted(host_id):
                    asserted_agent_id_by_host_id.setdefault(host_id, agent_id)
                    continue
                if self.resolver.get_host_state(host_id) in DOWN_HOST_STATES:
                    continue
                try:
                    web_access_outcome = machine_operator.set_web_access(agent_id, True)
                except MachineOperationError as e:
                    logger.debug("Left the web access of shared workspace {} to be asserted again: {}", agent_id, e)
                    continue
                if web_access_outcome is WebAccessOutcome.APPLIED:
                    asserted_agent_id_by_host_id[host_id] = agent_id
            self._web_access_asserted_agent_id_by_host_id_by_user_id[user_id] = asserted_agent_id_by_host_id

    def _sync_connections(self, accounts: Mapping[str, str]) -> None:
        """Pull every account's connections, push dirty rows, and re-materialize the provider blocks.

        The materializer runs on every pass, not only when a pull changed a
        row: it lists the accounts itself, under its own lock, so a signout
        that happened during the pulls is honored rather than undone by a
        stale snapshot (and it is a no-op writer when nothing changed).
        """
        if self.connection_store is None:
            return
        for user_id, account_email in accounts.items():
            outcome = self.connection_store.pull(user_id, account_email)
            if outcome.is_reached:
                self.connection_store.push_dirty(user_id, account_email)
        if self.provider_materializer is not None:
            self.provider_materializer.materialize()

    def _sync_shared_with_me(
        self,
        accounts: Mapping[str, str],
        matches_by_user_id: Mapping[str, tuple[SharedWithMeMatchCliInfo, ...] | None],
        is_forced: bool,
    ) -> None:
        """Pull and push every account's shared-with-me documents, then refetch the listings that need it.

        The documents (verdicts and pasted links) sync like the settings
        document; the listing is refetched only when its match set moved, the
        cache is absent or stale, or the pass was kicked, so a quiet tick costs
        the records pull alone (specs/shared-with-me, 4.7). A fetch or pull the
        CLI refuses or cannot reach is logged and keeps the cache; it never
        fails the pass.
        """
        if self.shared_with_me_store is None:
            return
        # An empty listing that the identity read failed to produce means
        # "unknown", not "nobody is signed in": the caches are kept.
        if not accounts and self.session_store.is_last_identity_read_failed:
            logger.warning("Leaving the shared-with-me caches alone: the signed-in accounts could not be listed")
            return
        # A signed-out account (interactive or retired) has no listing here.
        for user_id in self.shared_with_me_store.list_cached_user_ids():
            if user_id not in accounts:
                self.shared_with_me_store.forget_account(user_id)
        for user_id, account_email in accounts.items():
            self.shared_with_me_store.sync_documents(user_id, account_email)
            # Stamped right before the fetch: the stamp is also the store's
            # ordering guard against a fetch a route landed meanwhile.
            self.shared_with_me_store.refresh_if_needed(
                user_id, account_email, matches_by_user_id.get(user_id), is_forced, datetime.now(timezone.utc)
            )

    def _sync_account_settings(self, accounts: Mapping[str, str]) -> None:
        """Pull every account's settings record and push the dirty ones (spec section 7.2).

        A pull that changed any record has the same side effects as a local
        edit, through ``on_account_settings_changed``: the device's record is
        never pulled or pushed (the ``local`` pseudo-account is not in the
        signed-in set), so it only ever changes through local edits, which
        apply their own side effects.
        """
        if self.settings_store is None:
            return
        is_any_changed = False
        for user_id, account_email in accounts.items():
            outcome = self.settings_store.pull(user_id, account_email)
            if outcome.is_reached:
                self.settings_store.push_dirty(user_id, account_email)
            is_any_changed = is_any_changed or outcome.is_changed
        if is_any_changed and self.on_account_settings_changed is not None:
            self.on_account_settings_changed()

    def _retire_accounts_with_dead_sessions(self, accounts: Mapping[str, str]) -> list[str]:
        """Sign out (locally) every account whose account instance discovery reports as unauthenticated
        and whose forced refresh the connector refuses; returns the retired user ids.

        A transient refresh failure leaves the account active: only the plugin's
        own auth error proves the session dead. A successful refresh bounces
        discovery so the errored snapshot is replaced. An account with a
        workspace create in flight on one of its providers is skipped (not
        even refreshed); the refresh cooldown retries it on a later pass.
        """
        if self.imbue_cloud_cli is None:
            return []
        errors = self.resolver.get_provider_errors()
        retired: list[str] = []
        is_any_refreshed = False
        now = time.monotonic()
        for user_id, account_email in accounts.items():
            error = errors.get(ProviderInstanceName(imbue_cloud_provider_name_for_user(user_id)))
            if error is None or error.type_name not in SESSION_EXPIRED_ERROR_TYPE_NAMES:
                continue
            last_refresh_at = self._last_session_refresh_at_by_user_id.get(user_id)
            if last_refresh_at is not None and now - last_refresh_at < _SESSION_REFRESH_COOLDOWN_SECONDS:
                continue
            if self._has_live_create_on_account(user_id):
                logger.info(
                    "Leaving the expired-looking session of {} alone: a workspace is still being created on "
                    "one of the account's providers",
                    account_email,
                )
                continue
            self._last_session_refresh_at_by_user_id[user_id] = now
            outcome = self.imbue_cloud_cli.auth_refresh_outcome(account_email)
            match outcome:
                case AuthRefreshOutcome.REFRESHED:
                    logger.info(
                        "Refreshed the expired-looking session of {} after a discovery auth error", account_email
                    )
                    is_any_refreshed = True
                case AuthRefreshOutcome.SESSION_DEAD:
                    logger.warning(
                        "The session of {} is dead (refresh refused); signing the account out", account_email
                    )
                    if self.on_account_session_dead is not None:
                        self.on_account_session_dead(user_id)
                    if self.on_account_signed_out is not None:
                        self.on_account_signed_out(user_id, account_email)
                    # A re-signin within the cooldown starts a fresh session,
                    # which deserves its own refresh on the next auth error.
                    self._last_session_refresh_at_by_user_id.pop(user_id, None)
                    retired.append(user_id)
                case AuthRefreshOutcome.TRANSIENT_FAILURE:
                    pass
                case _ as unreachable:
                    assert_never(unreachable)
        if is_any_refreshed and self.on_discovery_bounce_needed is not None:
            self.on_discovery_bounce_needed()
        return retired

    def _has_live_create_on_account(self, user_id: str) -> bool:
        if self.agent_creator is None:
            return False
        return has_live_create_on_account(
            user_id,
            self.connection_store,
            self.agent_creator.live_in_flight_provider_instance_names(),
            self.agent_creator.live_in_flight_account_ids(),
        )

    def _resolve_initial_syncs(
        self,
        tracked_user_ids: Sequence[str],
        accounts: Mapping[str, str],
        is_pull_ok_by_user_id: Mapping[str, bool],
    ) -> None:
        """Settle tracked accounts after a pass: DONE on a successful pull, FAILED otherwise.

        The pull outcome matters because the record store deliberately
        swallows per-account pull failures (one unreachable account must not
        break the others): resolving on the pass alone would mark an account
        DONE with zero workspaces during a connector outage -- a false "you
        have no synced workspaces" on the very install the banner exists for.
        Entries for signed-out accounts are dropped; an entry that already
        reached DONE is never downgraded by a later failed pull.
        """
        for user_id in tracked_user_ids:
            if user_id not in accounts:
                with self._initial_sync_lock:
                    self._initial_sync_by_user_id.pop(user_id, None)
                continue
            if not is_pull_ok_by_user_id.get(user_id, False):
                self._mark_initial_sync_failed_unless_done(user_id, "could not fetch records from the sync service")
                continue
            active_count = sum(
                1 for record in self.record_store.list_records(user_id) if record.state == RECORD_STATE_ACTIVE
            )
            resolved_status = InitialSyncStatus(
                user_id=user_id,
                email=accounts[user_id],
                state=InitialSyncState.DONE,
                workspace_count=active_count,
                error=None,
            )
            with self._initial_sync_lock:
                self._initial_sync_by_user_id[user_id] = resolved_status

    def _mark_initial_sync_failed_unless_done(self, user_id: str, error: str) -> None:
        with self._initial_sync_lock:
            status = self._initial_sync_by_user_id.get(user_id)
            if status is not None and status.state != InitialSyncState.DONE:
                self._initial_sync_by_user_id[user_id] = status.model_copy_update(
                    to_update(status.field_ref().state, InitialSyncState.FAILED),
                    to_update(status.field_ref().error, error),
                )

    def _mark_pending_initial_syncs_failed(self, error: str) -> None:
        with self._initial_sync_lock:
            for user_id, status in self._initial_sync_by_user_id.items():
                if status.state == InitialSyncState.PENDING:
                    self._initial_sync_by_user_id[user_id] = status.model_copy_update(
                        to_update(status.field_ref().state, InitialSyncState.FAILED),
                        to_update(status.field_ref().error, error),
                    )

    def run_one_pass_guarded(self) -> None:
        """Run one pass; an expected failure is logged and marks tracked PENDING accounts FAILED.

        The loop is the only writer-side repair mechanism, so it must never
        die on a single bad pass (e.g. a connector outage) -- the next tick or
        kick retries, and a later successful pass flips FAILED back to DONE.
        """
        try:
            self.run_one_pass()
        except (
            ImbueCloudCliError,
            WorkspaceSyncError,
            SyncCryptoError,
            SecretWrappingError,
            OSError,
            # The pass re-materializes the provider settings, which a malformed env
            # override or a hand-broken settings.toml makes fail until it is fixed.
            MindsSettingsError,
            tomllib.TOMLDecodeError,
            TOMLKitError,
        ) as e:
            logger.opt(exception=e).error("Machine-record sync pass failed")
            self._mark_pending_initial_syncs_failed(str(e))

    def _loop(self) -> None:
        # ``_exited_event`` is what :meth:`stop` blocks on, so it must be set on
        # every exit path (clean stop or an unexpected escape) -- otherwise a
        # shutdown would wait out the full timeout for a loop that is gone.
        try:
            # The first pass waits for a complete discovery snapshot so records
            # can be built with real metadata (names, providers, host ids).
            while not self._stop_event.is_set() and not self.resolver.has_completed_initial_discovery():
                self._stop_event.wait(_DISCOVERY_POLL_SECONDS)
            while not self._stop_event.is_set():
                # Clear BEFORE the pass: a kick arriving mid-pass then stays set,
                # so the wait below returns immediately and the request is served
                # by the next pass instead of being lost.
                self._kick_event.clear()
                self.run_one_pass_guarded()
                is_kicked = self._kick_event.wait(self.timing.tick_seconds)
                if not is_kicked:
                    self._hold_periodic_pass_while_creating()
        finally:
            self._exited_event.set()

    def _hold_periodic_pass_while_creating(self) -> None:
        """Wait while a workspace create is in flight, and for a settle window after the last one ends.

        A pass spawns several cold ``mngr imbue_cloud`` subprocesses that
        compete for CPU with the create and with the workspace coming up.
        Returns at once on a kick (a kick may carry state a user action needs,
        such as a freshly signed-in account's key bundle mirror, which gates
        the master-password change) or a stop, and after
        ``max_create_hold_seconds`` at the latest.
        """
        if self.agent_creator is None:
            return
        hold_started_at = time.monotonic()
        last_live_at: float | None = None
        while not self._kick_event.is_set():
            now = time.monotonic()
            is_create_live = bool(self.agent_creator.live_in_flight_create_attempt_ids())
            if is_create_live and last_live_at is None:
                logger.debug("Holding the periodic sync pass: a workspace create is in flight")
            if is_create_live:
                last_live_at = now
            is_settled = last_live_at is None or now - last_live_at >= self.timing.post_create_settle_seconds
            if not is_create_live and is_settled:
                return
            if now - hold_started_at >= self.timing.max_create_hold_seconds:
                logger.info(
                    "Running the periodic sync pass held for a workspace create after {:.0f}s",
                    now - hold_started_at,
                )
                return
            self._kick_event.wait(self.timing.create_hold_poll_seconds)

    def start(self, concurrency_group: ConcurrencyGroup) -> None:
        """Start the daemon loop on the app's root concurrency group."""
        self._exited_event.clear()
        concurrency_group.start_new_thread(
            target=self._loop,
            name="workspace-record-sync",
            daemon=True,
            is_checked=False,
        )
