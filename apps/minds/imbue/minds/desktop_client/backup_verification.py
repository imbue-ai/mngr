"""Verify that a workspace's backup service is at (or above) the minimum required version.

Runs as part of the per-workspace backups route: for an online,
verification-enabled workspace, one ``mngr exec`` runs the stdlib-only check
program (``workspace_programs/backup_check.py``) which compares the installed
backup-service code (``system/services/host_backup``, ``system/libs/host_backup``,
or ``libs/host_backup`` on
pre-declutter workspaces) against the *minimum required* ``minds-v*`` tag
(fetching tags from the ``official`` remote only when the tag is missing
locally), reports the supervisord state of the ``host-backup`` program, and
returns the workspace's ``restic.env`` (sha256 + content).

Imbue Studio then classifies the result into problems. At-or-above the minimum is
fine: content matching the minimum tag, the minimum tag being an ancestor of
the workspace HEAD (which also silently accepts user edits on top), or an
installed ``backup-update:`` identity at or above the minimum all produce no
warning. A workspace with a working, hand-configured ``restic.env`` and no
canonical env on the Imbue Studio side is *adopted*: the env is pulled into the canonical
store during the check so status and management just start working.

A workspace that sets up its own backups holds the credentials that are right,
so a ``restic.env`` there that differs from the canonical copy is no problem of
the workspace's: the canonical copy is the one behind, and
``backup_credentials_mirror`` brings it up to date. The check reports
``ENV_MISSING`` and ``ENV_MISMATCH`` only for a workspace on a template from
before that, whose ``restic.env`` Imbue Studio wrote. A workspace that could not
be asked which of the two it is, and whose ``restic.env`` differs from the
canonical copy, gets no verdict (``UNKNOWN``).

Offline workspaces report ``OFFLINE`` (no badge); workspaces with verification
disabled report ``DISABLED``. The flag lives in each workspace's own
``backup.toml`` (cached per install while the workspace is stopped), and the
check program answers it first -- cheaply, skipping the real work -- so a
disabled workspace costs one small exec rather than a full check. Cross-workspace
parallelism is the frontend's job -- there is deliberately no batch entry
point here.
"""

import base64
import os
from collections.abc import Callable
from datetime import datetime
from enum import auto
from typing import Final
from typing import assert_never

from loguru import logger
from pydantic import Field

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.imbue_common.enums import UpperCaseStrEnum
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.ids import InvalidRandomIdError
from imbue.imbue_common.model_update import to_update
from imbue.imbue_common.pure import pure
from imbue.minds.build_info import resolve_release_id
from imbue.minds.config.data_types import InstallationPaths
from imbue.minds.desktop_client.agent_address import build_agent_address
from imbue.minds.desktop_client.backend_resolver import BackendResolverInterface
from imbue.minds.desktop_client.backup_env_store import env_content_sha256
from imbue.minds.desktop_client.backup_env_store import parse_restic_env
from imbue.minds.desktop_client.backup_env_store import read_canonical_env
from imbue.minds.desktop_client.backup_env_store import write_canonical_env
from imbue.minds.desktop_client.backup_provisioning import run_mngr_exec_on_agent
from imbue.minds.desktop_client.workspace_facts_cache import WorkspaceFactsCache
from imbue.minds.desktop_client.workspace_program_command import build_workspace_program_command
from imbue.minds.desktop_client.workspace_program_command import extract_marker_json
from imbue.minds.workspace_programs import backup_check
from imbue.minds.workspace_programs.backup_protocol import BackupCodeState
from imbue.minds.workspace_programs.backup_protocol import BackupServiceState
from imbue.minds.workspace_programs.backup_protocol import CHECK_RESULT_MARKER
from imbue.minds.workspace_programs.backup_protocol import parse_backup_code_state
from imbue.minds.workspace_programs.backup_protocol import parse_backup_service_state
from imbue.minds.workspace_programs.backup_verification_flag import VERIFICATION_DISABLED_KEY
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import HostState

# One exec runs the whole check; sized to cover a first-encounter `git fetch
# official --tags` on a slow network (the script gives the fetch 300s) on top
# of the (fast, local) git diff, so the script's structured "fetch failed"
# detail always beats the exec timeout. Public so the backups route can size
# its concurrency-group exit budget to outlast the check thread.
CHECK_EXEC_TIMEOUT_SECONDS: Final[float] = 360.0

