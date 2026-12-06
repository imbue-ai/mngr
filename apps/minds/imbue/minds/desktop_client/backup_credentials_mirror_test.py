import json
from base64 import b64decode
from collections.abc import Mapping
from collections.abc import Sequence
from pathlib import Path

import httpx2
import pytest
from pydantic import AnyUrl

from imbue.imbue_common.model_update import to_update
from imbue.imbue_common.secret_wrapping import decrypt_secrets
from imbue.minds.config.data_types import InstallationPaths
from imbue.minds.desktop_client.backup_credentials_mirror import BackupCredentialsMirror
from imbue.minds.desktop_client.backup_env_store import env_content_sha256
from imbue.minds.desktop_client.backup_env_store import list_archived_envs
from imbue.minds.desktop_client.backup_env_store import read_canonical_env
from imbue.minds.desktop_client.backup_env_store import write_canonical_env
from imbue.minds.desktop_client.conftest import FAKE_CONNECTOR_URL
from imbue.minds.desktop_client.conftest import FakeImbueCloudCli
from imbue.minds.desktop_client.conftest import hold_data_key_for_test
from imbue.minds.desktop_client.conftest import make_session_store_for_test
from imbue.minds.desktop_client.conftest import protect_account_for_test
from imbue.minds.desktop_client.dek_store import delete_dek
from imbue.minds.desktop_client.dek_store import load_dek
from imbue.minds.desktop_client.sealed_blob_binding import without_sealed_for
from imbue.minds.desktop_client.session_store import MultiAccountSessionStore
from imbue.minds.desktop_client.testing import FAKE_BACKUP_USER_ID
from imbue.minds.desktop_client.testing import ForwardAnswer
from imbue.minds.desktop_client.testing import OneMachineBackendResolver
from imbue.minds.desktop_client.testing import WORKSPACE_STATUS_NOT_FOUND
from imbue.minds.desktop_client.testing import make_fake_workspace_routes_client
from imbue.minds.desktop_client.testing import routing_workspace_forward
from imbue.minds.desktop_client.testing import too_new_workspace_status_response
from imbue.minds.desktop_client.testing import workspace_route_requests
from imbue.minds.desktop_client.testing import workspace_status_response
from imbue.minds.desktop_client.workspace_record_changes import RecordSecretsActionKind
from imbue.minds.desktop_client.workspace_record_store import RECORD_STATE_ACTIVE
from imbue.minds.desktop_client.workspace_record_store import ReplicaRecord
from imbue.minds.desktop_client.workspace_record_store import SUPPORTED_PAYLOAD_FORMAT
from imbue.minds.desktop_client.workspace_record_store import WorkspaceSecretsPayload
from imbue.minds.desktop_client.workspace_record_store import encode_encrypted_secrets
from imbue.minds.desktop_client.workspace_routes import WorkspaceBackupSetupState
from imbue.minds.desktop_client.workspace_routes import WorkspaceBackupState
from imbue.minds.desktop_client.workspace_routes import WorkspaceOperation
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import HostState
from imbue.mngr_imbue_cloud.wire_types import SUPPORTED_RECORD_FORMAT

_EMAIL = "a@b.com"
_STATE = ("GET", "/api/workspace/backups")
_CREDENTIALS = ("GET", "/api/workspace/backups/credentials")
_ENV = "RESTIC_REPOSITORY=rest:https://store.example/user/agent/\nRESTIC_PASSWORD=made-by-the-workspace\n"
_OTHER_REPOSITORY_ENV = "RESTIC_REPOSITORY=s3:https://s3.example/before\nRESTIC_PASSWORD=before\n"


def _state_answer(env_text: str | None, setup_state: str = "READY") -> httpx2.Response:
    """What a workspace that uses ``env_text`` (none for None) answers about its backups."""
    return httpx2.Response(
        200,
        json={
            "destination": "IMBUE_CLOUD" if env_text is not None else "NONE",
            "setup": {"state": setup_state, "detail": "", "started_at": None, "finished_at": None, "retry_at": None},
            "is_configured": env_text is not None,
            "is_verification_enabled": True,
            "repository": "rest:https://store.example/user/agent/" if env_text is not None else "",
            "credentials_digest": env_content_sha256(env_text) if env_text is not None else "",
            "lease": None,
        },
    )


def _credentials_answer(env_text: str) -> httpx2.Response:
    return httpx2.Response(200, json={"env_text": env_text, "digest": env_content_sha256(env_text)})


