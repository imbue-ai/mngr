"""Unit tests for the backup-service check classification rules."""

import base64
import json
import shlex
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from pathlib import Path

import pytest

from imbue.minds.config.data_types import InstallationPaths
from imbue.minds.desktop_client.backend_resolver import StaticBackendResolver
from imbue.minds.desktop_client.backup_env_store import env_content_sha256
from imbue.minds.desktop_client.backup_env_store import read_canonical_env
from imbue.minds.desktop_client.backup_verification import BACKUP_STALE_AFTER_SECONDS
from imbue.minds.desktop_client.backup_verification import BACKUP_STALE_MINIMUM_UPTIME_SECONDS
from imbue.minds.desktop_client.backup_verification import BackupServiceCheckState
from imbue.minds.desktop_client.backup_verification import BackupServiceProblem
from imbue.minds.desktop_client.backup_verification import MINIMUM_BACKUP_SERVICE_TAG
from imbue.minds.desktop_client.backup_verification import MINIMUM_BACKUP_TAG_ENV_VAR
from imbue.minds.desktop_client.backup_verification import check_backup_service_for_workspace
from imbue.minds.desktop_client.backup_verification import classify_check_payload
from imbue.minds.desktop_client.backup_verification import is_backup_history_stale
from imbue.minds.desktop_client.backup_verification import minimum_backup_tag
from imbue.minds.desktop_client.conftest import make_resolver_with_labelled_cloud_workspace
from imbue.minds.desktop_client.testing import install_stub_mngr_on_path
from imbue.minds.desktop_client.workspace_facts_cache import WorkspaceFactsCache
from imbue.minds.workspace_programs.backup_protocol import CHECK_RESULT_MARKER
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import HostState

_CANONICAL_ENV = "RESTIC_REPOSITORY=s3:r\nRESTIC_PASSWORD=p\n"


def _env_payload(content: str) -> dict[str, object]:
    return {
        "present": True,
        "sha256": env_content_sha256(content),
        "content_b64": base64.b64encode(content.encode("utf-8")).decode("ascii"),
    }


def _healthy_payload() -> dict[str, object]:
    return {
        "schema": 1,
        "target_tag": "minds-v1.2.3",
        "code_state": "matches",
        "code_detail": "",
        "installed_version": "minds-v1.2.3",
        "service_state": "running",
        "service_detail": "host-backup RUNNING",
        "env": _env_payload(_CANONICAL_ENV),
    }


def test_all_green_classifies_ok() -> None:
    check, env_to_adopt = classify_check_payload(
        _healthy_payload(), canonical_env=_CANONICAL_ENV, is_workspace_env_its_own=False
    )
    assert check.state == BackupServiceCheckState.OK
    assert check.problems == ()
    assert check.installed_version == "minds-v1.2.3"
    assert check.minimum_version == "minds-v1.2.3"
    assert env_to_adopt is None


def test_outdated_code_is_flagged() -> None:
    payload = _healthy_payload()
    payload["code_state"] = "outdated"
    check, _ = classify_check_payload(payload, canonical_env=_CANONICAL_ENV, is_workspace_env_its_own=False)
    assert check.state == BackupServiceCheckState.PROBLEMS
    assert BackupServiceProblem.CODE_OUTDATED in check.problems


def test_newer_code_is_not_flagged() -> None:
    payload = _healthy_payload()
    payload["code_state"] = "newer"
    check, _ = classify_check_payload(payload, canonical_env=_CANONICAL_ENV, is_workspace_env_its_own=False)
    assert check.state == BackupServiceCheckState.OK


def test_unverifiable_code_is_flagged_with_detail() -> None:
    payload = _healthy_payload()
    payload["code_state"] = "unverifiable"
    payload["code_detail"] = "git fetch official --tags failed: no network"
    check, _ = classify_check_payload(payload, canonical_env=_CANONICAL_ENV, is_workspace_env_its_own=False)
    assert BackupServiceProblem.UNVERIFIABLE in check.problems
    assert "no network" in check.detail


def test_service_not_running_is_flagged() -> None:
    payload = _healthy_payload()
    payload["service_state"] = "not_running"
    payload["service_detail"] = "host-backup STOPPED"
    check, _ = classify_check_payload(payload, canonical_env=_CANONICAL_ENV, is_workspace_env_its_own=False)
    assert BackupServiceProblem.SERVICE_NOT_RUNNING in check.problems
    assert "STOPPED" in check.detail


