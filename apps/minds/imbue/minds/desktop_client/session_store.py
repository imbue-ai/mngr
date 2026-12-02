"""Workspace<->account association store for the Imbue Studio desktop client.

The mngr_imbue_cloud plugin owns the SuperTokens session state on disk
(tokens, the email -> user_id index, and the active-account marker).
Association is record existence: a workspace belongs to the account whose
workspace-record replica (see ``workspace_record_store``) holds an ACTIVE
record for it. This store joins that view with account *identity* (email,
display_name), which it fetches on demand from the plugin via
``ImbueCloudCli.auth_list()`` and caches in memory so the chrome SSE /
workspace list rendering paths don't fan out into subprocesses on every
poll. The cache is validated against a cheap stat-level fingerprint of the
plugin's on-disk sessions directory, so sign-ins and sign-outs performed
outside the app (e.g. ``mngr imbue_cloud auth signin`` in a terminal under
the app's MNGR_HOST_DIR) surface on the next read without a restart. In-app
sign-in / sign-out flows still call :meth:`invalidate_identity_cache` for an
immediate, unconditional refresh.
"""

import threading
from pathlib import Path

from loguru import logger
from pydantic import Field
from pydantic import PrivateAttr

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.mutable_model import MutableModel
from imbue.imbue_common.primitives import NonEmptyStr
from imbue.minds.desktop_client.backend_resolver import BackendResolverInterface
from imbue.minds.desktop_client.connections.primitives import LOCAL_PROFILE_USER_ID
from imbue.minds.desktop_client.connections.primitives import imbue_cloud_provider_name_for_user
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudAuthAccount
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudCli
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudCliError
from imbue.minds.desktop_client.workspace_record_store import ReplicaRecord
from imbue.minds.desktop_client.workspace_record_store import WorkspaceRecordStore
from imbue.minds.desktop_client.workspace_record_store import is_record_too_new
from imbue.minds.errors import WorkspaceSyncError
from imbue.mngr_imbue_cloud.config import get_active_profile_dir
from imbue.mngr_imbue_cloud.config import get_sessions_dir
from imbue.mngr_imbue_cloud.errors import ImbueCloudError

_USER_ID_PREFIX_LENGTH = 16

# One (name, mtime_ns, size, inode) tuple per entry of the plugin's sessions dir.
_SessionsFingerprint = tuple[tuple[str, int, int, int], ...]


def _sessions_state_fingerprint(sessions_dir: Path) -> _SessionsFingerprint:
    """Stat-level fingerprint of the plugin's on-disk session state.

    Any signin/signout through the plugin CLI touches this directory (it
    writes ``<user_id>.json``, ``accounts.json``, and ``active_account``),
    so a changed fingerprint means the cached ``auth list`` result may be
    stale. The inode is included because the plugin writes via atomic
    temp-file-plus-rename (a new inode every write): it catches a rewrite
    that races a fingerprint within one coarse-clock mtime tick without
    changing the size. A missing directory fingerprints the same as an
    empty one: both mean "no sessions".
    """
    try:
        entries = sorted(sessions_dir.iterdir())
    except OSError:
        return ()
    fingerprint: list[tuple[str, int, int, int]] = []
    for entry in entries:
        try:
            stats = entry.stat()
        except OSError:
            # Deleted between iterdir and stat (a concurrent signout); the
            # dir mutation shows up as the entry's absence on the next read.
            continue
        fingerprint.append((entry.name, stats.st_mtime_ns, stats.st_size, stats.st_ino))
    return tuple(fingerprint)


class SuperTokensUserId(NonEmptyStr):
    """A SuperTokens user ID (UUID v4)."""

    ...


class UserIdPrefix(NonEmptyStr):
    """First 16 hex chars of a SuperTokens user ID, used to name per-account resources (e.g. R2 buckets)."""

    ...


class AccountSession(FrozenModel):
    """Identity of one signed-in account joined with its workspace_ids.

    Built on demand by :class:`MultiAccountSessionStore` from
    ``ImbueCloudCli.auth_list()`` (identity: ``user_id`` / ``email`` /
    ``display_name``) and the workspace-record replica (``workspace_ids``).
    """

    user_id: SuperTokensUserId = Field(description="SuperTokens user ID")
    email: str = Field(description="User email address")
    display_name: str | None = Field(default=None, description="User-editable display name")
    profile_picture_url: str | None = Field(default=None, description="Public URL of the account's profile picture")
    workspace_ids: list[str] = Field(default_factory=list, description="Agent IDs associated with this account")
    is_active: bool = Field(
        default=False,
        description="Whether the plugin marks this account active (most recent signin / `auth use` pin)",
    )


