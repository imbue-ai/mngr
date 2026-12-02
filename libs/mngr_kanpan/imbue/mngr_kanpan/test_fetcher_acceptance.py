"""Acceptance tests for fetch_board_snapshot and fetch_local_snapshot.

These tests exercise the full fetch pipeline with real agents created via the
local provider, rather than mocking list_agents.

To run these tests locally:

    just test libs/mngr_kanpan/imbue/mngr_kanpan/test_fetcher_acceptance.py
"""

import os
from collections.abc import Callable
from datetime import datetime
from datetime import timezone
from pathlib import Path
from typing import Any

import pluggy
import pytest
from pydantic import TypeAdapter

from imbue.imbue_common.model_update import to_update
from imbue.mngr import hookimpl
from imbue.mngr.cli.testing import create_test_agent_state
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.config.data_types import ProviderInstanceConfig
from imbue.mngr.hosts.background_tasks import TURN_END_FILE_NAME
from imbue.mngr.hosts.common import get_agent_state_dir_path
from imbue.mngr.hosts.host import Host
from imbue.mngr.interfaces.agent import AgentInterface
from imbue.mngr.interfaces.data_types import AgentDetails
from imbue.mngr.interfaces.host import OnlineHostInterface
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import AgentName
from imbue.mngr.primitives import HostName
from imbue.mngr.primitives import HostState
from imbue.mngr.primitives import ProviderBackendName
from imbue.mngr.primitives import ProviderInstanceName
from imbue.mngr.primitives import TurnEnd
from imbue.mngr.primitives import TurnEndKind
from imbue.mngr.primitives import WaitingReason
from imbue.mngr.providers.local.instance import LOCAL_HOST_NAME
from imbue.mngr.providers.local.instance import LocalProviderInstance
from imbue.mngr_kanpan.data_source import BoolField
from imbue.mngr_kanpan.data_source import FIELD_COMMITS_AHEAD
from imbue.mngr_kanpan.data_source import FIELD_MUTED
from imbue.mngr_kanpan.data_source import FIELD_REPO_PATH
from imbue.mngr_kanpan.data_source import FieldValue
from imbue.mngr_kanpan.data_source import PLUGIN_NAME
from imbue.mngr_kanpan.data_source import is_muted
from imbue.mngr_kanpan.data_source import now_utc
from imbue.mngr_kanpan.data_sources.git_info import CommitsAheadField
from imbue.mngr_kanpan.data_sources.git_info import GitInfoDataSource
from imbue.mngr_kanpan.data_sources.repo_paths import RepoPathField
from imbue.mngr_kanpan.data_sources.repo_paths import RepoPathsDataSource
from imbue.mngr_kanpan.data_types import AgentBoardEntry
from imbue.mngr_kanpan.data_types import BoardSnapshot
from imbue.mngr_kanpan.data_types import KanpanPluginConfig
from imbue.mngr_kanpan.fetcher import FetchResult
from imbue.mngr_kanpan.fetcher import fetch_board_snapshot
from imbue.mngr_kanpan.fetcher import fetch_local_snapshot
from imbue.mngr_kanpan.fetcher import set_agent_mute
from imbue.mngr_kanpan.primitives import SectionId
from imbue.mngr_kanpan.sections import default_board_sections
from imbue.mngr_kanpan.sections import resolve_board_sections


class _FakeRemoteDataSource:
    """A fake remote data source used in fetch_local_snapshot tests."""

    @property
    def name(self) -> str:
        return "fake_remote"

    @property
    def is_remote(self) -> bool:
        return True

    @property
    def columns(self) -> dict[str, str]:
        return {FIELD_REPO_PATH: "FAKE"}

    @property
    def field_types(self) -> dict[str, TypeAdapter[FieldValue]]:
        return {FIELD_REPO_PATH: TypeAdapter(RepoPathField)}

    def compute(
        self,
        agents: tuple[AgentDetails, ...],
        cached_fields: dict[AgentId, dict[str, FieldValue]],
        mngr_ctx: MngrContext,
    ) -> tuple[dict[AgentId, dict[str, FieldValue]], list[str]]:
        return (
            {
                agent.id: {
                    FIELD_REPO_PATH: RepoPathField(
                        path="should/not/appear",
                        created=datetime.now(tz=timezone.utc),
                    )
                }
                for agent in agents
            },
            [],
        )