# The minimum required backup-service version. Workspaces at or above it are
# never flagged; the update action still converges to the tag matching the
# running Imbue Studio release. Bumped manually only when a newer backup service is
# actually required -- this deliberately avoids re-flagging every workspace on
# every release. Overridable via MINDS_MINIMUM_BACKUP_TAG for dev/testing.
MINIMUM_BACKUP_SERVICE_TAG: Final[str] = "minds-v0.3.4"
MINIMUM_BACKUP_TAG_ENV_VAR: Final[str] = "MINDS_MINIMUM_BACKUP_TAG"

_REQUIRED_ADOPTION_KEYS: Final[tuple[str, ...]] = ("RESTIC_REPOSITORY", "RESTIC_PASSWORD")


class BackupServiceProblem(UpperCaseStrEnum):
    """One detected backup-service problem; any of these earns the warning badge."""

    NOT_CONFIGURED = auto()
    CODE_OUTDATED = auto()
    ENV_MISSING = auto()
    ENV_MISMATCH = auto()
    SERVICE_NOT_RUNNING = auto()
    UNVERIFIABLE = auto()
    # Configured, but the newest snapshot is much older than the backup
    # cadence while the workspace has been up long enough to have produced
    # one -- the catch-all for a silently dead backup pipeline.
    BACKUPS_STALE = auto()


class BackupServiceCheckState(UpperCaseStrEnum):
    """Overall verdict for a workspace's backup-service check."""

    # Everything matches; no badge.
    OK = auto()
    # One or more problems detected; the badge is shown.
    PROBLEMS = auto()
    # The workspace is not reachable right now; nothing extra is shown.
    OFFLINE = auto()
    # Verification is disabled for this workspace; no checks run, no badge.
    DISABLED = auto()
    # The check could not produce a verdict (e.g. it crashed); a later
    # per-workspace request simply retries. No badge.
    UNKNOWN = auto()


class BackupServiceCheck(FrozenModel):
    """The classified result of one workspace's backup-service check."""

    state: BackupServiceCheckState = Field(description="Overall verdict")
    problems: tuple[BackupServiceProblem, ...] = Field(
        default=(), description="Detected problems, empty unless state is PROBLEMS"
    )
    installed_version: str | None = Field(
        default=None, description="Installed backup-code version (last backup-update tag, or nearest minds-v* tag)"
    )
    minimum_version: str | None = Field(
        default=None, description="The minimum required minds-v* tag the check compared against"
    )
    detail: str = Field(default="", description="Human-readable extra detail (e.g. why unverifiable)")
    uptime_seconds: float | None = Field(
        default=None, description="How long the workspace has been up (PID 1 elapsed time), when the check ran"
    )

    def with_added_problem(self, problem: BackupServiceProblem) -> "BackupServiceCheck":
        if problem in self.problems:
            return self
        return self.model_copy_update(
            to_update(self.field_ref().state, BackupServiceCheckState.PROBLEMS),
            to_update(self.field_ref().problems, self.problems + (problem,)),
        )


def minimum_backup_tag() -> str:
    """The minimum required backup-service tag (env-overridable for dev/testing)."""
    return os.environ.get(MINIMUM_BACKUP_TAG_ENV_VAR) or MINIMUM_BACKUP_SERVICE_TAG


# CLEANUP: the BACKUPS_STALE verdict, with these thresholds, `is_backup_history_stale`
# and the listing of snapshots on this computer that feeds it, goes once every
# supported workspace answers how its backup runs stand (`runs` in its backup
# state), which says the same from inside the workspace.
# Staleness thresholds for the BACKUPS_STALE verdict. The backup cadence is
# hourly, so a newest snapshot older than three intervals means the pipeline
# is dead rather than merely between ticks; the uptime floor keeps a workspace
# that was stopped for a while (and only just started) from being flagged
# before its startup backup has had a chance to run.
BACKUP_STALE_AFTER_SECONDS: Final[float] = 3 * 3600.0
BACKUP_STALE_MINIMUM_UPTIME_SECONDS: Final[float] = 3600.0


@pure
def is_backup_history_stale(
    newest_snapshot_time: datetime | None,
    # PID 1 elapsed seconds reported by the check exec; None when unknown
    # (an unknown uptime never flags -- staleness requires positive evidence
    # that the workspace has been up long enough to have backed up).
    uptime_seconds: float | None,
    is_backing_up: bool,
    now: datetime,
) -> bool:
    """Whether a configured workspace's snapshot history says its backup pipeline is dead."""
    if uptime_seconds is None or uptime_seconds < BACKUP_STALE_MINIMUM_UPTIME_SECONDS:
        return False
    if is_backing_up:
        return False
    if newest_snapshot_time is None:
        return True
    return (now - newest_snapshot_time).total_seconds() > BACKUP_STALE_AFTER_SECONDS


