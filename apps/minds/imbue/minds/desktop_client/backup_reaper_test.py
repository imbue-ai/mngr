import json
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from pathlib import Path

import pytest
from pydantic import AnyUrl
from pydantic import Field

from imbue.minds.desktop_client.backup_env_store import archive_canonical_env
from imbue.minds.desktop_client.backup_env_store import canonical_env_path
from imbue.minds.desktop_client.backup_env_store import list_archived_envs
from imbue.minds.desktop_client.backup_env_store import read_canonical_env
from imbue.minds.desktop_client.backup_env_store import repository_of_env
from imbue.minds.desktop_client.backup_env_store import write_canonical_env
from imbue.minds.desktop_client.backup_export import _export_in_flight
from imbue.minds.desktop_client.backup_reaper import BackupReaperManager
from imbue.minds.desktop_client.backup_reaper import BackupTarget
from imbue.minds.desktop_client.backup_reaper import BackupTargetKind
from imbue.minds.desktop_client.backup_reaper import ReapCandidate
from imbue.minds.desktop_client.backup_reaper import _is_bucket_not_found_error
from imbue.minds.desktop_client.backup_reaper import backup_owner_key_from_env
from imbue.minds.desktop_client.backup_reaper import backup_target_from_env
from imbue.minds.desktop_client.backup_reaper import candidate_backup_targets
from imbue.minds.desktop_client.backup_reaper import collect_destroyed_candidates
from imbue.minds.desktop_client.backup_reaper import emails_by_backup_owner_key
from imbue.minds.desktop_client.backup_reaper import evict_oldest_reapable_backup
from imbue.minds.desktop_client.backup_reaper import is_backup_target_present
from imbue.minds.desktop_client.backup_reaper import list_orphan_env_agent_ids
from imbue.minds.desktop_client.backup_reaper import parse_destroyed_at
from imbue.minds.desktop_client.backup_reaper import user_id_prefix_for
from imbue.minds.desktop_client.conftest import FAKE_CONNECTOR_URL
from imbue.minds.desktop_client.conftest import FakeImbueCloudCli
from imbue.minds.desktop_client.conftest import TEST_CLOUD_PROVIDER_NAME
from imbue.minds.desktop_client.conftest import hold_data_key_for_test
from imbue.minds.desktop_client.conftest import make_session_store_for_test
from imbue.minds.desktop_client.dek_store import delete_dek
from imbue.minds.desktop_client.imbue_cloud_cli import BackupRepositoryInfo
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudCliError
from imbue.minds.desktop_client.testing import FAKE_BACKUP_USER_SEGMENT
from imbue.minds.desktop_client.testing import legacy_restic_env
from imbue.minds.desktop_client.testing import store_restic_env
from imbue.minds.desktop_client.workspace_record_store import RECORD_STATE_DESTROYED
from imbue.minds.desktop_client.workspace_record_store import ReplicaRecord
from imbue.minds.desktop_client.workspace_record_store import WorkspaceRecordStore
from imbue.minds.desktop_client.workspace_record_store import encode_encrypted_secrets
from imbue.mngr.primitives import AgentId

_BYO_ENV = "RESTIC_REPOSITORY=s3:https://s3.amazonaws.com/my-own-bucket\nRESTIC_PASSWORD=pw\n"

_AGENT_OLD = "agent-" + "a" * 32
_AGENT_NEW = "agent-" + "b" * 32
_AGENT_NOSTAMP = "agent-" + "c" * 32
_AGENT_RECORDED = "agent-" + "d" * 32
_AGENT_ORPHAN = "agent-" + "e" * 32
_AGENT_NEWER = "agent-" + "f" * 32
_AGENT_OLDER = "agent-" + "0" * 32
_AGENT_GONE = "agent-" + "1" * 32
_AGENT_LIVE = "agent-" + "2" * 32
_AGENT_MOVED = "agent-" + "3" * 32
# The account whose store repositories sit under FAKE_BACKUP_USER_SEGMENT.
_STORE_USER_ID = "01234567-89ab-cdef-0123-456789abcdef"
_OTHER_USER_SEGMENT = "f" * 32


class _RecordingReaperCli(FakeImbueCloudCli):
    """FakeImbueCloudCli that records destroys (legacy buckets and store repositories) and simulates outcomes."""

    destroyed_names: list[str] = Field(default_factory=list)
    failing_bucket_names: set[str] = Field(default_factory=set)
    existing_bucket_names: set[str] | None = Field(
        default=None, description="When set, only these buckets exist; every other name is missing"
    )

    def destroy_backup_repository(self, account: str, workspace_id: str) -> None:
        super().destroy_backup_repository(account, workspace_id)
        self.destroyed_names.append(workspace_id)

    def destroy_bucket_force(self, account: str, name: str) -> None:
        if name in self.failing_bucket_names:
            error = ImbueCloudCliError("bucket destroy failed")
            error.stderr = '{"error": "CloudflareApiError"}'
            raise error
        if self.existing_bucket_names is not None and name not in self.existing_bucket_names:
            # The shape the real CLI wrapper raises: the plugin's own class name in the
            # stderr JSON, and the connector's wording (quoted) as the message.
            error = ImbueCloudCliError(f"bucket destroy: 'Bucket not found: {name}'")
            error.stderr = (
                f'{{"error": "\'Bucket not found: {name}\'", "error_class": "ImbueCloudBucketNotFoundError"}}'
            )
            raise error
        self.destroyed_names.append(name)