class _MirrorHarness:
    """One running workspace behind a fake shell, the device that mirrors it, and the account's fake connector."""

    def __init__(
        self,
        tmp_path: Path,
        answers_by_route: Mapping[tuple[str, str], ForwardAnswer | Sequence[ForwardAnswer]],
        *,
        status: ForwardAnswer | None = None,
        is_under_an_account: bool = True,
        host_state: HostState = HostState.RUNNING,
    ) -> None:
        self.agent_id = AgentId()
        self.cli = FakeImbueCloudCli(connector_url=AnyUrl(FAKE_CONNECTOR_URL))
        self.cli.add_account(user_id=FAKE_BACKUP_USER_ID, email=_EMAIL)
        self.session_store: MultiAccountSessionStore = make_session_store_for_test(tmp_path, cli=self.cli)
        record_store = self.session_store.record_store
        assert record_store is not None
        self.record_store = record_store
        self.paths: InstallationPaths = record_store.paths
        host_id = HostId()
        if is_under_an_account:
            record_store.upsert_local_record(
                FAKE_BACKUP_USER_ID,
                _EMAIL,
                ReplicaRecord(
                    host_id=str(host_id), agent_id=str(self.agent_id), display_name="ws", state=RECORD_STATE_ACTIVE
                ),
            )
        resolver = OneMachineBackendResolver(host_id=host_id, url_by_agent_and_service={str(self.agent_id): {}})
        resolver.set_host_state(host_state)
        self.requests, handler = routing_workspace_forward(answers_by_route, status=status)
        self.states_read: list[tuple[AgentId, WorkspaceBackupState]] = []
        self.mirror = BackupCredentialsMirror(
            paths=self.paths,
            session_store=self.session_store,
            workspace_routes=make_fake_workspace_routes_client(handler),
            resolver=resolver,
            on_backup_state_read_callbacks=(lambda agent_id, state: self.states_read.append((agent_id, state)),),
        )

    def unlock(self) -> None:
        protect_account_for_test(self.cli, self.paths, FAKE_BACKUP_USER_ID, _EMAIL)

    def route_requests(self) -> list[tuple[str, str]]:
        return workspace_route_requests(self.requests)

    def record_secrets(self) -> WorkspaceSecretsPayload | None:
        """The encrypted part of the workspace's record as the connector holds it now."""
        self.record_store.pull(FAKE_BACKUP_USER_ID, _EMAIL)
        (record,) = self.record_store.list_records(FAKE_BACKUP_USER_ID)
        return self.record_store.decrypt_record_secrets(FAKE_BACKUP_USER_ID, record)

    def stored_revision(self) -> object:
        """The revision of the workspace's record at the connector, which every write of it raises."""
        return self.cli.sync_records_by_email[_EMAIL][str(self.agent_id)]["revision"]

    def archived_envs(self) -> list[str]:
        return [archive.path.read_text() for archive in list_archived_envs(self.paths, self.agent_id)]

    def let_a_newer_app_rewrite_the_record(self, *, is_whole_record_newer: bool) -> None:
        """Have the connector hold the record in a format above this app's, and this device hear of it.

        The whole record's format, or its encrypted part's alone; what the record holds is unchanged.
        """
        dek = load_dek(self.paths, FAKE_BACKUP_USER_ID)
        assert dek is not None
        stored_row = self.cli.sync_records_by_email[_EMAIL][str(self.agent_id)]
        blob = stored_row["encrypted_secrets"]
        assert isinstance(blob, str)
        newer_payload = {**json.loads(decrypt_secrets(dek, b64decode(blob))), "payload_format": 99}
        assert SUPPORTED_PAYLOAD_FORMAT < 99
        newer_part: dict[str, object] = (
            {"record_format": SUPPORTED_RECORD_FORMAT + 1}
            if is_whole_record_newer
            else {"encrypted_secrets": encode_encrypted_secrets(dek, json.dumps(newer_payload).encode("utf-8"))}
        )
        self.cli.sync_records_by_email[_EMAIL][str(self.agent_id)] = {
            **stored_row,
            "revision": int(str(stored_row["revision"])) + 1,
            **newer_part,
        }
        self.record_store.pull(FAKE_BACKUP_USER_ID, _EMAIL)


def test_credentials_this_device_and_the_record_already_hold_are_not_read_again(tmp_path: Path) -> None:
    harness = _MirrorHarness(tmp_path, {_STATE: _state_answer(_ENV), _CREDENTIALS: _credentials_answer(_ENV)})
    harness.unlock()
    harness.mirror.mirror_all()
    assert harness.route_requests() == [_STATE, _CREDENTIALS]
    revision_after_first_pass = harness.stored_revision()

    harness.mirror.mirror_all()

    # The second pass read the state alone: the digests agreed, so no credentials travelled and no record
    # was written.
    assert harness.route_requests() == [_STATE, _CREDENTIALS, _STATE]
    assert harness.stored_revision() == revision_after_first_pass