def update_target_backup_tag() -> str:
    """The minds-v* tag the update action converges to (the running release).

    Display-only on the Imbue Studio side: the update script itself re-resolves the
    version (falling back to the highest available tag for dev builds).
    """
    return f"minds-v{resolve_release_id()}"


def is_workspace_online(resolver: BackendResolverInterface, agent_id: AgentId) -> bool:
    """Whether the workspace's host is currently RUNNING (reachable for exec)."""
    display_info = resolver.get_agent_display_info(agent_id)
    if display_info is None:
        return False
    try:
        host_id = HostId(display_info.host_id)
    except InvalidRandomIdError:
        # A non-canonical host id (e.g. "localhost") has no discovery host
        # state to consult; treat it as not verifiably online.
        return False
    host_state = resolver.get_host_state(host_id)
    return host_state == HostState.RUNNING


def classify_check_payload(
    payload: dict[str, object],
    *,
    canonical_env: str | None,
    # Whether the workspace sets up its own backups, and so holds the credentials that are right; None when
    # the workspace could not be asked which.
    is_workspace_env_its_own: bool | None,
) -> tuple[BackupServiceCheck, str | None]:
    """Classify the check script's payload; returns (check, env_to_adopt).

    ``env_to_adopt`` is the workspace env content when Imbue Studio holds no canonical
    env but the workspace has a complete one (the caller persists it). Pure so
    the classification rules are directly testable.
    """
    problems: list[BackupServiceProblem] = []
    details: list[str] = []

    match parse_backup_code_state(payload.get("code_state")):
        case BackupCodeState.OUTDATED:
            problems.append(BackupServiceProblem.CODE_OUTDATED)
        case BackupCodeState.MATCHES | BackupCodeState.NEWER:
            pass
        case BackupCodeState.UNVERIFIABLE:
            problems.append(BackupServiceProblem.UNVERIFIABLE)
            code_detail = str(payload.get("code_detail", ""))
            if code_detail:
                details.append(code_detail)
        case _ as unreachable:
            assert_never(unreachable)

    match parse_backup_service_state(payload.get("service_state")):
        case BackupServiceState.RUNNING:
            pass
        case BackupServiceState.NOT_RUNNING | BackupServiceState.UNKNOWN:
            problems.append(BackupServiceProblem.SERVICE_NOT_RUNNING)
            service_detail = str(payload.get("service_detail", ""))
            if service_detail:
                details.append(service_detail)
        case _ as unreachable:
            assert_never(unreachable)

    env_payload = payload.get("env")
    env_info: dict[str, object] = (
        {str(key): value for key, value in env_payload.items()} if isinstance(env_payload, dict) else {}
    )
    is_env_present = bool(env_info.get("present"))
    env_sha = str(env_info.get("sha256", ""))
    env_to_adopt: str | None = None

    if canonical_env is None:
        adoptable = _decode_adoptable_env(env_info) if is_env_present else None
        if adoptable is not None:
            env_to_adopt = adoptable
        else:
            problems.append(BackupServiceProblem.NOT_CONFIGURED)
    elif is_workspace_env_its_own is None:
        # Whose copy of the credentials is the right one is not known, so two copies that differ are neither
        # a problem of the workspace's nor none: the check has no verdict.
        if not is_env_present or env_sha != env_content_sha256(canonical_env):
            return BackupServiceCheck(state=BackupServiceCheckState.UNKNOWN), None
    elif is_workspace_env_its_own:
        # This device's copy follows the workspace's, so a workspace with none has its backups turned off.
        if not is_env_present:
            problems.append(BackupServiceProblem.NOT_CONFIGURED)
    elif not is_env_present:
        # CLEANUP: remove this branch and the next, with the two problems, once SECURITY_FLOOR_VERSION reaches
        # the first template release in which a workspace sets up its own backups.
        problems.append(BackupServiceProblem.ENV_MISSING)
    elif env_sha != env_content_sha256(canonical_env):
        problems.append(BackupServiceProblem.ENV_MISMATCH)
    else:
        pass

    raw_uptime = payload.get("uptime_seconds")
    uptime_seconds = float(raw_uptime) if isinstance(raw_uptime, (int, float)) else None

    state = BackupServiceCheckState.PROBLEMS if problems else BackupServiceCheckState.OK
    check = BackupServiceCheck(
        state=state,
        problems=tuple(problems),
        installed_version=str(payload.get("installed_version") or "") or None,
        minimum_version=str(payload.get("target_tag") or "") or None,
        detail="; ".join(details),
        uptime_seconds=uptime_seconds,
    )
    return check, env_to_adopt