def test_unrecognized_code_and_service_states_are_flagged_rather_than_passed() -> None:
    payload = _healthy_payload()
    payload["code_state"] = "superseded"
    payload["service_state"] = "paused"
    check, _ = classify_check_payload(payload, canonical_env=_CANONICAL_ENV, is_workspace_env_its_own=False)
    assert BackupServiceProblem.UNVERIFIABLE in check.problems
    assert BackupServiceProblem.SERVICE_NOT_RUNNING in check.problems


def test_missing_workspace_env_is_flagged_when_canonical_exists() -> None:
    payload = _healthy_payload()
    payload["env"] = {"present": False}
    check, _ = classify_check_payload(payload, canonical_env=_CANONICAL_ENV, is_workspace_env_its_own=False)
    assert BackupServiceProblem.ENV_MISSING in check.problems


def test_drifted_workspace_env_is_flagged_when_canonical_exists() -> None:
    payload = _healthy_payload()
    payload["env"] = _env_payload("RESTIC_REPOSITORY=s3:other\nRESTIC_PASSWORD=x\n")
    check, _ = classify_check_payload(payload, canonical_env=_CANONICAL_ENV, is_workspace_env_its_own=False)
    assert BackupServiceProblem.ENV_MISMATCH in check.problems


def test_a_workspace_that_sets_up_its_own_backups_is_never_told_its_env_differs_from_this_devices_copy() -> None:
    payload = _healthy_payload()
    payload["env"] = _env_payload("RESTIC_REPOSITORY=s3:other\nRESTIC_PASSWORD=x\n")

    check, env_to_adopt = classify_check_payload(payload, canonical_env=_CANONICAL_ENV, is_workspace_env_its_own=True)

    # The workspace's credentials are the right ones, so there is nothing to repair there.
    assert check.state == BackupServiceCheckState.OK
    assert check.problems == ()
    assert env_to_adopt is None


def test_a_workspace_that_sets_up_its_own_backups_and_has_none_is_not_configured_whatever_this_device_holds() -> None:
    payload = _healthy_payload()
    payload["env"] = {"present": False}

    check, _ = classify_check_payload(payload, canonical_env=_CANONICAL_ENV, is_workspace_env_its_own=True)

    assert check.problems == (BackupServiceProblem.NOT_CONFIGURED,)


@pytest.mark.parametrize(
    "workspace_env",
    [{"present": False}, _env_payload("RESTIC_REPOSITORY=s3:other\nRESTIC_PASSWORD=x\n")],
    ids=["missing", "different"],
)
def test_an_env_that_differs_has_no_verdict_for_a_workspace_that_could_not_be_asked_whose_copy_is_right(
    workspace_env: dict[str, object],
) -> None:
    payload = _healthy_payload()
    payload["env"] = workspace_env

    check, env_to_adopt = classify_check_payload(payload, canonical_env=_CANONICAL_ENV, is_workspace_env_its_own=None)

    # Neither ENV_MISSING nor ENV_MISMATCH, which are faults of a workspace on an older template alone, and
    # not OK either: the workspace may be one.
    assert (check.state, check.problems) == (BackupServiceCheckState.UNKNOWN, ())
    assert env_to_adopt is None


def test_an_env_that_matches_is_ok_for_a_workspace_that_could_not_be_asked_whose_copy_is_right() -> None:
    check, _ = classify_check_payload(_healthy_payload(), canonical_env=_CANONICAL_ENV, is_workspace_env_its_own=None)

    assert (check.state, check.problems) == (BackupServiceCheckState.OK, ())


def test_no_canonical_env_and_no_workspace_env_is_not_configured() -> None:
    payload = _healthy_payload()
    payload["env"] = {"present": False}
    check, env_to_adopt = classify_check_payload(payload, canonical_env=None, is_workspace_env_its_own=False)
    assert BackupServiceProblem.NOT_CONFIGURED in check.problems
    assert env_to_adopt is None


