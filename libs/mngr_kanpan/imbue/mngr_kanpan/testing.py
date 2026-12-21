from collections.abc import Mapping
from collections.abc import Sequence
from datetime import datetime
from datetime import timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from loguru import logger

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.interfaces.data_types import AgentDetails
from imbue.mngr.interfaces.data_types import HostDetails
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import AgentLifecycleState
from imbue.mngr.primitives import AgentName
from imbue.mngr.primitives import BackgroundTask
from imbue.mngr.primitives import BackgroundTaskKind
from imbue.mngr.primitives import CommandString
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import HostState
from imbue.mngr.primitives import ProviderInstanceName
from imbue.mngr.primitives import TurnEnd
from imbue.mngr.primitives import WaitingReason
from imbue.mngr_kanpan.data_source import CellDisplay
from imbue.mngr_kanpan.data_source import FieldValue
from imbue.mngr_kanpan.data_sources.github import AdditionalPrReference
from imbue.mngr_kanpan.data_sources.github import PrColorKey
from imbue.mngr_kanpan.data_sources.github import PrField
from imbue.mngr_kanpan.data_sources.github import PrState
from imbue.mngr_kanpan.data_types import AgentBoardEntry
from imbue.mngr_kanpan.data_types import BoardSections
from imbue.mngr_kanpan.data_types import BoardSnapshot
from imbue.mngr_kanpan.data_types import KanpanPluginConfig
from imbue.mngr_kanpan.default_settings import layer_over_default_settings
from imbue.mngr_kanpan.pr_cell import compile_pr_colors
from imbue.mngr_kanpan.primitives import SectionId
from imbue.mngr_kanpan.sections import resolve_board_sections
from imbue.mngr_kanpan.state_cell_config import StateCellConfig
from imbue.mngr_kanpan.state_cell_config import compile_state_cell_config
from imbue.mngr_kanpan.terminal_colors import TerminalColor


def make_host_details(
    provider_name: str = "local",
    host_id: HostId | None = None,
    host_state: HostState | None = None,
) -> HostDetails:
    """Create a minimal HostDetails for testing."""
    return HostDetails(
        id=host_id or HostId.generate(),
        name="test-host",
        provider_name=ProviderInstanceName(provider_name),
        state=host_state,
    )


def make_agent_details(
    name: str = "test-agent",
    state: AgentLifecycleState = AgentLifecycleState.RUNNING,
    work_dir: Path = Path("/tmp/test-work-dir"),
    provider_name: str = "local",
    initial_branch: str | None = None,
    labels: dict[str, str] | None = None,
    plugin: dict[str, Any] | None = None,
    agent_id: AgentId | None = None,
    host_id: HostId | None = None,
    host_state: HostState | None = None,
    turn_end: TurnEnd | None = None,
    background_tasks: Sequence[BackgroundTask] = (),
    create_time: datetime | None = None,
    session_title: str | None = None,
) -> AgentDetails:
    """Create a minimal AgentDetails for testing."""
    return AgentDetails(
        id=agent_id or AgentId.generate(),
        name=AgentName(name),
        type="claude",
        command=CommandString("claude"),
        work_dir=work_dir,
        initial_branch=initial_branch,
        create_time=create_time or datetime.now(tz=timezone.utc),
        start_on_boot=False,
        state=state,
        turn_end=turn_end,
        background_tasks=tuple(background_tasks),
        session_title=session_title,
        host=make_host_details(provider_name, host_id=host_id, host_state=host_state),
        labels=labels or {},
        plugin=plugin or {},
    )


def make_mngr_ctx() -> MngrContext:
    """Create a bare minimal MngrContext for tests that just need the type."""
    return SimpleNamespace()  # ty: ignore[invalid-explicit-return]


def make_mngr_ctx_with_cg(cg: ConcurrencyGroup) -> MngrContext:
    """Create a MngrContext with a ConcurrencyGroup attached."""
    return SimpleNamespace(concurrency_group=cg)  # ty: ignore[invalid-explicit-return]


def make_mngr_ctx_with_config(config: KanpanPluginConfig) -> MngrContext:
    """Create a MngrContext that returns the given KanpanPluginConfig."""
    return SimpleNamespace(get_plugin_config=lambda name, cls: config)  # ty: ignore[invalid-explicit-return]


def make_mngr_ctx_with_profile_dir(profile_dir: Path) -> MngrContext:
    """Create a MngrContext with a profile_dir for field cache tests."""
    return SimpleNamespace(profile_dir=profile_dir)  # ty: ignore[invalid-explicit-return]


def make_pr_field(
    *,
    created: datetime,
    number: int = 1,
    state: PrState = PrState.OPEN,
    is_draft: bool = False,
    head_branch: str = "test-branch",
    additional_prs: tuple[AdditionalPrReference, ...] = (),
) -> PrField:
    """Create a PrField for testing."""
    return PrField(
        number=number,
        title="Test PR",
        state=state,
        url=f"https://github.com/org/repo/pull/{number}",
        head_branch=head_branch,
        is_draft=is_draft,
        additional_prs=additional_prs,
        created=created,
    )