class _ClockRecordingDataSource:
    """A data source that records when it ran, to order the fetch's own stamps against it."""

    def __init__(self) -> None:
        self.ran_at: datetime | None = None

    @property
    def name(self) -> str:
        return "clock_recording"

    @property
    def is_remote(self) -> bool:
        return False

    @property
    def columns(self) -> dict[str, str]:
        return {}

    @property
    def field_types(self) -> dict[str, TypeAdapter[FieldValue]]:
        return {}

    def compute(
        self,
        agents: tuple[AgentDetails, ...],
        cached_fields: dict[AgentId, dict[str, FieldValue]],
        mngr_ctx: MngrContext,
    ) -> tuple[dict[AgentId, dict[str, FieldValue]], list[str]]:
        self.ran_at = now_utc()
        return ({}, [])


class _PermissionsWaitingReasonPlugin:
    """Publishes every agent as waiting on a permission dialog, in a harness's own `waiting_reason` field."""

    @hookimpl
    def agent_field_generators(
        self,
    ) -> tuple[str, dict[str, Callable[[AgentInterface, OnlineHostInterface], Any]]]:
        return ("test_harness", {"waiting_reason": lambda agent, host: WaitingReason.PERMISSIONS})


@pytest.fixture
def local_host(local_provider: LocalProviderInstance) -> Host:
    """Create a local Host via the local provider."""
    return local_provider.create_host(HostName(LOCAL_HOST_NAME))


@pytest.fixture
def work_dir(tmp_path: Path) -> Path:
    """Create a temporary work directory for agents."""
    d = tmp_path / "work_dir"
    d.mkdir()
    return d


def _read_persisted_mute(agent: AgentInterface) -> bool:
    """Read the mute flag straight from the agent's certified plugin data.

    Deliberately not via a board fetch: a fetch probes each agent's tmux lifecycle,
    which a write-semantics check does not need and which makes it timeout-flaky
    under load.
    """
    return is_muted(agent.get_plugin_data(PLUGIN_NAME))


def _ctx_with_failing_provider(mngr_ctx: MngrContext) -> MngrContext:
    """Return a copy of ``mngr_ctx`` with an extra provider that fails to load.

    The provider references a backend that does not exist, so any attempt to
    instantiate or discover it raises. This stands in for a real provider that
    becomes unreachable during a refresh -- e.g. a remote provider behind a
    flaky network connection -- which is the condition that used to make muted
    agents leak out of the Muted section.
    """
    failing_config = ProviderInstanceConfig(backend=ProviderBackendName("nonexistent-backend-xyz"))
    updated_config = mngr_ctx.config.model_copy_update(
        to_update(
            mngr_ctx.config.field_ref().providers,
            {**mngr_ctx.config.providers, ProviderInstanceName("failing-provider"): failing_config},
        ),
    )
    return mngr_ctx.model_copy_update(to_update(mngr_ctx.field_ref().config, updated_config))


# fetch_board_snapshot


@pytest.mark.acceptance
def test_fetch_board_snapshot_with_no_agents(temp_mngr_ctx: MngrContext) -> None:
    """Board snapshot with no real agents returns an empty snapshot."""
    result = fetch_board_snapshot(temp_mngr_ctx, [], {}, default_board_sections())
    assert isinstance(result, FetchResult)
    assert isinstance(result.snapshot, BoardSnapshot)
    assert result.snapshot.entries == ()
    assert result.cached_fields == {}


@pytest.mark.acceptance
@pytest.mark.tmux
def test_fetch_board_snapshot_real_agent_gets_entry(
    local_host: Host,
    work_dir: Path,
    temp_mngr_ctx: MngrContext,
) -> None:
    """A real agent created via local provider shows up in the board snapshot."""
    create_test_agent_state(local_host, work_dir, "snapshot-agent")
    result = fetch_board_snapshot(temp_mngr_ctx, [], {}, default_board_sections())
    assert isinstance(result.snapshot, BoardSnapshot)
    names = [e.name for e in result.snapshot.entries]
    assert AgentName("snapshot-agent") in names