def test_complete_external_env_is_adopted_instead_of_not_configured() -> None:
    external_env = "RESTIC_REPOSITORY=s3:external\nRESTIC_PASSWORD=secret\n"
    payload = _healthy_payload()
    payload["env"] = _env_payload(external_env)
    check, env_to_adopt = classify_check_payload(payload, canonical_env=None, is_workspace_env_its_own=False)
    assert BackupServiceProblem.NOT_CONFIGURED not in check.problems
    assert env_to_adopt == external_env


def test_incomplete_external_env_is_not_adopted() -> None:
    payload = _healthy_payload()
    # An env without RESTIC_PASSWORD is incomplete and must not be adopted.
    payload["env"] = _env_payload("RESTIC_REPOSITORY=s3:external\n")
    check, env_to_adopt = classify_check_payload(payload, canonical_env=None, is_workspace_env_its_own=False)
    assert BackupServiceProblem.NOT_CONFIGURED in check.problems
    assert env_to_adopt is None


def test_multiple_problems_accumulate() -> None:
    payload = _healthy_payload()
    payload["code_state"] = "outdated"
    payload["service_state"] = "not_running"
    payload["env"] = {"present": False}
    check, _ = classify_check_payload(payload, canonical_env=_CANONICAL_ENV, is_workspace_env_its_own=False)
    assert set(check.problems) == {
        BackupServiceProblem.CODE_OUTDATED,
        BackupServiceProblem.SERVICE_NOT_RUNNING,
        BackupServiceProblem.ENV_MISSING,
    }


def test_minimum_backup_tag_defaults_to_the_fixed_constant() -> None:
    assert minimum_backup_tag() == MINIMUM_BACKUP_SERVICE_TAG
    assert MINIMUM_BACKUP_SERVICE_TAG.startswith("minds-v")


def test_minimum_backup_tag_honors_the_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(MINIMUM_BACKUP_TAG_ENV_VAR, "minds-v9.9.9")
    assert minimum_backup_tag() == "minds-v9.9.9"


def test_classify_parses_the_reported_workspace_uptime() -> None:
    payload = _healthy_payload()
    payload["uptime_seconds"] = 7200
    check, _ = classify_check_payload(payload, canonical_env=_CANONICAL_ENV, is_workspace_env_its_own=False)
    assert check.uptime_seconds == 7200.0


def test_classify_treats_a_missing_or_malformed_uptime_as_unknown() -> None:
    check_without, _ = classify_check_payload(
        _healthy_payload(), canonical_env=_CANONICAL_ENV, is_workspace_env_its_own=False
    )
    assert check_without.uptime_seconds is None

    payload = _healthy_payload()
    payload["uptime_seconds"] = "not-a-number"
    check_malformed, _ = classify_check_payload(payload, canonical_env=_CANONICAL_ENV, is_workspace_env_its_own=False)
    assert check_malformed.uptime_seconds is None


def test_backup_history_is_stale_only_after_the_age_threshold() -> None:
    now = datetime(2026, 7, 26, 12, 0, 0, tzinfo=timezone.utc)
    fresh = now - timedelta(minutes=30)
    old = now - timedelta(hours=BACKUP_STALE_AFTER_SECONDS / 3600.0 + 1)

    assert (
        is_backup_history_stale(newest_snapshot_time=fresh, uptime_seconds=7200.0, is_backing_up=False, now=now)
        is False
    )
    assert (
        is_backup_history_stale(newest_snapshot_time=old, uptime_seconds=7200.0, is_backing_up=False, now=now) is True
    )


def test_backup_history_is_not_stale_while_the_workspace_just_started() -> None:
    # A workspace stopped for days and started minutes ago has an old newest
    # snapshot, but its startup backup has not had a chance to run yet.
    now = datetime(2026, 7, 26, 12, 0, 0, tzinfo=timezone.utc)
    old = now - timedelta(days=2)

    assert (
        is_backup_history_stale(
            newest_snapshot_time=old,
            uptime_seconds=BACKUP_STALE_MINIMUM_UPTIME_SECONDS - 60.0,
            is_backing_up=False,
            now=now,
        )
        is False
    )
    assert (
        is_backup_history_stale(
            newest_snapshot_time=old,
            uptime_seconds=BACKUP_STALE_MINIMUM_UPTIME_SECONDS + 60.0,
            is_backing_up=False,
            now=now,
        )
        is True
    )