def _make_reaper_fixture(tmp_path: Path) -> tuple[BackupReaperManager, _RecordingReaperCli, WorkspaceRecordStore]:
    cli = _RecordingReaperCli(connector_url=AnyUrl(FAKE_CONNECTOR_URL))
    session_store = make_session_store_for_test(tmp_path, cli=cli)
    record_store = session_store.record_store
    assert record_store is not None
    manager = BackupReaperManager(
        paths=record_store.paths, record_store=record_store, imbue_cloud_cli=cli, connector_url=""
    )
    return manager, cli, record_store


def _tombstone(
    record_store: WorkspaceRecordStore, user_id: str, host_id: str, agent_id: str, destroyed_days_ago: int
) -> None:
    destroyed_at = (datetime.now(timezone.utc) - timedelta(days=destroyed_days_ago)).isoformat()
    record = ReplicaRecord(
        host_id=host_id,
        agent_id=agent_id,
        display_name=f"ws-{agent_id}",
        state=RECORD_STATE_DESTROYED,
        destroyed_at=destroyed_at,
    )
    record_store.upsert_local_record(user_id, "a@b.com", record)


def test_a_missing_bucket_is_recognized_from_the_plugin_cli_error_class() -> None:
    # What `mngr imbue_cloud bucket destroy` writes to stderr for a bucket the connector no longer
    # has: its own exception class, not the connector's R2BucketNotFoundError.
    error = ImbueCloudCliError("bucket destroy: 'Bucket not found: c13b--host-14ab'")
    error.stderr = (
        '{\n  "error": "\'Bucket not found: c13b--host-14ab\'",\n  "error_class": "ImbueCloudBucketNotFoundError"\n}'
    )
    assert _is_bucket_not_found_error(error) is True

    other = ImbueCloudCliError("bucket destroy failed")
    other.stderr = '{"error": "upstream timeout", "error_class": "CloudflareApiError"}'
    assert _is_bucket_not_found_error(other) is False


def test_is_backup_target_present_asks_the_connector_about_both_target_kinds() -> None:
    cli = FakeImbueCloudCli(connector_url=FAKE_CONNECTOR_URL)
    cli.backup_repositories = [
        BackupRepositoryInfo(
            workspace_id="agent-kept", repository_url="rest:x", used_bytes=1, created_at="2026-01-01T00:00:00+00:00"
        )
    ]
    cli.legacy_bucket_names = ["host-kept"]
    store_kept = BackupTarget(kind=BackupTargetKind.STORE_REPOSITORY, name="agent-kept")
    store_gone = BackupTarget(kind=BackupTargetKind.STORE_REPOSITORY, name="agent-gone")
    bucket_kept = BackupTarget(kind=BackupTargetKind.LEGACY_BUCKET, name="host-kept")
    bucket_gone = BackupTarget(kind=BackupTargetKind.LEGACY_BUCKET, name="host-gone")
    assert is_backup_target_present(cli, "a@b.com", store_kept) is True
    assert is_backup_target_present(cli, "a@b.com", store_gone) is False
    assert is_backup_target_present(cli, "a@b.com", bucket_kept) is True
    assert is_backup_target_present(cli, "a@b.com", bucket_gone) is False


def test_is_backup_target_present_raises_when_the_connector_cannot_answer() -> None:
    cli = FakeImbueCloudCli(connector_url=FAKE_CONNECTOR_URL)
    cli.is_backup_repository_listing_failing = True
    with pytest.raises(ImbueCloudCliError):
        is_backup_target_present(cli, "a@b.com", BackupTarget(kind=BackupTargetKind.STORE_REPOSITORY, name="agent-x"))


def test_parse_destroyed_at_handles_iso_z_and_garbage() -> None:
    parsed = parse_destroyed_at("2026-07-01T00:00:00Z")
    assert parsed is not None and parsed.tzinfo is not None
    assert parse_destroyed_at("2026-07-01 00:00:00+00:00") is not None
    assert parse_destroyed_at("not-a-date") is None
    assert parse_destroyed_at(None) is None
    assert parse_destroyed_at("") is None


