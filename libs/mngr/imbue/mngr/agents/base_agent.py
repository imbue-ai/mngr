import fcntl
import json
import shlex
from contextlib import contextmanager
from datetime import datetime
from datetime import timezone
from pathlib import Path
from typing import Any
from typing import Callable
from typing import Final
from typing import Generator
from typing import Mapping
from typing import Sequence
from typing import final
from uuid import uuid4

from loguru import logger
from pydantic import Field
from tenacity import retry
from tenacity import retry_if_exception_type
from tenacity import stop_after_attempt
from tenacity import wait_fixed

from imbue.imbue_common.logging import log_span
from imbue.imbue_common.pure import pure
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.errors import CorruptedAgentDataError
from imbue.mngr.errors import HostConnectionError
from imbue.mngr.errors import MessageLockTimeoutError
from imbue.mngr.errors import SendMessageError
from imbue.mngr.errors import UserInputError
from imbue.mngr.hosts.background_tasks import SESSION_TITLE_RELATIVE_PATH
from imbue.mngr.hosts.background_tasks import build_lifecycle_probe_read_command
from imbue.mngr.hosts.background_tasks import determine_agent_probe_result
from imbue.mngr.hosts.background_tasks import parse_lifecycle_probe_reading
from imbue.mngr.hosts.background_tasks import parse_reported_session_title
from imbue.mngr.hosts.common import check_agent_type_known
from imbue.mngr.hosts.common import find_agent_session_name
from imbue.mngr.hosts.common import find_first_pane_info
from imbue.mngr.hosts.common import get_agent_state_dir_path
from imbue.mngr.hosts.common import get_command_basename
from imbue.mngr.hosts.tmux import AGENT_PANE_ID_OPTION
from imbue.mngr.hosts.tmux import LONG_MESSAGE_THRESHOLD
from imbue.mngr.hosts.tmux import TmuxSessionTarget
from imbue.mngr.hosts.tmux import TmuxWindowTarget
from imbue.mngr.hosts.tmux import capture_tmux_pane_content
from imbue.mngr.hosts.tmux import quote_tmux_text_argument
from imbue.mngr.interfaces.agent import AgentConfigT
from imbue.mngr.interfaces.agent import AgentInterface
from imbue.mngr.interfaces.agent import InteractiveAgentMixin
from imbue.mngr.interfaces.agent import SupportsKeyChordMixin
from imbue.mngr.interfaces.data_types import CommandResult
from imbue.mngr.interfaces.data_types import FileTransferSpec
from imbue.mngr.interfaces.data_types import HostLifecycleSnapshot
from imbue.mngr.interfaces.host import CreateAgentOptions
from imbue.mngr.interfaces.host import OnlineHostInterface
from imbue.mngr.primitives import ActivitySource
from imbue.mngr.primitives import AgentLifecycleState
from imbue.mngr.primitives import CommandString
from imbue.mngr.primitives import LifecycleProbeResult
from imbue.mngr.primitives import RUNNING_AGENT_LIFECYCLE_STATES
from imbue.mngr.primitives import read_checked_out_branch
from imbue.mngr.utils.env_utils import parse_env_file
from imbue.mngr.utils.polling import poll_until

_CAPTURE_PANE_TIMEOUT_SECONDS: Final[float] = 10.0

# Bound on each command a send runs while holding the message lock (the tmux calls, the delivery
# event append). Each answers in milliseconds when healthy; under gVisor a process spawn alone is
# several times slower, so this leaves wide headroom while still turning a wedged tmux server into
# a failed send instead of a lock held forever.
SEND_COMMAND_TIMEOUT_SECONDS: Final[float] = 15.0

_MESSAGE_LOCK_POLL_INTERVAL_SECONDS: Final[float] = 0.05


@pure
def build_clear_pane_modes_tmux_subcommand(target_arg: str) -> str:
    """The tmux subcommand that leaves any pane mode, for chaining ahead of a keystroke write with ``\\;``.

    tmux parses a whole ``\\;`` list before running any of it, and ``copy-mode -q`` only exists
    from tmux 3.2, so a bare ``copy-mode -q`` would make older tmux reject the write chained after
    it. ``if-shell -F`` checks the format inside the same tmux process and parses the inner command
    only when the pane really is in a mode.
    """
    clear_modes = shlex.quote(f"copy-mode -q -t {target_arg}")
    return f"if-shell -F -t {target_arg} '#{{pane_in_mode}}' {clear_modes}"


@pure
def describe_failed_send_command(result: CommandResult, timeout_seconds: float) -> str:
    """Why a send command failed; a local command killed by its timeout leaves no output, so say so."""
    return result.stderr or result.stdout or f"no output (it may have hit the {timeout_seconds:.0f}s timeout)"


