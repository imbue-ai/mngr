from collections.abc import Sequence
from enum import auto
from pathlib import Path
from typing import Annotated
from typing import Any
from typing import Final
from typing import Literal

from pydantic import Field
from pydantic import SerializeAsAny

from imbue.imbue_common.enums import UpperCaseStrEnum
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.pure import pure
from imbue.mngr.config.data_types import PluginConfig
from imbue.mngr.interfaces.data_types import AgentDetails
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import AgentInstanceKey
from imbue.mngr.primitives import AgentLifecycleState
from imbue.mngr.primitives import AgentName
from imbue.mngr.primitives import BackgroundTask
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import HostState
from imbue.mngr.primitives import ProviderInstanceName
from imbue.mngr.primitives import TurnEnd
from imbue.mngr.primitives import WaitingReason
from imbue.mngr_kanpan.data_source import CellDisplay
from imbue.mngr_kanpan.data_source import FieldValue
from imbue.mngr_kanpan.errors import KanpanError
from imbue.mngr_kanpan.primitives import SectionId
from imbue.mngr_kanpan.terminal_colors import TerminalColor


class KanpanConfigError(KanpanError, ValueError):
    """Raised when kanpan's plugin config holds a value the board cannot run with."""

    ...


# The section an agent lands in when no configured section's rule holds for it.
OTHER_SECTION_ID: Final[SectionId] = SectionId("OTHER")


class BoardSectionConfig(FrozenModel):
    """A board section as configured: the rule that puts an agent in it and the heading it shows under."""

    id: SectionId = Field(description="Name used by `section_order`, header counts and `--format json`")
    title: str = Field(description="Heading text, drawn in `color`")
    subtitle: str = Field(default="", description="Plain text after the title, e.g. `PR merged` in `Done - PR merged`")
    when: str = Field(description="CEL expression over the agent that puts it in this section")
    color: TerminalColor | None = Field(default=None, description="Color of the title; None draws it plain")

    @property
    def label(self) -> str:
        """The heading text without its count, e.g. ``Done - PR merged``."""
        return f"{self.title} - {self.subtitle}" if self.subtitle else self.title


class SectionRule(FrozenModel):
    """A section's `when` expression, compiled."""

    section_id: SectionId = Field(description="Section an agent goes into when the rule holds for it")
    program: Any = Field(description="The compiled CEL program")


class BoardSections(FrozenModel):
    """The board's sections resolved from config: how agents are placed in them, shown, and ordered within them."""

    rules: tuple[SectionRule, ...] = Field(
        description="Section rules in matching priority; an agent takes the first that holds"
    )
    display_order: tuple[SectionId, ...] = Field(description="Sections the board shows, top to bottom")
    section_by_id: dict[SectionId, BoardSectionConfig] = Field(description="Every section, OTHER included")
    sort_keys: tuple[tuple[Any, bool], ...] = Field(
        description="Compiled CEL sort keys, each with whether it sorts descending, that order the rows in a section"
    )