def test_credentials_the_workspace_made_reach_this_devices_copy_and_the_record(tmp_path: Path) -> None:
    harness = _MirrorHarness(tmp_path, {_STATE: _state_answer(_ENV), _CREDENTIALS: _credentials_answer(_ENV)})
    harness.unlock()

    harness.mirror.mirror_all()

    assert read_canonical_env(harness.paths, harness.agent_id) == _ENV
    secrets = harness.record_secrets()
    assert secrets is not None and secrets.restic_env == _ENV


def test_credentials_for_another_repository_are_kept_as_an_archive_here_and_in_the_record(tmp_path: Path) -> None:
    harness = _MirrorHarness(tmp_path, {_STATE: _state_answer(_ENV), _CREDENTIALS: _credentials_answer(_ENV)})
    harness.unlock()
    write_canonical_env(harness.paths, harness.agent_id, _OTHER_REPOSITORY_ENV)
    harness.session_store.set_backup_credentials_in_record(str(harness.agent_id))

    harness.mirror.mirror_all()

    # The workspace moved to another repository. The one it used before holds that repository's only
    # password, so it is kept, on this device and in the record.
    assert read_canonical_env(harness.paths, harness.agent_id) == _ENV
    assert harness.archived_envs() == [_OTHER_REPOSITORY_ENV]
    secrets = harness.record_secrets()
    assert secrets is not None
    assert secrets.restic_env == _ENV
    assert secrets.restic_env_archived == {"s3:https://s3.example/before": _OTHER_REPOSITORY_ENV}


def test_a_record_that_fell_behind_is_written_again_from_this_devices_copy_without_reading_credentials(
    tmp_path: Path,
) -> None:
    harness = _MirrorHarness(tmp_path, {_STATE: _state_answer(_ENV)})
    harness.unlock()
    # This device holds what the workspace uses, and the record holds none: a client from before the
    # record's write rules blanked them.
    write_canonical_env(harness.paths, harness.agent_id, _ENV)

    harness.mirror.mirror_all()

    assert harness.route_requests() == [_STATE]
    secrets = harness.record_secrets()
    assert secrets is not None and secrets.restic_env == _ENV


def test_a_workspace_that_uses_no_credentials_has_them_archived_here_and_in_the_record(tmp_path: Path) -> None:
    harness = _MirrorHarness(tmp_path, {_STATE: _state_answer(None, setup_state="NONE")})
    harness.unlock()
    write_canonical_env(harness.paths, harness.agent_id, _ENV)
    harness.session_store.set_backup_credentials_in_record(str(harness.agent_id))

    harness.mirror.mirror_all()

    # Backups were turned off in the workspace. Nothing is deleted: the password still opens the repository.
    assert harness.route_requests() == [_STATE]
    assert read_canonical_env(harness.paths, harness.agent_id) is None
    assert harness.archived_envs() == [_ENV]
    secrets = harness.record_secrets()
    assert secrets is not None
    assert secrets.restic_env is None
    assert secrets.restic_env_archived == {"rest:https://store.example/user/agent": _ENV}

    harness.mirror.mirror_all()

    assert harness.archived_envs() == [_ENV]


@pytest.mark.parametrize("is_whole_record_newer", [True, False])
def test_backups_turned_off_under_a_record_a_newer_app_wrote_leave_this_devices_copy_to_the_record(
    tmp_path: Path, is_whole_record_newer: bool
) -> None:
    harness = _MirrorHarness(tmp_path, {_STATE: _state_answer(None, setup_state="NONE")})
    harness.unlock()
    write_canonical_env(harness.paths, harness.agent_id, _ENV)
    harness.session_store.set_backup_credentials_in_record(str(harness.agent_id))
    harness.let_a_newer_app_rewrite_the_record(is_whole_record_newer=is_whole_record_newer)

    # Two rounds of the backend's sync: the mirror, then the record's own importer.
    for _ in range(2):
        harness.mirror.mirror_workspace(harness.agent_id)
        harness.record_store.materialize_env_from_record(str(harness.agent_id))

    # The record takes no change from this app and would write the credentials it names back, so
    # archiving the copy here would add one archive each round.
    assert harness.archived_envs() == []
    assert read_canonical_env(harness.paths, harness.agent_id) == _ENV