def _decode_adoptable_env(env_info: dict[str, object]) -> str | None:
    """Decode the workspace env and return it iff it is complete enough to adopt."""
    content_b64 = env_info.get("content_b64")
    if not isinstance(content_b64, str) or not content_b64:
        return None
    try:
        content = base64.b64decode(content_b64).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None
    parsed = parse_restic_env(content)
    if all(parsed.get(key) for key in _REQUIRED_ADOPTION_KEYS):
        return content
    return None


def check_backup_service_for_workspace(
    paths: InstallationPaths,
    agent_id: AgentId,
    *,
    resolver: BackendResolverInterface,
    facts_cache: WorkspaceFactsCache,
    # Tells the workspace's record that the workspace uses the credentials this
    # check adopted. The record's sync never reads that from the env files.
    note_credentials_set: Callable[[], None],
    # Whether the workspace sets up its own backups (see the module docstring); None when it could not be asked.
    is_workspace_env_its_own: bool | None,
    parent_cg: ConcurrencyGroup | None = None,
) -> BackupServiceCheck:
    """Run the full backup-service check for one workspace (exec + classify + adopt).

    The verification flag lives in the workspace's own ``backup.toml`` (spec section 7.4): an
    offline workspace is answered from the install's cached copy, and an online one from the
    check exec itself, whose program reads the flag first and answers it alone when
    verification is off -- so a flag flipped on another computer is seen here on the next check.
    A still-queued local toggle (the cache's dirty flag) wins until its write-through lands.
    """
    cached_record = facts_cache.read(agent_id)
    is_cached_disabled = cached_record.is_backup_verification_disabled
    if not is_workspace_online(resolver, agent_id):
        if is_cached_disabled:
            return BackupServiceCheck(state=BackupServiceCheckState.DISABLED)
        return BackupServiceCheck(state=BackupServiceCheckState.OFFLINE)
    if is_cached_disabled and cached_record.is_backup_verification_dirty:
        # The user just turned it off here; nothing to verify while the write-through is queued.
        return BackupServiceCheck(state=BackupServiceCheckState.DISABLED)

    command_str = build_workspace_program_command(backup_check, ("--minimum-tag", minimum_backup_tag()))
    result = run_mngr_exec_on_agent(
        build_agent_address(agent_id, resolver),
        command_str,
        parent_cg=parent_cg,
        timeout_seconds=CHECK_EXEC_TIMEOUT_SECONDS,
    )
    if result.returncode != 0 or result.is_timed_out:
        detail = (result.stderr or result.stdout).strip()[-500:]
        logger.debug("Backup check exec failed for {}: {}", agent_id, detail)
        if is_cached_disabled:
            # The workspace said verification is off at the last read; a check that cannot
            # run now must not put a warning badge on it (same fallback as the offline path).
            return BackupServiceCheck(state=BackupServiceCheckState.DISABLED)
        return BackupServiceCheck(
            state=BackupServiceCheckState.PROBLEMS,
            problems=(BackupServiceProblem.UNVERIFIABLE,),
            minimum_version=minimum_backup_tag(),
            detail=f"check could not run: {detail}",
        )
    payload = extract_marker_json(result.stdout, CHECK_RESULT_MARKER)
    if payload is None:
        if is_cached_disabled:
            return BackupServiceCheck(state=BackupServiceCheckState.DISABLED)
        return BackupServiceCheck(
            state=BackupServiceCheckState.PROBLEMS,
            problems=(BackupServiceProblem.UNVERIFIABLE,),
            minimum_version=minimum_backup_tag(),
            detail="check produced no parseable result",
        )
    # The workspace's own flag is the authority once read; a queued local toggle stays dirty
    # until its own write-through lands.
    is_workspace_disabled = payload.get(VERIFICATION_DISABLED_KEY) is True
    facts_cache.adopt_backup_verification(agent_id, is_disabled=is_workspace_disabled, is_queued_write_applied=False)
    if is_workspace_disabled:
        return BackupServiceCheck(state=BackupServiceCheckState.DISABLED)

    canonical_env = read_canonical_env(paths, agent_id)
    check, env_to_adopt = classify_check_payload(
        payload, canonical_env=canonical_env, is_workspace_env_its_own=is_workspace_env_its_own
    )
    if env_to_adopt is not None:
        # Adopt an externally-configured env into the canonical store so
        # status and management start working (also covers a second Imbue Studio
        # install managing the same workspace).
        logger.info("Adopting externally-configured restic.env for machine {}", agent_id)
        write_canonical_env(paths, agent_id, env_to_adopt)
        note_credentials_set()
    return check