class AgentBoardEntry(FrozenModel):
    """A single agent entry on the kanpan board."""

    agent_id: AgentId = Field(description="Agent ID (unique per host, not globally)")
    host_id: HostId = Field(description="Host the agent runs on")
    name: AgentName = Field(description="Agent name")
    agent: AgentDetails = Field(
        exclude=True,
        description="The agent as `mngr list` reads it, which section rules and the row sort are evaluated against",
    )
    state: AgentLifecycleState = Field(description="Agent lifecycle state")
    turn_end: TurnEnd | None = Field(
        default=None,
        description="How and when the agent's last turn ended, as mngr publishes it; None while a turn is open "
        "or when nothing recorded one",
    )
    waiting_reason: WaitingReason | None = Field(
        default=None,
        description="Why the agent's turn is not progressing, as its agent plugin publishes it in "
        "`plugin.<harness>.waiting_reason`",
    )
    background_tasks: tuple[BackgroundTask, ...] = Field(
        default=(),
        description="The background tasks the agent left running after its turn, as mngr publishes them",
    )
    host_state: HostState | None = Field(default=None, description="State of the agent's host, as mngr publishes it")
    provider_name: ProviderInstanceName = Field(description="Provider instance name")
    work_dir: Path | None = Field(default=None, description="Local work directory (None for remote agents)")
    branch: str | None = Field(default=None, description="Git branch for this agent")
    is_muted: bool = Field(default=False, description="Whether the agent is muted")
    fields: dict[str, SerializeAsAny[FieldValue]] = Field(
        default_factory=dict,
        description="Field values from data sources. SerializeAsAny so model_dump emits each "
        "FieldValue subclass's full payload (incl. its `kind` discriminator) rather than only "
        "the FieldValue base fields.",
    )
    cells: dict[str, CellDisplay] = Field(
        default_factory=dict,
        description="Cell displays keyed by column: each field's `display()` under its field key, and the STATE "
        "cell under `state` on an entry the board shows or prints",
    )
    section: SectionId = Field(
        default=OTHER_SECTION_ID,
        description="Board section this agent belongs to: the first section whose rule holds for it",
    )

    @property
    def instance_key(self) -> AgentInstanceKey:
        """The ``(host, agent)`` coordinate identifying this row's concrete agent instance.

        Marks and mark-driven commands key on this (never the bare agent id):
        the same agent id can exist on multiple hosts (e.g. mid-migration),
        and acting on one row must never touch the other host's instance.
        """
        return AgentInstanceKey.build(self.agent_id, self.host_id)


class BoardSnapshot(FrozenModel):
    """A complete snapshot of the kanpan board state."""

    entries: tuple[AgentBoardEntry, ...] = Field(description="All agent board entries")
    errors: tuple[str, ...] = Field(default=(), description="Errors encountered during fetch")
    fetch_time_seconds: float = Field(description="Time taken to fetch data")


@pure
def group_entries_by_section(
    snapshot: BoardSnapshot,
    section_order: Sequence[SectionId],
) -> list[tuple[SectionId, list[AgentBoardEntry]]]:
    """Group entries by section in display order.

    Sections are returned in ``section_order``; empty sections are omitted, and
    entries within a section keep their snapshot order. Entries whose section is
    not in ``section_order`` are dropped, so the result is what the board shows.
    """
    by_section: dict[SectionId, list[AgentBoardEntry]] = {}
    for entry in snapshot.entries:
        by_section.setdefault(entry.section, []).append(entry)
    return [(section, by_section[section]) for section in section_order if by_section.get(section)]


@pure
def entries_shown_on_board(
    snapshot: BoardSnapshot,
    section_order: Sequence[SectionId],
) -> tuple[AgentBoardEntry, ...]:
    """The entries the board renders, in board order (by section, then snapshot order)."""
    return tuple(entry for _section, entries in group_entries_by_section(snapshot, section_order) for entry in entries)


class DataSourceConfig(FrozenModel):
    """Base configuration for a data source (enable/disable only).

    Used as the base class for source-specific configs (e.g. GitHubDataSourceConfig)
    that add their own fields. User-facing `KanpanPluginConfig.data_sources` stores
    raw dicts because the TOML loader uses ``model_construct`` and each source parses
    its own shape.
    """

    enabled: bool = Field(default=True, description="Whether this data source is enabled")


class CustomCommand(FrozenModel):
    """A user-defined command for the kanpan board.

    The ``kind`` discriminator distinguishes this from the builtin command
    shapes in ``KanpanCommand``; user TOML configs always parse as this
    shape and so cannot reach the builtin-specific dispatch paths
    (``mngr destroy`` for delete, ``git push`` for push).
    """

    kind: Literal["user"] = "user"
    name: str = Field(description="Display name shown in the status bar")
    command: str = Field(
        default="",
        description="Shell command to run. MNGR_AGENT_NAME env var is set to the focused agent's name, and "
        "MNGR_INPUT to the text typed at the prompt (empty when `prompt` is unset).",
    )
    prompt: str = Field(
        default="",
        description="When non-empty, running the command first opens a one-line input using this text as "
        "the caption; the submitted text is passed to the command as the MNGR_INPUT env var. Combined with "
        "`markable`, the input is asked once when x executes and the answer applies to every marked agent.",
    )
    refresh_afterwards: bool = Field(default=False, description="Whether to trigger a board refresh after completion")
    enabled: bool = Field(default=True, description="Whether this command is active")
    markable: bool | str = Field(
        default=False,
        description="If set to anything other than false, pressing the key marks agents for batch execution with x"
        " instead of running immediately."
        " Set to a color name (e.g. 'light red') to customize the mark indicator color.",
    )

    @property
    def is_markable(self) -> bool:
        """Whether pressing the key toggles a mark instead of running the command.

        Any ``markable`` other than ``False`` marks; an empty color string marks too,
        with an empty mark-indicator color.
        """
        return self.markable is not False