def test_a_locked_account_keeps_the_mirror_on_this_device_and_owes_the_record_until_it_is_unlocked(
    tmp_path: Path,
) -> None:
    harness = _MirrorHarness(tmp_path, {_STATE: _state_answer(_ENV), _CREDENTIALS: _credentials_answer(_ENV)})
    harness.unlock()
    delete_dek(harness.paths, FAKE_BACKUP_USER_ID)

    harness.mirror.mirror_all()

    assert read_canonical_env(harness.paths, harness.agent_id) == _ENV
    (row,) = harness.record_store.list_records(FAKE_BACKUP_USER_ID)
    assert row.encrypted_secrets is None
    assert row.pending_secrets_actions == (RecordSecretsActionKind.SET_BACKUP_CREDENTIALS,)

    # A later pass finds this device's copy current and cannot read the record, so it reads no credentials.
    harness.mirror.mirror_all()
    assert harness.route_requests() == [_STATE, _CREDENTIALS, _STATE]


def test_an_account_with_no_master_password_keeps_the_mirror_on_this_device_alone(tmp_path: Path) -> None:
    harness = _MirrorHarness(tmp_path, {_STATE: _state_answer(_ENV), _CREDENTIALS: _credentials_answer(_ENV)})
    hold_data_key_for_test(harness.paths, FAKE_BACKUP_USER_ID)

    harness.mirror.mirror_all()
    harness.mirror.mirror_all()

    assert read_canonical_env(harness.paths, harness.agent_id) == _ENV
    assert harness.cli.sync_records_by_email[_EMAIL][str(harness.agent_id)]["encrypted_secrets"] is None
    (row,) = harness.record_store.list_records(FAKE_BACKUP_USER_ID)
    assert row.pending_secrets_actions == ()


def test_a_workspace_under_no_account_keeps_the_mirror_on_this_device_alone(tmp_path: Path) -> None:
    harness = _MirrorHarness(
        tmp_path,
        {
            _STATE: [_state_answer(_ENV), _state_answer(None, setup_state="NONE")],
            _CREDENTIALS: _credentials_answer(_ENV),
        },
        is_under_an_account=False,
    )

    harness.mirror.mirror_all()

    assert read_canonical_env(harness.paths, harness.agent_id) == _ENV
    assert harness.record_store.list_records(FAKE_BACKUP_USER_ID) == []
    assert harness.cli.sync_records_by_email == {}

    # Backups turned off in the workspace are followed on this device all the same.
    harness.mirror.mirror_all()

    assert read_canonical_env(harness.paths, harness.agent_id) is None
    assert harness.archived_envs() == [_ENV]


def test_a_workspace_that_is_too_new_is_not_read_and_nothing_it_holds_here_changes(tmp_path: Path) -> None:
    harness = _MirrorHarness(
        tmp_path,
        {_STATE: _state_answer(None), _CREDENTIALS: _credentials_answer(_ENV)},
        status=too_new_workspace_status_response(),
    )
    harness.unlock()
    write_canonical_env(harness.paths, harness.agent_id, _OTHER_REPOSITORY_ENV)

    harness.mirror.mirror_all()

    assert harness.route_requests() == []
    assert read_canonical_env(harness.paths, harness.agent_id) == _OTHER_REPOSITORY_ENV
    assert harness.states_read == []


@pytest.mark.parametrize(
    "status",
    [
        WORKSPACE_STATUS_NOT_FOUND,
        workspace_status_response(
            [
                operation
                for operation in WorkspaceOperation
                if operation
                not in (
                    WorkspaceOperation.BACKUPS_READ,
                    WorkspaceOperation.BACKUPS_DESTINATION_WRITE,
                    WorkspaceOperation.BACKUPS_CREDENTIALS_READ,
                )
            ]
        ),
    ],
    ids=["before-the-routes", "routes-without-its-own-backup-setup"],
)
def test_a_workspace_on_a_template_from_before_its_own_backup_setup_is_not_read(
    tmp_path: Path, status: httpx2.Response
) -> None:
    harness = _MirrorHarness(
        tmp_path,
        {_STATE: _state_answer(None), _CREDENTIALS: _credentials_answer(_ENV)},
        status=status,
    )
    harness.unlock()
    # Imbue Studio made these credentials itself, and wrote them into the workspace.
    write_canonical_env(harness.paths, harness.agent_id, _OTHER_REPOSITORY_ENV)

    harness.mirror.mirror_all()

    assert harness.route_requests() == []
    assert read_canonical_env(harness.paths, harness.agent_id) == _OTHER_REPOSITORY_ENV
    assert harness.archived_envs() == []


