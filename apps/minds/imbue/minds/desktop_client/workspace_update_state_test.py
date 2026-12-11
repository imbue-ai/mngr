"""Detection: version comparison, the tri-state, and how the composed state is assembled."""

import threading
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from pathlib import Path
from typing import Final

import httpx2
import pytest
from pydantic import ConfigDict
from pydantic import Field
from pydantic import PrivateAttr

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.imbue_common.mutable_model import MutableModel
from imbue.minds.desktop_client.backend_resolver import StaticBackendResolver
from imbue.minds.desktop_client.kernel_security import KernelProbe
from imbue.minds.desktop_client.kernel_security import KernelProbeTransport
from imbue.minds.desktop_client.testing import FIXED_KERNEL_PROBE
from imbue.minds.desktop_client.testing import ForwardHandler
from imbue.minds.desktop_client.testing import VULNERABLE_KERNEL_PROBE
from imbue.minds.desktop_client.testing import exec_json_envelope
from imbue.minds.desktop_client.testing import landed_verdict
from imbue.minds.desktop_client.testing import make_fake_workspace_routes_client
from imbue.minds.desktop_client.testing import make_update_state_store
from imbue.minds.desktop_client.testing import routing_workspace_forward
from imbue.minds.desktop_client.testing import too_new_workspace_forward
from imbue.minds.desktop_client.testing import too_new_workspace_status_response
from imbue.minds.desktop_client.testing import workspace_route_requests
from imbue.minds.desktop_client.testing import workspace_status_response
from imbue.minds.desktop_client.testing import workspace_update_state_body
from imbue.minds.desktop_client.ui_models import UiUpdateRowState
from imbue.minds.desktop_client.ui_models import UiWorkspaceUpdate
from imbue.minds.desktop_client.update_channel import ReleaseChannel
from imbue.minds.desktop_client.update_status import FAILURE_UPDATE_VERDICTS
from imbue.minds.desktop_client.update_status import KernelFixActivity
from imbue.minds.desktop_client.update_status import KernelSecurityStatus
from imbue.minds.desktop_client.update_status import UpdateActivity
from imbue.minds.desktop_client.update_status import UpdateAvailability
from imbue.minds.desktop_client.update_status import UpdateDetectionFacts
from imbue.minds.desktop_client.update_status import UpdateDispatchFailure
from imbue.minds.desktop_client.update_status import UpdateLastDispatch
from imbue.minds.desktop_client.update_status import UpdateRunFacts
from imbue.minds.desktop_client.update_status import UpdateRunStatus
from imbue.minds.desktop_client.update_status import UpdateScheduleFacts
from imbue.minds.desktop_client.update_status import UpdateScheduleRecord
from imbue.minds.desktop_client.update_status import UpdateSkipReason
from imbue.minds.desktop_client.update_status import UpdateStartedBy
from imbue.minds.desktop_client.update_status import UpdateUnknownReason
from imbue.minds.desktop_client.update_status import UpdateVerdict
from imbue.minds.desktop_client.update_workspace_command import UpdateWorkspaceFacts
from imbue.minds.desktop_client.workspace_facts_cache import WorkspaceFactsCache
from imbue.minds.desktop_client.workspace_facts_cache import WorkspaceFactsRecord
from imbue.minds.desktop_client.workspace_routes import SUPPORTED_WORKSPACE_COMPATIBILITY
from imbue.minds.desktop_client.workspace_routes import WORKSPACE_STATUS_PATH
from imbue.minds.desktop_client.workspace_routes import WorkspaceRoutesClient
from imbue.minds.desktop_client.workspace_routes import WorkspaceUpdateAction
from imbue.minds.desktop_client.workspace_update_state import AutoUpdatePolicy
from imbue.minds.desktop_client.workspace_update_state import ORIGINAL_MINDS_VERSION_LABEL
from imbue.minds.desktop_client.workspace_update_state import UpdateDetection
from imbue.minds.desktop_client.workspace_update_state import UpdateRowSlices
from imbue.minds.desktop_client.workspace_update_state import WorkspaceUpdateDetector
from imbue.minds.desktop_client.workspace_update_state import WorkspaceUpdateStateStore
from imbue.minds.desktop_client.workspace_update_state import build_update_row_state
from imbue.minds.desktop_client.workspace_update_state import derive_update_detection
from imbue.minds.desktop_client.workspace_update_state import is_below_in_place_update_floor
from imbue.minds.desktop_client.workspace_update_state import next_update_window
from imbue.minds.desktop_client.workspace_update_state import should_auto_arm
from imbue.minds.desktop_client.workspace_update_state import topology_signature
from imbue.minds.utils.mngr_caller import MngrCallResult
from imbue.minds.utils.mngr_caller import MngrCaller
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import HostState
from imbue.mngr.utils.polling import wait_for


@pytest.mark.witnesses("workspace-updates.behind-the-app", partial="the detection verdict only")
def test_a_workspace_below_the_ceiling_is_out_of_date() -> None:
    assert (
        derive_update_detection("minds-v0.3.12", "minds-v0.4.1", channel=ReleaseChannel.STABLE).availability
        is UpdateAvailability.OUT_OF_DATE
    )


@pytest.mark.witnesses("workspace-updates.at-the-app", partial="the detection verdict only")
def test_a_workspace_at_the_ceiling_is_up_to_date() -> None:
    assert (
        derive_update_detection("minds-v0.4.1", "minds-v0.4.1", channel=ReleaseChannel.STABLE).availability
        is UpdateAvailability.UP_TO_DATE
    )


@pytest.mark.witnesses("workspace-updates.ahead-of-the-app", partial="the detection verdict only")
def test_a_workspace_above_the_ceiling_reports_the_app_as_behind() -> None:
    """Reverse divergence is its own answer: there is nothing to run in the workspace."""
    assert (
        derive_update_detection("minds-v0.5.0", "minds-v0.4.1", channel=ReleaseChannel.STABLE).availability
        is UpdateAvailability.APP_BEHIND
    )


@pytest.mark.witnesses("workspace-updates.minor-release-granularity")
@pytest.mark.parametrize(
    ("workspace_ref", "ceiling_ref", "expected"),
    [
        ("minds-v0.9.3", "minds-v0.10.0", UpdateAvailability.OUT_OF_DATE),
        ("minds-v0.7.9", "minds-v0.8.4", UpdateAvailability.OUT_OF_DATE),
        ("minds-v0.9.5", "minds-v1.0.0", UpdateAvailability.OUT_OF_DATE),
        ("minds-v0.8.3", "minds-v0.9.0-rc.1", UpdateAvailability.OUT_OF_DATE),
        ("minds-v0.8.3", "minds-v0.8.4", UpdateAvailability.PATCH_AVAILABLE),
        ("minds-v0.8.0", "minds-v0.8.4", UpdateAvailability.PATCH_AVAILABLE),
        ("minds-v0.10.0-rc.1", "minds-v0.10.0", UpdateAvailability.PATCH_AVAILABLE),
        ("minds-v0.8.4", "minds-v0.8.3", UpdateAvailability.APP_BEHIND),
    ],
)
def test_only_a_newer_minor_release_makes_a_workspace_out_of_date(
    workspace_ref: str, ceiling_ref: str, expected: UpdateAvailability
) -> None:
    detection = derive_update_detection(workspace_ref, ceiling_ref, channel=ReleaseChannel.STABLE)
    assert detection.availability is expected
    assert detection.unknown_reason is None


@pytest.mark.witnesses("workspace-updates.alpha-takes-every-release")
@pytest.mark.parametrize(
    ("workspace_ref", "ceiling_ref", "alpha_reading", "other_reading"),
    [
        ("minds-v0.8.3", "minds-v0.8.4", UpdateAvailability.OUT_OF_DATE, UpdateAvailability.PATCH_AVAILABLE),
        ("minds-v0.10.0-rc.1", "minds-v0.10.0", UpdateAvailability.OUT_OF_DATE, UpdateAvailability.PATCH_AVAILABLE),
        ("minds-v0.9.3", "minds-v0.10.0", UpdateAvailability.OUT_OF_DATE, UpdateAvailability.OUT_OF_DATE),
        # The security floor and the readings with no gap below the ceiling do not depend on the channel.
        ("minds-v0.9.0-rc.1", "minds-v0.9.0", UpdateAvailability.SECURITY_UPDATE, UpdateAvailability.SECURITY_UPDATE),
        ("minds-v0.10.0", "minds-v0.10.0", UpdateAvailability.UP_TO_DATE, UpdateAvailability.UP_TO_DATE),
        ("minds-v0.10.1", "minds-v0.10.0", UpdateAvailability.APP_BEHIND, UpdateAvailability.APP_BEHIND),
    ],
)
def test_on_the_alpha_channel_any_release_behind_makes_a_workspace_out_of_date(
    workspace_ref: str, ceiling_ref: str, alpha_reading: UpdateAvailability, other_reading: UpdateAvailability
) -> None:
    assert derive_update_detection(workspace_ref, ceiling_ref, channel=ReleaseChannel.ALPHA).availability is (
        alpha_reading
    )
    for channel in (ReleaseChannel.STABLE, ReleaseChannel.BETA):
        assert derive_update_detection(workspace_ref, ceiling_ref, channel=channel).availability is other_reading


@pytest.mark.witnesses("workspace-updates.below-the-security-floor")
@pytest.mark.parametrize(
    ("workspace_ref", "ceiling_ref", "expected"),
    [
        # Below the floor within the ceiling's minor release: a security update, not a patch.
        ("minds-v0.9.0-rc.1", "minds-v0.9.0", UpdateAvailability.SECURITY_UPDATE),
        ("minds-v0.9.0-rc.3", "minds-v0.9.2", UpdateAvailability.SECURITY_UPDATE),
        # Below the floor across minor releases.
        ("minds-v0.8.7", "minds-v0.9.0", UpdateAvailability.SECURITY_UPDATE),
        ("minds-v0.8.3", "minds-v0.10.1", UpdateAvailability.SECURITY_UPDATE),
        # At the floor: the minor-release rule decides.
        ("minds-v0.9.0", "minds-v0.9.2", UpdateAvailability.PATCH_AVAILABLE),
        ("minds-v0.9.0", "minds-v0.10.0", UpdateAvailability.OUT_OF_DATE),
        ("minds-v0.9.0", "minds-v0.9.0", UpdateAvailability.UP_TO_DATE),
        # A ceiling below the floor cannot deliver the fix, so the minor-release rule decides.
        ("minds-v0.8.3", "minds-v0.8.7", UpdateAvailability.PATCH_AVAILABLE),
        ("minds-v0.7.9", "minds-v0.8.7", UpdateAvailability.OUT_OF_DATE),
        ("minds-v0.8.7", "minds-v0.9.0-rc.2", UpdateAvailability.OUT_OF_DATE),
    ],
)
def test_a_workspace_below_the_security_floor_has_a_security_update_when_the_ceiling_can_deliver_it(
    workspace_ref: str, ceiling_ref: str, expected: UpdateAvailability
) -> None:
    detection = derive_update_detection(workspace_ref, ceiling_ref, channel=ReleaseChannel.STABLE)
    assert detection.availability is expected
    assert detection.unknown_reason is None


@pytest.mark.witnesses("workspace-updates.security-floor-needs-a-released-app", partial="the detection verdict only")
def test_a_dev_build_offers_no_security_update() -> None:
    detection = derive_update_detection("minds-v0.8.7", "gabriel/some-branch", channel=ReleaseChannel.STABLE)
    assert detection.availability is UpdateAvailability.UNKNOWN
    assert detection.unknown_reason is UpdateUnknownReason.NO_APP_VERSION


@pytest.mark.witnesses("workspace-updates.too-old-over-security-update", partial="the detection verdict only")
def test_a_workspace_below_the_in_place_cutoff_needs_recreation_rather_than_a_security_update() -> None:
    """Recreation is checked first: an in-place security update cannot be applied to such a workspace either."""
    assert (
        derive_update_detection("minds-v0.3.9", "minds-v0.9.0", channel=ReleaseChannel.STABLE).availability
        is UpdateAvailability.NEEDS_RECREATION
    )


def test_a_security_update_is_offered_and_dispatchable() -> None:
    security = _state_with(UpdateAvailability.SECURITY_UPDATE)
    assert security.is_update_offered is True
    assert security.is_update_dispatchable is True


@pytest.mark.witnesses("workspace-updates.development-build", partial="the detection verdict only")
def test_a_dev_build_imposes_no_ceiling() -> None:
    """A branch ceiling cannot name a version, so it must not badge anything."""
    assert (
        derive_update_detection("minds-v0.3.10", "main", channel=ReleaseChannel.STABLE).availability
        is UpdateAvailability.UNKNOWN
    )


def _state_with(availability: UpdateAvailability) -> UiWorkspaceUpdate:
    return UiWorkspaceUpdate(
        availability=availability,
        current_version="",
        supported_version="",
        activity=UpdateActivity.IDLE,
    )


@pytest.mark.witnesses("workspace-updates.too-old-to-update-in-place", partial="the detection verdict only")
def test_a_workspace_below_the_in_place_cutoff_needs_recreation_whatever_the_app_is_pinned_to() -> None:
    """The cutoff is a fact about the workspace, so a dev build's missing ceiling does not hide it."""
    assert (
        derive_update_detection("minds-v0.3.9", "minds-v0.4.1", channel=ReleaseChannel.STABLE).availability
        is UpdateAvailability.NEEDS_RECREATION
    )
    assert (
        derive_update_detection("minds-v0.3.9", "main", channel=ReleaseChannel.STABLE).availability
        is UpdateAvailability.NEEDS_RECREATION
    )
    assert (
        derive_update_detection("minds-v0.2.0", None, channel=ReleaseChannel.STABLE).availability
        is UpdateAvailability.NEEDS_RECREATION
    )


@pytest.mark.parametrize("workspace_ref", [None, "", "main", "gabriel/some-branch", "my-own-template"])
def test_a_version_nobody_could_read_is_never_below_the_in_place_floor(workspace_ref: str | None) -> None:
    """The floor refuses mutations, so an unreadable version must not trip it.

    The backup-service update refuses a machine below the floor outright; if an
    unparseable ref counted as below it, every machine on a branch template --
    and every machine the detector has not resolved yet -- would lose that
    update.
    """
    assert is_below_in_place_update_floor(workspace_ref) is False


def test_a_workspace_that_needs_recreation_is_neither_offered_nor_dispatchable() -> None:
    """Sending the update agent in would only have it discover what the app already read."""
    too_old = _state_with(UpdateAvailability.NEEDS_RECREATION)
    assert too_old.is_update_offered is False
    assert too_old.is_update_dispatchable is False


@pytest.mark.witnesses("workspace-updates.no-workspace-version", partial="the detection verdict only")
def test_a_workspace_with_no_readable_version_is_unknown() -> None:
    """A custom-template or tagless workspace is never reported as out of date."""
    assert (
        derive_update_detection(None, "minds-v0.4.1", channel=ReleaseChannel.STABLE).availability
        is UpdateAvailability.UNKNOWN
    )
    assert (
        derive_update_detection("my-own-template", "minds-v0.4.1", channel=ReleaseChannel.STABLE).availability
        is UpdateAvailability.UNKNOWN
    )


def test_unknown_is_never_claimed_as_behind_but_is_still_worth_asking() -> None:
    """Saying a machine is behind needs a reading; sending in the agent that can produce one does not."""
    unknown = _state_with(UpdateAvailability.UNKNOWN)
    assert unknown.is_update_offered is False
    assert unknown.is_update_dispatchable is True

    for availability in (UpdateAvailability.UP_TO_DATE, UpdateAvailability.APP_BEHIND):
        settled = _state_with(availability)
        assert settled.is_update_offered is False
        assert settled.is_update_dispatchable is False


def test_a_patch_is_never_offered_but_may_be_run_by_hand() -> None:
    patch_available = _state_with(UpdateAvailability.PATCH_AVAILABLE)
    assert patch_available.is_update_offered is False
    assert patch_available.is_update_dispatchable is True


@pytest.mark.witnesses("workspace-updates.unknown-names-the-missing-side")
def test_unknown_names_which_side_had_no_version() -> None:
    """A dev build reads unknown over machines whose version it read perfectly well."""
    dev_build = derive_update_detection("minds-v0.3.12", "gabriel/some-branch", channel=ReleaseChannel.STABLE)
    assert dev_build.unknown_reason is UpdateUnknownReason.NO_APP_VERSION

    custom_template = derive_update_detection("my-own-template", "minds-v0.4.1", channel=ReleaseChannel.STABLE)
    assert custom_template.unknown_reason is UpdateUnknownReason.NO_MACHINE_VERSION

    # Neither side readable: the missing ceiling wins, since it explains every row.
    assert (
        derive_update_detection(None, "main", channel=ReleaseChannel.STABLE).unknown_reason
        is UpdateUnknownReason.NO_APP_VERSION
    )


def _out_of_date_store(tmp_path: Path) -> tuple[WorkspaceUpdateStateStore, AgentId]:
    store = make_update_state_store(tmp_path)
    agent_id = AgentId.generate()
    store.record_detection(
        agent_id,
        detection=UpdateDetection(availability=UpdateAvailability.OUT_OF_DATE),
        current_version="minds-v0.3.12",
        supported_version="minds-v0.4.1",
        is_readable=True,
    )
    return store, agent_id