class ActionBuiltinRole(UpperCaseStrEnum):
    """Identifies a non-markable builtin action that runs immediately on key press.

    Dispatch in ``_dispatch_command`` uses ``match`` over this enum with
    ``assert_never`` so the type checker flags any missing branch when a
    new action role is added.
    """

    REFRESH = auto()
    MUTE = auto()
    UNMARK = auto()
    EXECUTE = auto()
    SEARCH = auto()


class MarkableBuiltinRole(UpperCaseStrEnum):
    """Identifies a markable builtin whose key press toggles a mark.

    Batch dispatch in ``_submit_batch_item`` uses ``match`` over this enum
    with ``assert_never`` so the type checker flags any missing branch when
    a new markable role is added.
    """

    PUSH = auto()
    DELETE = auto()


class ActionBuiltinCommand(FrozenModel):
    """A non-markable kanpan builtin (refresh, mute, unmark, execute, search).

    Constructed only internally in ``tui._BUILTIN_COMMANDS``. The
    ``markable`` field is not modelled here: by construction these are
    never markable.
    """

    kind: Literal["action_builtin"] = "action_builtin"
    role: ActionBuiltinRole = Field(description="Which action this is; drives dispatch in tui._dispatch_command.")
    name: str = Field(description="Display name shown in the status bar")
    enabled: bool = Field(default=True, description="Whether this builtin is active")


class MarkableBuiltinCommand(FrozenModel):
    """A markable kanpan builtin (push, delete).

    Constructed only internally in ``tui._BUILTIN_COMMANDS``. Markable is a
    required color string by construction; key press toggles a mark, and
    later ``_submit_batch_item`` dispatches based on ``role``.
    """

    kind: Literal["markable_builtin"] = "markable_builtin"
    role: MarkableBuiltinRole = Field(description="Which markable builtin this is; drives batch dispatch.")
    name: str = Field(description="Display name shown in the status bar")
    enabled: bool = Field(default=True, description="Whether this builtin is active")
    markable: str = Field(description="Mark indicator color (e.g. 'light red').")


KanpanCommand = Annotated[CustomCommand | ActionBuiltinCommand | MarkableBuiltinCommand, Field(discriminator="kind")]

# When `staleness_threshold_seconds` is unset, use this fraction of
# `refresh_interval_seconds` so values that weren't updated in the last cycle
# show as stale, but values that were just refreshed within their cycle don't
# briefly grey out near the cycle boundary.
STALENESS_FRACTION_OF_REFRESH_INTERVAL = 0.9

# Short enough that a board left open describes the fleet as it is rather than as the last
# full refresh found it, long enough that the read it costs stays a small share of the time
# the board spends idle.
DEFAULT_LOCAL_REFRESH_INTERVAL_SECONDS = 30.0