def make_additional_pr(
    number: int, state: PrState = PrState.OPEN, nested_repo: str | None = None, is_draft: bool = False
) -> AdditionalPrReference:
    """Create a reference to an additional PR: on another worktree branch, or in a nested repository."""
    return AdditionalPrReference(
        number=number,
        url=f"https://github.com/{nested_repo or 'org/repo'}/pull/{number}",
        state=state,
        is_draft=is_draft,
        repo=nested_repo,
    )


TEST_BOARD_HOST_ID: HostId = HostId("host-" + "0" * 31 + "d")
TEST_BOARD_SECTION_ID: SectionId = SectionId("STILL_COOKING")


def make_background_tasks(*kinds: BackgroundTaskKind) -> tuple[BackgroundTask, ...]:
    """One background task record per kind, in order, e.g. `task-0` of the first kind."""
    return tuple(BackgroundTask(name=f"task-{index}", kind=kind) for index, kind in enumerate(kinds))


def make_board_entry(
    name: str = "test-agent",
    state: AgentLifecycleState = AgentLifecycleState.RUNNING,
    provider_name: str = "local",
    branch: str | None = None,
    is_muted: bool = False,
    section: SectionId = TEST_BOARD_SECTION_ID,
    fields: Mapping[str, FieldValue] | None = None,
    cells: Mapping[str, CellDisplay] | None = None,
    agent_id: AgentId | None = None,
    host_id: HostId | None = None,
    turn_end: TurnEnd | None = None,
    waiting_reason: WaitingReason | None = None,
    background_tasks: Sequence[BackgroundTask] = (),
    host_state: HostState | None = None,
    labels: Mapping[str, str] | None = None,
    create_time: datetime | None = None,
) -> AgentBoardEntry:
    """Create an AgentBoardEntry for testing, carrying an agent that agrees with it."""
    effective_agent_id = agent_id or AgentId.generate()
    # A fixed default host: tests that model "the same agent across two
    # snapshots" pass the same agent_id and must land on the same instance
    # key. Pass host_id explicitly to model agents on distinct hosts.
    effective_host_id = host_id or TEST_BOARD_HOST_ID
    agent = make_agent_details(
        name=name,
        state=state,
        provider_name=provider_name,
        initial_branch=branch,
        labels=dict(labels or {}),
        plugin={} if waiting_reason is None else {"claude": {"waiting_reason": str(waiting_reason)}},
        agent_id=effective_agent_id,
        host_id=effective_host_id,
        host_state=host_state,
        turn_end=turn_end,
        background_tasks=background_tasks,
        create_time=create_time,
    )
    return AgentBoardEntry(
        agent_id=effective_agent_id,
        host_id=effective_host_id,
        name=AgentName(name),
        agent=agent,
        state=state,
        turn_end=turn_end,
        waiting_reason=waiting_reason,
        background_tasks=tuple(background_tasks),
        host_state=host_state,
        provider_name=ProviderInstanceName(provider_name),
        branch=branch,
        is_muted=is_muted,
        section=section,
        fields=dict(fields or {}),
        cells=dict(cells or {}),
    )


def make_board_snapshot(
    entries: tuple[AgentBoardEntry, ...] = (),
    errors: tuple[str, ...] = (),
    fetch_time_seconds: float = 1.5,
) -> BoardSnapshot:
    """Create a BoardSnapshot for testing."""
    return BoardSnapshot(
        entries=entries,
        errors=errors,
        fetch_time_seconds=fetch_time_seconds,
    )


EXAMPLE_STATE_COLORS: Mapping[str, str] = {
    "PERMISSIONS": "h220",
    "FAILED": "h160",
    "DONE": "h160",
    "RUNNING": "h40",
    "RUNNING_BACKGROUND": "h37",
    "STOPPED": "h244",
}
EXAMPLE_STATE_AGE_COLORS: Mapping[str, str] = {"1m": "h46", "1h": "h34", "1d": "h214", "7d": "h250", "older": "h240"}
EXAMPLE_PR_COLORS: Mapping[str, str] = {"OPEN": "h71", "DRAFT": "", "MERGED": "light magenta", "CLOSED": "dark red"}


def _load_plugin_config(**raw_config: Any) -> KanpanPluginConfig:
    """Raw TOML values over the default settings, as kanpan loads its plugin config at startup."""
    return layer_over_default_settings(KanpanPluginConfig.model_construct(**raw_config))


def make_state_cell_config(**raw_config: Any) -> StateCellConfig:
    """The STATE cell's config from raw TOML values over the default settings, as kanpan compiles it at startup."""
    return compile_state_cell_config(_load_plugin_config(**raw_config))


def make_pr_colors(**raw_config: Any) -> dict[PrColorKey, TerminalColor]:
    """The PRS cell's colors from raw TOML values over the default settings, as kanpan compiles them at startup."""
    return compile_pr_colors(_load_plugin_config(**raw_config))


def make_board_sections(**raw_config: Any) -> BoardSections:
    """The board's sections from raw TOML values over the default settings, as kanpan resolves them at startup."""
    return resolve_board_sections(_load_plugin_config(**raw_config))


def log_error_from_mngr_code(message: str) -> None:
    """Log `message` at ERROR from a module under `imbue`, as mngr's own code does."""
    logger.error(message)