def test_a_run_starting_does_not_disturb_the_detected_versions(tmp_path: Path) -> None:
    """The three writers own separate slices; a run must not blank the version display."""
    store, agent_id = _out_of_date_store(tmp_path)
    store.set_activity(agent_id, UpdateActivity.RUNNING)

    state = store.get(agent_id)
    assert state.current_version == "minds-v0.3.12"
    assert state.supported_version == "minds-v0.4.1"
    assert state.activity is UpdateActivity.RUNNING


def test_a_detection_sweep_landing_mid_run_does_not_reset_the_activity(tmp_path: Path) -> None:
    store, agent_id = _out_of_date_store(tmp_path)
    store.set_activity(agent_id, UpdateActivity.APPLYING)

    store.record_detection(
        agent_id,
        detection=UpdateDetection(availability=UpdateAvailability.OUT_OF_DATE),
        current_version="minds-v0.3.12",
        supported_version="minds-v0.4.1",
        is_readable=True,
    )

    assert store.get(agent_id).activity is UpdateActivity.APPLYING


def test_a_new_run_clears_the_previous_run_s_verdict(tmp_path: Path) -> None:
    """The badge must not keep saying "failed" over a run that is going again."""
    store, agent_id = _out_of_date_store(tmp_path)
    store.set_activity(agent_id, UpdateActivity.RUNNING)
    store.adopt_run_record(
        agent_id, landed_verdict(UpdateVerdict.STUCK, detail="it wedged", resulting_ref="minds-v0.3.12")
    )
    assert store.get(agent_id).verdict is UpdateVerdict.STUCK

    store.set_activity(agent_id, UpdateActivity.STARTING)

    assert store.get(agent_id).verdict is None


@pytest.mark.witnesses("workspace-updates.updated-note", partial="earning the note only")
def test_a_run_that_landed_earns_the_updated_note(tmp_path: Path) -> None:
    store, agent_id = _out_of_date_store(tmp_path)
    store.set_activity(agent_id, UpdateActivity.RUNNING)
    store.adopt_run_record(agent_id, landed_verdict(UpdateVerdict.UPDATED, resulting_ref="minds-v0.4.1"))

    assert store.get(agent_id).success_note_version == "minds-v0.4.1"


def test_dismissing_the_note_keeps_the_rest_of_the_run_s_story(tmp_path: Path) -> None:
    store, agent_id = _out_of_date_store(tmp_path)
    store.set_activity(agent_id, UpdateActivity.RUNNING)
    store.adopt_run_record(
        agent_id,
        landed_verdict(
            UpdateVerdict.UPDATED_WITH_REBUILD_ITEMS,
            detail="Your dashboard needs a look.",
            resulting_ref="minds-v0.4.1",
        ),
    )

    store.dismiss_success_note(agent_id)

    state = store.get(agent_id)
    assert state.success_note_version == ""
    assert state.verdict is UpdateVerdict.UPDATED_WITH_REBUILD_ITEMS
    assert state.verdict_detail == "Your dashboard needs a look."


def test_a_failed_run_earns_no_note(tmp_path: Path) -> None:
    """There is nothing to congratulate; the verdict is what the row has to say."""
    store, agent_id = _out_of_date_store(tmp_path)
    store.set_activity(agent_id, UpdateActivity.RUNNING)
    store.adopt_run_record(agent_id, landed_verdict(UpdateVerdict.STUCK, resulting_ref="minds-v0.3.12"))

    state = store.get(agent_id)
    assert state.success_note_version == ""
    assert state.verdict is UpdateVerdict.STUCK


def test_forgetting_a_destroyed_workspace_drops_every_slice(tmp_path: Path) -> None:
    store, agent_id = _out_of_date_store(tmp_path)
    store.set_activity(agent_id, UpdateActivity.RUNNING)

    store.forget(agent_id)

    assert str(agent_id) not in store.snapshot()


def test_dismissing_a_run_outcome_clears_a_stall_as_well_as_a_verdict(tmp_path: Path) -> None:
    """Both draw the row's "Update didn't finish" badge, so both have to be dismissible."""
    store, agent_id = _out_of_date_store(tmp_path)
    store.set_activity(agent_id, UpdateActivity.RUNNING)
    store.set_activity(agent_id, UpdateActivity.STALLED)

    store.dismiss_run_outcome(agent_id)

    state = store.get(agent_id)
    assert state.activity is UpdateActivity.IDLE
    assert state.verdict is None


def test_dismissing_a_run_outcome_leaves_a_live_run_alone(tmp_path: Path) -> None:
    """The dismissal is about a run that has ended; an in-flight one has not."""
    store, agent_id = _out_of_date_store(tmp_path)
    store.set_activity(agent_id, UpdateActivity.RUNNING)

    store.dismiss_run_outcome(agent_id)

    assert store.get(agent_id).activity is UpdateActivity.RUNNING


def test_a_conditional_activity_write_is_taken_only_while_the_row_has_not_moved(tmp_path: Path) -> None:
    """A row that moved on since the reading a write was decided from keeps the later reading."""
    store, agent_id = _out_of_date_store(tmp_path)
    store.set_activity(agent_id, UpdateActivity.RUNNING)

    is_moved = store.set_activity(agent_id, UpdateActivity.WAITING, only_from=frozenset({UpdateActivity.RUNNING}))
    assert is_moved is True
    assert store.get(agent_id).activity is UpdateActivity.WAITING

    store.adopt_run_record(agent_id, landed_verdict(UpdateVerdict.UPDATED, resulting_ref="minds-v0.4.1"))
    is_moved = store.set_activity(
        agent_id, UpdateActivity.STALLED, only_from=frozenset({UpdateActivity.RUNNING, UpdateActivity.WAITING})
    )

    assert is_moved is False
    state = store.get(agent_id)
    assert state.activity is UpdateActivity.IDLE
    assert state.verdict is UpdateVerdict.UPDATED


def test_a_run_in_flight_is_what_locks_the_row(tmp_path: Path, root_concurrency_group: ConcurrencyGroup) -> None:
    store, agent_id = _out_of_date_store(tmp_path)
    for activity in (UpdateActivity.STARTING, UpdateActivity.RUNNING, UpdateActivity.WAITING, UpdateActivity.APPLYING):
        store.set_activity(agent_id, activity)
        assert store.get(agent_id).is_run_in_flight is True
    for activity in (UpdateActivity.IDLE, UpdateActivity.STALLED):
        store.set_activity(agent_id, activity)
        assert store.get(agent_id).is_run_in_flight is False


class _WorkspacesResolver(StaticBackendResolver):
    """A fixed set of active workspaces, their host states, and their create-time labels."""

    host_state_by_agent: Mapping[AgentId, HostState | None] = Field(default_factory=dict)
    label_by_agent: Mapping[str, str] = Field(default_factory=dict)

    def list_active_workspace_host_states(self) -> Mapping[AgentId, HostState | None]:
        return self.host_state_by_agent

    def get_agent_label(self, agent_id: AgentId, label_key: str) -> str | None:
        if label_key != ORIGINAL_MINDS_VERSION_LABEL:
            return None
        return self.label_by_agent.get(str(agent_id))


class _VersionReadingMngrCaller(MngrCaller):
    """Answers the one-exec version read per agent (marker line, then tag), recording who was asked.

    ``barrier`` (when set) is waited on inside every call, so a test can assert the reads overlap.
    An agent in ``failing_agent_ids`` gets the failed exec a stale address produces.
    """

    version_by_agent: Mapping[str, str] = Field(default_factory=dict)
    marker_subject_by_agent: Mapping[str, str] = Field(default_factory=dict)
    failing_agent_ids: frozenset[str] = Field(default=frozenset())
    barrier: threading.Barrier | None = Field(default=None)
    _read_agent_ids: list[str] = PrivateAttr(default_factory=list)
    _read_lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)

    model_config = ConfigDict(arbitrary_types_allowed=True, extra="forbid")

    def call(
        self,
        argv: Sequence[str],
        timeout: float | None = None,
        env_overrides: Mapping[str, str] | None = None,
        cwd: Path | None = None,
    ) -> MngrCallResult:
        agent_id_str = argv[2]
        with self._read_lock:
            self._read_agent_ids.append(agent_id_str)
        if self.barrier is not None:
            self.barrier.wait(timeout=10.0)
        if agent_id_str in self.failing_agent_ids:
            return MngrCallResult(returncode=1, stderr="Agent lookup failed; discovery returned: no hosts")
        # Neither line is a failure of the command: ``git log`` prints nothing for
        # no marker, and the read discards ``describe``'s exit code.
        lines = [self.marker_subject_by_agent.get(agent_id_str), self.version_by_agent.get(agent_id_str)]
        stdout = "".join(f"{line}\n" for line in lines if line is not None)
        return MngrCallResult(returncode=0, stdout=exec_json_envelope(stdout))

    @property
    def read_agent_ids(self) -> list[str]:
        with self._read_lock:
            return list(self._read_agent_ids)


# A reachable workspace's read with nothing armed, no run record and no dispatch.
_NO_FACTS = UpdateWorkspaceFacts(schedule=None, run_status=None, last_dispatch=None, is_signed_in=None)


def _detector(
    tmp_path: Path,
    resolver: _WorkspacesResolver,
    caller: MngrCaller,
    concurrency_group: ConcurrencyGroup,
    *,
    store: WorkspaceUpdateStateStore | None = None,
    interval_seconds: float = 300.0,
    unanswered_retry_seconds: float = 15.0,
    read_update_facts: Callable[[AgentId, bool], UpdateWorkspaceFacts | None] | None = None,
    auto_update_policy: AutoUpdatePolicy | None = None,
    armed: list[AgentId] | None = None,
    kernel_transport: KernelProbeTransport | None = None,
    read_kernel_probe: Callable[[AgentId, KernelProbeTransport], KernelProbe | None] | None = None,
    read_release_channel: Callable[[], ReleaseChannel] = lambda: ReleaseChannel.STABLE,
    workspace_routes: WorkspaceRoutesClient | None = None,
    # The workspaces whose machine the forward recorded as keeping its gateway.
    machine_recreation_required_agent_ids: frozenset[AgentId] = frozenset(),
    # The workspaces whose machine no provisioning pass has finished on yet.
    machine_unread_agent_ids: frozenset[AgentId] = frozenset(),
    # In place of the two sets above, for a record that changes while a sweep reads it.
    is_machine_recreation_required_for: Callable[[AgentId], bool] | None = None,
    is_machine_read_for: Callable[[AgentId], bool] | None = None,
) -> WorkspaceUpdateDetector:
    armed_ids = armed if armed is not None else []
    return WorkspaceUpdateDetector(
        store=store if store is not None else make_update_state_store(tmp_path),
        backend_resolver=resolver,
        mngr_caller=caller,
        workspace_routes=workspace_routes,
        concurrency_group=concurrency_group,
        read_supported_version=lambda: "minds-v0.4.1",
        read_release_channel=read_release_channel,
        interval_seconds=interval_seconds,
        unanswered_retry_seconds=unanswered_retry_seconds,
        read_update_facts=(
            read_update_facts if read_update_facts is not None else lambda _agent_id, _is_sign_in_checked: _NO_FACTS
        ),
        read_auto_update_policy=lambda _agent_id: (
            auto_update_policy
            if auto_update_policy is not None
            else AutoUpdatePolicy(is_enabled=False, skipped_target_ref="")
        ),
        arm_for_auto_update=armed_ids.append,
        kernel_transport_for=lambda _agent_id: kernel_transport,
        read_kernel_probe=(read_kernel_probe if read_kernel_probe is not None else lambda _agent_id, _transport: None),
        is_machine_recreation_required_for=(
            is_machine_recreation_required_for
            if is_machine_recreation_required_for is not None
            else lambda agent_id: agent_id in machine_recreation_required_agent_ids
        ),
        is_machine_read_for=(
            is_machine_read_for
            if is_machine_read_for is not None
            else lambda agent_id: agent_id not in machine_unread_agent_ids
        ),
    )


@pytest.mark.witnesses("workspace-updates.unread-workspace-is-unknown")
@pytest.mark.parametrize(
    ("host_state", "is_exec_failing", "is_exec_expected"),
    [
        # --no-start: a stopped machine cannot answer, so it is not asked.
        (HostState.STOPPED, False, False),
        (HostState.RUNNING, True, True),
        (HostState.RUNNING, False, True),
    ],
    ids=["stopped", "exec-failed", "nothing-to-read"],
)
def test_a_workspace_whose_git_has_not_answered_is_unknown_from_a_label_at_the_floor_or_above(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
    host_state: HostState,
    is_exec_failing: bool,
    is_exec_expected: bool,
) -> None:
    """Its label names an out-of-date release, but only the one it was created at, so it must not read as out of date."""
    agent_id = AgentId.generate()
    resolver = _WorkspacesResolver(
        url_by_agent_and_service={},
        host_state_by_agent={agent_id: host_state},
        label_by_agent={str(agent_id): "minds-v0.3.10"},
    )
    caller = _VersionReadingMngrCaller(
        failing_agent_ids=frozenset({str(agent_id)}) if is_exec_failing else frozenset()
    )
    detector = _detector(tmp_path, resolver, caller, root_concurrency_group)

    detector.run_pass()

    assert caller.read_agent_ids == ([str(agent_id)] if is_exec_expected else [])
    state = detector.store.get(agent_id)
    assert state.current_version == ""
    assert state.availability is UpdateAvailability.UNKNOWN
    assert state.unknown_reason is UpdateUnknownReason.NO_MACHINE_VERSION