class KanpanPluginConfig(PluginConfig):
    """Configuration for the kanpan plugin."""

    commands: dict[str, CustomCommand] = Field(
        default_factory=dict,
        description="Custom commands keyed by their trigger key",
    )
    column_order: list[str] | None = Field(
        default=None,
        description="Display order for columns. Uses field keys from data sources. "
        "Built-in column names: name, state. "
        "Data source field keys: session_title, commits_ahead, pr, ci, conflicts, unresolved, repo_path. "
        "If None, uses the default column order plus any user-configured columns.",
    )
    sections: list[dict[str, Any]] | None = Field(
        default=None,
        description="Board sections, in matching priority: an agent goes into the first section whose `when` CEL "
        "expression holds for it, and into OTHER when none does. Each entry has 'id', 'title' and 'when', and "
        "optionally 'subtitle' and 'color'. If None, takes the list in kanpan's default settings.",
    )
    section_order: list[str] | None = Field(
        default=None,
        description="Display order for board sections, by id; independent of the matching priority `sections` "
        "sets. Sections not listed are hidden, except OTHER, which shows last unless listed. If None, sections "
        "display in the order `sections` lists them, or, when `sections` is unset too, in the order kanpan's "
        "default settings list.",
    )
    sort: str | None = Field(
        default=None,
        description="Order of the rows in each section, as CEL sort keys with `mngr list --sort`'s syntax and "
        "semantics, e.g. 'name asc, create_time desc'. Rows the keys rank equal stay in name order. "
        "If None, sorts by create_time.",
    )
    header_status: str | None = Field(
        default=None,
        description="Text shown at the right of the header, e.g. "
        "'{state == \"RUNNING\"} running / {total}'. Each braced CEL expression renders as the number "
        "of agents the board is showing that it holds for, counted against the same entry shape "
        "`--format json` emits (agent_id, name, state, turn_end, waiting_reason, background_tasks, "
        "host_state, provider_name, work_dir, branch, is_muted, section, fields, cells). That shape is "
        "narrower than what --include sees, so an expression naming anything else (labels, host, age) "
        "matches no agent and stays at zero. '{total}' counts every agent; '{{' and '}}' are literal "
        "braces. Unset (default) shows nothing.",
    )
    state_cell_parts: list[str] | None = Field(
        default=None,
        description="The parts the STATE cell shows after the state word, in cell order: age, waiting_reason, "
        "turn_end, host_state, background_tasks. The age is the word right after the state, so it comes first "
        "when listed; each other part follows ' · '. A part not listed is never shown. If None, takes the list "
        "in kanpan's default settings.",
    )
    state_colors: dict[str, str] | None = Field(
        default=None,
        description="Color of the STATE cell, keyed by a value mngr publishes: a waiting_reason (PERMISSIONS), "
        "a turn_end kind (FAILED) or a state (RUNNING). When several apply to an agent, its waiting_reason "
        "(on a WAITING agent) wins, then its turn_end kind, then its state. A color is anything urwid can draw: "
        "a 16-color name, 'h<n>', '#rgb' or 'g<n>'; '' is the default text color. Merges key by key over the "
        "table in kanpan's default settings; a value no table names is drawn in the default text color.",
    )
    state_age_colors: dict[str, str] | None = Field(
        default=None,
        description="Color of the age in the STATE cell, keyed by upper bounds ('<n>m', '<n>h' or '<n>d') in "
        "increasing order: an age takes the color of the first bound it is under. 'older' colors an age past the "
        "last bound. Colors take the forms state_colors does. Merges key by key over the table in kanpan's "
        "default settings; an age no key covers takes the rest of the cell's color.",
    )
    pr_colors: dict[str, str] | None = Field(
        default=None,
        description="Color of each PR in the PRS cell, keyed by its state: OPEN, DRAFT (an open draft PR), MERGED "
        "or CLOSED. Colors take the forms state_colors does. Merges key by key over the table in kanpan's default "
        "settings; a state no table names is drawn in the default text color.",
    )
    nested_repo_globs: list[str] | None = Field(
        default=None,
        description="Glob patterns, relative to an agent's work dir, of the directories holding other repositories "
        "the agent checked out there. The PRS column also lists the pull requests on those repositories' branches. "
        "An empty list reads none. If None, takes the list in kanpan's default settings.",
    )
    batch_concurrency: Annotated[int, Field(ge=1)] = Field(
        default=4,
        description="How many marked operations `x` runs at once. Marked agents are independent, so "
        "they need not wait for each other -- a command that blocks (e.g. `mngr message` waiting on "
        "an agent to accept) otherwise makes a batch take the sum of its parts. Raise it for more "
        "overlap, or set 1 to run them strictly one at a time.",
    )
    refresh_interval_seconds: Annotated[float, Field(gt=0)] = Field(
        default=600.0,
        description="Seconds between periodic full refreshes (default 10 minutes)",
    )
    local_refresh_interval_seconds: Annotated[float, Field(ge=0)] = Field(
        default=DEFAULT_LOCAL_REFRESH_INTERVAL_SECONDS,
        description="Seconds between periodic local refreshes, which run every local data "
        "source, so `STATE`, `commits_ahead`, label columns and any header count over them stay "
        "current between full refreshes. Remote columns (PR, CI, shell) are carried forward and "
        "keep the full refresh's cadence. A tick that lands while the previous one is still "
        "running is skipped rather than queued, so the interval can be shorter than a refresh "
        "takes. Set 0 to run these only in response to an action. A refresh costs roughly a "
        "second per few dozen agents and is spent whether or not anything changed, so shortening "
        "the interval trades that against how soon the board shows what it did not cause.",
    )
    retry_cooldown_seconds: float = Field(
        default=60.0,
        description="Minimum seconds before retrying after a failed full refresh",
    )
    staleness_threshold_seconds: float | None = Field(
        default=None,
        description="Field values whose `created` timestamp is older than this many seconds "
        "are rendered greyed-out to indicate they may be out of date. "
        "When unset (default), resolves to 90% of `refresh_interval_seconds` so that anything "
        "that wasn't updated in the last refresh cycle shows as stale. Set explicitly to override.",
    )
    data_sources: dict[str, dict[str, Any]] = Field(
        default_factory=dict,
        description="Data source configurations keyed by source name (e.g. 'github', 'repo_paths'). "
        "Each entry is a raw dict -- source-specific fields are parsed by the matching data source.",
    )
    shell_commands: dict[str, dict[str, Any]] = Field(
        default_factory=dict,
        description="Shell command data sources keyed by field key. "
        "Each entry should have 'name', 'header', and 'command' (all str).",
    )

    columns: dict[str, dict[str, Any]] = Field(
        default_factory=dict,
        description="Label-backed columns keyed by field key. "
        "Each entry should have 'header' (str) and optionally 'colors' (dict[str, str]).",
    )
    on_before_refresh: dict[str, Any] = Field(
        default_factory=dict,
        description="[deprecated] Before-refresh hooks - use data sources instead",
    )
    on_after_refresh: dict[str, Any] = Field(
        default_factory=dict,
        description="[deprecated] After-refresh hooks - use data sources instead",
    )

    def check_refresh_intervals(self) -> None:
        """Reject a periodic interval the board's alarm chains could never advance past.

        Plugin config is built with `model_construct`, which skips the bound declared on the
        field, so an out-of-range interval arrives here intact. Both chains re-arm on firing, so
        an alarm that is always due leaves urwid's loop no iteration in which it is idle -- and
        idle is when the screen repaints, so the board pegs a core and freezes. Zero arms no
        alarm at all, which is why the local refresh takes it as the way to ask for none and the
        full refresh, having no such off switch, does not.
        """
        if self.refresh_interval_seconds <= 0:
            raise KanpanConfigError(
                "plugins.kanpan.refresh_interval_seconds must be greater than zero, "
                f"but is {self.refresh_interval_seconds}"
            )
        if self.local_refresh_interval_seconds < 0:
            raise KanpanConfigError(
                "plugins.kanpan.local_refresh_interval_seconds cannot be negative, "
                f"but is {self.local_refresh_interval_seconds}; use 0 to run no periodic local refreshes"
            )

    def effective_staleness_threshold_seconds(self) -> float:
        """Resolved staleness threshold: explicit value, or
        ``STALENESS_FRACTION_OF_REFRESH_INTERVAL * refresh_interval_seconds``.
        """
        if self.staleness_threshold_seconds is not None:
            return self.staleness_threshold_seconds
        return STALENESS_FRACTION_OF_REFRESH_INTERVAL * self.refresh_interval_seconds