def test_a_workspace_that_does_not_answer_or_is_stopped_changes_nothing(tmp_path: Path) -> None:
    unanswering = _MirrorHarness(tmp_path / "unanswering", {_STATE: httpx2.ConnectError("refused")})
    write_canonical_env(unanswering.paths, unanswering.agent_id, _ENV)
    stopped = _MirrorHarness(
        tmp_path / "stopped", {_STATE: _state_answer(None, setup_state="NONE")}, host_state=HostState.STOPPED
    )
    write_canonical_env(stopped.paths, stopped.agent_id, _ENV)

    unanswering.mirror.mirror_all()
    stopped.mirror.mirror_all()

    assert read_canonical_env(unanswering.paths, unanswering.agent_id) == _ENV
    assert read_canonical_env(stopped.paths, stopped.agent_id) == _ENV
    # A stopped workspace is not even asked.
    assert stopped.requests == []


def test_credentials_that_do_not_match_their_own_digest_are_not_taken(tmp_path: Path) -> None:
    harness = _MirrorHarness(
        tmp_path,
        {_STATE: _state_answer(_ENV), _CREDENTIALS: httpx2.Response(200, json={"env_text": _ENV, "digest": "00"})},
    )

    harness.mirror.mirror_all()

    assert read_canonical_env(harness.paths, harness.agent_id) is None


@pytest.mark.parametrize(
    "credentials_answer",
    [
        httpx2.Response(403, json={"error": "Only the owner reads the credentials.", "code": "OWNER_ONLY"}),
        httpx2.Response(500, text="Internal Server Error"),
        httpx2.ConnectError("refused"),
        # The workspace turned its backups off between the two reads.
        httpx2.Response(200, json={"env_text": "", "digest": ""}),
    ],
    ids=["refused", "failed", "unreached", "turned-off-meanwhile"],
)
def test_a_read_of_changed_credentials_that_is_not_answered_leaves_the_copy_and_the_record_as_they_were(
    tmp_path: Path, credentials_answer: ForwardAnswer
) -> None:
    harness = _MirrorHarness(
        tmp_path,
        {
            _STATE: [_state_answer(_OTHER_REPOSITORY_ENV), _state_answer(_ENV)],
            _CREDENTIALS: [_credentials_answer(_OTHER_REPOSITORY_ENV), credentials_answer],
        },
    )
    harness.unlock()
    harness.mirror.mirror_all()
    assert read_canonical_env(harness.paths, harness.agent_id) == _OTHER_REPOSITORY_ENV
    revision_before = harness.stored_revision()

    harness.mirror.mirror_all()

    assert harness.route_requests() == [_STATE, _CREDENTIALS, _STATE, _CREDENTIALS]
    assert read_canonical_env(harness.paths, harness.agent_id) == _OTHER_REPOSITORY_ENV
    assert harness.archived_envs() == []
    assert harness.stored_revision() == revision_before
    secrets = harness.record_secrets()
    assert secrets is not None and secrets.restic_env == _OTHER_REPOSITORY_ENV


def test_every_backup_state_a_workspace_answers_is_handed_on(tmp_path: Path) -> None:
    harness = _MirrorHarness(tmp_path, {_STATE: _state_answer(None, setup_state="AWAITING_STORAGE")})

    harness.mirror.mirror_all()

    ((agent_id, state),) = harness.states_read
    assert agent_id == harness.agent_id
    assert state.setup.state is WorkspaceBackupSetupState.AWAITING_STORAGE


def test_with_no_master_password_the_credentials_of_an_imbue_cloud_workspace_reach_its_record(tmp_path: Path) -> None:
    """The account's default key seals the part of an Imbue Cloud record, so its mirror is not this device's alone."""
    harness = _MirrorHarness(tmp_path, {_STATE: _state_answer(_ENV), _CREDENTIALS: _credentials_answer(_ENV)})
    (row,) = harness.record_store.list_records(FAKE_BACKUP_USER_ID)
    harness.record_store.upsert_local_record(
        FAKE_BACKUP_USER_ID,
        _EMAIL,
        row.model_copy_update(to_update(row.field_ref().provider_kind, "imbue_cloud_alice-example-com")),
    )
    harness.record_store.reconcile_key_bundle(FAKE_BACKUP_USER_ID, _EMAIL)

    harness.mirror.mirror_all()

    assert read_canonical_env(harness.paths, harness.agent_id) == _ENV
    blob = harness.cli.sync_records_by_email[_EMAIL][str(harness.agent_id)]["encrypted_secrets"]
    assert isinstance(blob, str)
    sealed = json.loads(decrypt_secrets(harness.cli.default_key_of(_EMAIL), b64decode(blob)))
    assert without_sealed_for(sealed) == {"payload_format": 1, "restic_env": _ENV}