@pytest.mark.acceptance
@pytest.mark.tmux
def test_fetch_board_snapshot_entry_has_correct_fields(
    local_host: Host,
    work_dir: Path,
    temp_mngr_ctx: MngrContext,
) -> None:
    """Board entry for a real agent has expected field structure."""
    agent = create_test_agent_state(local_host, work_dir, "fields-agent")
    result = fetch_board_snapshot(temp_mngr_ctx, [], {}, default_board_sections())
    entries = {e.name: e for e in result.snapshot.entries}
    entry = entries[AgentName("fields-agent")]
    assert isinstance(entry, AgentBoardEntry)
    assert entry.agent_id == agent.id
    assert FIELD_MUTED in entry.fields
    muted_field = entry.fields[FIELD_MUTED]
    assert isinstance(muted_field, BoolField)
    assert muted_field.value is False
    assert entry.is_muted is False
    assert entry.section == SectionId("STILL_COOKING")


@pytest.mark.acceptance
@pytest.mark.tmux
def test_fetch_board_snapshot_entry_carries_the_state_signals_mngr_published(
    local_host: Host,
    work_dir: Path,
    temp_mngr_ctx: MngrContext,
    plugin_manager: pluggy.PluginManager,
) -> None:
    plugin_manager.register(_PermissionsWaitingReasonPlugin())
    agent = create_test_agent_state(local_host, work_dir, "signals-agent")
    ended_at = datetime(2026, 10, 20, 12, 34, 56, tzinfo=timezone.utc)
    turn_end_path = get_agent_state_dir_path(local_host.host_dir, agent.id) / TURN_END_FILE_NAME
    turn_end_path.write_text(f"ended:{int(ended_at.timestamp())} kind:FAILED native_type:rate_limit\n")

    result = fetch_board_snapshot(temp_mngr_ctx, [], {}, default_board_sections())

    entry = {e.name: e for e in result.snapshot.entries}[AgentName("signals-agent")]
    assert entry.turn_end == TurnEnd(kind=TurnEndKind.FAILED, native_type="rate_limit", ended_at=ended_at)
    assert entry.waiting_reason == WaitingReason.PERMISSIONS
    assert entry.host_state == HostState.RUNNING
    assert entry.background_tasks == ()


@pytest.mark.acceptance
@pytest.mark.tmux
def test_fetch_board_snapshot_with_repo_paths_source(
    local_host: Host,
    work_dir: Path,
    temp_mngr_ctx: MngrContext,
) -> None:
    """RepoPathsDataSource populates repo_path field from agent label."""
    agent = create_test_agent_state(local_host, work_dir, "repo-paths-agent")
    agent.set_labels({"remote": "git@github.com:org/myrepo.git"})
    result = fetch_board_snapshot(temp_mngr_ctx, [RepoPathsDataSource()], {}, default_board_sections())
    entries = {e.name: e for e in result.snapshot.entries}
    entry = entries[AgentName("repo-paths-agent")]
    assert FIELD_REPO_PATH in entry.fields
    repo_field = entry.fields[FIELD_REPO_PATH]
    assert isinstance(repo_field, RepoPathField)
    assert repo_field.path == "org/myrepo"


@pytest.mark.acceptance
@pytest.mark.tmux
def test_fetch_board_snapshot_with_git_info_source(
    local_host: Host,
    temp_git_repo: Path,
    temp_mngr_ctx: MngrContext,
) -> None:
    """GitInfoDataSource populates commits_ahead field from agent work dir."""
    create_test_agent_state(local_host, temp_git_repo, "git-info-agent")
    result = fetch_board_snapshot(temp_mngr_ctx, [GitInfoDataSource()], {}, default_board_sections())
    entries = {e.name: e for e in result.snapshot.entries}
    entry = entries[AgentName("git-info-agent")]
    assert FIELD_COMMITS_AHEAD in entry.fields
    commits_field = entry.fields[FIELD_COMMITS_AHEAD]
    assert isinstance(commits_field, CommitsAheadField)


@pytest.mark.acceptance
@pytest.mark.tmux
def test_fetch_board_snapshot_work_dir_set_for_local_agent(
    local_host: Host,
    work_dir: Path,
    temp_mngr_ctx: MngrContext,
) -> None:
    """Local agent with an existing work_dir has it populated on the board entry."""
    create_test_agent_state(local_host, work_dir, "work-dir-agent")
    result = fetch_board_snapshot(temp_mngr_ctx, [], {}, default_board_sections())
    entries = {e.name: e for e in result.snapshot.entries}
    entry = entries[AgentName("work-dir-agent")]
    assert entry.work_dir == work_dir