def test_backup_target_parsing_from_env_identifies_store_legacy_and_byo() -> None:
    legacy_env = legacy_restic_env("abc123--host-9c35")
    assert backup_target_from_env(legacy_env) == BackupTarget(kind=BackupTargetKind.LEGACY_BUCKET, name="host-9c35")
    assert backup_owner_key_from_env(legacy_env) == "abc123"
    store_env = store_restic_env(_AGENT_OLD, is_with_rest_credentials=True)
    assert backup_target_from_env(store_env) == BackupTarget(kind=BackupTargetKind.STORE_REPOSITORY, name=_AGENT_OLD)
    assert backup_owner_key_from_env(store_env) == FAKE_BACKUP_USER_SEGMENT
    assert backup_target_from_env(_BYO_ENV) is None
    assert backup_owner_key_from_env(_BYO_ENV) is None


def test_user_id_prefix_matches_connector_derivation() -> None:
    assert user_id_prefix_for("12345678-1234-5678-1234-567812345678") == "1234567812345678"


def test_emails_by_backup_owner_key_maps_both_key_shapes() -> None:
    emails = emails_by_backup_owner_key({"12345678-1234-5678-1234-567812345678": "a@b.com"})
    assert emails["1234567812345678"] == "a@b.com"
    assert emails["12345678123456781234567812345678"] == "a@b.com"


def test_candidate_backup_targets_resolution_order() -> None:
    def _candidate(backup_bucket: str | None) -> ReapCandidate:
        return ReapCandidate(
            user_id="user-1",
            account_email="a@b.com",
            agent_id=_AGENT_OLD,
            host_id="host-legacy",
            backup_bucket=backup_bucket,
            display_name="ws",
            destroyed_at=datetime.now(timezone.utc),
        )

    legacy = BackupTargetKind.LEGACY_BUCKET
    store = BackupTargetKind.STORE_REPOSITORY
    env = legacy_restic_env("abc123--host-from-env")
    # The record's explicit location wins over a divergent env: a store path or a legacy bucket name.
    assert candidate_backup_targets(_candidate(f"{FAKE_BACKUP_USER_SEGMENT}/{_AGENT_OLD}"), env) == (
        BackupTarget(kind=store, name=_AGENT_OLD),
    )
    assert candidate_backup_targets(_candidate(f"abc123--{_AGENT_OLD}"), env) == (
        BackupTarget(kind=legacy, name=_AGENT_OLD),
    )
    # A bucket name without the owner separator is unusable; fall through to the env.
    assert candidate_backup_targets(_candidate("separatorless-bucket"), env) == (
        BackupTarget(kind=legacy, name="host-from-env"),
    )
    # No explicit location: the env decides, and a BYO env means no target at all.
    assert candidate_backup_targets(_candidate(None), env) == (BackupTarget(kind=legacy, name="host-from-env"),)
    store_env = store_restic_env(_AGENT_OLD, is_with_rest_credentials=True)
    assert candidate_backup_targets(_candidate(None), store_env) == (BackupTarget(kind=store, name=_AGENT_OLD),)
    assert candidate_backup_targets(_candidate(None), _BYO_ENV) is None
    # No location and no env: the legacy bucket name is derived, workspace-keyed first, then host-keyed.
    assert candidate_backup_targets(_candidate(None), None) == (
        BackupTarget(kind=legacy, name=_AGENT_OLD),
        BackupTarget(kind=legacy, name="host-legacy"),
    )


def test_collect_destroyed_candidates_sorts_oldest_first_and_skips_unstamped(tmp_path: Path) -> None:
    _manager, _cli, record_store = _make_reaper_fixture(tmp_path)
    _tombstone(record_store, "user-1", "host-new1", _AGENT_NEW, destroyed_days_ago=1)
    _tombstone(record_store, "user-1", "host-old1", _AGENT_OLD, destroyed_days_ago=40)
    # A tombstone with no stamp is not a candidate yet.
    record_store.upsert_local_record(
        "user-1",
        "a@b.com",
        ReplicaRecord(host_id="host-nostamp", agent_id=_AGENT_NOSTAMP, state=RECORD_STATE_DESTROYED),
    )

    candidates = collect_destroyed_candidates(record_store, {"user-1": "a@b.com"})

    assert [candidate.host_id for candidate in candidates] == ["host-old1", "host-new1"]


def test_reap_candidate_deletes_bucket_record_and_env(tmp_path: Path) -> None:
    manager, cli, record_store = _make_reaper_fixture(tmp_path)
    _tombstone(record_store, "user-1", "host-old1", _AGENT_OLD, destroyed_days_ago=40)
    agent_id = AgentId(_AGENT_OLD)
    write_canonical_env(record_store.paths, agent_id, legacy_restic_env("user1--host-old1"))

    is_reaped = manager.reap_candidate(
        ReapCandidate(
            user_id="user-1",
            account_email="a@b.com",
            agent_id=_AGENT_OLD,
            host_id="host-old1",
            display_name="ws",
            destroyed_at=datetime.now(timezone.utc) - timedelta(days=40),
        ),
        reason="retention_expired",
    )

    assert is_reaped is True
    assert cli.destroyed_names == ["host-old1"]
    assert record_store.list_records("user-1") == []
    assert not canonical_env_path(record_store.paths, agent_id).exists()