def test_backup_history_is_not_stale_without_uptime_evidence_or_mid_backup() -> None:
    now = datetime(2026, 7, 26, 12, 0, 0, tzinfo=timezone.utc)
    old = now - timedelta(days=2)

    # Unknown uptime never flags (staleness requires positive evidence).
    assert (
        is_backup_history_stale(newest_snapshot_time=old, uptime_seconds=None, is_backing_up=False, now=now) is False
    )
    # A backup running right now is the pipeline working, however old the last one.
    assert (
        is_backup_history_stale(newest_snapshot_time=old, uptime_seconds=7200.0, is_backing_up=True, now=now) is False
    )


def test_backup_history_with_no_snapshots_is_stale_once_up_long_enough() -> None:
    now = datetime(2026, 7, 26, 12, 0, 0, tzinfo=timezone.utc)
    assert (
        is_backup_history_stale(newest_snapshot_time=None, uptime_seconds=7200.0, is_backing_up=False, now=now) is True
    )


def test_with_added_problem_flips_the_state_and_is_idempotent() -> None:
    check, _ = classify_check_payload(_healthy_payload(), canonical_env=_CANONICAL_ENV, is_workspace_env_its_own=False)
    assert check.state == BackupServiceCheckState.OK

    flagged = check.with_added_problem(BackupServiceProblem.BACKUPS_STALE)
    assert flagged.state == BackupServiceCheckState.PROBLEMS
    assert flagged.problems == (BackupServiceProblem.BACKUPS_STALE,)

    reflagged = flagged.with_added_problem(BackupServiceProblem.BACKUPS_STALE)
    assert reflagged.problems == (BackupServiceProblem.BACKUPS_STALE,)


def test_an_offline_workspace_answers_from_the_cached_verification_flag(tmp_path: Path) -> None:
    """A stopped workspace cannot be read, so the install's cached flag decides DISABLED vs OFFLINE."""
    paths = InstallationPaths(data_dir=tmp_path)
    facts_cache = WorkspaceFactsCache(records_dir=tmp_path / "workspace_facts_cache")
    resolver = StaticBackendResolver(url_by_agent_and_service={})
    agent_id = AgentId.generate()

    offline = check_backup_service_for_workspace(
        paths,
        agent_id,
        resolver=resolver,
        facts_cache=facts_cache,
        note_credentials_set=lambda: None,
        is_workspace_env_its_own=False,
    )
    assert offline.state == BackupServiceCheckState.OFFLINE

    facts_cache.set_backup_verification_enabled(agent_id, False)
    disabled = check_backup_service_for_workspace(
        paths,
        agent_id,
        resolver=resolver,
        facts_cache=facts_cache,
        note_credentials_set=lambda: None,
        is_workspace_env_its_own=False,
    )
    assert disabled.state == BackupServiceCheckState.DISABLED


def test_a_check_that_adopts_the_workspaces_env_tells_the_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A workspace whose backups were set up from elsewhere holds an env this device has no copy of. The
    check keeps a copy and tells the record, whose sync reads nothing about backup credentials from the
    env files; a later check finds the copy and has nothing more to tell."""
    paths = InstallationPaths(data_dir=tmp_path / "minds")
    facts_cache = WorkspaceFactsCache(records_dir=tmp_path / "workspace_facts_cache")
    agent_id = AgentId.generate()
    host_id = HostId.generate()
    resolver = make_resolver_with_labelled_cloud_workspace(agent_id, "cloud-ws", host_id=host_id)
    resolver.set_host_state_override(host_id, HostState.RUNNING)
    external_env = "RESTIC_REPOSITORY=s3:external\nRESTIC_PASSWORD=secret\n"
    check_answer = CHECK_RESULT_MARKER + json.dumps({**_healthy_payload(), "env": _env_payload(external_env)})
    install_stub_mngr_on_path(tmp_path / "bin", monkeypatch, f"echo {shlex.quote(check_answer)}")
    env_at_each_note: list[str | None] = []

    for _ in range(2):
        check = check_backup_service_for_workspace(
            paths,
            agent_id,
            resolver=resolver,
            facts_cache=facts_cache,
            note_credentials_set=lambda: env_at_each_note.append(read_canonical_env(paths, agent_id)),
            is_workspace_env_its_own=False,
        )
        assert check.state == BackupServiceCheckState.OK

    assert read_canonical_env(paths, agent_id) == external_env
    assert env_at_each_note == [external_env]