class UserInfo(FrozenModel):
    """Public user information returned by the auth status endpoint."""

    user_id: SuperTokensUserId = Field(description="SuperTokens user ID")
    email: str = Field(description="User email address")
    display_name: str | None = Field(default=None, description="Display name from OAuth provider")
    user_id_prefix: UserIdPrefix = Field(description="First 16 hex chars of the user ID, used in resource names")


def derive_user_id_prefix(user_id: str) -> UserIdPrefix:
    """Derive a 16-char hex prefix from a SuperTokens user ID (UUID v4).

    Strips hyphens from the UUID and takes the first 16 hex characters.
    """
    hex_chars = user_id.replace("-", "")
    return UserIdPrefix(hex_chars[:_USER_ID_PREFIX_LENGTH])


class MultiAccountSessionStore(MutableModel):
    """Joins plugin-owned auth identity with the workspace-record association view.

    Identity is sourced from ``ImbueCloudCli.auth_list()`` and cached in
    memory. The cache is coherent with the plugin's on-disk session store:
    each read stat-fingerprints the plugin's sessions directory (when
    ``mngr_host_dir`` is configured) and refreshes when it changed, so
    out-of-band CLI sign-ins/sign-outs surface without an app restart.
    In-app sign-in / sign-out callers still invoke
    :meth:`invalidate_identity_cache` for an immediate refresh. Associations
    come from (and are written through) the :class:`WorkspaceRecordStore`;
    when none is configured every workspace reads as private and association
    writes raise.
    """

    data_dir: Path = Field(frozen=True, description="Root data directory (e.g. ~/.minds)")
    cli: ImbueCloudCli = Field(frozen=True, description="Plugin CLI used to source account identity")
    record_store: WorkspaceRecordStore | None = Field(
        default=None, description="Association source of truth; None disables associations entirely"
    )
    mngr_host_dir: Path | None = Field(
        default=None,
        frozen=True,
        description=(
            "The app's mngr host dir (the MNGR_HOST_DIR its plugin subprocesses run under). Used to "
            "locate the plugin's sessions directory so the identity cache can detect out-of-band "
            "sign-ins/sign-outs; None disables the on-disk coherence check (the cache then only "
            "refreshes via invalidate_identity_cache)."
        ),
    )
    _cache_lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)
    _identity_cache: dict[str, ImbueCloudAuthAccount] | None = PrivateAttr(default=None)
    # The sessions-dir fingerprint the current ``_identity_cache`` was built
    # against (None while the sessions dir is not yet resolvable). Compared on
    # every cached read; a mismatch means the plugin's on-disk session state
    # changed underneath us and the cache must be rebuilt.
    _identity_cache_fingerprint: _SessionsFingerprint | None = PrivateAttr(default=None)
    # Resolved lazily: the profile dir needs the host dir's config.toml, which
    # the app may not have initialized yet at construction time.
    _sessions_dir: Path | None = PrivateAttr(default=None)
    # Whether the cache has already been force-refreshed since it was last
    # invalidated. The refresh exists to recover from a signin that rotated to a
    # new user_id, which can only have happened once per invalidation -- without
    # this, a record naming an account that is NOT signed in (a stale ACTIVE row
    # left by a sign-out) re-ran `mngr imbue_cloud auth list` on EVERY read. That
    # subprocess costs ~1.7s, and it sits on the page-render path, so opening the
    # workspace's settings took seconds whenever such a record existed.
    _has_force_refreshed: bool = PrivateAttr(default=False)
    _is_last_identity_read_failed: bool = PrivateAttr(default=False)

    # Identity cache (sourced from the plugin)

    @property
    def is_last_identity_read_failed(self) -> bool:
        """Whether the most recent ``auth list`` read failed (empty fallback).

        Lets callers distinguish "the user has no accounts" from "the account
        listing was unavailable" -- e.g. the landing route must not bounce a
        just-signed-in user back to the start flow because a transient
        subprocess failure made ``list_accounts()`` return empty.
        """
        with self._cache_lock:
            return self._is_last_identity_read_failed

    def invalidate_identity_cache(self) -> None:
        """Drop the cached ``auth list`` result.

        In-app sign-in / sign-out / oauth flows invoke this so the cache
        reflects the plugin's view on the very next read (out-of-band
        changes are caught by the sessions-dir fingerprint check instead).
        """
        with self._cache_lock:
            self._identity_cache = None

    def _resolve_sessions_dir_locked(self) -> Path | None:
        """The plugin's sessions dir, or None while it cannot be resolved yet.

        Resolution needs the host dir's ``config.toml`` (for the active
        profile id); a miss is retried on the next read rather than cached.
        """
        if self.mngr_host_dir is None:
            return None
        if self._sessions_dir is None:
            try:
                profile_dir = get_active_profile_dir(self.mngr_host_dir)
            except ImbueCloudError:
                return None
            self._sessions_dir = get_sessions_dir(profile_dir)
        return self._sessions_dir

    def _identity_by_user_id(self, refresh: bool = False) -> dict[str, ImbueCloudAuthAccount]:
        with self._cache_lock:
            # Fingerprint BEFORE the subprocess runs: a session write that
            # lands mid-listing then mismatches on the next read (refreshing
            # once more) instead of being masked by a post-listing stamp.
            sessions_dir = self._resolve_sessions_dir_locked()
            current_fingerprint = None if sessions_dir is None else _sessions_state_fingerprint(sessions_dir)
            if (
                not refresh
                and self._identity_cache is not None
                and current_fingerprint == self._identity_cache_fingerprint
            ):
                # Return a shallow copy so that an ``invalidate_identity_cache``
                # call from another thread can't swap the underlying dict
                # while a caller iterates over it.
                return dict(self._identity_cache)
            if self._identity_cache is not None and current_fingerprint != self._identity_cache_fingerprint:
                logger.info("The plugin's on-disk session state changed; refreshing the identity cache")
                # A new cache generation: allow one more rotated-user_id
                # recovery refresh against the new on-disk state.
                self._has_force_refreshed = False
            try:
                accounts = self.cli.auth_list()
            except ImbueCloudCliError as exc:
                logger.warning("Failed to list imbue_cloud accounts: {}", exc)
                # Don't poison the cache with the empty fallback: a transient
                # subprocess failure would otherwise stick ``no accounts``
                # until the next sign-in / sign-out invalidates the cache.
                self._is_last_identity_read_failed = True
                return {}
            self._is_last_identity_read_failed = False
            if refresh:
                self._has_force_refreshed = True
            self._identity_cache = {account.user_id: account for account in accounts}
            self._identity_cache_fingerprint = current_fingerprint
            return dict(self._identity_cache)

    def _associations_view(self) -> dict[str, list[str]]:
        if self.record_store is None:
            return {}
        return self.record_store.associations_view()

    def _require_account(self, user_id: str) -> ImbueCloudAuthAccount:
        """Resolve a signed-in account by user_id, refreshing the cache once on a miss."""
        account = self._identity_by_user_id().get(user_id)
        if account is None and not self._has_force_refreshed:
            account = self._identity_by_user_id(refresh=True).get(user_id)
        if account is None:
            raise WorkspaceSyncError(f"No signed-in account matches user id {user_id[:8]}")
        return account

    # Public read API

    def list_accounts(self) -> list[AccountSession]:
        """Return every signed-in account, joined with any workspaces it owns."""
        identity = self._identity_by_user_id()
        associations = self._associations_view()
        return [_build_session(account, associations.get(user_id, [])) for user_id, account in identity.items()]

    def get_session(self, user_id: str) -> AccountSession | None:
        """Return ``user_id``'s session record, or None if not signed in."""
        identity = self._identity_by_user_id()
        account = identity.get(user_id)
        if account is None:
            return None
        return _build_session(account, self._associations_view().get(user_id, []))

    def get_account_email(self, user_id: str) -> str | None:
        """Return the email for ``user_id``, or None if not signed in."""
        identity = self._identity_by_user_id()
        account = identity.get(user_id)
        return None if account is None else account.email

    def get_user_info(self, user_id: str) -> UserInfo | None:
        """Return the UI-side ``UserInfo`` for ``user_id``, or None."""
        identity = self._identity_by_user_id()
        account = identity.get(user_id)
        if account is None:
            return None
        return UserInfo(
            user_id=SuperTokensUserId(account.user_id),
            email=account.email,
            display_name=account.display_name,
            user_id_prefix=derive_user_id_prefix(account.user_id),
        )

    def get_account_for_workspace(self, agent_id: str) -> AccountSession | None:
        """Find the account that owns ``agent_id`` (or None if private).

        When the replica's owner isn't in the cached ``auth list`` snapshot,
        the cache is refreshed once before giving up -- this recovers from an
        identity cache populated before a signin rotated to a new user_id.
        """
        associations = self._associations_view()
        for user_id, workspace_ids in associations.items():
            if agent_id in workspace_ids:
                identity = self._identity_by_user_id()
                account = identity.get(user_id)
                if account is None and not self._has_force_refreshed:
                    identity = self._identity_by_user_id(refresh=True)
                    account = identity.get(user_id)
                if account is None:
                    return None
                return _build_session(account, workspace_ids)
        return None

    def get_owner_user_id_for_workspace(self, workspace_any_id: str) -> str | None:
        """The account a workspace (by either coordinate) is associated with, signed in here or not.

        None for a workspace with no record. The association is record existence,
        so it names an account whose session is gone from this device as readily
        as a signed-in one: the window scoping lists such a workspace under its
        account, not under the device. A ``host-`` coordinate (a restored window's
        URL) is mapped through the records too, so a workspace discovery does not
        report resolves all the same.
        """
        if self.record_store is None:
            return None
        agent_id = (
            self.record_store.active_agent_id_for_host(workspace_any_id)
            if workspace_any_id.startswith("host-")
            else workspace_any_id
        )
        if agent_id is None:
            return None
        for user_id, workspace_ids in self._associations_view().items():
            if agent_id in workspace_ids:
                return user_id
        return None

    def is_any_signed_in(self) -> bool:
        """Whether at least one account is currently signed in (per the plugin)."""
        return bool(self._identity_by_user_id())

    # Public write API (workspace associations)

    def associate_workspace(self, user_id: str, agent_id: str, resolver: BackendResolverInterface) -> None:
        """Bind ``agent_id`` to ``user_id`` by creating its workspace record (settings semantics).

        Pushes synchronously: raises ``WorkspaceSyncError`` when the connector
        is unreachable, when the workspace isn't locally discovered, or when it
        is owned by another account (disassociate first, then associate).
        """
        if self.record_store is None:
            raise WorkspaceSyncError("Workspace sync is not configured; cannot associate workspaces")
        account = self._require_account(user_id)
        self.record_store.associate_workspace_or_raise(user_id, account.email, agent_id, resolver)
        logger.info("Associated machine {} with user {}", agent_id, user_id[:8])

    def associate_created_workspace(
        self,
        user_id: str,
        agent_id: str,
        host_id: str,
        display_name: str,
        color: str | None,
        is_cloud_row: bool,
        provider_kind: str | None = None,
    ) -> None:
        """Create-path association: seed the record now, queued for push.

        Runs once the new workspace has confirmed its initial data, or has
        failed to in the time the create allows, as one of the create's last
        steps, so the record starts with the form
        metadata plus whatever this device already holds: the provider is the
        instance the create addressed (``provider_kind``; a cloud row without
        one is the account's Imbue Cloud instance), and its per-host material
        was written before create returned, so the first push carries the
        secrets when the account is unlocked: a device that pulls before the
        reconcile's refresh already sees a record it can unlock and a machine
        it can open. The refresh still enriches whatever is missing (a local
        row's provider, a backup env written later). Never blocks or fails
        creation: a push failure just leaves the row dirty for the reconcile.
        """
        if self.record_store is None:
            logger.warning("Machine sync is not configured; created machine {} stays private", agent_id)
            return
        account = self._require_account(user_id)
        if provider_kind is None:
            provider_kind = imbue_cloud_provider_name_for_user(str(account.user_id)) if is_cloud_row else ""
        seed = ReplicaRecord(
            host_id=host_id,
            agent_id=agent_id,
            display_name=display_name or agent_id,
            color=color,
            provider_kind=provider_kind,
            hosting_device_id=None if is_cloud_row else self.record_store.device_id,
            device_label=self.record_store.device_label,
        )
        self.record_store.seed_created_record(user_id, account.email, seed)
        logger.info("Associated created machine {} with user {}", agent_id, user_id[:8])

    def _email_of_signed_in_owner(self, agent_id: str) -> str | None:
        """The email of the signed-in account whose record names ``agent_id``, or None when there is none here."""
        account = self.get_account_for_workspace(agent_id)
        return str(account.email) if account is not None else None

    def set_backup_credentials_in_record(self, agent_id: str) -> None:
        """Tell a workspace's record that its backups were set up, or moved, with the credentials this device holds.

        Does nothing for a workspace under no account. For one whose account
        is signed out here, the change is owed to the record until it signs in.
        """
        if self.record_store is not None:
            self.record_store.set_backup_credentials(agent_id, self._email_of_signed_in_owner(agent_id))

    def set_local_doorway_answer_key_in_record(self, agent_id: str) -> None:
        """Tell a workspace's record the key this computer's doorway signs answers with, when that doorway serves it.

        Does nothing for a workspace under no account. See ``WorkspaceRecordStore.set_local_doorway_answer_key``.
        """
        if self.record_store is not None:
            self.record_store.set_local_doorway_answer_key(agent_id, self._email_of_signed_in_owner(agent_id))

    def set_reported_doorway_answer_key_in_record(self, agent_id: str, doorway_answer_key: str) -> bool:
        """Have a workspace's record name the key the doorway of its own machine has just reported.

        Returns False when the write is still to be made, by asking the doorway again, and True with no
        record store, which has no record to write. See ``WorkspaceRecordStore.set_reported_doorway_answer_key``.
        """
        if self.record_store is None:
            return True
        return self.record_store.set_reported_doorway_answer_key(
            agent_id, self._email_of_signed_in_owner(agent_id), doorway_answer_key
        )

    def archive_backup_credentials_in_record(self, agent_id: str) -> None:
        """Tell a workspace's record that its backups were turned off here; as :meth:`set_backup_credentials_in_record`."""
        if self.record_store is not None:
            self.record_store.archive_backup_credentials(agent_id, self._email_of_signed_in_owner(agent_id))

    def backup_credentials_digest_in_record(self, agent_id: str) -> str | None:
        """The digest of the backup credentials a workspace's record says it uses; None when there is none to compare.

        See ``WorkspaceRecordStore.backup_credentials_digest_in_record``.
        """
        if self.record_store is None:
            return None
        return self.record_store.backup_credentials_digest_in_record(agent_id)

    def is_backup_credentials_change_refused_by_record(self, agent_id: str) -> bool:
        """Whether a workspace's record takes no change of its backup credentials from this app.

        See ``WorkspaceRecordStore.is_backup_credentials_change_refused``.
        """
        return self.record_store is not None and self.record_store.is_backup_credentials_change_refused(agent_id)

    def set_display_name_in_record(self, agent_id: str, display_name: str) -> None:
        """Write a rename made here to a workspace's record, which is the truth for its name.

        Does nothing for a workspace under no account. Raises
        ``WorkspaceRecordTooNewError`` for a record a newer app wrote.
        """
        if self.record_store is not None:
            self.record_store.set_display_name(agent_id, self._email_of_signed_in_owner(agent_id), display_name)

    def set_color_in_record(self, agent_id: str, color: str) -> None:
        """Write a recolour made here to a workspace's record; as :meth:`set_display_name_in_record`."""
        if self.record_store is not None:
            self.record_store.set_color(agent_id, self._email_of_signed_in_owner(agent_id), color)

    def is_record_written_by_a_newer_app(self, agent_id: str) -> bool:
        """Whether ``agent_id`` has an active record this app may not write."""
        if self.record_store is None:
            return False
        found = self.record_store.find_active_record(agent_id)
        return found is not None and is_record_too_new(found[1])

    def disassociate_workspace(self, user_id: str, agent_id: str) -> None:
        """Remove ``agent_id``'s record (the workspace becomes private; requires connectivity)."""
        if self.record_store is None:
            return
        account = self._require_account(user_id)
        self.record_store.disassociate_workspace_or_raise(user_id, account.email, agent_id)
        logger.info("Disassociated machine {} from user {}", agent_id, user_id[:8])


def get_owning_account_id_for_workspace(
    session_store: MultiAccountSessionStore | None,
    workspace_any_id: str,
) -> str:
    """The account whose windows list a workspace: its association's, else the device's."""
    if session_store is None:
        return LOCAL_PROFILE_USER_ID
    return session_store.get_owner_user_id_for_workspace(workspace_any_id) or LOCAL_PROFILE_USER_ID


def _build_session(account: ImbueCloudAuthAccount, workspace_ids: list[str]) -> AccountSession:
    return AccountSession(
        user_id=SuperTokensUserId(account.user_id),
        email=account.email,
        display_name=account.display_name,
        profile_picture_url=account.profile_picture_url,
        workspace_ids=list(workspace_ids),
        is_active=account.is_active,
    )