def test_reap_candidate_deletes_a_store_repository_through_the_backup_repo_command(tmp_path: Path) -> None:
    manager, cli, record_store = _make_reaper_fixture(tmp_path)
    _tombstone(record_store, "user-1", "host-old1", _AGENT_OLD, destroyed_days_ago=40)
    agent_id = AgentId(_AGENT_OLD)
    # A migrated workspace: the legacy env was archived before the store env
    # became canonical, and goes with it.
    write_canonical_env(record_store.paths, agent_id, legacy_restic_env("user1--host-old1"))
    archive_canonical_env(record_store.paths, agent_id, now=datetime(2026, 1, 1, tzinfo=timezone.utc))
    write_canonical_env(record_store.paths, agent_id, store_restic_env(_AGENT_OLD, is_with_rest_credentials=True))

    is_reaped = manager.reap_candidate(
        ReapCandidate(
            user_id="user-1",
            account_email="a@b.com",
            agent_id=_AGENT_OLD,
            host_id="host-old1",
            backup_bucket=f"{FAKE_BACKUP_USER_SEGMENT}/{_AGENT_OLD}",
            display_name="ws",
            destroyed_at=datetime.now(timezone.utc) - timedelta(days=40),
        ),
        reason="retention_expired",
    )

    assert is_reaped is True
    assert cli.destroyed_backup_repositories == [_AGENT_OLD]
    assert cli.destroyed_names == [_AGENT_OLD]
    assert record_store.list_records("user-1") == []
    assert not canonical_env_path(record_store.paths, agent_id).exists()
    assert list_archived_envs(record_store.paths, agent_id) == []


# this tests: IF a destroyed workspace inside its retention names a store repository the account no longer has
# (a window deleted it to free room on a full plan) THEN: its record and this device's env go, and one whose
# repository is still there, one that never named a repository, one on storage of the user's own, and one
# whose repository is another account's (which this account's listing never names) are kept
def test_a_destroyed_workspace_whose_named_repository_is_gone_is_reaped_inside_its_retention(tmp_path: Path) -> None:
    manager, cli, record_store = _make_reaper_fixture(tmp_path)
    for agent_id in (_AGENT_GONE, _AGENT_LIVE, _AGENT_NOSTAMP, _AGENT_RECORDED, _AGENT_MOVED):
        _tombstone(record_store, _STORE_USER_ID, f"host-{agent_id[-4:]}", agent_id, destroyed_days_ago=2)
    write_canonical_env(
        record_store.paths, AgentId(_AGENT_MOVED), store_restic_env(_AGENT_MOVED, user_segment=_OTHER_USER_SEGMENT)
    )
    write_canonical_env(record_store.paths, AgentId(_AGENT_GONE), store_restic_env(_AGENT_GONE))
    write_canonical_env(record_store.paths, AgentId(_AGENT_LIVE), store_restic_env(_AGENT_LIVE))
    write_canonical_env(record_store.paths, AgentId(_AGENT_RECORDED), _BYO_ENV)
    cli.backup_repositories = [
        BackupRepositoryInfo(
            workspace_id=_AGENT_LIVE,
            repository_url=f"rest:https://store.example/{FAKE_BACKUP_USER_SEGMENT}/{_AGENT_LIVE}/",
            used_bytes=0,
            created_at="2026-01-01T00:00:00+00:00",
        )
    ]

    reaped = manager.reap_candidates_whose_repository_is_gone(
        collect_destroyed_candidates(record_store, {_STORE_USER_ID: "a@b.com"})
    )

    assert reaped == [_AGENT_GONE]
    assert sorted(record.agent_id for record in record_store.list_records(_STORE_USER_ID)) == sorted(
        [_AGENT_LIVE, _AGENT_NOSTAMP, _AGENT_RECORDED, _AGENT_MOVED]
    )
    assert canonical_env_path(record_store.paths, AgentId(_AGENT_MOVED)).exists()
    assert not canonical_env_path(record_store.paths, AgentId(_AGENT_GONE)).exists()
    assert canonical_env_path(record_store.paths, AgentId(_AGENT_LIVE)).exists()
    assert canonical_env_path(record_store.paths, AgentId(_AGENT_RECORDED)).exists()