def _try_acquire_exclusive_flock(file_descriptor: int) -> bool:
    try:
        fcntl.flock(file_descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def quote_agent_args(agent_args: tuple[str, ...]) -> tuple[str, ...]:
    """Shell-quote raw ``agent_args`` for splicing into a shell-evaluated command.

    ``agent_args`` are raw argv strings (passed after ``--`` and threaded through
    Click as ``click.UNPROCESSED``): the OS shell stripped their quote characters
    when it built argv at invocation time, so each element must be re-quoted before
    it is joined into the (shell-evaluated) launch command. Without this, a value
    containing spaces or shell metacharacters -- e.g. ``--model "Gemini 3.5 Flash
    (Medium)"`` -- word-splits and the ``(`` is parsed as a subshell.

    ``cli_args`` must NOT be passed through here: string-form ``cli_args`` configs
    are split with a quote-preserving (non-POSIX) shlex (see ``split_cli_args_string``)
    and so already arrive shell-safe.
    """
    return tuple(shlex.quote(arg) for arg in agent_args)


def build_stderr_tee_redirect(quoted_log_path: str) -> str:
    """A ``2> ...`` redirection that copies a command's stderr to a log file AND the pane.

    ``quoted_log_path`` is spliced into the shell command verbatim, so it must already be
    shell-safe (``shlex.quote``d, or a double-quoted ``$VAR``-based expression).

    An interactive harness renders its TUI on stdout and reports startup errors and
    crashes on stderr: the file makes those collectable after the fact, and the pane copy
    (``tee``'s ``>&2`` is the pane's stderr, inherited before the redirect applies) is
    where someone looking at a dead agent expects them. Process substitution, rather than
    a pipeline, leaves stdout alone and keeps the command's own exit status, which the
    ``||`` fallback chains depend on.

    ``tee -i`` ignores SIGINT: whether a tty Ctrl-C reaches ``tee`` depends on the pane
    shell's job-control setup, and where it does, a Ctrl-C the harness itself handles
    would otherwise kill ``tee`` and turn the harness's stderr into a broken pipe. The
    log is truncated per launch (no ``-a``), which bounds it without rotation.

    Process substitution is a bash/zsh/ksh feature, not POSIX, so the agent pane's shell
    must be one of those (see ``_build_sourced_launch_steps``). The shell does not wait for
    the substitution to finish, so the last lines can reach the file a moment after the
    command exits; readers that need them promptly should poll.
    """
    return f"2> >(tee -i {quoted_log_path} >&2)"


class BaseAgent(AgentInterface[AgentConfigT]):
    """Concrete agent implementation that stores data on the host filesystem."""

    host: OnlineHostInterface = Field(description="The host this agent runs on (must be online)")
    send_command_timeout_seconds: float = Field(
        default=SEND_COMMAND_TIMEOUT_SECONDS,
        description="Bound on each command a send runs while holding the message lock",
    )

    def get_host(self) -> OnlineHostInterface:
        return self.host

    def assemble_command(
        self,
        host: OnlineHostInterface,
        agent_args: tuple[str, ...],
        command_override: CommandString | None,
        initial_message: str | None = None,
    ) -> CommandString:
        """Assemble the agent command from an optional base plus ``cli_args`` and ``agent_args``.

        The base comes from ``command_override`` if provided, otherwise
        ``agent_config.command`` if set, otherwise nothing. After the base,
        ``cli_args`` and then ``agent_args`` are appended (joined with spaces).
        ``agent_args`` are shell-quoted (they are raw argv); ``cli_args`` and the
        base are left as-is (they arrive already shell-safe). Raises
        ``UserInputError`` if the final command would be empty -- i.e. no base,
        no ``cli_args``, and no ``agent_args``.

        ``initial_message`` is accepted for interface compatibility but is
        not used here. Subclasses that bake the prompt into the command line
        (e.g. streaming headless agents that ``cat`` a staged prompt file)
        should override to consume it; subclasses that deliver the prompt
        some other way, or ignore it entirely, can inherit this no-op.
        """
        if command_override is not None:
            base = str(command_override)
        elif self.agent_config.command is not None:
            base = str(self.agent_config.command)
        else:
            base = None

        parts: list[str] = []
        if base is not None:
            parts.append(base)
        if self.agent_config.cli_args:
            parts.extend(self.agent_config.cli_args)
        # cli_args arrive already shell-safe; agent_args are raw argv and must be quoted
        # (see ``quote_agent_args``). ``mngr_claude`` overrides this method but applies the
        # identical rule via the same helper.
        parts.extend(quote_agent_args(agent_args))

        if not parts:
            raise UserInputError(
                f"Agent type '{self.agent_type}' has no command to run. "
                f"Pass a shell command after `--` "
                f"(e.g. `mngr create foo --type command -- sleep 99999`), "
                f"or set `command = '...'` on a custom `[agent_types.X]` in your config."
            )

        command = CommandString(" ".join(parts))
        logger.trace("Assembled command: {}", command)
        return command

    def upgrade_stored_command(self, command: CommandString) -> CommandString:
        return command

    def _get_agent_dir(self) -> Path:
        """Get the agent's state directory path."""
        return get_agent_state_dir_path(self.host.host_dir, self.id)

    def _get_data_path(self) -> Path:
        """Get the path to the agent's data.json file."""
        return self._get_agent_dir() / "data.json"

    @retry(
        retry=retry_if_exception_type(json.JSONDecodeError),
        stop=stop_after_attempt(3),
        wait=wait_fixed(3),
        reraise=True,
    )
    def _read_data_with_retry(self) -> dict[str, Any]:
        content = self.host.read_text_file(self._get_data_path())
        return json.loads(content)

    def _read_data(self) -> dict[str, Any]:
        """Read the agent's data.json file."""
        try:
            return self._read_data_with_retry()
        except FileNotFoundError:
            return {}
        except json.JSONDecodeError as e:
            raise CorruptedAgentDataError(self.id, self._get_data_path(), e) from e

    def _write_data(self, data: dict[str, Any]) -> None:
        """Write the agent's data.json file and persist to external storage."""
        self.host.write_file(
            self._get_data_path(), json.dumps(data, indent=2).encode(), is_atomic=True, is_durable=True
        )

        # Persist agent data to external storage (e.g., Modal volume)
        self.host.save_agent_data(self.id, data)

    # Certified Field Getters/Setters

    def get_command(self) -> CommandString:
        data = self._read_data()
        cmd = data.get("command")
        return CommandString(cmd) if cmd else CommandString("bash")

    def set_command(self, command: CommandString) -> None:
        data = self._read_data()
        data["command"] = str(command)
        self._write_data(data)

    def get_labels(self) -> dict[str, str]:
        data = self._read_data()
        return data.get("labels", {})

    def set_labels(self, labels: Mapping[str, str]) -> None:
        data = self._read_data()
        data["labels"] = dict(labels)
        self._write_data(data)

    def get_created_branch_name(self) -> str | None:
        data = self._read_data()
        return data.get("created_branch_name")

    def get_checked_out_branch_name(self) -> str | None:
        return read_checked_out_branch(self._read_data())

    def get_is_start_on_boot(self) -> bool:
        data = self._read_data()
        return data.get("start_on_boot", False)

    def set_is_start_on_boot(self, value: bool) -> None:
        data = self._read_data()
        data["start_on_boot"] = value
        self._write_data(data)

    # Interaction

    def is_running(self) -> bool:
        """Check if the agent is currently running by checking lifecycle state."""
        state = self.get_lifecycle_state()
        is_running = state in RUNNING_AGENT_LIFECYCLE_STATES
        logger.trace("Determined agent {} is_running={} (lifecycle_state={})", self.name, is_running, state)
        return is_running

    def get_lifecycle_state(self) -> AgentLifecycleState:
        """Get the lifecycle state of this agent using tmux format variables.

        Collects tmux state and ps output via SSH, then delegates to the shared
        determine_agent_probe_result pure function for the actual state logic.
        """
        return self.probe_lifecycle().state

    @final
    def probe_lifecycle(self) -> LifecycleProbeResult:
        """Get the lifecycle state and the agent's main process PID in one probe.

        Reads the host's tmux panes and process table, then delegates to
        ``probe_lifecycle_from_snapshot``, the method subclasses override (a listing
        calls it directly with a snapshot shared across the host's agents). The PID
        is that of the running agent process (e.g. ``claude``) when the agent is
        RUNNING, RUNNING_BACKGROUND or WAITING, else None. It is a PID in the agent
        host's namespace, so callers watching the process for spontaneous death must
        only do so when that host is the local machine.
        """
        return self.probe_lifecycle_from_snapshot(self.host.read_lifecycle_snapshot())

    def probe_lifecycle_from_snapshot(self, lifecycle_snapshot: HostLifecycleSnapshot | None) -> LifecycleProbeResult:
        """Determine the lifecycle state and PID from a host snapshot.

        A snapshot that could not be read is UNKNOWN, never STOPPED or DONE: a host too loaded
        to answer in time says nothing about whether this agent is still running.
        """
        try:
            readable_snapshot = self._read_snapshot_after_migrating_unnamed_primary_window(lifecycle_snapshot)
            if readable_snapshot is None:
                logger.trace("Determined agent {} lifecycle state: UNKNOWN (tmux panes unreadable)", self.name)
                return LifecycleProbeResult(state=AgentLifecycleState.UNKNOWN)

            work_state = self.host.execute_idempotent_command(
                build_lifecycle_probe_read_command(str(self._get_agent_dir())),
                timeout_seconds=5.0,
            )
            # A read that failed says nothing about whether a turn is open.
            if not work_state.success:
                logger.trace(
                    "Determined agent {} lifecycle state: UNKNOWN (work state unreadable: {})",
                    self.name,
                    work_state.stderr,
                )
                return LifecycleProbeResult(state=AgentLifecycleState.UNKNOWN)
            reading = parse_lifecycle_probe_reading(work_state.stdout)

            expected_process_name = self.get_expected_process_name()
            is_type_known = check_agent_type_known(str(self.agent_type), self.mngr_ctx.config)

            probe = determine_agent_probe_result(
                tmux_info=self._find_primary_pane_info(readable_snapshot),
                is_blocked_on_dialog=self.is_blocked_on_dialog() if reading.is_active else False,
                expected_process_name=expected_process_name,
                ps_output=readable_snapshot.ps_output,
                reading=reading,
                is_agent_type_known=is_type_known,
                alternate_process_name_prefixes=self.alternate_process_name_prefixes,
            )
            logger.trace("Determined agent {} lifecycle state: {} (pid={})", self.name, probe.state, probe.pid)
            return probe
        except HostConnectionError:
            logger.trace("Determined agent {} lifecycle state: UNKNOWN (host connection error)", self.name)
            return LifecycleProbeResult(state=AgentLifecycleState.UNKNOWN)

    def _read_snapshot_after_migrating_unnamed_primary_window(
        self, lifecycle_snapshot: HostLifecycleSnapshot | None
    ) -> HostLifecycleSnapshot | None:
        """The snapshot to read this agent from, re-read once if its pre-upgrade primary window was just renamed.

        A session that exists but has no window by the configured name predates named-window
        targeting; renaming its primary window lets name-based targeting resolve again.
        """
        if lifecycle_snapshot is None or self._find_session_name(lifecycle_snapshot) is None:
            return lifecycle_snapshot
        if self._find_primary_pane_info(lifecycle_snapshot) is not None:
            return lifecycle_snapshot
        if not self._migrate_unnamed_primary_window():
            return lifecycle_snapshot
        return self.host.read_lifecycle_snapshot()

    def _find_session_name(self, lifecycle_snapshot: HostLifecycleSnapshot) -> str | None:
        return find_agent_session_name(lifecycle_snapshot.panes, self.id, self.session_name)

    def _find_primary_pane_info(self, lifecycle_snapshot: HostLifecycleSnapshot) -> str | None:
        """The agent's primary window's ``dead|command|pid``, or None when it has no such window."""
        session_name = self._find_session_name(lifecycle_snapshot)
        if session_name is None:
            return None
        return find_first_pane_info(lifecycle_snapshot.panes, session_name, str(self.tmux_target.window))

    def _migrate_unnamed_primary_window(self) -> bool:
        """One-time migration for in-flight agents created before named-window targeting.

        Agents started before mngr named the primary window (``tmux.primary_window_name``)
        have an unnamed primary window (tmux auto-named it after the running command), so
        targeting it by name misses and every window-targeted op silently fails. When the
        session exists but the by-name probe missed, rename the session's primary (lowest-index)
        window to the configured name so name-based targeting resolves again. This exists ONLY
        to migrate such pre-upgrade sessions; it is not part of normal operation, and a
        correctly-named session never reaches this path (the probe would have hit).

        Selecting the lowest-index window (rather than ``:0`` or the active window) is robust to
        the user's ``base-index`` and to extra mngr windows (ttyd, watchers): the agent always
        runs in the session's first-created window. Runs through the host exec layer, so it works
        on remote hosts too. Returns whether the rename command succeeded.
        """
        session_target = TmuxSessionTarget(session_name=self.session_name)
        quoted_primary_window_name = shlex.quote(self.mngr_ctx.config.tmux.primary_window_name)
        # Guard with has-session so a non-existent session is a no-op, then rename the
        # lowest-index window (the agent's primary window) to the configured name.
        rename_command = (
            f"tmux has-session -t {session_target.as_shell_arg()} 2>/dev/null && "
            f"MNGR_PRIMARY_WINDOW_INDEX=$(tmux list-windows -t {session_target.as_shell_arg()} "
            f"-F '#I' 2>/dev/null | sort -n | head -n 1) && "
            f'tmux rename-window -t {session_target.as_shell_arg()}:"$MNGR_PRIMARY_WINDOW_INDEX" '
            f"{quoted_primary_window_name}"
        )
        result = self.host.execute_idempotent_command(rename_command, timeout_seconds=5.0)
        return result.success

    def get_expected_process_name(self) -> str:
        """Get the expected process name for lifecycle state detection.

        The class's ``fixed_process_name`` when it sets one (for agents launched through a complex
        shell command, e.g. with exports and fallbacks), else the command's first word.
        """
        if self.fixed_process_name is not None:
            return self.fixed_process_name
        return get_command_basename(self.get_command())

    def _check_file_exists(self, path: Path) -> bool:
        """Check if a file exists on the host."""
        try:
            self.host.read_text_file(path)
            return True
        except FileNotFoundError:
            return False

    def get_initial_message(self) -> str | None:
        data = self._read_data()
        return data.get("initial_message")

    def get_resume_message(self) -> str | None:
        data = self._read_data()
        return data.get("resume_message")

    def get_ready_timeout_seconds(self) -> float:
        data = self._read_data()
        stored = data.get("ready_timeout_seconds")
        if stored is None:
            return self.mngr_ctx.config.agent_ready_timeout
        return stored

    @property
    def tmux_target(self) -> TmuxWindowTarget:
        """Structured tmux target for the agent's primary window.

        Pins the named primary window (``tmux.primary_window_name``, default
        ``agent``) because agents run there; using the session without a window
        component selects the *currently active* window, which is wrong when
        additional windows exist (e.g., watchers, ttyd). Targeting by name (not
        ``:0``) keeps this correct regardless of the user's tmux ``base-index``.
        """
        return TmuxWindowTarget(session_name=self.session_name, window=self.mngr_ctx.config.tmux.primary_window_name)

    @contextmanager
    def _message_lock(self, timeout_seconds: float | None = None) -> Generator[None, None, None]:
        """Acquire an exclusive file lock to serialize concurrent message sends.

        Multiple processes (e.g., telegram bot, bootstrap, cron scripts) may call
        ``mngr message`` for the same agent concurrently. Without serialization,
        their tmux send-keys calls can interleave, corrupting the message.

        With ``timeout_seconds`` set, raises ``MessageLockTimeoutError`` if another holder still
        has the lock when it expires; None waits as long as it takes.

        Uses ``flock`` on a lock file in the agent's state directory. Only locks
        for local hosts (where the lock file is on the local filesystem). For
        remote hosts, concurrent sends from the same machine are serialized by
        the remote provider's SSH connection, and concurrent sends from different
        machines are rare enough to not warrant cross-host locking.
        """
        # FIXME: you CAN lock remotely, it's just a little more difficult.
        #  We should fix this both here, and for lock_cooperatively
        if not self.host.is_local:
            yield
            return

        lock_path = self._get_agent_dir() / "message.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with open(lock_path, "w") as lock_file:
            if timeout_seconds is None:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            else:
                is_acquired = poll_until(
                    lambda: _try_acquire_exclusive_flock(lock_file.fileno()),
                    timeout=timeout_seconds,
                    poll_interval=_MESSAGE_LOCK_POLL_INTERVAL_SECONDS,
                )
                if not is_acquired:
                    raise MessageLockTimeoutError(str(self.name), timeout_seconds)
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    @contextmanager
    def hold_message_lock(self, timeout_seconds: float) -> Generator[None, None, None]:
        with self._message_lock(timeout_seconds=timeout_seconds):
            yield

    def wait_for_ready_signal(
        self, is_readiness_awaited: bool, start_action: Callable[[], None], timeout: float | None = None
    ) -> None:
        """Wait for the agent to become ready, executing start_action while listening.

        Can be overridden by agent implementations that support signal-based readiness
        detection (e.g., polling for a marker file, or waiting for a TUI banner).
        Default just runs start_action without waiting for readiness confirmation.

        Implementations that override this should raise AgentStartError if the agent
        doesn't signal readiness within the timeout, and SendMessageError if it cannot
        take input (e.g. a dialog holds it).
        """
        start_action()

    def capture_pane_content(self, include_scrollback: bool = False, window: int | str | None = None) -> str | None:
        """Capture the current tmux pane content for this agent.

        When window is None, captures the agent's primary window (window 0).
        Otherwise, captures the given tmux window (by index or name) in the
        agent's session.

        A named window is captured as WRITTEN, not resolved to the agent's recorded pane: someone
        asking for another window means that window, and handing back the agent's pane instead
        would answer a question they did not ask.
        """
        if window is not None:
            other_window = TmuxWindowTarget(session_name=self.session_name, window=window)
            return self._capture_pane_content(other_window.as_shell_arg(), include_scrollback=include_scrollback)
        return self._capture_pane_content(self.tmux_target, include_scrollback=include_scrollback)

    def _send_target_arg(self, tmux_target: TmuxWindowTarget | str) -> str:
        """The tmux ``-t`` argument every send should use: the agent's own pane, by ID.

        ``session:window`` resolves to whichever pane is ACTIVE, so one split silently delivers
        the message into the new shell instead. The pane ID recorded at session creation is
        unique for that pane's life and fails loudly once it is gone, which is what we want -- a
        misrouted message is far worse than a refused one.

        Falls back to the window target when the option is absent, which is how a session created
        before this existed keeps working.

        Only the agent's own window resolves to a pane. A caller asking about another window --
        `mngr capture -w <window>` -- means that window, and answering with the agent pane would
        show them the wrong thing entirely.

        Resolved per call, and deliberately not memoised on the agent. A session name is reused when an agent restarts -- which the
        chat's Force button does on purpose -- so a remembered ID outlives the pane it names, and
        the next send would type into a pane that no longer exists or into whichever pane
        inherited that ID. Reading it is one tmux call, and that is the price of addressing the
        pane that exists now rather than the one that did.

        A send resolves once and hands the resulting string to every step after it; a string is
        returned unchanged, since it is a target this already resolved.
        """
        if isinstance(tmux_target, str):
            return tmux_target
        session_arg = shlex.quote(f"={tmux_target.session_name}:")
        result = self.host.execute_stateful_command(
            f"tmux show-options -v -t {session_arg} {AGENT_PANE_ID_OPTION}",
            timeout_seconds=self.send_command_timeout_seconds,
        )
        pane_id = result.stdout.strip() if result.success else ""
        return shlex.quote(pane_id) if pane_id else tmux_target.as_shell_arg()

    def _clear_pane_modes(self, target_arg: str) -> None:
        """Leave copy-mode (or any other mode) before typing into the pane.

        tmux modes -- copy, clock, choose-tree, customize -- intercept keys, so ``send-keys`` into
        a pane in one is swallowed entirely. ``paste-buffer`` is NOT, which is what makes this
        nasty rather than merely broken: a long message pastes into the input box and the Enter
        after it disappears, leaving the text sitting there unsent rather than failing.

        Users reach copy-mode by accident constantly -- with ``mouse on``, one wheel-up enters it
        with no obvious indicator. ``copy-mode -q`` clears every mode type in one call. Best
        effort: if it fails, the send that follows will report the real problem.
        """
        self.host.execute_stateful_command(
            f"tmux {build_clear_pane_modes_tmux_subcommand(target_arg)}",
            timeout_seconds=self.send_command_timeout_seconds,
        )

    def _run_send_command(self, command: str, failed_step: str) -> None:
        """Run one command of a send, bounded by ``send_command_timeout_seconds``; raise SendMessageError if it fails."""
        result = self.host.execute_stateful_command(command, timeout_seconds=self.send_command_timeout_seconds)
        if not result.success:
            raise SendMessageError(
                str(self.name),
                f"{failed_step} failed: {describe_failed_send_command(result, self.send_command_timeout_seconds)}",
            )

    def _capture_pane_content(
        self, tmux_target: TmuxWindowTarget | str, include_scrollback: bool = False, include_styles: bool = False
    ) -> str | None:
        """Capture the agent pane's content, returning None on failure.

        Reads the same pane the sends write to. A window target resolves to whichever pane is
        ACTIVE, so after a split this would read the wrong pane -- and every decision built on a
        capture (is a dialog up, did the paste land, is the TUI ready) would be about a shell the
        agent is not in.

        Accepts an already-resolved target so a polling caller can look the pane up once instead
        of once per iteration; a readiness wait can capture sixty times, and resolving inside each
        would triple the round trips it costs.
        """
        return capture_tmux_pane_content(
            self.host,
            self._send_target_arg(tmux_target),
            timeout_seconds=_CAPTURE_PANE_TIMEOUT_SECONDS,
            include_scrollback=include_scrollback,
            include_styles=include_styles,
        )

    def _check_pane_contains(self, tmux_target: TmuxWindowTarget, text: str) -> bool:
        """Check if the pane content contains the given text."""
        content = self._capture_pane_content(tmux_target)
        found = content is not None and text in content
        return found

    # Status (Reported)

    def get_reported_url(self) -> str | None:
        status_path = self._get_agent_dir() / "status" / "url"
        try:
            return self.host.read_text_file(status_path).strip()
        except FileNotFoundError:
            return None

    def get_reported_start_time(self) -> datetime | None:
        status_path = self._get_agent_dir() / "status" / "start_time"
        try:
            content = self.host.read_text_file(status_path).strip()
            return datetime.fromisoformat(content)
        except FileNotFoundError:
            return None

    def get_reported_session_title(self) -> str | None:
        session_title_path = self._get_agent_dir() / SESSION_TITLE_RELATIVE_PATH
        try:
            content = self.host.read_file(session_title_path).decode("utf-8", errors="replace")
        except FileNotFoundError:
            return None
        return parse_reported_session_title(content)

    # Activity

    def get_reported_activity_time(self, activity_type: ActivitySource) -> datetime | None:
        """Return the last activity time using file modification time.

        Activity time is determined by mtime, not by parsing the JSON content.
        This ensures consistency across all activity writers (Python, bash, lua)
        and allows simple scripts to just touch files without writing JSON.
        """
        activity_path = self._get_agent_dir() / "activity" / activity_type.value.lower()
        return self.host.get_file_mtime(activity_path)

    def record_activity(self, activity_type: ActivitySource) -> None:
        """Record activity by writing JSON with timestamp and metadata.

        The JSON contains:
        - time: milliseconds since Unix epoch (int)
        - agent_id: the agent's ID (for debugging)
        - agent_name: the agent's name (for debugging)

        Note: The authoritative activity time is the file's mtime, not the
        JSON content. The JSON is for debugging/auditing purposes.
        """
        activity_path = self._get_agent_dir() / "activity" / activity_type.value.lower()
        now = datetime.now(timezone.utc)
        data = {
            "time": int(now.timestamp() * 1000),
            "agent_id": str(self.id),
            "agent_name": str(self.name),
        }
        self.host.write_text_file(activity_path, json.dumps(data, indent=2))
        logger.trace("Recorded {} activity for agent {}", activity_type, self.name)

    def record_message_delivery_event(self, event_type: str, detail: str) -> None:
        """Append a structured message-delivery event to the agent's events dir.

        Soft delivery states (an unconfirmed relaxed send, pre-existing
        input-box text) are recorded at ``events/messages/events.jsonl`` so
        they are auditable via ``mngr event`` rather than only visible in
        process logs. Failures are logged and swallowed: observability must
        never break a send.
        """
        events_dir = self._get_agent_dir() / "events" / "messages"
        events_path = events_dir / "events.jsonl"
        now = datetime.now(timezone.utc)
        event_line = json.dumps(
            {
                "timestamp": now.strftime("%Y-%m-%dT%H:%M:%S.%f000Z"),
                "type": event_type,
                "event_id": f"evt-{uuid4().hex}",
                "source": "messages",
                "agent_id": str(self.id),
                "agent_name": str(self.name),
                "detail": detail,
            }
        )
        append_command = (
            f"mkdir -p {shlex.quote(str(events_dir))} && "
            f"printf '%s\\n' {shlex.quote(event_line)} >> {shlex.quote(str(events_path))}"
        )
        try:
            result = self.host.execute_stateful_command(
                append_command, timeout_seconds=self.send_command_timeout_seconds
            )
        except (HostConnectionError, TimeoutError) as e:
            # TimeoutError: the remote SSH layer re-raises its socket timeout
            # as-is (see Host.execute_idempotent_command).
            logger.warning("Failed to record message delivery event {}: {}", event_type, e)
            return
        if not result.success:
            logger.warning(
                "Failed to record message delivery event {}: {}", event_type, result.stderr or result.stdout
            )

    # Plugin Data (Certified)

    def get_plugin_data(self, plugin_name: str) -> dict[str, Any]:
        data = self._read_data()
        plugin_data = data.get("plugin", {})
        return plugin_data.get(plugin_name, {})

    def set_plugin_data(self, plugin_name: str, data: dict[str, Any]) -> None:
        agent_data = self._read_data()
        if "plugin" not in agent_data:
            agent_data["plugin"] = {}
        agent_data["plugin"][plugin_name] = data
        self._write_data(agent_data)

    # Plugin Data (Reported)

    def get_reported_plugin_file(self, plugin_name: str, filename: str) -> str:
        plugin_path = self._get_agent_dir() / "plugin" / plugin_name / filename
        return self.host.read_text_file(plugin_path)

    def set_reported_plugin_file(self, plugin_name: str, filename: str, data: str) -> None:
        plugin_path = self._get_agent_dir() / "plugin" / plugin_name / filename
        self.host.write_text_file(plugin_path, data)

    def list_reported_plugin_files(self, plugin_name: str) -> list[str]:
        plugin_dir = self._get_agent_dir() / "plugin" / plugin_name
        try:
            result = self.host.execute_idempotent_command(f"ls -1 '{plugin_dir}'", timeout_seconds=5.0)
            if result.success:
                return [f.strip() for f in result.stdout.split("\n") if f.strip()]
            return []
        except (OSError, HostConnectionError):
            return []

    # Environment

    def get_env_vars(self) -> dict[str, str]:
        env_path = self._get_agent_dir() / "env"
        try:
            content = self.host.read_text_file(env_path)
            return parse_env_file(content)
        except FileNotFoundError:
            return {}

    def set_env_vars(self, env: Mapping[str, str]) -> None:
        lines = [f"{key}={value}" for key, value in env.items()]
        content = "\n".join(lines) + "\n" if lines else ""
        env_path = self._get_agent_dir() / "env"
        self.host.write_text_file(env_path, content)

    def get_env_var(self, key: str) -> str | None:
        env = self.get_env_vars()
        return env.get(key)

    def set_env_var(self, key: str, value: str) -> None:
        env = self.get_env_vars()
        env[key] = value
        self.set_env_vars(env)

    # Computed Properties

    @property
    def runtime_seconds(self) -> float | None:
        start_time = self.get_reported_start_time()
        if start_time is None:
            return None
        now = datetime.now(timezone.utc)
        return (now - start_time).total_seconds()

    # Provisioning Lifecycle

    def on_before_provisioning(
        self,
        host: OnlineHostInterface,
        options: CreateAgentOptions,
        mngr_ctx: MngrContext,
    ) -> None:
        """Default implementation: no-op.

        Subclasses can override to validate preconditions before provisioning.
        """

    def get_provision_file_transfers(
        self,
        host: OnlineHostInterface,
        options: CreateAgentOptions,
        mngr_ctx: MngrContext,
    ) -> Sequence[FileTransferSpec]:
        """Default implementation: no file transfers.

        Subclasses can override to declare files to transfer during provisioning.
        """
        return []

    def provision(
        self,
        host: OnlineHostInterface,
        options: CreateAgentOptions,
        mngr_ctx: MngrContext,
    ) -> None:
        """Default implementation: no-op.

        Subclasses can override to perform agent-type-specific provisioning.
        """

    def on_after_provisioning(
        self,
        host: OnlineHostInterface,
        options: CreateAgentOptions,
        mngr_ctx: MngrContext,
    ) -> None:
        """Default implementation: no-op.

        Subclasses can override to perform finalization after provisioning.
        """

    # Destruction Lifecycle

    def on_destroy(self, host: OnlineHostInterface) -> None:
        """Default implementation: no-op.

        Subclasses can override to perform cleanup when the agent is destroyed.
        """


class SendKeysAgent(InteractiveAgentMixin, SupportsKeyChordMixin, BaseAgent[AgentConfigT]):
    """A ``BaseAgent`` that delivers interactive messages by sending keystrokes into its tmux pane.

    Shared by the keystroke-driven agents -- the interactive TUI coding agents
    (via ``InteractiveTuiAgent``) and the bare ``command`` runner. Headless agents
    and the server/extension-driven agents (opencode, pi) do not use this:
    headless agents take no interactive input at all, and opencode/pi implement
    ``send_message`` against their own APIs. Implements the
    ``InteractiveAgentMixin`` contract with a literal-text-plus-Enter send, and the
    ``SupportsKeyChordMixin`` contract with a single locked tmux key press.
    """

    def press_key_chord(self, key: str) -> None:
        """Press ONE tmux key token (e.g. ``"M-q"``) into the agent's pane, under the message lock.

        Holds the same per-agent ``message.lock`` as ``send_message`` so a chord can
        never interleave with a text send (whose literal text and Enter are two
        separate tmux writes): an unserialized chord landing between them would cancel
        a half-delivered message. The token is passed straight to ``tmux send-keys``
        as a key name (NOT ``-l`` literal), so ``M-q`` reaches the pane as Meta+q.
        The choice of which key to press belongs to the caller; this presses whatever
        it is given.
        """
        with self._message_lock(), log_span("Pressing key chord {} to agent {}", key, self.name):
            target_arg = self._send_target_arg(self.tmux_target)
            self._clear_pane_modes(target_arg)
            self._run_send_command(
                f"tmux send-keys -t {target_arg} {quote_tmux_text_argument(key)}", f"tmux send-keys {key}"
            )

    def send_message(self, message: str) -> None:
        """Send a message to the running agent.

        Acquires an exclusive file lock to prevent concurrent sends from
        interleaving tmux input. Runs preflight checks (e.g., dialog detection)
        first -- errors from preflight indicate a condition that won't resolve
        by resending (e.g., a blocking dialog).

        This is the simple send (literal text + Enter). Interactive TUI agents
        subclass ``InteractiveTuiAgent`` (itself a ``SendKeysAgent``), which
        overrides ``_send_message_holding_lock`` with the paste-detection /
        submission-signal pipeline.
        """
        with self._message_lock():
            self._send_message_holding_lock(message)

    def _refuse_message_containing_nul(self, message: str) -> None:
        """Refuse a message holding a NUL character, before anything touches the pane.

        NUL cannot be typed into a terminal, nor carried in the command line that types the text.
        Every ``_send_message_holding_lock`` calls this first, since callers that take the lock
        themselves enter there rather than through ``send_message``.
        """
        if "\0" in message:
            raise SendMessageError(
                str(self.name), "the message contains a NUL character, which cannot be typed into the agent's terminal"
            )

    def _send_message_holding_lock(self, message: str) -> None:
        """Deliver a message; the caller must already hold the message lock.

        Separate from ``send_message`` so a caller can take the lock itself, to bound the wait or
        to re-check the agent before sending.
        """
        self._refuse_message_containing_nul(message)
        with log_span("Sending message to agent {} (length={})", self.name, len(message)):
            target_arg = self._send_target_arg(self.tmux_target)
            self._preflight_send_message(target_arg)
            self._send_message_simple(target_arg, message)

    def _preflight_send_message(self, tmux_target: TmuxWindowTarget | str) -> str | None:
        """Run preflight checks before sending a message, returning the input-box pane content they last saw, if any.

        Called at the start of send_message. Default is a no-op that saw nothing.
        Subclasses can override to perform checks (e.g., dialog detection)
        and raise an appropriate error to abort the send. A subclass that reads the pane returns
        what it read once nothing held the input, so the send can check readiness and leftover
        input against that screen instead of capturing it again.
        """
        return None

    def _is_message_delivered_as_paste(self, message: str) -> bool:
        """Whether to deliver ``message`` as one bracketed paste rather than as typed keystrokes.

        Default: only a message too long for a single ``tmux send-keys`` command. A TUI that reads
        some typed input as a keyboard shortcut instead of text overrides this to paste that input,
        which the TUI inserts as text.
        """
        return len(message) >= LONG_MESSAGE_THRESHOLD

    def _send_tmux_literal_keys(self, tmux_target: TmuxWindowTarget | str, message: str) -> str:
        """Send literal text to a tmux pane, typed or pasted per ``_is_message_delivered_as_paste``.

        Returns the resolved tmux target it sent to, so a caller following up with Enter can
        reuse it rather than paying for a second lookup of the same pane.

        A typed message goes through ``tmux send-keys -l``. A pasted one is written to a temp file
        on the host and delivered with ``tmux load-buffer`` + ``tmux paste-buffer``, which also
        avoids the tmux "command too long" error for long messages.

        The paste carries ``-p``, so tmux wraps it in the bracketed-paste markers that tell the
        pane's program one paste begins and ends. A TUI reads its pty in chunks of a few
        kilobytes; without those markers it sees a large message as unrelated keystrokes and
        keeps only the final chunk, leaving the agent to act on the tail of its instructions.
        tmux emits the markers only for a program that has turned bracketed-paste mode on. A
        shell pane counts: readline and zle both enable it by default, so a ``CommandAgent``
        running a shell takes a multi-line message as one line-buffer edit that the Enter after
        it runs, rather than running each of its lines as the LF-turned-CR arrived.

        Leaving any pane mode (see ``_clear_pane_modes``) rides in the same tmux invocation as the
        write, since each invocation is a process spawn and those are slow under gVisor.
        """
        target_arg = self._send_target_arg(tmux_target)
        clear_pane_modes = build_clear_pane_modes_tmux_subcommand(target_arg)
        if not self._is_message_delivered_as_paste(message):
            self._run_send_command(
                f"tmux {clear_pane_modes} \\; send-keys -t {target_arg} -l -- {quote_tmux_text_argument(message)}",
                "tmux send-keys",
            )
        else:
            tmp_path = Path(f"/tmp/mngr-msg-buffer-{self.session_name}.txt")
            quoted_buffer = shlex.quote(f"mngr-{self.session_name}")
            quoted_path = shlex.quote(str(tmp_path))
            try:
                self.host.write_text_file(tmp_path, message)
                self._run_send_command(
                    f"tmux load-buffer -b {quoted_buffer} {quoted_path} \\; {clear_pane_modes} \\; "
                    f"paste-buffer -p -b {quoted_buffer} -t {target_arg}",
                    "tmux load-buffer/paste-buffer",
                )
            finally:
                self.host.execute_idempotent_command(
                    f"tmux delete-buffer -b {quoted_buffer} 2>/dev/null; rm -f {quoted_path}",
                    timeout_seconds=self.send_command_timeout_seconds,
                )
        return target_arg

    def _send_message_simple(self, tmux_target: TmuxWindowTarget | str, message: str) -> None:
        """Send a message directly without waiting for paste confirmation."""
        target_arg = self._send_tmux_literal_keys(tmux_target, message)

        # Reuses that target rather than resolving again: the literal keys immediately above
        # cleared the modes too, and nothing between them can have put the pane back into one.
        self._run_send_command(f"tmux send-keys -t {target_arg} Enter", "tmux send-keys Enter")