@pytest.mark.acceptance
@pytest.mark.tmux
def test_fetch_board_snapshot_cached_fields_updated(
    local_host: Host,
    work_dir: Path,
    temp_mngr_ctx: MngrContext,
) -> None:
    """cached_fields in the result includes fields for the real agent."""
    agent = create_test_agent_state(local_host, work_dir, "cache-agent")
    agent.set_labels({"remote": "git@github.com:org/repo.git"})
    result = fetch_board_snapshot(temp_mngr_ctx, [RepoPathsDataSource()], {}, default_board_sections())
    assert agent.id in result.cached_fields


@pytest.mark.acceptance
@pytest.mark.tmux
def test_fetch_board_snapshot_places_real_agents_by_a_rule_over_the_include_context_and_sorts_them(
    local_host: Host,
    work_dir: Path,
    temp_mngr_ctx: MngrContext,
) -> None:
    create_test_agent_state(local_host, work_dir, "rule-agent-b")
    create_test_agent_state(local_host, work_dir, "rule-agent-a")
    sections = resolve_board_sections(
        KanpanPluginConfig(
            sections=[{"id": "LOCAL", "title": "Local", "when": 'host.provider == "local" && age >= 0.0'}],
            sort="name desc",
        )
    )

    result = fetch_board_snapshot(temp_mngr_ctx, [], {}, sections)

    assert [(entry.name, entry.section) for entry in result.snapshot.entries] == [
        (AgentName("rule-agent-b"), SectionId("LOCAL")),
        (AgentName("rule-agent-a"), SectionId("LOCAL")),
    ]


# fetch_local_snapshot


@pytest.mark.acceptance
@pytest.mark.tmux
def test_fetch_local_snapshot_skips_remote_sources(
    local_host: Host,
    temp_git_repo: Path,
    temp_mngr_ctx: MngrContext,
) -> None:
    """fetch_local_snapshot only runs non-remote data sources.

    GitInfoDataSource (is_remote=False) should run; a fabricated remote source
    should be skipped.
    """
    create_test_agent_state(local_host, temp_git_repo, "git-local-agent")
    result = fetch_local_snapshot(
        temp_mngr_ctx,
        [GitInfoDataSource(), _FakeRemoteDataSource()],
        {},
        default_board_sections(),
    )
    entries = {e.name: e for e in result.snapshot.entries}
    entry = entries[AgentName("git-local-agent")]
    # commits_ahead is from GitInfoDataSource (local), so it should be present
    assert FIELD_COMMITS_AHEAD in entry.fields
    # repo_path would only come from the remote source, so it should be absent
    assert FIELD_REPO_PATH not in entry.fields


# set_agent_mute