# this tests: IF a destroyed workspace's record still names the store repository it backed up to before it moved
# to storage of the user's own, and that repository is gone THEN: its record and the credentials this device
# holds for it are kept (the workspace's backup is not in that repository), whether those credentials were in
# use when it was destroyed or kept from before its backups were turned off
@pytest.mark.parametrize("is_backing_up_when_destroyed", [True, False])
def test_a_destroyed_workspace_that_moved_off_its_gone_store_repository_keeps_its_credentials(
    tmp_path: Path, is_backing_up_when_destroyed: bool
) -> None:
    manager, cli, record_store = _make_reaper_fixture(tmp_path)
    destroyed_at = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    record_store.upsert_local_record(
        _STORE_USER_ID,
        "a@b.com",
        ReplicaRecord(
            host_id="host-moved",
            agent_id=_AGENT_MOVED,
            display_name="ws-moved",
            state=RECORD_STATE_DESTROYED,
            destroyed_at=destroyed_at,
            backup_bucket=f"{FAKE_BACKUP_USER_SEGMENT}/{_AGENT_MOVED}",
        ),
    )
    write_canonical_env(record_store.paths, AgentId(_AGENT_MOVED), _BYO_ENV)
    archive_canonical_env(record_store.paths, AgentId(_AGENT_MOVED), now=datetime.now(timezone.utc))
    if is_backing_up_when_destroyed:
        write_canonical_env(record_store.paths, AgentId(_AGENT_MOVED), _BYO_ENV)
    env_in_use = _BYO_ENV if is_backing_up_when_destroyed else None
    candidates = collect_destroyed_candidates(record_store, {_STORE_USER_ID: "a@b.com"})
    assert [candidate.backup_bucket for candidate in candidates] == [f"{FAKE_BACKUP_USER_SEGMENT}/{_AGENT_MOVED}"]

    reaped = manager.reap_candidates_whose_repository_is_gone(candidates)

    assert reaped == []
    assert cli.destroyed_names == []
    assert [record.agent_id for record in record_store.list_records(_STORE_USER_ID)] == [_AGENT_MOVED]
    assert read_canonical_env(record_store.paths, AgentId(_AGENT_MOVED)) == env_in_use
    assert len(list_archived_envs(record_store.paths, AgentId(_AGENT_MOVED))) == 1


# this tests: IF a destroyed workspace's named store repository is gone and this device's own copy of its
# credentials names that repository, or it has none THEN: the record's encrypted part, which another device may
# have written since, decides too: the record is reaped where it holds no credentials or the gone repository's,
# and kept where it holds credentials of other storage, in use or kept from before the workspace's backups were
# turned off, or an encrypted part this device cannot read
@pytest.mark.parametrize(
    ("local_env", "record_secrets", "is_account_unlocked", "is_reaped"),
    [
        (None, None, True, True),
        (store_restic_env(_AGENT_MOVED), {"restic_env": store_restic_env(_AGENT_MOVED)}, True, True),
        (None, {"restic_env": _BYO_ENV}, True, False),
        (store_restic_env(_AGENT_MOVED), {"restic_env": _BYO_ENV}, True, False),
        (store_restic_env(_AGENT_MOVED), {"restic_env": _BYO_ENV}, False, False),
        (None, {"restic_env_archived": {repository_of_env(_BYO_ENV): _BYO_ENV}}, True, False),
        (
            None,
            {
                "restic_env_archived": {
                    repository_of_env(store_restic_env(_AGENT_MOVED)): store_restic_env(_AGENT_MOVED)
                }
            },
            True,
            True,
        ),
    ],
)
def test_the_credentials_in_a_destroyed_workspaces_record_decide_whether_its_gone_repository_was_its_backup(
    tmp_path: Path,
    local_env: str | None,
    record_secrets: dict[str, object] | None,
    is_account_unlocked: bool,
    is_reaped: bool,
) -> None:
    manager, cli, record_store = _make_reaper_fixture(tmp_path)
    dek = hold_data_key_for_test(record_store.paths, _STORE_USER_ID)
    record_store.upsert_local_record(
        _STORE_USER_ID,
        "a@b.com",
        ReplicaRecord(
            host_id="host-moved",
            agent_id=_AGENT_MOVED,
            display_name="ws-moved",
            # With no master password a part is read only of an Imbue Cloud record.
            provider_kind=TEST_CLOUD_PROVIDER_NAME,
            state=RECORD_STATE_DESTROYED,
            destroyed_at=(datetime.now(timezone.utc) - timedelta(days=2)).isoformat(),
            backup_bucket=f"{FAKE_BACKUP_USER_SEGMENT}/{_AGENT_MOVED}",
        ),
    )
    if record_secrets is not None:
        # Another device writes the record's encrypted part, and this one reads the record again.
        connector_row = cli.sync_records_by_email["a@b.com"][_AGENT_MOVED]
        connector_row["encrypted_secrets"] = encode_encrypted_secrets(dek, json.dumps(record_secrets).encode("utf-8"))
        connector_row["revision"] = 2
        assert record_store.pull(_STORE_USER_ID, "a@b.com") is not None
    if local_env is not None:
        write_canonical_env(record_store.paths, AgentId(_AGENT_MOVED), local_env)
    if not is_account_unlocked:
        delete_dek(record_store.paths, _STORE_USER_ID)

    reaped = manager.reap_candidates_whose_repository_is_gone(
        collect_destroyed_candidates(record_store, {_STORE_USER_ID: "a@b.com"})
    )

    assert reaped == ([_AGENT_MOVED] if is_reaped else [])
    assert [record.agent_id for record in record_store.list_records(_STORE_USER_ID)] == (
        [] if is_reaped else [_AGENT_MOVED]
    )
    assert read_canonical_env(record_store.paths, AgentId(_AGENT_MOVED)) == (None if is_reaped else local_env)