@pytest.mark.witnesses("workspace-updates.unread-below-cutoff-needs-recreation")
def test_a_workspace_whose_git_has_not_answered_needs_recreation_from_a_label_below_the_floor(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """No update can have taken it past the floor, so its label is still its version."""
    agent_id = AgentId.generate()
    resolver = _WorkspacesResolver(
        url_by_agent_and_service={},
        host_state_by_agent={agent_id: HostState.RUNNING},
        label_by_agent={str(agent_id): "minds-v0.3.5"},
    )
    caller = _VersionReadingMngrCaller(failing_agent_ids=frozenset({str(agent_id)}))
    detector = _detector(tmp_path, resolver, caller, root_concurrency_group)

    detector.run_pass()

    state = detector.store.get(agent_id)
    assert state.current_version == "minds-v0.3.5"
    assert state.availability is UpdateAvailability.NEEDS_RECREATION


def test_a_workspace_whose_machine_keeps_its_gateway_needs_recreation_however_current_its_template(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """The forward's record of the machine is the second reason for recreation, and travels with the detection."""
    recorded_agent_id = AgentId.generate()
    other_agent_id = AgentId.generate()
    resolver = _WorkspacesResolver(
        url_by_agent_and_service={},
        host_state_by_agent={recorded_agent_id: HostState.RUNNING, other_agent_id: HostState.RUNNING},
    )
    caller = _VersionReadingMngrCaller(
        version_by_agent={str(recorded_agent_id): "minds-v0.4.1", str(other_agent_id): "minds-v0.4.1"}
    )
    detector = _detector(
        tmp_path,
        resolver,
        caller,
        root_concurrency_group,
        machine_recreation_required_agent_ids=frozenset({recorded_agent_id}),
    )

    detector.run_pass()

    recorded = detector.store.get(recorded_agent_id)
    assert recorded.availability is UpdateAvailability.NEEDS_RECREATION
    assert recorded.current_version == "minds-v0.4.1"
    assert detector.store.get(other_agent_id).availability is UpdateAvailability.UP_TO_DATE
    facts_by_agent = detector.store.facts_snapshot()
    assert facts_by_agent[str(recorded_agent_id)].is_machine_recreation_required
    assert not facts_by_agent[str(other_agent_id)].is_machine_recreation_required


def test_an_unknown_host_state_is_still_read(tmp_path: Path, root_concurrency_group: ConcurrencyGroup) -> None:
    """A resolver with no host-state data must not leave every machine unbadged."""
    agent_id = AgentId.generate()
    resolver = _WorkspacesResolver(url_by_agent_and_service={}, host_state_by_agent={agent_id: None})
    caller = _VersionReadingMngrCaller(version_by_agent={str(agent_id): "minds-v0.3.12"})
    detector = _detector(tmp_path, resolver, caller, root_concurrency_group)

    detector.run_pass()

    assert caller.read_agent_ids == [str(agent_id)]
    assert detector.store.get(agent_id).current_version == "minds-v0.3.12"


@pytest.mark.witnesses("workspace-updates.updated-workspace-not-re-offered")
def test_a_tagless_machine_reads_the_update_it_already_applied(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """Its clone has no ``minds-v*`` tag and the label is its birth version, so only the marker can name the update."""
    agent_id = AgentId.generate()
    resolver = _WorkspacesResolver(
        url_by_agent_and_service={},
        host_state_by_agent={agent_id: HostState.RUNNING},
        label_by_agent={str(agent_id): "minds-v0.3.17"},
    )
    caller = _VersionReadingMngrCaller(
        marker_subject_by_agent={str(agent_id): "update-self: merge upstream template (minds-v0.4.1)"},
    )
    detector = _detector(tmp_path, resolver, caller, root_concurrency_group)

    detector.run_pass()

    state = detector.store.get(agent_id)
    assert state.current_version == "minds-v0.4.1"
    assert state.availability is UpdateAvailability.UP_TO_DATE


def test_a_second_sweep_reuses_the_version_it_already_read(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """A version moves when an update lands or a machine starts, and not otherwise."""
    agent_id = AgentId.generate()
    resolver = _WorkspacesResolver(url_by_agent_and_service={}, host_state_by_agent={agent_id: HostState.RUNNING})
    caller = _VersionReadingMngrCaller(version_by_agent={str(agent_id): "minds-v0.3.12"})
    detector = _detector(tmp_path, resolver, caller, root_concurrency_group)

    detector.run_pass()
    detector.run_pass()
    detector.run_pass()

    assert caller.read_agent_ids == [str(agent_id)]
    assert detector.store.get(agent_id).current_version == "minds-v0.3.12"


def test_a_machine_that_just_started_is_re_read(tmp_path: Path, root_concurrency_group: ConcurrencyGroup) -> None:
    """Its git only became readable now."""
    agent_id = AgentId.generate()
    resolver = _WorkspacesResolver(
        url_by_agent_and_service={},
        host_state_by_agent={agent_id: HostState.STOPPED},
        label_by_agent={str(agent_id): "minds-v0.3.1"},
    )
    caller = _VersionReadingMngrCaller(version_by_agent={str(agent_id): "minds-v0.4.1"})
    detector = _detector(tmp_path, resolver, caller, root_concurrency_group)
    detector.run_pass()

    resolver.host_state_by_agent = {agent_id: HostState.RUNNING}
    detector.run_pass()

    assert caller.read_agent_ids == [str(agent_id)]
    assert detector.store.get(agent_id).current_version == "minds-v0.4.1"
    assert detector.store.get(agent_id).availability is UpdateAvailability.UP_TO_DATE


@pytest.mark.witnesses("workspace-updates.read-held-while-unreadable")
def test_a_machine_that_became_unreadable_keeps_the_version_it_was_read_at(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """Its git cannot move while nothing runs in it.

    Pressing Update on a running machine announces it as STARTING before the
    no-op start returns; the badge must not drop to unknown for the length of
    that announcement.
    """
    agent_id = AgentId.generate()
    resolver = _WorkspacesResolver(
        url_by_agent_and_service={},
        host_state_by_agent={agent_id: HostState.RUNNING},
        label_by_agent={str(agent_id): "minds-v0.3.10"},
    )
    caller = _VersionReadingMngrCaller(version_by_agent={str(agent_id): "minds-v0.4.1"})
    detector = _detector(tmp_path, resolver, caller, root_concurrency_group)
    detector.run_pass()
    assert detector.store.get(agent_id).is_workspace_readable is True

    resolver.host_state_by_agent = {agent_id: HostState.STARTING}
    detector.run_pass()

    state = detector.store.get(agent_id)
    assert state.current_version == "minds-v0.4.1"
    # Its version still stands, but a sweep that cannot read it cannot arm it under auto-update either.
    assert state.is_workspace_readable is False
    assert caller.read_agent_ids == [str(agent_id)]


def test_a_running_machine_whose_update_read_does_not_answer_is_not_readable(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """Discovery can call a host RUNNING whose exec fails; auto-update cannot arm it, so the row must not say it can."""
    agent_id = AgentId.generate()
    resolver = _WorkspacesResolver(url_by_agent_and_service={}, host_state_by_agent={agent_id: HostState.RUNNING})
    caller = _VersionReadingMngrCaller(version_by_agent={str(agent_id): "minds-v0.3.12"})
    detector = _detector(
        tmp_path, resolver, caller, root_concurrency_group, read_update_facts=lambda _agent_id, _checked: None
    )

    detector.run_pass()

    assert detector.store.get(agent_id).is_workspace_readable is False


def test_a_machine_readable_again_is_re_read_whatever_the_cache_s_age(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """A version it was read at before going away is served meanwhile, not trusted afterwards."""
    agent_id = AgentId.generate()
    resolver = _WorkspacesResolver(url_by_agent_and_service={}, host_state_by_agent={agent_id: HostState.RUNNING})
    caller = _VersionReadingMngrCaller(version_by_agent={str(agent_id): "minds-v0.3.12"})
    detector = _detector(tmp_path, resolver, caller, root_concurrency_group)
    detector.run_pass()
    resolver.host_state_by_agent = {agent_id: HostState.STOPPED}
    detector.run_pass()

    resolver.host_state_by_agent = {agent_id: HostState.RUNNING}
    caller.version_by_agent = {str(agent_id): "minds-v0.4.1"}
    detector.run_pass()

    assert caller.read_agent_ids == [str(agent_id), str(agent_id)]
    assert detector.store.get(agent_id).current_version == "minds-v0.4.1"


@pytest.mark.witnesses("workspace-updates.read-held-past-a-failed-read")
def test_a_read_that_failed_keeps_the_version_already_read(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """An exec that timed out under slow discovery says nothing about the version."""
    agent_id = AgentId.generate()
    resolver = _WorkspacesResolver(
        url_by_agent_and_service={},
        host_state_by_agent={agent_id: HostState.RUNNING},
        label_by_agent={str(agent_id): "minds-v0.3.10"},
    )
    caller = _VersionReadingMngrCaller(version_by_agent={str(agent_id): "minds-v0.4.1"})
    detector = _detector(tmp_path, resolver, caller, root_concurrency_group, interval_seconds=0.0)
    detector.run_pass()

    caller.version_by_agent = {}
    detector.run_pass()

    state = detector.store.get(agent_id)
    assert caller.read_agent_ids == [str(agent_id), str(agent_id)]
    assert state.current_version == "minds-v0.4.1"


def test_a_landed_update_invalidates_the_cached_version(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """Otherwise the badge would keep showing the version the update replaced."""
    agent_id = AgentId.generate()
    resolver = _WorkspacesResolver(url_by_agent_and_service={}, host_state_by_agent={agent_id: HostState.RUNNING})
    caller = _VersionReadingMngrCaller(version_by_agent={str(agent_id): "minds-v0.3.12"})
    detector = _detector(tmp_path, resolver, caller, root_concurrency_group)
    detector.run_pass()

    caller.version_by_agent = {str(agent_id): "minds-v0.4.1"}
    detector.invalidate_cached_version(agent_id)
    detector.run_pass()

    assert caller.read_agent_ids == [str(agent_id), str(agent_id)]
    assert detector.store.get(agent_id).current_version == "minds-v0.4.1"


def test_a_read_that_came_back_empty_is_not_cached(tmp_path: Path, root_concurrency_group: ConcurrencyGroup) -> None:
    """A machine that has just come up must not be pinned to a failed read for a whole interval."""
    agent_id = AgentId.generate()
    resolver = _WorkspacesResolver(url_by_agent_and_service={}, host_state_by_agent={agent_id: HostState.RUNNING})
    caller = _VersionReadingMngrCaller(version_by_agent={})
    detector = _detector(tmp_path, resolver, caller, root_concurrency_group)

    detector.run_pass()
    caller.version_by_agent = {str(agent_id): "minds-v0.3.12"}
    detector.run_pass()

    assert caller.read_agent_ids == [str(agent_id), str(agent_id)]
    assert detector.store.get(agent_id).current_version == "minds-v0.3.12"


def test_the_reads_of_a_sweep_overlap(tmp_path: Path, root_concurrency_group: ConcurrencyGroup) -> None:
    """Serially, a machine's badge waited on every machine ahead of it in discovery's unstable order."""
    agent_ids = [AgentId.generate() for _ in range(3)]
    resolver = _WorkspacesResolver(
        url_by_agent_and_service={},
        host_state_by_agent={agent_id: HostState.RUNNING for agent_id in agent_ids},
    )
    # Nothing is released until all three reads are in flight at once.
    caller = _VersionReadingMngrCaller(
        version_by_agent={str(agent_id): "minds-v0.3.12" for agent_id in agent_ids},
        barrier=threading.Barrier(len(agent_ids)),
    )
    detector = _detector(tmp_path, resolver, caller, root_concurrency_group)

    detector.run_pass()

    assert sorted(caller.read_agent_ids) == sorted(str(agent_id) for agent_id in agent_ids)
    for agent_id in agent_ids:
        assert detector.store.get(agent_id).availability is UpdateAvailability.OUT_OF_DATE


def test_a_workspace_that_is_gone_loses_its_cached_read(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """A destroyed workspace must not leave its version behind for an id that comes back."""
    agent_id = AgentId.generate()
    resolver = _WorkspacesResolver(url_by_agent_and_service={}, host_state_by_agent={agent_id: HostState.RUNNING})
    caller = _VersionReadingMngrCaller(version_by_agent={str(agent_id): "minds-v0.3.12"})
    detector = _detector(tmp_path, resolver, caller, root_concurrency_group)
    detector.run_pass()

    resolver.host_state_by_agent = {}
    detector.run_pass()
    resolver.host_state_by_agent = {agent_id: HostState.RUNNING}
    detector.run_pass()

    assert caller.read_agent_ids == [str(agent_id), str(agent_id)]


def test_a_sweep_that_loses_a_workspace_keeps_the_row_whose_run_is_in_flight(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """A crashed provider publishes no agents at all; only positive evidence ends a run."""
    updating_id, idle_id = AgentId.generate(), AgentId.generate()
    resolver = _WorkspacesResolver(
        url_by_agent_and_service={},
        host_state_by_agent={updating_id: HostState.RUNNING, idle_id: HostState.RUNNING},
    )
    caller = _VersionReadingMngrCaller(
        version_by_agent={str(updating_id): "minds-v0.3.12", str(idle_id): "minds-v0.3.12"}
    )
    detector = _detector(tmp_path, resolver, caller, root_concurrency_group)
    detector.run_pass()
    detector.store.set_activity(updating_id, UpdateActivity.APPLYING)

    resolver.host_state_by_agent = {}
    detector.run_pass()

    assert detector.store.get(updating_id).activity is UpdateActivity.APPLYING
    assert detector.store.get(idle_id).activity is UpdateActivity.IDLE
    assert str(idle_id) not in detector.store.snapshot()


def test_only_a_material_discovery_change_is_worth_a_sweep() -> None:
    """The resolver fires its change callback on many changes that leave the workspace set alone."""
    agent_id, other_id = AgentId.generate(), AgentId.generate()
    running = {agent_id: HostState.RUNNING}

    assert topology_signature(running) == topology_signature({agent_id: HostState.RUNNING})
    assert topology_signature(running) != topology_signature({agent_id: HostState.STOPPED})
    assert topology_signature(running) != topology_signature({agent_id: HostState.RUNNING, other_id: None})
    assert topology_signature(running) != topology_signature({})
    # Neither a host dropping out of a partial snapshot nor one passing through STOPPING is a move.
    assert topology_signature(running) == topology_signature({agent_id: None})
    assert topology_signature({agent_id: HostState.STOPPING}) == topology_signature({agent_id: HostState.STOPPED})


# The workspace's own run record
def _run_record(
    *,
    chat: str = "update-abc123",
    started_at: datetime | None = None,
    verdict: UpdateVerdict | None = None,
    resulting_ref: str = "",
    applied_at: datetime | None = None,
) -> UpdateRunStatus:
    return UpdateRunStatus(
        chat_agent_name=chat,
        started_at=started_at if started_at is not None else datetime(2026, 8, 26, 3, 0, tzinfo=timezone.utc),
        applied_at=applied_at,
        verdict=verdict,
        resulting_ref=resulting_ref,
        verdict_at=datetime(2026, 8, 26, 3, 20, tzinfo=timezone.utc) if verdict is not None else None,
    )


def test_a_verdictless_record_enters_the_row_as_a_running_run(tmp_path: Path) -> None:
    """How a run the user launched by hand in a chat becomes visible."""
    store = make_update_state_store(tmp_path)
    agent_id = AgentId.generate()

    store.observe_run_record(agent_id, _run_record())

    state = store.get(agent_id)
    assert state.activity is UpdateActivity.RUNNING
    assert state.chat_agent_name == "update-abc123"
    assert state.is_run_in_flight is True


def test_a_verdictless_record_whose_apply_landed_enters_the_row_as_finishing(tmp_path: Path) -> None:
    store = make_update_state_store(tmp_path)
    agent_id = AgentId.generate()
    store.observe_run_record(agent_id, _run_record(applied_at=datetime(2026, 8, 26, 3, 10, tzinfo=timezone.utc)))

    state = store.get(agent_id)
    assert state.activity is UpdateActivity.FINISHING
    assert state.is_run_in_flight is True


def test_a_record_naming_no_run_is_not_entered_as_a_running_one(tmp_path: Path) -> None:
    """Entering a record the liveness probe cannot match as RUNNING would lock the row for good; its verdict still lands."""
    store = make_update_state_store(tmp_path)
    agent_id = AgentId.generate()

    store.observe_run_record(agent_id, _run_record(chat=""))

    assert store.get(agent_id).activity is UpdateActivity.IDLE
    assert store.get(agent_id).is_run_in_flight is False

    store.observe_run_record(agent_id, _run_record(chat="", verdict=UpdateVerdict.STUCK))

    assert store.get(agent_id).verdict is UpdateVerdict.STUCK


def test_a_recorded_verdict_lands_on_an_idle_row_with_its_note(tmp_path: Path) -> None:
    """A run that finished while the app was closed still reaches the badge and earns its note."""
    store = make_update_state_store(tmp_path)
    agent_id = AgentId.generate()

    store.observe_run_record(
        agent_id,
        _run_record(verdict=UpdateVerdict.UPDATED, resulting_ref="minds-v0.4.1"),
    )

    state = store.get(agent_id)
    assert state.activity is UpdateActivity.IDLE
    assert state.verdict is UpdateVerdict.UPDATED
    assert state.success_note_version == "minds-v0.4.1"


def test_a_record_never_touches_a_row_with_a_run_in_flight(tmp_path: Path) -> None:
    """The liveness poll owns in-flight rows."""
    store = make_update_state_store(tmp_path)
    agent_id = AgentId.generate()
    assert store.try_begin_run(agent_id, target_override="")

    store.observe_run_record(agent_id, _run_record(chat="update-old", verdict=UpdateVerdict.REFUSED))

    state = store.get(agent_id)
    assert state.activity is UpdateActivity.STARTING
    assert state.verdict is None


def test_a_dismissed_outcome_is_not_resurrected_but_a_newer_runs_is_recorded(tmp_path: Path) -> None:
    """The dismissed record stays on disk and is re-read forever; a newer run's record must still land."""
    store = make_update_state_store(tmp_path)
    agent_id = AgentId.generate()
    started_at = datetime(2026, 8, 26, 3, 0, tzinfo=timezone.utc)
    store.observe_run_record(agent_id, _run_record(started_at=started_at, verdict=UpdateVerdict.STUCK))
    store.dismiss_run_outcome(agent_id)
    assert store.get(agent_id).verdict is None

    store.observe_run_record(agent_id, _run_record(started_at=started_at, verdict=UpdateVerdict.STUCK))
    assert store.get(agent_id).verdict is None

    newer = datetime(2026, 8, 27, 3, 0, tzinfo=timezone.utc)
    store.observe_run_record(agent_id, _run_record(started_at=newer, verdict=UpdateVerdict.UPDATED))
    assert store.get(agent_id).verdict is UpdateVerdict.UPDATED


def test_a_dismissed_outcome_stays_dismissed_after_a_relaunch(tmp_path: Path) -> None:
    """A relaunched app re-reads the same run record on its first sweep."""
    agent_id = AgentId.generate()
    started_at = datetime(2026, 8, 26, 3, 0, tzinfo=timezone.utc)
    first_launch = make_update_state_store(tmp_path)
    first_launch.observe_run_record(agent_id, _run_record(started_at=started_at, verdict=UpdateVerdict.STUCK))
    first_launch.dismiss_run_outcome(agent_id)

    relaunched = make_update_state_store(tmp_path)
    relaunched.observe_run_record(agent_id, _run_record(started_at=started_at, verdict=UpdateVerdict.STUCK))
    assert relaunched.get(agent_id).verdict is None

    newer = datetime(2026, 8, 27, 3, 0, tzinfo=timezone.utc)
    relaunched.observe_run_record(agent_id, _run_record(started_at=newer, verdict=UpdateVerdict.REFUSED))
    assert relaunched.get(agent_id).verdict is UpdateVerdict.REFUSED


def test_a_dismissed_stall_does_not_come_back_as_a_running_run_after_a_relaunch(tmp_path: Path) -> None:
    """A stall's record is verdictless, so a forgotten dismissal would re-enter it as in flight and lock the row."""
    agent_id = AgentId.generate()
    started_at = datetime(2026, 8, 26, 3, 0, tzinfo=timezone.utc)
    first_launch = make_update_state_store(tmp_path)
    first_launch.observe_run_record(agent_id, _run_record(started_at=started_at))
    first_launch.set_activity(agent_id, UpdateActivity.STALLED)
    first_launch.dismiss_run_outcome(agent_id)

    relaunched = make_update_state_store(tmp_path)
    relaunched.observe_run_record(agent_id, _run_record(started_at=started_at))

    state = relaunched.get(agent_id)
    assert state.activity is UpdateActivity.IDLE
    assert state.is_run_in_flight is False

    newer = datetime(2026, 8, 27, 3, 0, tzinfo=timezone.utc)
    relaunched.observe_run_record(agent_id, _run_record(chat="update-newer", started_at=newer))
    assert relaunched.get(agent_id).activity is UpdateActivity.RUNNING


def test_dismissing_a_landed_runs_outcome_keeps_its_note_after_a_relaunch(tmp_path: Path) -> None:
    """The badge and the note are dismissed separately, so a relaunch must not let one take the other."""
    agent_id = AgentId.generate()
    record = _run_record(verdict=UpdateVerdict.UPDATED, resulting_ref="minds-v0.4.1")
    first_launch = make_update_state_store(tmp_path)
    first_launch.observe_run_record(agent_id, record)
    first_launch.dismiss_run_outcome(agent_id)

    relaunched = make_update_state_store(tmp_path)
    relaunched.observe_run_record(agent_id, record)
    relaunched.observe_run_record(agent_id, record)

    state = relaunched.get(agent_id)
    assert state.success_note_version == "minds-v0.4.1"
    assert state.verdict is None


@pytest.mark.witnesses("workspace-updates.updated-note", partial="the dismissal outliving a relaunch")
def test_a_dismissed_note_stays_dismissed_after_a_relaunch_without_clearing_the_outcome(tmp_path: Path) -> None:
    agent_id = AgentId.generate()
    record = _run_record(verdict=UpdateVerdict.UPDATED_WITH_REBUILD_ITEMS, resulting_ref="minds-v0.4.1")
    first_launch = make_update_state_store(tmp_path)
    first_launch.observe_run_record(agent_id, record)
    first_launch.dismiss_success_note(agent_id)

    relaunched = make_update_state_store(tmp_path)
    relaunched.observe_run_record(agent_id, record)

    state = relaunched.get(agent_id)
    assert state.success_note_version == ""
    assert state.verdict is UpdateVerdict.UPDATED_WITH_REBUILD_ITEMS


def test_dismissing_an_earlier_runs_note_during_a_newer_run_keeps_the_newer_runs_note(tmp_path: Path) -> None:
    """The note outlives its record once a newer run starts; the dismissal must name the run that earned it."""
    agent_id = AgentId.generate()
    first_launch = make_update_state_store(tmp_path)
    first_launch.observe_run_record(
        agent_id,
        _run_record(
            started_at=datetime(2026, 8, 26, 3, 0, tzinfo=timezone.utc),
            verdict=UpdateVerdict.UPDATED,
            resulting_ref="minds-v0.4.1",
        ),
    )
    assert first_launch.try_begin_run(agent_id, target_override="")
    first_launch.dismiss_success_note(agent_id)

    relaunched = make_update_state_store(tmp_path)
    relaunched.observe_run_record(
        agent_id,
        _run_record(
            chat="update-newer",
            started_at=datetime(2026, 8, 27, 3, 0, tzinfo=timezone.utc),
            verdict=UpdateVerdict.UPDATED,
            resulting_ref="minds-v0.5.0",
        ),
    )

    assert relaunched.get(agent_id).success_note_version == "minds-v0.5.0"


# Bounds the park in both directions: long enough that a dismissal racing an unlocked
# read always gets through, short enough that one blocked behind the lock does not hang.
_PARK_SECONDS: Final[float] = 1.0


class _ParkableFactsCache(WorkspaceFactsCache):
    """A facts cache whose read can be parked once, holding a sweep where it consults the dismissals."""

    _is_park_armed: threading.Event = PrivateAttr(default_factory=threading.Event)
    _is_parked: threading.Event = PrivateAttr(default_factory=threading.Event)
    _is_park_over: threading.Event = PrivateAttr(default_factory=threading.Event)

    def arm_park(self) -> None:
        self._is_park_armed.set()

    def wait_until_parked(self) -> None:
        assert self._is_parked.wait(timeout=_PARK_SECONDS), "the sweep never reached its dismissal read"

    def end_park(self) -> None:
        self._is_park_over.set()

    def read(self, agent_id: AgentId) -> WorkspaceFactsRecord:
        record = super().read(agent_id)
        if self._is_park_armed.is_set():
            self._is_park_armed.clear()
            self._is_parked.set()
            self._is_park_over.wait(timeout=_PARK_SECONDS)
        return record


def test_a_dismissal_landing_while_a_sweep_reads_the_dismissals_is_not_undone(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """The dismissals a sweep decides from and the row it writes have to come from one lock hold.

    A dismissal persists the run and clears the row under that lock; a sweep that read the
    store before the write and reached the row after it would put the badge straight back.
    """
    agent_id = AgentId.generate()
    facts_cache = _ParkableFactsCache(records_dir=tmp_path / "workspace_facts_cache")
    store = make_update_state_store(tmp_path, facts_cache=facts_cache)
    record = _run_record(verdict=UpdateVerdict.STUCK)
    store.observe_run_record(agent_id, record)
    is_dismissed = threading.Event()

    def dismiss() -> None:
        store.dismiss_run_outcome(agent_id)
        is_dismissed.set()

    facts_cache.arm_park()
    with root_concurrency_group.make_concurrency_group("dismissal-race") as race:
        race.start_new_thread(target=store.observe_run_record, args=(agent_id, record), name="sweep")
        facts_cache.wait_until_parked()
        race.start_new_thread(target=dismiss, name="dismiss")
        # Held off by the sweep's lock hold, this waits out; unlocked, it lands here.
        is_dismissed.wait(timeout=_PARK_SECONDS)
        facts_cache.end_park()

    assert store.get(agent_id).verdict is None


def test_a_stalled_runs_own_record_does_not_re_enter_it_as_running(tmp_path: Path) -> None:
    """STALLED is a later reading than the record, which must not undo it on every sweep."""
    store = make_update_state_store(tmp_path)
    agent_id = AgentId.generate()
    started_at = datetime(2026, 8, 26, 3, 0, tzinfo=timezone.utc)
    store.observe_run_record(agent_id, _run_record(started_at=started_at))
    store.set_activity(agent_id, UpdateActivity.STALLED)

    store.observe_run_record(agent_id, _run_record(started_at=started_at))

    assert store.get(agent_id).activity is UpdateActivity.STALLED


def test_the_sweep_reads_reachable_rows_and_leaves_an_in_flight_rows_record_to_the_poll(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """An in-flight row's record is the poll's to adopt, and an unreachable host cannot answer the exec."""
    idle_id = AgentId.generate()
    in_flight_id = AgentId.generate()
    stopped_id = AgentId.generate()
    resolver = _WorkspacesResolver(
        url_by_agent_and_service={},
        host_state_by_agent={
            idle_id: HostState.RUNNING,
            in_flight_id: HostState.RUNNING,
            stopped_id: HostState.STOPPED,
        },
    )
    caller = _VersionReadingMngrCaller()
    read_ids: list[str] = []

    def read_update_facts(agent_id: AgentId, is_sign_in_checked: bool) -> UpdateWorkspaceFacts | None:
        read_ids.append(str(agent_id))
        return UpdateWorkspaceFacts(
            schedule=None, run_status=_run_record(verdict=UpdateVerdict.UPDATED), last_dispatch=None, is_signed_in=None
        )

    detector = _detector(tmp_path, resolver, caller, root_concurrency_group, read_update_facts=read_update_facts)
    detector.store.try_begin_run(in_flight_id, target_override="")

    detector.run_pass()

    assert sorted(read_ids) == sorted([str(idle_id), str(in_flight_id)])
    assert detector.store.get(idle_id).verdict is UpdateVerdict.UPDATED
    assert detector.store.get(in_flight_id).verdict is None


_UNREACHED_FAILURE = UpdateDispatchFailure(
    message="Couldn't reach this workspace to start the update.", detail="Error: connection refused"
)


def test_only_a_run_started_after_a_failed_dispatch_clears_it_from_outside_the_app(tmp_path: Path) -> None:
    """The sweep re-reads the machine's last run record every pass; an earlier run's says nothing about the attempt."""
    store, agent_id = _out_of_date_store(tmp_path)
    assert store.try_begin_run(agent_id, target_override="")
    claimed_at = store.get(agent_id).run_started_at
    assert claimed_at is not None
    assert store.release_failed_claim(agent_id, _UNREACHED_FAILURE) is True

    store.observe_run_record(
        agent_id,
        _run_record(chat="update-earlier", started_at=claimed_at - timedelta(days=1), verdict=UpdateVerdict.UPDATED),
    )
    assert store.get(agent_id).dispatch_failure == "Couldn't reach this workspace to start the update."

    store.observe_run_record(
        agent_id, _run_record(chat="update-by-hand", started_at=claimed_at + timedelta(minutes=5))
    )

    state = store.get(agent_id)
    assert state.activity is UpdateActivity.RUNNING
    assert state.dispatch_failure == ""
    assert state.dispatch_failure_detail == ""


def test_a_failed_dispatch_whose_run_the_poll_already_entered_records_no_failure(tmp_path: Path) -> None:
    """A spawn that timed out after creating its chat has a live run; a failure recorded over it would be false."""
    store, agent_id = _out_of_date_store(tmp_path)
    assert store.try_begin_run(agent_id, target_override="")
    store.set_activity(agent_id, UpdateActivity.RUNNING)

    assert store.release_failed_claim(agent_id, _UNREACHED_FAILURE) is False

    state = store.get(agent_id)
    assert state.activity is UpdateActivity.RUNNING
    assert state.dispatch_failure == ""


def test_a_declined_bulk_attempt_is_not_recorded_over_a_run_in_flight(tmp_path: Path) -> None:
    """A run that started between the gate's reading and the record is the answer to the request."""
    store, agent_id = _out_of_date_store(tmp_path)
    assert store.try_begin_run(agent_id, target_override="")

    assert store.record_skipped_dispatch(agent_id, _UNREACHED_FAILURE) is False

    assert store.get(agent_id).dispatch_failure == ""


def _schedule_record(**overrides: object) -> UpdateScheduleRecord:
    fields: dict[str, object] = {
        "armed_at": datetime(2026, 10, 19, tzinfo=timezone.utc),
        "ceiling_ref": "minds-v0.4.1",
        "window_start_minute_utc": 9 * 60,
        "window_length_minutes": 3 * 60,
        "override_ref": "",
        "is_auto_armed": False,
        "marked_chat_name": "",
        "pending_skip_reason": "",
        "last_skip_reason": "",
        "last_skip_at": None,
    }
    fields.update(overrides)
    return UpdateScheduleRecord.model_validate(fields)


def test_the_row_is_scheduled_exactly_as_the_workspaces_file_says(tmp_path: Path) -> None:
    store, agent_id = _out_of_date_store(tmp_path)
    store.record_schedule(
        agent_id,
        schedule=_schedule_record(override_ref="minds-v0.4.2", is_auto_armed=True, last_skip_reason="LEASE_HELD"),
        last_dispatch=None,
        is_signed_in=None,
    )

    state = store.get(agent_id)
    assert state.is_scheduled is True
    assert state.is_schedule_auto_armed is True
    assert state.override_ref == "minds-v0.4.2"
    assert state.schedule_window_opens_at is not None and state.schedule_window_closes_at is not None
    assert state.schedule_window_opens_at % _SECONDS_PER_DAY == 9 * 60 * 60
    assert state.schedule_window_closes_at - state.schedule_window_opens_at == 3 * 60 * 60
    assert state.last_skip_reason == "An agent was already updating this workspace during the last update window."

    store.record_schedule(agent_id, schedule=None, last_dispatch=None, is_signed_in=None)

    assert store.get(agent_id).is_scheduled is False


def test_a_read_that_finds_the_schedule_an_unanswered_arm_wrote_drops_that_arms_failure(tmp_path: Path) -> None:
    store, agent_id = _out_of_date_store(tmp_path)
    store.record_schedule(agent_id, schedule=None, last_dispatch=None, is_signed_in=None)
    store.record_skipped_dispatch(agent_id, _UNREACHED_FAILURE)

    store.record_schedule(
        agent_id,
        schedule=_schedule_record(armed_at=datetime.now(timezone.utc) - timedelta(minutes=2)),
        last_dispatch=None,
        is_signed_in=None,
    )

    state = store.get(agent_id)
    assert (state.is_scheduled, state.dispatch_failure) == (True, "")


def test_a_schedule_armed_long_before_a_failed_attempt_leaves_that_failure_standing(tmp_path: Path) -> None:
    store, agent_id = _out_of_date_store(tmp_path)
    store.record_skipped_dispatch(agent_id, _UNREACHED_FAILURE)

    store.record_schedule(agent_id, schedule=_schedule_record(), last_dispatch=None, is_signed_in=None)

    assert store.get(agent_id).dispatch_failure == _UNREACHED_FAILURE.message


@pytest.mark.witnesses("workspace-updates.needs-sign-in", partial="the row state; not the sign-in button")
def test_a_sign_in_skip_reads_as_needing_sign_in_until_a_read_finds_an_account(tmp_path: Path) -> None:
    store, agent_id = _out_of_date_store(tmp_path)
    store.record_schedule(
        agent_id,
        schedule=_schedule_record(pending_skip_reason="NEEDS_SIGN_IN"),
        last_dispatch=None,
        is_signed_in=False,
    )
    assert store.get(agent_id).needs_sign_in is True

    store.record_schedule(
        agent_id, schedule=_schedule_record(pending_skip_reason="NEEDS_SIGN_IN"), last_dispatch=None, is_signed_in=True
    )

    assert store.get(agent_id).needs_sign_in is False


def test_a_refused_arm_reads_as_needing_sign_in_until_an_arm_lands(tmp_path: Path) -> None:
    store, agent_id = _out_of_date_store(tmp_path)
    store.record_sign_in_refusal(agent_id, is_refused=True)
    assert store.get(agent_id).needs_sign_in is True

    store.record_armed_schedule(agent_id, _schedule_record())

    state = store.get(agent_id)
    assert state.needs_sign_in is False
    assert state.is_scheduled is True


@pytest.mark.witnesses("workspace-updates.needs-sign-in", partial="the row clearing on a read, with nothing armed")
def test_a_refused_start_stops_needing_sign_in_once_a_read_finds_an_account(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """With nothing armed to re-arm, only the sweep's read can tell the row an account has landed."""
    agent_id = AgentId.generate()
    resolver = _WorkspacesResolver(url_by_agent_and_service={}, host_state_by_agent={agent_id: HostState.RUNNING})
    asked: list[bool] = []

    def read_update_facts(_agent_id: AgentId, is_sign_in_checked: bool) -> UpdateWorkspaceFacts:
        asked.append(is_sign_in_checked)
        return UpdateWorkspaceFacts(schedule=None, run_status=None, last_dispatch=None, is_signed_in=True)

    detector = _detector(
        tmp_path, resolver, _VersionReadingMngrCaller(), root_concurrency_group, read_update_facts=read_update_facts
    )
    detector.store.record_sign_in_refusal(agent_id, is_refused=True)

    detector.run_pass()

    assert asked == [True]
    assert detector.store.get(agent_id).needs_sign_in is False


def test_a_scheduled_runs_start_kind_and_chat_come_from_its_dispatch_when_its_record_predates_them(
    tmp_path: Path,
) -> None:
    """An older template's run record says neither; the dispatch that created the chat does."""
    store, agent_id = _out_of_date_store(tmp_path)
    store.observe_run_record(agent_id, _run_record(chat="update-to-minds-v0-4-1"))
    store.record_schedule(
        agent_id,
        schedule=None,
        last_dispatch=UpdateLastDispatch(
            chat_agent_name="update-to-minds-v0-4-1",
            chat_id="agent-" + "a" * 32,
            started_by=UpdateStartedBy.SCHEDULED,
            target_ref="minds-v0.4.1",
        ),
        is_signed_in=None,
    )

    state = store.get(agent_id)
    assert state.started_by is UpdateStartedBy.SCHEDULED
    assert state.chat_agent_id == "agent-" + "a" * 32


def test_a_run_keeps_its_watched_recurrence_when_its_record_carries_none(tmp_path: Path) -> None:
    """A record an older writer rewrote mid-run drops the id; the run is still the recurrence it was watched as."""
    store, agent_id = _out_of_date_store(tmp_path)
    assert store.try_begin_run(agent_id, target_override="")
    store.adopt_run_under_way(
        agent_id,
        chat_agent_name="Updates",
        chat_agent_id="agent-chat",
        run_started_at=None,
        recurrence_id="recurrence-agent-run",
    )

    store.adopt_run_record(agent_id, _run_record(chat="Updates"))

    assert store.run_recurrence_id(agent_id) == "recurrence-agent-run"


# The second is a chat name the earlier run's chat had, taken again once that chat was deleted.
@pytest.mark.parametrize("swept_chat", ("update-to-minds-v0-4-1", "update-to-minds-v0-4-0"))
def test_a_run_swept_in_after_a_dispatched_one_opens_its_own_chat(tmp_path: Path, swept_chat: str) -> None:
    """A cron-started run that ended while the app slept replaces the pressed run's row, chat id included."""
    store, agent_id = _out_of_date_store(tmp_path)
    assert store.try_begin_run(agent_id, target_override="")
    store.adopt_dispatched_chat(agent_id, chat_agent_name="update-to-minds-v0-4-0", chat_agent_id="agent-pressed")
    store.adopt_run_record(agent_id, _run_record(chat="update-to-minds-v0-4-0", verdict=UpdateVerdict.STUCK))

    store.observe_run_record(
        agent_id,
        _run_record(
            chat=swept_chat,
            started_at=datetime(2026, 8, 27, 3, 0, tzinfo=timezone.utc),
            verdict=UpdateVerdict.STUCK,
        ),
    )
    store.record_schedule(
        agent_id,
        schedule=None,
        last_dispatch=UpdateLastDispatch(
            chat_agent_name=swept_chat,
            chat_id="agent-scheduled",
            started_by=UpdateStartedBy.SCHEDULED,
            target_ref="minds-v0.4.1",
        ),
        is_signed_in=None,
    )

    state = store.get(agent_id)
    assert state.chat_agent_name == swept_chat
    assert state.chat_agent_id == "agent-scheduled"


@pytest.mark.witnesses("workspace-updates.needs-decision", partial="the row state; not the Updates tab")
def test_a_needs_decision_verdict_is_a_pending_decision_and_not_a_failure(tmp_path: Path) -> None:
    store, agent_id = _out_of_date_store(tmp_path)
    store.observe_run_record(agent_id, _run_record(verdict=UpdateVerdict.NEEDS_DECISION))

    state = store.get(agent_id)
    assert state.is_decision_pending is True
    assert state.verdict not in FAILURE_UPDATE_VERDICTS


def _dispatch_to(target_ref: str, chat: str = "update-to-minds-v0-4-1") -> UpdateLastDispatch:
    return UpdateLastDispatch(
        chat_agent_name=chat,
        chat_id="",
        started_by=UpdateStartedBy.SCHEDULED,
        target_ref=target_ref,
    )


_SECONDS_PER_DAY: Final[int] = 24 * 60 * 60
# Midnight UTC of a day, and a moment at noon of it.
_MIDNIGHT: Final[float] = datetime(2026, 11, 24, tzinfo=timezone.utc).timestamp()
_NOON: Final[float] = _MIDNIGHT + 12 * 60 * 60


@pytest.mark.parametrize(
    ("now", "start_minute_utc", "length_minutes", "expected_opens_at", "expected_closes_at"),
    [
        # Open now: the window's own opening, a moment in the past.
        (_NOON, 11 * 60, 3 * 60, _MIDNIGHT + 11 * 3600, _MIDNIGHT + 14 * 3600),
        # Opening this very second counts as open, and the second it closes does not.
        (_NOON, 12 * 60, 60, _NOON, _NOON + 3600),
        (_NOON, 11 * 60, 60, _NOON + 23 * 3600, _NOON + 24 * 3600),
        # Still to open today.
        (_NOON, 21 * 60 + 30, 4 * 60, _MIDNIGHT + 21.5 * 3600, _MIDNIGHT + 25.5 * 3600),
        # Closed for today: tomorrow's.
        (_NOON, 2 * 60, 3 * 60, _MIDNIGHT + 26 * 3600, _MIDNIGHT + 29 * 3600),
        # Opened yesterday evening and still open past midnight.
        (_MIDNIGHT + 3600, 23 * 60, 4 * 60, _MIDNIGHT - 3600, _MIDNIGHT + 3 * 3600),
        # A window of no length is never open.
        (_NOON, 12 * 60, 0, _NOON + 24 * 3600, _NOON + 24 * 3600),
    ],
    ids=["open", "opening-now", "just-closed", "later-today", "tomorrow", "wraps-midnight", "empty"],
)
def test_the_window_an_armed_schedule_may_start_in_is_the_one_open_now_else_the_next_to_open(
    now: float, start_minute_utc: int, length_minutes: int, expected_opens_at: float, expected_closes_at: float
) -> None:
    assert next_update_window(now, start_minute_utc, length_minutes) == (expected_opens_at, expected_closes_at)


def _row_state_of(
    slices: UpdateRowSlices,
    *,
    is_auto_update_enabled: bool = False,
    is_update_skipped: bool = False,
    is_backup_configured: bool = False,
    now: float = _NOON,
) -> UiUpdateRowState:
    return build_update_row_state(
        slices,
        is_auto_update_enabled=is_auto_update_enabled,
        is_update_skipped=is_update_skipped,
        is_backup_configured=is_backup_configured,
        now=now,
    )


def _behind_slices(
    run: UpdateRunFacts | None = None,
    schedule: UpdateScheduleFacts | None = None,
    detected: UpdateDetectionFacts | None = None,
) -> UpdateRowSlices:
    """The slices of a workspace the sweep read as a minor release behind this build's ``minds-v0.4.1``."""
    return UpdateRowSlices(
        detected=detected
        if detected is not None
        else UpdateDetectionFacts(
            availability=UpdateAvailability.OUT_OF_DATE,
            current_version="minds-v0.3.12",
            supported_version="minds-v0.4.1",
            is_readable=True,
        ),
        run=run if run is not None else UpdateRunFacts(),
        schedule=schedule if schedule is not None else UpdateScheduleFacts(),
    )


def test_a_row_with_nothing_of_a_run_and_nothing_armed_is_handed_over_as_an_idle_workspace_would_answer() -> None:
    row = _row_state_of(_behind_slices(), is_backup_configured=True)

    assert (row.availability, row.unknown_reason, row.supported_version, row.is_current, row.dispatch_failure) == (
        UpdateAvailability.OUT_OF_DATE,
        None,
        "minds-v0.4.1",
        True,
        None,
    )
    state = row.state
    assert (state.installed_version, state.activity) == ("minds-v0.3.12", UpdateActivity.IDLE)
    assert (state.run, state.schedule, state.start_failure, state.run_record, state.last_start) == (
        None,
        None,
        None,
        None,
        None,
    )
    assert (state.settings, state.channel_version) == (None, None)
    assert (state.needs_sign_in, state.is_update_skipped, state.will_self_arm, state.is_backup_configured) == (
        False,
        False,
        False,
        True,
    )
    assert state.allowed_actions == (
        WorkspaceUpdateAction.START,
        WorkspaceUpdateAction.SCHEDULE,
        WorkspaceUpdateAction.SKIP,
    )


def test_a_waiting_run_is_handed_over_with_its_chat_its_start_its_aim_and_its_recorded_hold() -> None:
    started_at = datetime(2026, 11, 24, 11, tzinfo=timezone.utc)
    record = UpdateRunStatus(
        chat_agent_name="update-to-minds-v0-4-1", started_at=started_at, is_holding=True, hold_detail="Your go-ahead."
    )
    dispatch = UpdateLastDispatch(
        chat_agent_name="update-to-minds-v0-4-1",
        chat_id="agent-dispatched",
        started_by=UpdateStartedBy.SCHEDULED,
        target_ref="minds-v0.4.1",
    )
    slices = _behind_slices(
        run=UpdateRunFacts(activity=UpdateActivity.WAITING, record=record, target_override="minds-v0.4.0"),
        schedule=UpdateScheduleFacts(last_dispatch=dispatch),
    )

    state = _row_state_of(slices).state

    assert state.activity is UpdateActivity.WAITING
    assert state.run is not None
    assert state.run.model_dump() == {
        "started_at": started_at.timestamp(),
        "chat_agent_name": "update-to-minds-v0-4-1",
        "chat_id": "agent-dispatched",
        "is_chat_gone": False,
        "started_by": UpdateStartedBy.SCHEDULED,
        "target_ref": "minds-v0.4.1",
        "override_ref": "minds-v0.4.0",
        "is_holding": True,
        "hold_detail": "Your go-ahead.",
        "verdict": None,
        "verdict_detail": "",
        "in_place_compatible_ref": "",
        "updated_to": "",
        "recurrence_id": "",
    }
    assert state.allowed_actions == (WorkspaceUpdateAction.SKIP,)


def test_a_hold_is_handed_over_only_while_the_run_waits_and_a_dispatch_only_for_its_own_chat() -> None:
    record = UpdateRunStatus(chat_agent_name="update-by-hand", is_holding=True, hold_detail="Your go-ahead.")
    dispatch = UpdateLastDispatch(
        chat_agent_name="update-to-minds-v0-4-1",
        chat_id="agent-dispatched",
        started_by=UpdateStartedBy.SCHEDULED,
        target_ref="minds-v0.4.1",
    )
    slices = _behind_slices(
        run=UpdateRunFacts(activity=UpdateActivity.RUNNING, record=record, is_chat_gone=True, chat_agent_id="agent-x"),
        schedule=UpdateScheduleFacts(last_dispatch=dispatch),
    )

    run = _row_state_of(slices).state.run

    assert run is not None
    assert (run.is_holding, run.hold_detail, run.target_ref, run.started_by) == (False, "", "", None)
    assert (run.started_at, run.chat_id, run.is_chat_gone) == (None, "", True)


@pytest.mark.parametrize(
    ("run", "expected_actions"),
    [
        (
            UpdateRunFacts(
                record=UpdateRunStatus(
                    chat_agent_name="update-x",
                    verdict=UpdateVerdict.REFUSED,
                    detail="Nothing admissible.",
                    in_place_compatible_ref="minds-v0.4.0",
                )
            ),
            (
                WorkspaceUpdateAction.START,
                WorkspaceUpdateAction.SCHEDULE,
                WorkspaceUpdateAction.SKIP,
                WorkspaceUpdateAction.DISMISS_OUTCOME,
            ),
        ),
        # A fresh run would set aside the work a pending decision is about.
        (
            UpdateRunFacts(record=UpdateRunStatus(chat_agent_name="update-x", verdict=UpdateVerdict.NEEDS_DECISION)),
            (WorkspaceUpdateAction.SKIP, WorkspaceUpdateAction.DISMISS_OUTCOME),
        ),
        (
            UpdateRunFacts(activity=UpdateActivity.STALLED, record=UpdateRunStatus(chat_agent_name="update-x")),
            (
                WorkspaceUpdateAction.START,
                WorkspaceUpdateAction.SCHEDULE,
                WorkspaceUpdateAction.SKIP,
                WorkspaceUpdateAction.DISMISS_OUTCOME,
            ),
        ),
        (
            UpdateRunFacts(dispatch_failure=UpdateDispatchFailure(message="Couldn't reach this workspace.")),
            (
                WorkspaceUpdateAction.START,
                WorkspaceUpdateAction.SCHEDULE,
                WorkspaceUpdateAction.SKIP,
                WorkspaceUpdateAction.DISMISS_OUTCOME,
            ),
        ),
        (
            UpdateRunFacts(success_note_version="minds-v0.4.1"),
            (
                WorkspaceUpdateAction.START,
                WorkspaceUpdateAction.SCHEDULE,
                WorkspaceUpdateAction.SKIP,
                WorkspaceUpdateAction.DISMISS_NOTE,
            ),
        ),
    ],
    ids=["verdict", "decision-pending", "stalled", "dispatch-failure", "note"],
)
def test_the_actions_a_handed_over_row_allows_are_the_ones_a_workspace_would_allow_from_the_same_facts(
    run: UpdateRunFacts, expected_actions: tuple[WorkspaceUpdateAction, ...]
) -> None:
    row = _row_state_of(_behind_slices(run=run))

    assert row.state.allowed_actions == expected_actions
    assert row.dispatch_failure == run.dispatch_failure


def test_a_verdict_and_a_note_are_handed_over_on_the_run() -> None:
    record = UpdateRunStatus(
        chat_agent_name="update-x",
        verdict=UpdateVerdict.REFUSED,
        detail="Nothing admissible.",
        in_place_compatible_ref="minds-v0.4.0",
    )

    run = _row_state_of(
        _behind_slices(run=UpdateRunFacts(record=record, success_note_version="minds-v0.3.12"))
    ).state.run

    assert run is not None
    assert (run.verdict, run.verdict_detail, run.in_place_compatible_ref, run.updated_to) == (
        UpdateVerdict.REFUSED,
        "Nothing admissible.",
        "minds-v0.4.0",
        "minds-v0.3.12",
    )


def test_a_note_alone_is_something_of_a_run_to_show() -> None:
    run = _row_state_of(_behind_slices(run=UpdateRunFacts(success_note_version="minds-v0.4.1"))).state.run

    assert run is not None
    assert (run.updated_to, run.chat_agent_name, run.started_at, run.verdict) == ("minds-v0.4.1", "", None, None)


@pytest.mark.parametrize(
    ("recorded_reason", "expected_reason"),
    [
        ("LEASE_HELD", UpdateSkipReason.LEASE_HELD),
        ("", None),
        ("A_REASON_OF_A_LATER_BUILD", None),
    ],
)
def test_an_armed_schedule_is_handed_over_with_its_target_and_the_window_it_may_start_in(
    recorded_reason: str, expected_reason: UpdateSkipReason | None
) -> None:
    schedule = _schedule_record(override_ref="minds-v0.4.2", is_auto_armed=True, last_skip_reason=recorded_reason)

    state = _row_state_of(_behind_slices(schedule=UpdateScheduleFacts(record=schedule))).state

    assert state.schedule is not None
    assert state.schedule.model_dump() == {
        "target_ref": "minds-v0.4.2",
        "override_ref": "minds-v0.4.2",
        "is_auto_armed": True,
        # The record's window is 09:00 to 12:00 UTC, which closed as the clock struck noon.
        "window_opens_at": _NOON + 21 * 3600,
        "window_closes_at": _NOON + 24 * 3600,
        "last_skip_reason": expected_reason,
        "last_skip_code": recorded_reason,
    }
    assert WorkspaceUpdateAction.CANCEL_SCHEDULE in state.allowed_actions


def test_a_schedule_that_follows_the_ceiling_aims_at_it() -> None:
    state = _row_state_of(_behind_slices(schedule=UpdateScheduleFacts(record=_schedule_record()))).state

    assert state.schedule is not None
    assert (state.schedule.target_ref, state.schedule.override_ref) == ("minds-v0.4.1", "")


def test_a_skipped_ceiling_and_a_ceiling_that_is_no_version_cannot_be_skipped() -> None:
    branch_ceiling = UpdateDetectionFacts(
        availability=UpdateAvailability.UNKNOWN,
        unknown_reason=UpdateUnknownReason.NO_APP_VERSION,
        current_version="minds-v0.3.12",
        supported_version="gabriel/some-branch",
        is_readable=True,
    )

    skipped = _row_state_of(_behind_slices(), is_update_skipped=True)
    on_a_branch = _row_state_of(_behind_slices(detected=branch_ceiling))

    assert (skipped.state.is_update_skipped, WorkspaceUpdateAction.SKIP in skipped.state.allowed_actions) == (
        True,
        False,
    )
    assert WorkspaceUpdateAction.SKIP not in on_a_branch.state.allowed_actions
    assert (on_a_branch.availability, on_a_branch.unknown_reason) == (
        UpdateAvailability.UNKNOWN,
        UpdateUnknownReason.NO_APP_VERSION,
    )


_ARMED_FOR_THE_CEILING = UpdateScheduleFacts(record=_schedule_record())
_SIGN_IN_SKIP = UpdateScheduleFacts(record=_schedule_record(last_skip_reason="NEEDS_SIGN_IN"))


@pytest.mark.parametrize(
    ("slices", "is_auto_update_enabled", "is_update_skipped", "will_self_arm"),
    [
        (_behind_slices(), True, False, True),
        (_behind_slices(), False, False, False),
        (
            _behind_slices(
                detected=UpdateDetectionFacts(
                    availability=UpdateAvailability.SECURITY_UPDATE, supported_version="minds-v0.4.1", is_readable=True
                )
            ),
            True,
            False,
            True,
        ),
        # A patch is never armed for, and neither is a workspace the last sweep could not read.
        (
            _behind_slices(
                detected=UpdateDetectionFacts(
                    availability=UpdateAvailability.PATCH_AVAILABLE, supported_version="minds-v0.4.1", is_readable=True
                )
            ),
            True,
            False,
            False,
        ),
        (
            _behind_slices(
                detected=UpdateDetectionFacts(
                    availability=UpdateAvailability.OUT_OF_DATE, supported_version="minds-v0.4.1", is_readable=False
                )
            ),
            True,
            False,
            False,
        ),
        (_behind_slices(run=UpdateRunFacts(is_sign_in_refused=True)), True, False, False),
        (_behind_slices(schedule=_SIGN_IN_SKIP), True, False, False),
        # A skipped release is not armed, but a schedule armed since the skip stands.
        (_behind_slices(), True, True, False),
        (_behind_slices(schedule=_ARMED_FOR_THE_CEILING), True, True, True),
        (
            _behind_slices(run=UpdateRunFacts(dispatch_failure=UpdateDispatchFailure(message="Couldn't schedule."))),
            True,
            False,
            False,
        ),
        # A release a run already went out for is not armed again; an earlier one's run does not hold this one back.
        (_behind_slices(schedule=UpdateScheduleFacts(last_dispatch=_dispatch_to("minds-v0.4.1"))), True, False, False),
        (_behind_slices(schedule=UpdateScheduleFacts(last_dispatch=_dispatch_to("minds-v0.4.0"))), True, False, True),
    ],
    ids=[
        "behind",
        "auto-update-off",
        "security-update",
        "patch",
        "unread",
        "sign-in-refused",
        "sign-in-skip",
        "skipped",
        "skipped-but-armed",
        "dispatch-failure",
        "already-dispatched",
        "earlier-release-dispatched",
    ],
)
def test_a_handed_over_row_says_whether_the_backend_is_about_to_arm_its_update(
    slices: UpdateRowSlices, is_auto_update_enabled: bool, is_update_skipped: bool, will_self_arm: bool
) -> None:
    row = _row_state_of(slices, is_auto_update_enabled=is_auto_update_enabled, is_update_skipped=is_update_skipped)

    assert row.state.will_self_arm is will_self_arm


def test_the_store_hands_over_the_slices_it_keeps_and_its_own_composed_state_leaves_self_arming_unsaid(
    tmp_path: Path,
) -> None:
    store, agent_id = _out_of_date_store(tmp_path)
    store.record_schedule(agent_id, schedule=_schedule_record(), last_dispatch=None, is_signed_in=None)
    store.observe_run_record(agent_id, _run_record(chat="update-x"))

    slices = store.facts_snapshot()[str(agent_id)].row_slices

    assert slices is not None
    assert (slices.detected.current_version, slices.run.record.chat_agent_name, slices.run.activity) == (
        "minds-v0.3.12",
        "update-x",
        UpdateActivity.RUNNING,
    )
    assert slices.schedule.record is not None and slices.schedule.record.ceiling_ref == "minds-v0.4.1"
    assert store.get(agent_id).will_self_arm is False


_ENABLED = AutoUpdatePolicy(is_enabled=True, skipped_target_ref="")


def _offered_state(**overrides: object) -> UiWorkspaceUpdate:
    fields: dict[str, object] = {
        "availability": UpdateAvailability.OUT_OF_DATE,
        "current_version": "minds-v0.3.12",
        "supported_version": "minds-v0.4.1",
        "activity": UpdateActivity.IDLE,
    }
    fields.update(overrides)
    return UiWorkspaceUpdate.model_validate(fields)


@pytest.mark.parametrize(
    ("state", "policy", "is_armed"),
    [
        (_offered_state(), _ENABLED, True),
        (_offered_state(), AutoUpdatePolicy(is_enabled=False, skipped_target_ref=""), False),
        # A workspace the sweep has not read is not a positive read: it may be current.
        (_offered_state(availability=UpdateAvailability.UNKNOWN, current_version=""), _ENABLED, False),
        # A patch rides along with the next minor release.
        (_offered_state(availability=UpdateAvailability.PATCH_AVAILABLE), _ENABLED, False),
        (_offered_state(is_scheduled=True), _ENABLED, False),
        (_offered_state(activity=UpdateActivity.RUNNING), _ENABLED, False),
        (_offered_state(verdict=UpdateVerdict.NEEDS_DECISION, is_decision_pending=True), _ENABLED, False),
        (_offered_state(), AutoUpdatePolicy(is_enabled=True, skipped_target_ref="minds-v0.4.1"), False),
        # A release skipped earlier does not hold back a newer one.
        (_offered_state(), AutoUpdatePolicy(is_enabled=True, skipped_target_ref="minds-v0.4.0"), True),
        # A run that failed after its lead's best effort is not retried unwatched.
        (_offered_state(verdict=UpdateVerdict.STUCK, chat_agent_name="update-to-minds-v0-4-1"), _ENABLED, False),
        # So is one that stalled with no verdict, which every surface reports as failed.
        (_offered_state(activity=UpdateActivity.STALLED, chat_agent_name="update-to-minds-v0-4-1"), _ENABLED, False),
    ],
)
@pytest.mark.witnesses("workspace-updates.arms-behind-workspaces")
@pytest.mark.witnesses("workspace-updates.skip-this-update", partial="the arming decision only")
def test_auto_update_arms_only_a_minor_release_behind_with_nothing_in_the_way(
    state: UiWorkspaceUpdate, policy: AutoUpdatePolicy, is_armed: bool
) -> None:
    assert should_auto_arm(state, policy, "minds-v0.4.1", last_dispatch=None) is is_armed


@pytest.mark.witnesses(
    "workspace-updates.failed-run-not-rescheduled",
    partial="the auto-update half; not what the app says once dismissed, nor updating by hand",
)
@pytest.mark.parametrize("is_stalled", (False, True))
def test_auto_update_retries_a_failed_release_only_once_a_newer_one_is_out(tmp_path: Path, is_stalled: bool) -> None:
    """Reading the failure dismisses it from the row; the attempt is still on record, so dismissing re-arms nothing."""
    store, agent_id = _out_of_date_store(tmp_path)
    chat = "update-to-minds-v0-4-1"
    if is_stalled:
        store.observe_run_record(agent_id, _run_record(chat=chat))
        store.set_activity(agent_id, UpdateActivity.STALLED)
    else:
        store.observe_run_record(agent_id, _run_record(chat=chat, verdict=UpdateVerdict.STUCK))
    dispatch = _dispatch_to("minds-v0.4.1", chat)
    store.record_schedule(agent_id, schedule=None, last_dispatch=dispatch, is_signed_in=None)
    assert should_auto_arm(store.get(agent_id), _ENABLED, "minds-v0.4.1", dispatch) is False

    store.dismiss_run_outcome(agent_id)
    # The sweep re-reads the record after the dismissal.
    store.observe_run_record(agent_id, _run_record(chat=chat, verdict=None if is_stalled else UpdateVerdict.STUCK))
    dismissed = store.get(agent_id)
    assert dismissed.verdict is None and dismissed.activity is not UpdateActivity.STALLED
    # The handed-over row does not say the release is about to be armed, so the app says the workspace is behind.
    slices = store.facts_snapshot()[str(agent_id)].row_slices
    assert slices is not None
    assert _row_state_of(slices, is_auto_update_enabled=True).state.will_self_arm is False

    assert should_auto_arm(dismissed, _ENABLED, "minds-v0.4.1", dispatch) is False
    assert should_auto_arm(dismissed, _ENABLED, "minds-v0.4.2", dispatch) is True


def test_auto_update_holds_back_a_shown_failure_the_last_dispatch_did_not_make() -> None:
    failed = _offered_state(verdict=UpdateVerdict.REFUSED, chat_agent_name="update-by-hand")

    assert should_auto_arm(failed, _ENABLED, "minds-v0.4.2", _dispatch_to("minds-v0.4.1")) is False


@pytest.mark.parametrize(
    "state",
    (
        _offered_state(),
        _offered_state(verdict=UpdateVerdict.STUCK, chat_agent_name="update-to-minds-v0-4-1"),
    ),
    ids=("dismissed", "failure-shown"),
)
def test_auto_update_arms_the_release_on_offer_after_a_run_to_a_version_the_user_named(
    state: UiWorkspaceUpdate,
) -> None:
    assert should_auto_arm(state, _ENABLED, "minds-v0.4.1", _dispatch_to("minds-v0.3.15")) is True


def _run_chat_detector(
    tmp_path: Path,
    concurrency_group: ConcurrencyGroup,
    agent_id: AgentId,
    store: WorkspaceUpdateStateStore,
    read_run_chat_id: Callable[[], str],
) -> WorkspaceUpdateDetector:
    """A sweep of ``agent_id`` whose read finds a STUCK run under a chat the last dispatch does not name."""
    resolver = _WorkspacesResolver(url_by_agent_and_service={}, host_state_by_agent={agent_id: HostState.RUNNING})
    return _detector(
        tmp_path,
        resolver,
        _VersionReadingMngrCaller(version_by_agent={str(agent_id): "minds-v0.3.12"}),
        concurrency_group,
        store=store,
        read_update_facts=lambda _agent_id, _is_sign_in_checked: UpdateWorkspaceFacts(
            schedule=None,
            run_status=_run_record(chat="update-self-1330f8", verdict=UpdateVerdict.STUCK),
            last_dispatch=_dispatch_to("minds-v0.4.1"),
            run_chat_id=read_run_chat_id(),
            is_signed_in=None,
        ),
    )


@pytest.mark.witnesses(
    "workspace-updates.chat-pointed-at-only-when-known",
    partial="the app's record of the chat only, not the titlebar and Updates tab wording",
)
def test_the_sweep_gives_a_run_the_chat_the_workspace_found_for_it_until_that_chat_is_gone(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """A run started by hand has no dispatch to name its chat, so the workspace's listing does."""
    agent_id = AgentId.generate()
    store = make_update_state_store(tmp_path)
    run_chat_ids = ["agent-by-hand", ""]
    detector = _run_chat_detector(tmp_path, root_concurrency_group, agent_id, store, lambda: run_chat_ids[0])

    detector.run_pass()
    assert store.get(agent_id).chat_agent_id == "agent-by-hand"

    run_chat_ids.pop(0)
    detector.run_pass()
    state = store.get(agent_id)
    assert (state.verdict, state.chat_agent_id, state.is_chat_gone) == (UpdateVerdict.STUCK, "", True)


@pytest.mark.parametrize("earlier_run_chat_id", ("agent-earlier", ""))
def test_the_sweep_leaves_an_in_flight_runs_chat_alone_while_the_run_record_is_an_earlier_runs(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup, earlier_run_chat_id: str
) -> None:
    """Until a dispatched run's agent writes its record, the workspace's lookup is of the earlier run's chat."""
    agent_id = AgentId.generate()
    store = make_update_state_store(tmp_path)
    assert store.try_begin_run(agent_id, target_override="")
    store.adopt_dispatched_chat(agent_id, chat_agent_name="update-to-minds-v0-4-1", chat_agent_id="agent-pressed")
    detector = _run_chat_detector(tmp_path, root_concurrency_group, agent_id, store, lambda: earlier_run_chat_id)

    detector.run_pass()

    state = store.get(agent_id)
    assert (state.activity, state.chat_agent_id, state.is_chat_gone) == (
        UpdateActivity.RUNNING,
        "agent-pressed",
        False,
    )


@pytest.mark.witnesses("workspace-updates.arms-behind-workspaces")
@pytest.mark.witnesses("workspace-updates.stopped-workspace-not-updated", partial="the row while stopped")
def test_the_sweep_arms_a_behind_workspace_under_auto_update_and_shows_a_stopped_one_unscheduled(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    behind_id = AgentId.generate()
    stopped_id = AgentId.generate()
    resolver = _WorkspacesResolver(
        url_by_agent_and_service={},
        host_state_by_agent={behind_id: HostState.RUNNING, stopped_id: HostState.STOPPED},
    )
    caller = _VersionReadingMngrCaller(version_by_agent={str(behind_id): "minds-v0.3.12"})
    armed: list[AgentId] = []
    store = make_update_state_store(tmp_path)
    store.record_schedule(stopped_id, schedule=_schedule_record(), last_dispatch=None, is_signed_in=None)
    detector = _detector(
        tmp_path,
        resolver,
        caller,
        root_concurrency_group,
        store=store,
        read_update_facts=lambda _agent_id, _is_sign_in_checked: UpdateWorkspaceFacts(
            schedule=None, run_status=None, last_dispatch=None, is_signed_in=None
        ),
        auto_update_policy=_ENABLED,
        armed=armed,
    )

    detector.run_pass()

    assert armed == [behind_id]
    assert store.get(stopped_id).is_scheduled is False


@pytest.mark.witnesses("workspace-updates.machine-recreation-not-auto-scheduled")
def test_the_sweep_holds_the_auto_update_arm_until_the_machine_is_read_and_never_arms_one_that_keeps_its_gateway(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """The forward records a machine that keeps its gateway only once it has read it, so until then nothing is armed."""
    agent_id = AgentId.generate()
    resolver = _WorkspacesResolver(url_by_agent_and_service={}, host_state_by_agent={agent_id: HostState.RUNNING})
    caller = _VersionReadingMngrCaller(version_by_agent={str(agent_id): "minds-v0.3.12"})
    armed: list[AgentId] = []
    store = make_update_state_store(tmp_path)
    unread = _detector(
        tmp_path,
        resolver,
        caller,
        root_concurrency_group,
        store=store,
        auto_update_policy=_ENABLED,
        armed=armed,
        machine_unread_agent_ids=frozenset({agent_id}),
    )

    unread.run_pass()
    is_offered_while_unread = store.get(agent_id).is_update_offered
    armed_while_unread = list(armed)
    read_as_keeping_gateway = _detector(
        tmp_path,
        resolver,
        caller,
        root_concurrency_group,
        store=store,
        auto_update_policy=_ENABLED,
        armed=armed,
        machine_recreation_required_agent_ids=frozenset({agent_id}),
    )
    read_as_keeping_gateway.run_pass()

    assert is_offered_while_unread
    assert armed_while_unread == []
    assert store.get(agent_id).availability is UpdateAvailability.NEEDS_RECREATION
    assert armed == []


@pytest.mark.witnesses("workspace-updates.machine-recreation-not-auto-scheduled")
def test_the_sweep_arms_nothing_when_the_forwards_pass_lands_between_its_reads_of_the_machine(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """The forward writes the gateway record and then the finished pass: a pass landing mid-sweep must not pair an
    old gateway reading with a new finished one."""
    agent_id = AgentId.generate()
    resolver = _WorkspacesResolver(url_by_agent_and_service={}, host_state_by_agent={agent_id: HostState.RUNNING})
    caller = _VersionReadingMngrCaller(version_by_agent={str(agent_id): "minds-v0.3.12"})
    armed: list[AgentId] = []
    finished_pass_agent_ids: set[AgentId] = set()

    def read_gateway_record_as_the_pass_lands(read_agent_id: AgentId) -> bool:
        is_recorded_as_keeping_gateway = read_agent_id in finished_pass_agent_ids
        finished_pass_agent_ids.add(read_agent_id)
        return is_recorded_as_keeping_gateway

    detector = _detector(
        tmp_path,
        resolver,
        caller,
        root_concurrency_group,
        auto_update_policy=_ENABLED,
        armed=armed,
        is_machine_recreation_required_for=read_gateway_record_as_the_pass_lands,
        is_machine_read_for=lambda read_agent_id: read_agent_id in finished_pass_agent_ids,
    )

    detector.run_pass()

    assert finished_pass_agent_ids == {agent_id}
    assert armed == []


@pytest.mark.witnesses("workspace-updates.alpha-takes-every-release", partial="the reading and arming only")
def test_the_sweep_offers_and_arms_a_patch_behind_workspace_once_the_app_is_on_alpha(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """The channel is re-read every sweep, so a switch reclassifies a workspace without a restart."""
    agent_id = AgentId.generate()
    resolver = _WorkspacesResolver(url_by_agent_and_service={}, host_state_by_agent={agent_id: HostState.RUNNING})
    caller = _VersionReadingMngrCaller(version_by_agent={str(agent_id): "minds-v0.4.0"})
    armed: list[AgentId] = []
    channels = [ReleaseChannel.STABLE]
    detector = _detector(
        tmp_path,
        resolver,
        caller,
        root_concurrency_group,
        auto_update_policy=_ENABLED,
        armed=armed,
        read_release_channel=lambda: channels[-1],
    )

    detector.run_pass()
    on_stable = detector.store.get(agent_id)
    armed_on_stable = list(armed)
    channels.append(ReleaseChannel.ALPHA)
    detector.run_pass()
    on_alpha = detector.store.get(agent_id)

    assert (on_stable.availability, on_stable.is_update_offered) == (UpdateAvailability.PATCH_AVAILABLE, False)
    assert armed_on_stable == []
    assert (on_alpha.availability, on_alpha.is_update_offered) == (UpdateAvailability.OUT_OF_DATE, True)
    assert armed == [agent_id]


# The kernel axis


def _detect_version(store: WorkspaceUpdateStateStore, agent_id: AgentId, version: str) -> None:
    store.record_detection(
        agent_id,
        detection=UpdateDetection(availability=UpdateAvailability.UP_TO_DATE),
        current_version=version,
        supported_version=version,
        is_readable=True,
    )


def test_a_machine_is_badged_vulnerable_with_the_fix_offered_once_its_template_can_install_it(tmp_path: Path) -> None:
    store = make_update_state_store(tmp_path)
    agent_id = AgentId.generate()
    store.record_kernel_probe(agent_id, transport=KernelProbeTransport.AGENT, probe=VULNERABLE_KERNEL_PROBE)

    _detect_version(store, agent_id, "minds-v0.8.7")
    too_old = store.get(agent_id).kernel
    _detect_version(store, agent_id, "minds-v0.9.1")
    fixable = store.get(agent_id).kernel

    assert too_old.status is KernelSecurityStatus.VULNERABLE
    assert too_old.is_fix_offered is False
    assert fixable.is_fix_offered is True
    assert fixable.running_kernel == "6.12.96+deb13-cloud-arm64"
    assert fixable.fixed_version == "6.12.113-1"


def test_a_machine_the_app_does_not_probe_stays_unknown_with_nothing_offered(tmp_path: Path) -> None:
    store = make_update_state_store(tmp_path)
    agent_id = AgentId.generate()
    _detect_version(store, agent_id, "minds-v0.9.1")

    store.record_kernel_probe(agent_id, transport=None, probe=None)

    kernel = store.get(agent_id).kernel
    assert kernel.status is KernelSecurityStatus.UNKNOWN
    assert kernel.is_fix_offered is False


def test_a_probe_that_did_not_answer_keeps_the_last_reading(tmp_path: Path) -> None:
    store = make_update_state_store(tmp_path)
    agent_id = AgentId.generate()
    store.record_kernel_probe(agent_id, transport=KernelProbeTransport.OUTER, probe=VULNERABLE_KERNEL_PROBE)

    store.record_kernel_probe(agent_id, transport=KernelProbeTransport.OUTER, probe=None)

    assert store.get(agent_id).kernel.status is KernelSecurityStatus.VULNERABLE


def test_the_restart_is_claimed_once_and_its_end_records_the_boot_it_verified(tmp_path: Path) -> None:
    store = make_update_state_store(tmp_path)
    agent_id = AgentId.generate()
    _detect_version(store, agent_id, "minds-v0.9.1")
    store.record_kernel_probe(agent_id, transport=KernelProbeTransport.AGENT, probe=VULNERABLE_KERNEL_PROBE)

    assert store.try_begin_kernel_fix(agent_id)
    assert not store.try_begin_kernel_fix(agent_id)
    assert store.get(agent_id).kernel.activity is KernelFixActivity.INSTALLING
    store.set_kernel_fix_activity(agent_id, KernelFixActivity.RESTARTING)
    assert store.get(agent_id).is_kernel_fix_in_flight
    store.end_kernel_fix(agent_id, probe=FIXED_KERNEL_PROBE, failure="")

    kernel = store.get(agent_id).kernel
    assert kernel.activity is KernelFixActivity.IDLE
    assert kernel.status is KernelSecurityStatus.FIXED
    assert kernel.is_fix_landed is True
    assert kernel.is_fix_offered is False


def test_a_restart_that_failed_keeps_the_badge_and_says_why(tmp_path: Path) -> None:
    store = make_update_state_store(tmp_path)
    agent_id = AgentId.generate()
    _detect_version(store, agent_id, "minds-v0.9.1")
    store.record_kernel_probe(agent_id, transport=KernelProbeTransport.AGENT, probe=VULNERABLE_KERNEL_PROBE)
    assert store.try_begin_kernel_fix(agent_id)

    store.end_kernel_fix(agent_id, probe=None, failure="Couldn't stop the machine: vm busy")

    kernel = store.get(agent_id).kernel
    assert kernel.status is KernelSecurityStatus.VULNERABLE
    assert kernel.is_fix_offered is True
    assert kernel.failure == "Couldn't stop the machine: vm busy"
    assert kernel.is_fix_landed is False
    # A new press starts clean.
    assert store.try_begin_kernel_fix(agent_id)
    assert store.get(agent_id).kernel.failure == ""


def test_the_restart_and_a_template_run_refuse_to_claim_the_same_row(tmp_path: Path) -> None:
    store = make_update_state_store(tmp_path)
    restarting_id = AgentId.generate()
    updating_id = AgentId.generate()
    assert store.try_begin_kernel_fix(restarting_id)
    assert store.try_begin_run(updating_id, target_override="")

    assert not store.try_begin_run(restarting_id, target_override="")
    assert not store.try_begin_kernel_fix(updating_id)
    store.end_kernel_fix(restarting_id, probe=None, failure="")
    assert store.try_begin_run(restarting_id, target_override="")


def test_a_sweep_landing_mid_restart_leaves_the_restart_alone(tmp_path: Path) -> None:
    store = make_update_state_store(tmp_path)
    agent_id = AgentId.generate()
    store.record_kernel_probe(agent_id, transport=KernelProbeTransport.AGENT, probe=VULNERABLE_KERNEL_PROBE)
    assert store.try_begin_kernel_fix(agent_id)

    store.record_kernel_probe(agent_id, transport=KernelProbeTransport.AGENT, probe=VULNERABLE_KERNEL_PROBE)

    assert store.get(agent_id).kernel.activity is KernelFixActivity.INSTALLING


def test_forgetting_a_workspace_drops_its_kernel_slice(tmp_path: Path) -> None:
    store = make_update_state_store(tmp_path)
    agent_id = AgentId.generate()
    store.record_kernel_probe(agent_id, transport=KernelProbeTransport.AGENT, probe=VULNERABLE_KERNEL_PROBE)

    store.forget(agent_id)

    assert str(agent_id) not in store.snapshot()


class _KernelProbeReads:
    """Records which workspaces the sweep probed, answering each with the same probe."""

    def __init__(self, probe: KernelProbe | None) -> None:
        self.probe = probe
        self.probed: list[tuple[AgentId, KernelProbeTransport]] = []

    def __call__(self, agent_id: AgentId, transport: KernelProbeTransport) -> KernelProbe | None:
        self.probed.append((agent_id, transport))
        return self.probe


@pytest.mark.parametrize(
    ("transport", "host_state", "is_probe_expected"),
    [
        (KernelProbeTransport.AGENT, HostState.RUNNING, True),
        (KernelProbeTransport.OUTER, HostState.RUNNING, True),
        # A stopped machine is never started to be probed.
        (KernelProbeTransport.AGENT, HostState.STOPPED, False),
        (None, HostState.RUNNING, False),
    ],
)
def test_the_sweep_probes_the_kernel_of_a_running_machine_the_app_holds_root_on(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
    transport: KernelProbeTransport | None,
    host_state: HostState,
    is_probe_expected: bool,
) -> None:
    agent_id = AgentId.generate()
    resolver = _WorkspacesResolver(url_by_agent_and_service={}, host_state_by_agent={agent_id: host_state})
    caller = _VersionReadingMngrCaller(version_by_agent={str(agent_id): "minds-v0.9.1"})
    reads = _KernelProbeReads(VULNERABLE_KERNEL_PROBE)
    detector = _detector(
        tmp_path, resolver, caller, root_concurrency_group, kernel_transport=transport, read_kernel_probe=reads
    )

    detector.run_pass()

    assert reads.probed == ([(agent_id, transport)] if is_probe_expected else [])
    kernel = detector.store.get(agent_id).kernel
    assert kernel.status is (KernelSecurityStatus.VULNERABLE if is_probe_expected else KernelSecurityStatus.UNKNOWN)
    assert kernel.is_fix_offered is is_probe_expected


def test_a_kernel_read_holds_between_sweeps_until_the_restart_invalidates_it(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    agent_id = AgentId.generate()
    resolver = _WorkspacesResolver(url_by_agent_and_service={}, host_state_by_agent={agent_id: HostState.RUNNING})
    caller = _VersionReadingMngrCaller(version_by_agent={str(agent_id): "minds-v0.9.1"})
    reads = _KernelProbeReads(VULNERABLE_KERNEL_PROBE)
    detector = _detector(
        tmp_path,
        resolver,
        caller,
        root_concurrency_group,
        kernel_transport=KernelProbeTransport.AGENT,
        read_kernel_probe=reads,
    )

    detector.run_pass()
    detector.run_pass()
    reads.probe = FIXED_KERNEL_PROBE
    detector.invalidate_cached_kernel(agent_id)
    detector.run_pass()

    assert len(reads.probed) == 2
    assert detector.store.get(agent_id).kernel.status is KernelSecurityStatus.FIXED


# The workspace's own status route

_UPDATE_READ_ROUTE: Final[tuple[str, str]] = ("GET", "/api/workspace/update")
_NOTHING_TO_READ: Final[dict[str, object]] = workspace_update_state_body()


class _ReadsOfUpdateFacts(MutableModel):
    """Stands in for the sweep's read of a workspace's updates, recording who was read."""

    read_agent_ids: list[AgentId] = Field(default_factory=list)

    def __call__(self, agent_id: AgentId, is_sign_in_checked: bool) -> UpdateWorkspaceFacts | None:
        self.read_agent_ids.append(agent_id)
        return _NO_FACTS


class _StoppableWorkspacesResolver(_WorkspacesResolver):
    """Workspaces whose hosts a test stops between two sweeps."""

    _stopped_agent_ids: set[AgentId] = PrivateAttr(default_factory=set)

    def stop(self, agent_id: AgentId) -> None:
        self._stopped_agent_ids.add(agent_id)

    def start(self, agent_id: AgentId) -> None:
        self._stopped_agent_ids.discard(agent_id)

    def list_active_workspace_host_states(self) -> Mapping[AgentId, HostState | None]:
        return {
            agent_id: HostState.STOPPED if agent_id in self._stopped_agent_ids else host_state
            for agent_id, host_state in self.host_state_by_agent.items()
        }


def _forward_of_a_workspace_that_arms_itself(
    update_read: Mapping[str, object] = _NOTHING_TO_READ,
) -> tuple[list[httpx2.Request], ForwardHandler]:
    """The shell of a workspace that holds its own update settings, which answers ``update_read`` to a read of
    its update, and every request it was sent."""
    return routing_workspace_forward(
        {_UPDATE_READ_ROUTE: httpx2.Response(200, json=update_read)},
        status=workspace_status_response(template_ref="minds-v0.3.12", is_holding_update_settings=True),
    )


def _forward_with_changing_status(
    statuses: list[httpx2.Response], answers_by_route: Mapping[tuple[str, str], httpx2.Response]
) -> tuple[list[httpx2.Request], Callable[[httpx2.Request], httpx2.Response]]:
    """A workspace's shell whose status is the last of ``statuses`` at the time it is asked."""
    requests, routed = routing_workspace_forward(answers_by_route)

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path != WORKSPACE_STATUS_PATH:
            return routed(request)
        requests.append(request)
        current = statuses[-1]
        return httpx2.Response(current.status_code, headers=current.headers, content=current.content)

    return requests, handler


def test_the_version_a_workspaces_status_names_is_taken_and_git_is_not_run(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    agent_id = AgentId.generate()
    resolver = _WorkspacesResolver(url_by_agent_and_service={}, host_state_by_agent={agent_id: HostState.RUNNING})
    caller = _VersionReadingMngrCaller(version_by_agent={str(agent_id): "minds-v0.3.12"})
    requests, handler = routing_workspace_forward({}, status=workspace_status_response(template_ref="minds-v0.4.1"))
    detector = _detector(
        tmp_path, resolver, caller, root_concurrency_group, workspace_routes=make_fake_workspace_routes_client(handler)
    )

    detector.run_pass()

    assert detector.store.get(agent_id).current_version == "minds-v0.4.1"
    assert caller.read_agent_ids == []
    # One read decides how the workspace is swept, and one asks its version afresh.
    assert len(requests) == 2


@pytest.mark.parametrize(
    "status_answer",
    [
        # A checkout that names no version, and a shell from before the status route.
        workspace_status_response(template_ref=""),
        httpx2.Response(404, json={"detail": "Not found"}),
    ],
)
def test_a_workspace_whose_status_names_no_version_is_read_with_git(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup, status_answer: httpx2.Response
) -> None:
    agent_id = AgentId.generate()
    resolver = _WorkspacesResolver(url_by_agent_and_service={}, host_state_by_agent={agent_id: HostState.RUNNING})
    caller = _VersionReadingMngrCaller(version_by_agent={str(agent_id): "minds-v0.3.12"})
    _, handler = routing_workspace_forward({}, status=status_answer)
    detector = _detector(
        tmp_path, resolver, caller, root_concurrency_group, workspace_routes=make_fake_workspace_routes_client(handler)
    )

    detector.run_pass()

    assert detector.store.get(agent_id).current_version == "minds-v0.3.12"
    assert caller.read_agent_ids == [str(agent_id)]


# Which workspaces the sweep still arms


def test_a_workspace_that_arms_its_own_updates_is_neither_read_for_arming_nor_armed(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    agent_id = AgentId.generate()
    resolver = _WorkspacesResolver(url_by_agent_and_service={}, host_state_by_agent={agent_id: HostState.RUNNING})
    caller = _VersionReadingMngrCaller(version_by_agent={str(agent_id): "minds-v0.3.12"})
    requests, handler = _forward_of_a_workspace_that_arms_itself()
    reads = _ReadsOfUpdateFacts()
    armed: list[AgentId] = []
    detector = _detector(
        tmp_path,
        resolver,
        caller,
        root_concurrency_group,
        read_update_facts=reads,
        auto_update_policy=_ENABLED,
        armed=armed,
        workspace_routes=make_fake_workspace_routes_client(handler),
    )

    detector.run_pass()

    assert reads.read_agent_ids == []
    assert armed == []
    assert caller.read_agent_ids == []
    # Nothing is written into the workspace: its status and its update state are read, and that is all.
    assert {request.method for request in requests} == {"GET"}
    assert workspace_route_requests(requests) == [_UPDATE_READ_ROUTE]
    facts = detector.store.facts_snapshot()[str(agent_id)]
    assert facts.row_slices is None
    assert detector.store.get(agent_id).current_version == "minds-v0.3.12"


def test_the_run_of_a_workspace_that_arms_its_own_updates_is_still_seen_by_the_backend(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """The apply window holds recovery back for a run it knows is in flight."""
    agent_id = AgentId.generate()
    resolver = _WorkspacesResolver(url_by_agent_and_service={}, host_state_by_agent={agent_id: HostState.RUNNING})
    caller = _VersionReadingMngrCaller(version_by_agent={})
    run_record = {"chat_agent_name": "update-to-v0.4.1", "started_at": 1_700_000_000.0}
    _, handler = _forward_of_a_workspace_that_arms_itself(workspace_update_state_body(run_record=run_record))
    detector = _detector(
        tmp_path, resolver, caller, root_concurrency_group, workspace_routes=make_fake_workspace_routes_client(handler)
    )

    detector.run_pass()

    assert detector.store.get(agent_id).is_run_in_flight
    assert detector.store.facts_snapshot()[str(agent_id)].row_slices is None


def test_a_workspace_on_a_template_from_before_update_settings_is_still_read_and_armed(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    agent_id = AgentId.generate()
    resolver = _WorkspacesResolver(url_by_agent_and_service={}, host_state_by_agent={agent_id: HostState.RUNNING})
    caller = _VersionReadingMngrCaller(version_by_agent={})
    _, handler = routing_workspace_forward({}, status=workspace_status_response(template_ref="minds-v0.3.12"))
    reads = _ReadsOfUpdateFacts()
    armed: list[AgentId] = []
    detector = _detector(
        tmp_path,
        resolver,
        caller,
        root_concurrency_group,
        read_update_facts=reads,
        auto_update_policy=_ENABLED,
        armed=armed,
        workspace_routes=make_fake_workspace_routes_client(handler),
    )

    detector.run_pass()

    assert reads.read_agent_ids == [agent_id]
    assert armed == [agent_id]
    row_slices = detector.store.facts_snapshot()[str(agent_id)].row_slices
    assert row_slices is not None
    assert row_slices.detected.availability is UpdateAvailability.OUT_OF_DATE


def test_a_workspace_whose_update_gave_it_update_settings_is_handed_to_the_front_end_at_the_next_sweep(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    agent_id = AgentId.generate()
    resolver = _WorkspacesResolver(url_by_agent_and_service={}, host_state_by_agent={agent_id: HostState.RUNNING})
    caller = _VersionReadingMngrCaller(version_by_agent={})
    statuses = [workspace_status_response(template_ref="minds-v0.3.12")]
    _, handler = _forward_with_changing_status(
        statuses, {_UPDATE_READ_ROUTE: httpx2.Response(200, json=_NOTHING_TO_READ)}
    )
    routes = make_fake_workspace_routes_client(handler)
    reads = _ReadsOfUpdateFacts()
    armed: list[AgentId] = []
    detector = _detector(
        tmp_path,
        resolver,
        caller,
        root_concurrency_group,
        read_update_facts=reads,
        auto_update_policy=_ENABLED,
        armed=armed,
        workspace_routes=routes,
    )

    detector.run_pass()
    statuses.append(workspace_status_response(template_ref="minds-v0.4.1", is_holding_update_settings=True))
    # What the landing of an update does: the workspace may serve more than it did.
    routes.forget_status(agent_id)
    detector.invalidate_cached_version(agent_id)
    detector.run_pass()

    assert reads.read_agent_ids == [agent_id]
    assert armed == [agent_id]
    assert detector.store.facts_snapshot()[str(agent_id)].row_slices is None
    assert detector.store.get(agent_id).is_scheduled is False


def test_a_stopped_workspace_keeps_the_way_it_was_last_swept(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    agent_id = AgentId.generate()
    resolver = _StoppableWorkspacesResolver(
        url_by_agent_and_service={}, host_state_by_agent={agent_id: HostState.RUNNING}
    )
    caller = _VersionReadingMngrCaller(version_by_agent={})
    requests, handler = _forward_of_a_workspace_that_arms_itself()
    reads = _ReadsOfUpdateFacts()
    detector = _detector(
        tmp_path,
        resolver,
        caller,
        root_concurrency_group,
        read_update_facts=reads,
        workspace_routes=make_fake_workspace_routes_client(handler),
    )

    detector.run_pass()
    request_count_while_running = len(requests)
    resolver.stop(agent_id)
    detector.run_pass()

    # A stopped workspace is asked nothing, and is not swept the old way for being stopped.
    assert len(requests) == request_count_while_running
    assert reads.read_agent_ids == []
    assert detector.store.facts_snapshot()[str(agent_id)].row_slices is None


def test_a_workspace_that_arms_itself_and_is_stopped_at_the_next_launch_is_still_left_to_the_front_end(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """Handed back to the sweep, its update actions would go to the backend's handlers, which it does not read."""
    agent_id = AgentId.generate()
    caller = _VersionReadingMngrCaller(version_by_agent={})
    requests, handler = _forward_of_a_workspace_that_arms_itself()
    _detector(
        tmp_path,
        _WorkspacesResolver(url_by_agent_and_service={}, host_state_by_agent={agent_id: HostState.RUNNING}),
        caller,
        root_concurrency_group,
        workspace_routes=make_fake_workspace_routes_client(handler),
    ).run_pass()
    request_count_before_the_relaunch = len(requests)
    reads = _ReadsOfUpdateFacts()
    relaunched = _detector(
        tmp_path,
        _WorkspacesResolver(url_by_agent_and_service={}, host_state_by_agent={agent_id: HostState.STOPPED}),
        caller,
        root_concurrency_group,
        read_update_facts=reads,
        workspace_routes=make_fake_workspace_routes_client(handler),
    )

    relaunched.run_pass()

    assert relaunched.store.facts_snapshot()[str(agent_id)].row_slices is None
    assert reads.read_agent_ids == []
    assert len(requests) == request_count_before_the_relaunch


def test_a_workspace_that_arms_itself_and_was_last_read_as_too_new_is_still_left_to_the_front_end_at_the_next_launch(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """A status that is too new names no operation, which is not the workspace saying it holds no update settings."""
    agent_id = AgentId.generate()
    caller = _VersionReadingMngrCaller(version_by_agent={})
    running = _WorkspacesResolver(url_by_agent_and_service={}, host_state_by_agent={agent_id: HostState.RUNNING})
    _, arming_handler = _forward_of_a_workspace_that_arms_itself()
    _detector(
        tmp_path,
        running,
        caller,
        root_concurrency_group,
        workspace_routes=make_fake_workspace_routes_client(arming_handler),
    ).run_pass()
    _, too_new_handler = too_new_workspace_forward()
    _detector(
        tmp_path,
        running,
        caller,
        root_concurrency_group,
        workspace_routes=make_fake_workspace_routes_client(too_new_handler),
    ).run_pass()
    reads = _ReadsOfUpdateFacts()
    requests, stopped_handler = too_new_workspace_forward()
    relaunched = _detector(
        tmp_path,
        _WorkspacesResolver(url_by_agent_and_service={}, host_state_by_agent={agent_id: HostState.STOPPED}),
        caller,
        root_concurrency_group,
        read_update_facts=reads,
        workspace_routes=make_fake_workspace_routes_client(stopped_handler),
    )

    relaunched.run_pass()

    assert relaunched.store.facts_snapshot()[str(agent_id)].row_slices is None
    assert reads.read_agent_ids == []
    assert requests == []


def test_a_facts_cache_that_cannot_be_written_does_not_end_the_pass_of_a_workspace_that_arms_itself(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    agent_id = AgentId.generate()
    # A file where the cache's directory would be: no record can be written under it.
    not_a_directory = tmp_path / "not_a_directory"
    not_a_directory.write_text("")
    _, handler = _forward_of_a_workspace_that_arms_itself()
    detector = _detector(
        tmp_path,
        _WorkspacesResolver(url_by_agent_and_service={}, host_state_by_agent={agent_id: HostState.RUNNING}),
        _VersionReadingMngrCaller(version_by_agent={}),
        root_concurrency_group,
        store=make_update_state_store(
            tmp_path, facts_cache=WorkspaceFactsCache(records_dir=not_a_directory / "workspace_facts_cache")
        ),
        workspace_routes=make_fake_workspace_routes_client(handler),
    )

    detector.run_pass()

    assert detector.store.facts_snapshot()[str(agent_id)].row_slices is None
    assert detector.store.get(agent_id).current_version == "minds-v0.3.12"


def test_a_workspace_that_stopped_arming_itself_is_handed_over_again_at_the_next_launch(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    agent_id = AgentId.generate()
    caller = _VersionReadingMngrCaller(version_by_agent={})
    statuses = [workspace_status_response(template_ref="minds-v0.3.12", is_holding_update_settings=True)]
    _, handler = _forward_with_changing_status(
        statuses, {_UPDATE_READ_ROUTE: httpx2.Response(200, json=_NOTHING_TO_READ)}
    )
    routes = make_fake_workspace_routes_client(handler)
    detector = _detector(
        tmp_path,
        _WorkspacesResolver(url_by_agent_and_service={}, host_state_by_agent={agent_id: HostState.RUNNING}),
        caller,
        root_concurrency_group,
        workspace_routes=routes,
    )
    detector.run_pass()
    # Its status names the operation no more: it was put back on an older template.
    statuses.append(workspace_status_response(template_ref="minds-v0.3.12"))
    routes.forget_status(agent_id)
    detector.run_pass()
    relaunched = _detector(
        tmp_path,
        _WorkspacesResolver(url_by_agent_and_service={}, host_state_by_agent={agent_id: HostState.STOPPED}),
        caller,
        root_concurrency_group,
        workspace_routes=make_fake_workspace_routes_client(handler),
    )

    relaunched.run_pass()

    assert relaunched.store.facts_snapshot()[str(agent_id)].row_slices is not None


def test_a_workspace_whose_shell_fails_its_status_keeps_the_way_it_was_last_swept(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    agent_id = AgentId.generate()
    resolver = _WorkspacesResolver(url_by_agent_and_service={}, host_state_by_agent={agent_id: HostState.RUNNING})
    caller = _VersionReadingMngrCaller(version_by_agent={})
    _requests, serving = _forward_of_a_workspace_that_arms_itself()
    is_shell_failing = [False]

    def handler(request: httpx2.Request) -> httpx2.Response:
        if is_shell_failing[0] and request.url.path == WORKSPACE_STATUS_PATH:
            return httpx2.Response(503, json={"detail": "the shell is restarting"})
        return serving(request)

    routes = make_fake_workspace_routes_client(handler)
    reads = _ReadsOfUpdateFacts()
    detector = _detector(
        tmp_path, resolver, caller, root_concurrency_group, read_update_facts=reads, workspace_routes=routes
    )

    detector.run_pass()
    is_shell_failing[0] = True
    routes.forget_status(agent_id)
    detector.run_pass()

    # A status that failed says nothing of the template: the workspace still arms itself, and is not swept.
    assert reads.read_agent_ids == []
    assert detector.store.facts_snapshot()[str(agent_id)].row_slices is None
    assert detector.store.facts_cache.is_holding_update_settings(agent_id)


def test_a_workspace_too_new_for_this_build_is_asked_for_its_status_and_nothing_else(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    agent_id = AgentId.generate()
    resolver = _WorkspacesResolver(url_by_agent_and_service={}, host_state_by_agent={agent_id: HostState.RUNNING})
    caller = _VersionReadingMngrCaller(version_by_agent={str(agent_id): "minds-v0.3.12"})
    requests, handler = routing_workspace_forward(
        {},
        status=workspace_status_response(
            (), template_ref="minds-v0.3.12", compatibility=SUPPORTED_WORKSPACE_COMPATIBILITY + 1
        ),
    )
    reads = _ReadsOfUpdateFacts()
    armed: list[AgentId] = []
    kernel_probes = _KernelProbeReads(VULNERABLE_KERNEL_PROBE)
    detector = _detector(
        tmp_path,
        resolver,
        caller,
        root_concurrency_group,
        read_update_facts=reads,
        auto_update_policy=_ENABLED,
        armed=armed,
        # The probe of such a machine is a command inside the workspace.
        kernel_transport=KernelProbeTransport.AGENT,
        read_kernel_probe=kernel_probes,
        workspace_routes=make_fake_workspace_routes_client(handler),
    )

    detector.run_pass()

    # It names no operation, as a template too old to have one does, and is still not run the older way.
    assert reads.read_agent_ids == []
    assert armed == []
    assert caller.read_agent_ids == []
    assert kernel_probes.probed == []
    assert workspace_route_requests(requests) == []
    assert detector.store.facts_snapshot()[str(agent_id)].row_slices is None


@pytest.mark.parametrize("was_holding_update_settings", [False, True])
def test_a_workspace_found_too_new_by_the_status_asked_during_a_pass_is_asked_nothing_else(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup, was_holding_update_settings: bool
) -> None:
    agent_id = AgentId.generate()
    resolver = _WorkspacesResolver(url_by_agent_and_service={}, host_state_by_agent={agent_id: HostState.RUNNING})
    caller = _VersionReadingMngrCaller(version_by_agent={str(agent_id): "minds-v0.3.12"})
    # The status the client keeps is from before the workspace was updated by something this app did not see:
    # one from before the workspace held its update settings, or one of a workspace that arms itself.
    statuses = [workspace_status_response((), is_holding_update_settings=was_holding_update_settings)]
    requests, handler = _forward_with_changing_status(statuses, {})
    routes = make_fake_workspace_routes_client(handler)
    reads = _ReadsOfUpdateFacts()
    armed: list[AgentId] = []
    kernel_probes = _KernelProbeReads(VULNERABLE_KERNEL_PROBE)
    detector = _detector(
        tmp_path,
        resolver,
        caller,
        root_concurrency_group,
        read_update_facts=reads,
        auto_update_policy=_ENABLED,
        armed=armed,
        kernel_transport=KernelProbeTransport.AGENT,
        read_kernel_probe=kernel_probes,
        workspace_routes=routes,
    )
    routes.read_status(agent_id)
    statuses.append(too_new_workspace_status_response())

    detector.run_pass()

    assert reads.read_agent_ids == []
    assert armed == []
    assert caller.read_agent_ids == []
    assert kernel_probes.probed == []
    assert workspace_route_requests(requests) == []
    assert routes.is_too_new(agent_id)


def test_a_workspace_found_to_arm_itself_by_the_status_asked_during_a_pass_is_not_swept_in_that_pass(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    agent_id = AgentId.generate()
    resolver = _WorkspacesResolver(url_by_agent_and_service={}, host_state_by_agent={agent_id: HostState.RUNNING})
    caller = _VersionReadingMngrCaller(version_by_agent={str(agent_id): "minds-v0.3.12"})
    # The status the client keeps is from before the workspace moved to a template that holds its own update
    # settings, by something this app did not see.
    statuses = [workspace_status_response(())]
    _requests, handler = _forward_with_changing_status(statuses, {})
    routes = make_fake_workspace_routes_client(handler)
    reads = _ReadsOfUpdateFacts()
    armed: list[AgentId] = []
    detector = _detector(
        tmp_path,
        resolver,
        caller,
        root_concurrency_group,
        read_update_facts=reads,
        auto_update_policy=_ENABLED,
        armed=armed,
        workspace_routes=routes,
    )
    routes.read_status(agent_id)
    statuses.append(workspace_status_response((), is_holding_update_settings=True))

    detector.run_pass()

    # Reading its update facts refreshes its schedule with this app's values, which is the workspace's to arm.
    assert reads.read_agent_ids == []
    assert armed == []
    assert detector.store.facts_snapshot()[str(agent_id)].row_slices is None
    assert detector.store.facts_cache.is_holding_update_settings(agent_id)


def test_a_workspace_whose_status_has_never_answered_is_asked_nothing_else(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    agent_id = AgentId.generate()
    resolver = _WorkspacesResolver(url_by_agent_and_service={}, host_state_by_agent={agent_id: HostState.RUNNING})
    caller = _VersionReadingMngrCaller(version_by_agent={str(agent_id): "minds-v0.3.12"})
    _, handler = routing_workspace_forward({}, status=httpx2.ConnectError("refused"))
    reads = _ReadsOfUpdateFacts()
    armed: list[AgentId] = []
    kernel_probes = _KernelProbeReads(VULNERABLE_KERNEL_PROBE)
    detector = _detector(
        tmp_path,
        resolver,
        caller,
        root_concurrency_group,
        read_update_facts=reads,
        auto_update_policy=_ENABLED,
        armed=armed,
        # The probe of such a machine is a command inside the workspace.
        kernel_transport=KernelProbeTransport.AGENT,
        read_kernel_probe=kernel_probes,
        workspace_routes=make_fake_workspace_routes_client(handler),
    )

    detector.run_pass()

    assert reads.read_agent_ids == []
    assert armed == []
    assert caller.read_agent_ids == []
    assert kernel_probes.probed == []


_STATUS_NOT_SERVING_YET: Final[httpx2.Response] = httpx2.Response(503)


def test_a_workspace_whose_status_had_not_answered_is_handed_to_the_front_end_by_the_early_ask(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    agent_id = AgentId.generate()
    resolver = _WorkspacesResolver(url_by_agent_and_service={}, host_state_by_agent={agent_id: HostState.RUNNING})
    statuses = [_STATUS_NOT_SERVING_YET]
    _, handler = _forward_with_changing_status(
        statuses, {_UPDATE_READ_ROUTE: httpx2.Response(200, json=_NOTHING_TO_READ)}
    )
    detector = _detector(
        tmp_path,
        resolver,
        _VersionReadingMngrCaller(version_by_agent={}),
        root_concurrency_group,
        workspace_routes=make_fake_workspace_routes_client(handler),
    )

    detector.run_pass()
    is_handed_over_before_its_shell_served = detector.store.facts_snapshot()[str(agent_id)].row_slices is None
    statuses.append(workspace_status_response(template_ref="minds-v0.4.1", is_holding_update_settings=True))
    detector.run_unanswered_pass()

    assert not is_handed_over_before_its_shell_served
    assert detector.store.facts_snapshot()[str(agent_id)].row_slices is None
    assert detector.store.get(agent_id).current_version == "minds-v0.4.1"


def test_the_early_ask_asks_nothing_of_a_workspace_whose_status_has_answered(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    agent_id = AgentId.generate()
    resolver = _WorkspacesResolver(url_by_agent_and_service={}, host_state_by_agent={agent_id: HostState.RUNNING})
    requests, handler = routing_workspace_forward({}, status=workspace_status_response(template_ref="minds-v0.3.12"))
    reads = _ReadsOfUpdateFacts()
    detector = _detector(
        tmp_path,
        resolver,
        _VersionReadingMngrCaller(version_by_agent={}),
        root_concurrency_group,
        read_update_facts=reads,
        workspace_routes=make_fake_workspace_routes_client(handler),
    )

    detector.run_pass()
    request_count_after_the_sweep = len(requests)
    detector.run_unanswered_pass()

    assert reads.read_agent_ids == [agent_id]
    assert len(requests) == request_count_after_the_sweep


def test_a_workspace_whose_status_never_answers_is_left_to_the_sweep_after_its_early_asks(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    agent_id = AgentId.generate()
    resolver = _WorkspacesResolver(url_by_agent_and_service={}, host_state_by_agent={agent_id: HostState.RUNNING})
    requests, handler = _forward_with_changing_status([_STATUS_NOT_SERVING_YET], {})
    detector = _detector(
        tmp_path,
        resolver,
        _VersionReadingMngrCaller(version_by_agent={}),
        root_concurrency_group,
        workspace_routes=make_fake_workspace_routes_client(handler),
    )

    detector.run_pass()
    for _ in range(100):
        detector.run_unanswered_pass()
    request_count_once_the_early_asks_ran_out = len(requests)
    detector.run_unanswered_pass()

    # The sweep's own ask, and twenty early ones.
    assert request_count_once_the_early_asks_ran_out == 21
    assert len(requests) == request_count_once_the_early_asks_ran_out


def test_a_workspace_stopped_before_its_status_answered_spends_no_early_asks_and_is_owed_them_once_it_runs_again(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    agent_id = AgentId.generate()
    resolver = _StoppableWorkspacesResolver(
        url_by_agent_and_service={}, host_state_by_agent={agent_id: HostState.RUNNING}
    )
    requests, handler = _forward_with_changing_status([_STATUS_NOT_SERVING_YET], {})
    detector = _detector(
        tmp_path,
        resolver,
        _VersionReadingMngrCaller(version_by_agent={}),
        root_concurrency_group,
        workspace_routes=make_fake_workspace_routes_client(handler),
    )

    detector.run_pass()
    resolver.stop(agent_id)
    for _ in range(100):
        detector.run_unanswered_pass()
    request_count_while_stopped = len(requests)
    resolver.start(agent_id)
    detector.run_pass()
    detector.run_unanswered_pass()

    # Asked once by the first sweep and not again while stopped; then by the next sweep and by an early ask.
    assert request_count_while_stopped == 1
    assert len(requests) == 3


class _ShellNotServingWhenFirstAsked(MutableModel):
    """A workspace's shell that is not serving yet the first time its status is asked for, and names the update
    settings operation every time after."""

    routed: ForwardHandler = Field(description="What answers every route but the status")

    _status_request_count: int = PrivateAttr(default=0)

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        if request.url.path != WORKSPACE_STATUS_PATH:
            return self.routed(request)
        self._status_request_count += 1
        if self._status_request_count == 1:
            return httpx2.Response(_STATUS_NOT_SERVING_YET.status_code)
        return workspace_status_response(template_ref="minds-v0.4.1", is_holding_update_settings=True)


def test_the_sweep_strand_asks_an_unanswered_workspace_again_long_before_the_next_sweep(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    agent_id = AgentId.generate()
    resolver = _WorkspacesResolver(url_by_agent_and_service={}, host_state_by_agent={agent_id: HostState.RUNNING})
    _, routed = routing_workspace_forward({_UPDATE_READ_ROUTE: httpx2.Response(200, json=_NOTHING_TO_READ)})
    detector = _detector(
        tmp_path,
        resolver,
        _VersionReadingMngrCaller(version_by_agent={}),
        root_concurrency_group,
        unanswered_retry_seconds=0.01,
        workspace_routes=make_fake_workspace_routes_client(_ShellNotServingWhenFirstAsked(routed=routed)),
    )

    detector.start()
    try:
        # The next sweep is five minutes off, so only an early ask can find that the status answers now.
        wait_for(
            lambda: detector.store.facts_snapshot().get(str(agent_id)) is not None
            and detector.store.facts_snapshot()[str(agent_id)].row_slices is None,
            error_message="The workspace was not handed to the front end once its status answered",
        )
    finally:
        detector.stop()