@pytest.mark.acceptance
def test_set_agent_mute_writes_the_state_it_is_given(
    local_host: Host,
    work_dir: Path,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each call persists exactly the value it is given, so repeating a call is a no-op, not a flip."""
    agent = create_test_agent_state(local_host, work_dir, "set-mute-agent")

    # A fake `tmux` on PATH records whenever tmux runs. Reading the mute back from disk uses no
    # tmux; a board fetch would. So if the marker file never appears, the read didn't fall back
    # to a board fetch.
    tmux_probe_marker = tmp_path / "tmux_probed"
    fake_bin = tmp_path / "fake_bin"
    fake_bin.mkdir()
    fake_tmux = fake_bin / "tmux"
    fake_tmux.write_text(f'#!/bin/sh\ntouch "{tmux_probe_marker}"\nexit 1\n')
    fake_tmux.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ['PATH']}")

    set_agent_mute(temp_mngr_ctx, agent.id, local_host.id, local_host.provider_instance.name, True)
    assert _read_persisted_mute(agent) is True
    set_agent_mute(temp_mngr_ctx, agent.id, local_host.id, local_host.provider_instance.name, True)
    assert _read_persisted_mute(agent) is True
    set_agent_mute(temp_mngr_ctx, agent.id, local_host.id, local_host.provider_instance.name, False)
    assert _read_persisted_mute(agent) is False

    assert not tmux_probe_marker.exists(), "set/read of persisted mute must not probe tmux (MIND-198)"


@pytest.mark.acceptance
def test_set_agent_mute_touches_only_the_agents_own_provider(
    local_host: Host,
    work_dir: Path,
    temp_mngr_ctx: MngrContext,
) -> None:
    """Muting resolves through the agent's own provider, not a scan of every provider.

    Mute names the exact ``(provider, host, agent)`` instance, so a second, unrelated
    provider that cannot even be constructed is never touched. Were resolution an unscoped
    cross-provider discovery it would build that provider and fail the whole lookup.
    """
    agent = create_test_agent_state(local_host, work_dir, "scoped-mute-agent")
    ctx_with_broken_other_provider = _ctx_with_failing_provider(temp_mngr_ctx)

    set_agent_mute(ctx_with_broken_other_provider, agent.id, local_host.id, local_host.provider_instance.name, True)

    assert _read_persisted_mute(agent) is True


@pytest.mark.acceptance
@pytest.mark.tmux
def test_fetch_board_snapshot_stamps_mute_as_of_the_read_it_started(
    local_host: Host,
    work_dir: Path,
    temp_mngr_ctx: MngrContext,
) -> None:
    """``FIELD_MUTED.created`` marks when the fetch began, not when it built its rows.

    A mute pressed while a fetch is still running has to out-date that fetch's answer, and
    the stamp is the only thing ordering the two. Data sources run after the agent list is
    read and before the rows are built, so one of them running later than the stamp is what
    places the stamp at the start.
    """
    create_test_agent_state(local_host, work_dir, "mute-stamp-agent")
    clock = _ClockRecordingDataSource()
    result = fetch_board_snapshot(temp_mngr_ctx, [clock], {}, default_board_sections())
    entries = {e.name: e for e in result.snapshot.entries}
    muted_field = entries[AgentName("mute-stamp-agent")].fields[FIELD_MUTED]
    assert isinstance(muted_field, BoolField)
    assert clock.ran_at is not None
    assert muted_field.created <= clock.ran_at


@pytest.mark.acceptance
@pytest.mark.tmux
def test_fetch_board_snapshot_muted_agent_in_muted_section(
    local_host: Host,
    work_dir: Path,
    temp_mngr_ctx: MngrContext,
) -> None:
    """A muted agent appears in the MUTED section of the board snapshot."""
    agent = create_test_agent_state(local_host, work_dir, "muted-section-agent")
    set_agent_mute(temp_mngr_ctx, agent.id, local_host.id, local_host.provider_instance.name, True)
    result = fetch_board_snapshot(temp_mngr_ctx, [], {}, default_board_sections())
    entries = {e.name: e for e in result.snapshot.entries}
    entry = entries[AgentName("muted-section-agent")]
    assert entry.is_muted is True
    assert entry.section == SectionId("MUTED")
    muted_field = entry.fields[FIELD_MUTED]
    assert isinstance(muted_field, BoolField)
    assert muted_field.value is True


@pytest.mark.acceptance
@pytest.mark.tmux
def test_fetch_board_snapshot_muted_agent_stays_muted_when_a_provider_fails(
    local_host: Host,
    work_dir: Path,
    temp_mngr_ctx: MngrContext,
) -> None:
    """A muted agent stays in the MUTED section even when a provider fails to load.

    Reproduces the symptom of a transient provider-discovery failure: when a
    provider's discovery fails during a refresh, the muted agent used to lose
    its muted bit and get reclassified by PR state -- landing in PRS_FAILED once
    the GitHub fetch also failed, so it appeared mixed in with the non-muted
    rows. The muted bit now rides on each agent's AgentDetails (via kanpan's
    field generators) and is sourced through ``list_agents``, which tolerates a
    failing provider, so the muted agent must remain in MUTED.
    """
    agent = create_test_agent_state(local_host, work_dir, "muted-despite-failure-agent")
    set_agent_mute(temp_mngr_ctx, agent.id, local_host.id, local_host.provider_instance.name, True)

    failing_ctx = _ctx_with_failing_provider(temp_mngr_ctx)
    result = fetch_board_snapshot(failing_ctx, [], {}, default_board_sections())

    # Sanity-check that the failing provider was actually exercised, so this test
    # genuinely covers the provider-failure path rather than passing vacuously.
    assert any("nonexistent-backend-xyz" in error for error in result.snapshot.errors)

    entries = {e.name: e for e in result.snapshot.entries}
    entry = entries[AgentName("muted-despite-failure-agent")]
    assert entry.is_muted is True
    assert entry.section == SectionId("MUTED")