# this tests: IF the connector cannot list the account's repositories THEN: no destroyed workspace reads as one
# whose backup was deleted
def test_no_destroyed_workspace_is_reaped_for_a_gone_repository_while_the_connector_cannot_list_them(
    tmp_path: Path,
) -> None:
    manager, cli, record_store = _make_reaper_fixture(tmp_path)
    _tombstone(record_store, _STORE_USER_ID, "host-gone", _AGENT_GONE, destroyed_days_ago=2)
    write_canonical_env(record_store.paths, AgentId(_AGENT_GONE), store_restic_env(_AGENT_GONE))
    cli.is_backup_repository_listing_failing = True

    reaped = manager.reap_candidates_whose_repository_is_gone(
        collect_destroyed_candidates(record_store, {_STORE_USER_ID: "a@b.com"})
    )

    assert reaped == []
    assert [record.agent_id for record in record_store.list_records(_STORE_USER_ID)] == [_AGENT_GONE]
    assert canonical_env_path(record_store.paths, AgentId(_AGENT_GONE)).exists()


def test_reap_candidate_tolerates_already_missing_bucket(tmp_path: Path) -> None:
    manager, cli, record_store = _make_reaper_fixture(tmp_path)
    _tombstone(record_store, "user-1", "host-old1", _AGENT_OLD, destroyed_days_ago=40)
    cli.existing_bucket_names = set()

    is_reaped = manager.reap_candidate(
        ReapCandidate(
            user_id="user-1",
            account_email="a@b.com",
            agent_id=_AGENT_OLD,
            host_id="host-old1",
            display_name="ws",
            destroyed_at=datetime.now(timezone.utc) - timedelta(days=40),
        ),
        reason="retention_expired",
    )

    assert is_reaped is True
    assert record_store.list_records("user-1") == []


def test_reap_candidate_keeps_record_when_bucket_destroy_fails(tmp_path: Path) -> None:
    manager, cli, record_store = _make_reaper_fixture(tmp_path)
    _tombstone(record_store, "user-1", "host-old1", _AGENT_OLD, destroyed_days_ago=40)
    agent_id = AgentId(_AGENT_OLD)
    write_canonical_env(record_store.paths, agent_id, legacy_restic_env("user1--host-old1"))
    cli.failing_bucket_names = {"host-old1"}

    is_reaped = manager.reap_candidate(
        ReapCandidate(
            user_id="user-1",
            account_email="a@b.com",
            agent_id=_AGENT_OLD,
            host_id="host-old1",
            display_name="ws",
            destroyed_at=datetime.now(timezone.utc) - timedelta(days=40),
        ),
        reason="retention_expired",
    )

    # Strict order: a failed bucket destroy leaves the record and env for retry.
    assert is_reaped is False
    assert len(record_store.list_records("user-1")) == 1
    assert canonical_env_path(record_store.paths, agent_id).exists()


def test_reap_candidate_skips_bucket_for_byo_backend(tmp_path: Path) -> None:
    manager, cli, record_store = _make_reaper_fixture(tmp_path)
    _tombstone(record_store, "user-1", "host-old1", _AGENT_OLD, destroyed_days_ago=40)
    agent_id = AgentId(_AGENT_OLD)
    write_canonical_env(record_store.paths, agent_id, _BYO_ENV)

    is_reaped = manager.reap_candidate(
        ReapCandidate(
            user_id="user-1",
            account_email="a@b.com",
            agent_id=_AGENT_OLD,
            host_id="host-old1",
            display_name="ws",
            destroyed_at=datetime.now(timezone.utc) - timedelta(days=40),
        ),
        reason="retention_expired",
    )

    # BYO repositories are never ours to delete: only the record + env go.
    assert is_reaped is True
    assert cli.destroyed_names == []
    assert record_store.list_records("user-1") == []
    assert not canonical_env_path(record_store.paths, agent_id).exists()


def test_list_orphan_env_agent_ids_excludes_recorded_agents(tmp_path: Path) -> None:
    _manager, _cli, record_store = _make_reaper_fixture(tmp_path)
    _tombstone(record_store, "user-1", "host-a", _AGENT_RECORDED, destroyed_days_ago=1)
    write_canonical_env(record_store.paths, AgentId(_AGENT_RECORDED), _BYO_ENV)
    write_canonical_env(record_store.paths, AgentId(_AGENT_ORPHAN), _BYO_ENV)

    orphans = list_orphan_env_agent_ids(record_store.paths, record_store)

    assert [str(agent_id) for agent_id in orphans] == [_AGENT_ORPHAN]


def test_evict_oldest_reapable_backup_destroys_oldest_first(tmp_path: Path) -> None:
    _manager, cli, record_store = _make_reaper_fixture(tmp_path)
    _tombstone(record_store, "user-1", "host-newer", _AGENT_NEWER, destroyed_days_ago=2)
    _tombstone(record_store, "user-1", "host-older", _AGENT_OLDER, destroyed_days_ago=10)
    cli.existing_bucket_names = {"host-newer", "host-older"}

    is_evicted = evict_oldest_reapable_backup(
        record_store=record_store,
        paths=record_store.paths,
        imbue_cloud_cli=cli,
        user_id="user-1",
        account_email="a@b.com",
    )

    assert is_evicted is True
    assert cli.destroyed_names == ["host-older"]
    remaining = record_store.list_records("user-1")
    assert [record.host_id for record in remaining] == ["host-newer"]


def test_evict_oldest_reapable_backup_returns_false_when_nothing_left(tmp_path: Path) -> None:
    _manager, cli, record_store = _make_reaper_fixture(tmp_path)
    assert (
        evict_oldest_reapable_backup(
            record_store=record_store,
            paths=record_store.paths,
            imbue_cloud_cli=cli,
            user_id="user-1",
            account_email="a@b.com",
        )
        is False
    )


def test_evict_skips_missing_buckets_and_keeps_looking(tmp_path: Path) -> None:
    _manager, cli, record_store = _make_reaper_fixture(tmp_path)
    _tombstone(record_store, "user-1", "host-gone01", _AGENT_GONE, destroyed_days_ago=10)
    _tombstone(record_store, "user-1", "host-live01", _AGENT_LIVE, destroyed_days_ago=5)
    cli.existing_bucket_names = {"host-live01"}

    is_evicted = evict_oldest_reapable_backup(
        record_store=record_store,
        paths=record_store.paths,
        imbue_cloud_cli=cli,
        user_id="user-1",
        account_email="a@b.com",
    )

    # The already-gone bucket frees no quota, so its leftovers are cleaned and
    # the next candidate's bucket is what gets evicted.
    assert is_evicted is True
    assert cli.destroyed_names == ["host-live01"]
    assert [record.host_id for record in record_store.list_records("user-1")] == []


def test_evict_destroys_a_workspace_id_named_bucket_when_neither_record_nor_env_names_it(tmp_path: Path) -> None:
    # Neither the record nor a local env names the bucket: eviction finds it by the workspace id.
    _manager, cli, record_store = _make_reaper_fixture(tmp_path)
    _tombstone(record_store, "user-1", "host-older", _AGENT_OLDER, destroyed_days_ago=10)
    _tombstone(record_store, "user-1", "host-newer", _AGENT_NEWER, destroyed_days_ago=2)
    cli.existing_bucket_names = {_AGENT_OLDER, _AGENT_NEWER}

    is_evicted = evict_oldest_reapable_backup(
        record_store=record_store,
        paths=record_store.paths,
        imbue_cloud_cli=cli,
        user_id="user-1",
        account_email="a@b.com",
    )

    assert is_evicted is True
    assert cli.destroyed_names == [_AGENT_OLDER]
    assert [record.agent_id for record in record_store.list_records("user-1")] == [_AGENT_NEWER]


def test_reap_candidate_falls_back_to_the_host_named_bucket(tmp_path: Path) -> None:
    manager, cli, record_store = _make_reaper_fixture(tmp_path)
    _tombstone(record_store, "user-1", "host-old1", _AGENT_OLD, destroyed_days_ago=40)
    cli.existing_bucket_names = {"host-old1"}

    is_reaped = manager.reap_candidate(
        ReapCandidate(
            user_id="user-1",
            account_email="a@b.com",
            agent_id=_AGENT_OLD,
            host_id="host-old1",
            display_name="ws",
            destroyed_at=datetime.now(timezone.utc) - timedelta(days=40),
        ),
        reason="retention_expired",
    )

    assert is_reaped is True
    assert cli.destroyed_names == ["host-old1"]
    assert record_store.list_records("user-1") == []


def test_evict_skips_candidates_with_export_in_flight(tmp_path: Path) -> None:
    _manager, cli, record_store = _make_reaper_fixture(tmp_path)
    _tombstone(record_store, "user-1", "host-older", _AGENT_OLDER, destroyed_days_ago=10)
    _tombstone(record_store, "user-1", "host-newer", _AGENT_NEWER, destroyed_days_ago=2)
    cli.existing_bucket_names = {"host-older", "host-newer"}

    # The oldest candidate's backup is mid-download: eviction must not destroy
    # its bucket out from under the export, so the next-oldest is evicted.
    with _export_in_flight(AgentId(_AGENT_OLDER)):
        is_evicted = evict_oldest_reapable_backup(
            record_store=record_store,
            paths=record_store.paths,
            imbue_cloud_cli=cli,
            user_id="user-1",
            account_email="a@b.com",
        )

    assert is_evicted is True
    assert cli.destroyed_names == ["host-newer"]
    assert [record.host_id for record in record_store.list_records("user-1")] == ["host-older"]


# this tests: IF the plan is full and the oldest destroyed workspace moved its backups to storage of the user's own,
# while its record still names the store repository it left THEN: that repository alone is deleted to free room,
# and the record and the credentials of its backup are kept; once the repository is gone the workspace frees
# nothing more, and the next oldest is evicted whole
def test_evict_keeps_the_record_and_credentials_of_a_workspace_whose_backup_moved_to_other_storage(
    tmp_path: Path,
) -> None:
    _manager, cli, record_store = _make_reaper_fixture(tmp_path)
    record_store.upsert_local_record(
        _STORE_USER_ID,
        "a@b.com",
        ReplicaRecord(
            host_id="host-moved",
            agent_id=_AGENT_MOVED,
            display_name="ws-moved",
            state=RECORD_STATE_DESTROYED,
            destroyed_at=(datetime.now(timezone.utc) - timedelta(days=10)).isoformat(),
            backup_bucket=f"{FAKE_BACKUP_USER_SEGMENT}/{_AGENT_MOVED}",
        ),
    )
    write_canonical_env(record_store.paths, AgentId(_AGENT_MOVED), _BYO_ENV)
    _tombstone(record_store, _STORE_USER_ID, "host-newer", _AGENT_NEWER, destroyed_days_ago=2)
    cli.existing_bucket_names = {"host-newer"}
    cli.backup_repositories = [
        BackupRepositoryInfo(
            workspace_id=_AGENT_MOVED,
            repository_url=f"rest:https://store.example/{FAKE_BACKUP_USER_SEGMENT}/{_AGENT_MOVED}/",
            used_bytes=0,
            created_at="2026-01-01T00:00:00+00:00",
        )
    ]

    def evict() -> bool:
        return evict_oldest_reapable_backup(
            record_store=record_store,
            paths=record_store.paths,
            imbue_cloud_cli=cli,
            user_id=_STORE_USER_ID,
            account_email="a@b.com",
        )

    assert evict() is True
    assert cli.destroyed_names == [_AGENT_MOVED]
    assert sorted(record.agent_id for record in record_store.list_records(_STORE_USER_ID)) == sorted(
        [_AGENT_MOVED, _AGENT_NEWER]
    )
    assert read_canonical_env(record_store.paths, AgentId(_AGENT_MOVED)) == _BYO_ENV

    assert evict() is True
    assert cli.destroyed_names == [_AGENT_MOVED, "host-newer"]
    assert [record.agent_id for record in record_store.list_records(_STORE_USER_ID)] == [_AGENT_MOVED]
    assert read_canonical_env(record_store.paths, AgentId(_AGENT_MOVED)) == _BYO_ENV

    assert evict() is False
    assert [record.agent_id for record in record_store.list_records(_STORE_USER_ID)] == [_AGENT_MOVED]


def test_manager_retention_falls_back_without_connector(tmp_path: Path) -> None:
    manager, _cli, _record_store = _make_reaper_fixture(tmp_path)
    assert manager.get_retention_seconds() == 60.0 * 60.0 * 24.0 * 30.0


def test_cached_retention_never_fetches_and_falls_back(tmp_path: Path) -> None:
    """The no-network accessor returns the fallback without a connector fetch.

    Even with a connector configured, an empty cache yields the 30-day fallback
    rather than triggering a fetch -- the destroyed-workspaces page shell relies
    on this to paint without blocking on a (up to 10-second) connector round-trip.
    """
    _manager, cli, record_store = _make_reaper_fixture(tmp_path)
    manager_with_connector = BackupReaperManager(
        paths=record_store.paths,
        record_store=record_store,
        imbue_cloud_cli=cli,
        connector_url=str(FAKE_CONNECTOR_URL),
    )
    assert manager_with_connector.get_cached_retention_seconds() == 60.0 * 60.0 * 24.0 * 30.0
