import json
import os
import pwd
import shlex
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable
from collections.abc import Generator
from collections.abc import Mapping
from collections.abc import Sequence
from contextlib import contextmanager
from enum import auto
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any
from typing import Final
from urllib.parse import urlsplit

import httpx2
import pytest
from pydantic import Field
from pydantic import PrivateAttr

from imbue.imbue_common.enums import UpperCaseStrEnum
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.mutable_model import MutableModel
from imbue.mngr.agents.agent_release_testing import AgentReleaseContext
from imbue.mngr.agents.agent_release_testing import AgentReleaseProfile
from imbue.mngr.agents.agent_release_testing import agent_state_dir
from imbue.mngr.agents.agent_release_testing import send_expecting_success
from imbue.mngr.hosts.tmux import build_tmux_capture_pane_command
from imbue.mngr.primitives import BackgroundTaskKind
from imbue.mngr.utils.polling import poll_until
from imbue.mngr.utils.testing import agent_primary_window_target
from imbue.mngr.utils.testing import get_short_random_string
from imbue.mngr.utils.testing import get_subprocess_test_env
from imbue.mngr.utils.testing import init_git_repo
from imbue.mngr.utils.testing import link_executables_on_path_except
from imbue.mngr.utils.testing import run_git_command
from imbue.mngr.utils.testing import run_mngr_subprocess
from imbue.mngr.utils.testing import send_tmux_keys_to_agent
from imbue.mngr.utils.testing import write_executable_script
from imbue.mngr_claude.claude_config import GET_SETTINGS_REQUEST_ID
from imbue.mngr_claude.claude_config import get_agent_claude_config_dir
from imbue.mngr_claude.dialogs import INPUT_PROMPT_GLYPH
from imbue.mngr_claude.dialogs import get_pane_text_without_input_row_hints
from imbue.mngr_claude.dialogs import has_input_prompt_line

# Shell-mode input rows verbatim from `capture-pane -e` captures of the claude build
# `CLAUDE_CODE_VERSION` names.
# An empty box: a bare `!` submitted on a fresh agent.
STYLED_EMPTY_SHELL_ROW_WITH_TRY_HINT: Final[str] = (
    '!\xa0\x1b[7m\x1b[39mT\x1b[0;2mry\x1b[0m \x1b[2m"how\x1b[0m \x1b[2mdo\x1b[0m \x1b[2mI\x1b[0m '
    '\x1b[2mlog\x1b[0m \x1b[2man\x1b[0m \x1b[2merror?"\x1b[0m'
)
# A human typed the hint's words.
STYLED_TYPED_SHELL_ROW_READING_LIKE_THE_HINT: Final[str] = '!\xa0\x1b[39mTry "how do I log an error?"\x1b[7m \x1b[0m'

_TEST_FIXTURES_DIR: Final[Path] = Path(__file__).parent / "resources" / "test_fixtures"


class CapturedPanePlatform(UpperCaseStrEnum):
    """The platform a pane was captured on: Claude draws its filled dot differently on macOS."""

    MACOS = auto()
    LINUX = auto()


def read_agent_list_capture(screen_name: str, platform: CapturedPanePlatform, suffix: str = ".txt") -> str:
    """A pane captured from claude 2.1.331 with one background subagent running, its header and account lines cut off.

    ``screen_name`` names the conversation on screen and the agent list's cursor (``subagent_view``,
    ``main_view_cursor_on_main``, ...). ``.txt`` captures are ``capture-pane -p``, the ``.ansi`` ones
    ``capture-pane -e -p``. The macOS ones are 80 columns wide, the Linux ones a workspace's 200.
    """
    return (_TEST_FIXTURES_DIR / f"agent_list_{screen_name}_2_1_331_{platform.value.lower()}{suffix}").read_text()


def show_message_as_a_turn_above_the_input_box(pane_content: str, message: str) -> str:
    """The pane with ``message`` shown as a submitted turn just above its input box's top rule.

    Claude draws a non-breaking space after the input row's glyph and a plain one after a past turn's.
    """
    lines = pane_content.split("\n")
    input_row_idx = next(idx for idx in reversed(range(len(lines))) if f"{INPUT_PROMPT_GLYPH}\xa0" in lines[idx])
    return "\n".join([*lines[: input_row_idx - 1], f"{INPUT_PROMPT_GLYPH} {message}", *lines[input_row_idx - 1 :]])


# Captured from the claude build `CLAUDE_CODE_VERSION` names, started with --dangerously-skip-permissions
# and no skipDangerousModePermissionPrompt in its settings. Esc on it exits Claude.
BYPASS_PERMISSIONS_WARNING_PANE: Final[str] = (
    "────────────────────────────────────────\n"
    "  WARNING: Claude Code running in Bypass Permissions mode\n"
    "\n"
    "  In Bypass Permissions mode, Claude Code will not ask for your approval before running potentially dangerous commands.\n"
    "  This mode should only be used in a sandboxed container/VM that has restricted internet access and can easily be restored if damaged.\n"
    "\n"
    "  By proceeding, you accept all responsibility for actions taken while running in Bypass Permissions mode.\n"
    "\n"
    "  https://code.claude.com/docs/en/security\n"
    "\n"
    "  ❯ No, exit\n"
    "    Yes, I accept\n"
    "\n"
    "  Enter to confirm · Esc to cancel\n"
)


def _build_styled_input_box_pane(rule_colour_sgr: str, styled_input_row: str, styled_footer: str) -> str:
    rule = rule_colour_sgr + "─" * 40
    return "\n".join((rule, styled_input_row, rule, styled_footer))


def build_styled_shell_mode_pane(styled_input_row: str) -> str:
    """The bottom of a shell-mode pane under `capture-pane -e`, with shortened rules and footer around the row."""
    return _build_styled_input_box_pane(
        rule_colour_sgr="\x1b[38;5;211m",
        styled_input_row=styled_input_row,
        styled_footer="\x1b[39m  \x1b[38;5;211m! for shell mode\x1b[39m",
    )


def build_styled_prompt_pane(styled_input_row: str) -> str:
    """The bottom of a normal-mode pane under `capture-pane -e`, with shortened rules and footer around the row."""
    return _build_styled_input_box_pane(
        rule_colour_sgr="\x1b[38;5;244m",
        styled_input_row=styled_input_row,
        styled_footer="\x1b[39m  \x1b[38;5;220m⏵⏵ auto mode on\x1b[38;5;246m (shift+tab to cycle)\x1b[39m",
    )


# claude's native session store, relative to the agent state dir: ``<this>/<encoded-cwd>/<session-id>.jsonl``.
_CLAUDE_PROJECTS_RELPATH: Final[str] = (get_agent_claude_config_dir(Path()) / "projects").as_posix()

# mngr's raw copy of claude's session JSONL, relative to the agent state dir.
RAW_TRANSCRIPT_RELPATH: Final[str] = "logs/claude_transcript/events.jsonl"

# Claude Code's alias for the current Haiku, the cheapest tier.
RELEASE_TEST_MODEL: Final[str] = "haiku"

# Each label the claude build `CLAUDE_CODE_VERSION` names gives a background task's `type`, and the kind the Stop
# hook records it as.
BACKGROUND_TASK_KIND_BY_CLAUDE_TASK_LABEL: Final[Mapping[str, BackgroundTaskKind]] = {
    "shell": BackgroundTaskKind.SHELL,
    "subagent": BackgroundTaskKind.SUBAGENT,
    "teammate": BackgroundTaskKind.SUBAGENT,
    "cloud session": BackgroundTaskKind.SUBAGENT,
    "workflow": BackgroundTaskKind.SUBAGENT,
    "monitor": BackgroundTaskKind.MONITOR,
    "MCP task": BackgroundTaskKind.OTHER,
    "dream": BackgroundTaskKind.OTHER,
    "auto-mode scan": BackgroundTaskKind.OTHER,
    "memory save": BackgroundTaskKind.OTHER,
    "code": BackgroundTaskKind.OTHER,
}

# Still running when the turn that backgrounds it ends and when the agent is stopped.
BACKGROUND_SLEEP_SECONDS: Final[int] = 613
BACKGROUND_SLEEP_PROMPT: Final[str] = (
    f"Use the Bash tool with run_in_background set to true to run exactly: sleep {BACKGROUND_SLEEP_SECONDS} "
    "-- do not wait for it or check on it, and then reply with just OK."
)


def put_fake_claude_on_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script_body: str) -> None:
    """Put a ``claude`` first on PATH that runs ``script_body`` under sh."""
    fake_bin_dir = tmp_path / "fake_claude_bin"
    fake_bin_dir.mkdir()
    write_executable_script(fake_bin_dir / "claude", f"#!/bin/sh\n{script_body}\n")
    monkeypatch.setenv("PATH", f"{fake_bin_dir}{os.pathsep}{os.environ['PATH']}")


def take_claude_off_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Replace PATH with one dir of links to every executable on it except ``claude``."""
    bin_dir = tmp_path / "bin-without-claude"
    link_executables_on_path_except(bin_dir, "claude")
    monkeypatch.setenv("PATH", str(bin_dir))


def build_get_settings_answer_line(request_id: str, answer: Mapping[str, Any]) -> str:
    """A stream-json ``control_response`` line answering ``request_id`` with ``answer``."""
    return json.dumps({"type": "control_response", "response": {"request_id": request_id, **answer}})


def put_fake_claude_reporting_settings_sources_on_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sources: Sequence[Mapping[str, Any]]
) -> Path:
    """Put a ``claude`` first on PATH that answers a get_settings request with ``sources``.

    Returns the log each run appends its ``argv=``, ``cwd=``, ``config_dir=``, ``is_sandbox=`` and ``stdin=`` lines to.
    """
    invocation_log = tmp_path / "fake_claude_invocations.log"
    answer = build_get_settings_answer_line(
        GET_SETTINGS_REQUEST_ID,
        {"subtype": "success", "response": {"effective": {}, "sources": list(sources), "applied": {}}},
    )
    put_fake_claude_on_path(
        tmp_path,
        monkeypatch,
        f"log={shlex.quote(str(invocation_log))}\n"
        'printf \'argv=%s\\n\' "$*" >> "$log"\n'
        'printf \'cwd=%s\\n\' "$(pwd)" >> "$log"\n'
        'printf \'config_dir=%s\\n\' "${CLAUDE_CONFIG_DIR:-}" >> "$log"\n'
        'printf \'is_sandbox=%s\\n\' "${IS_SANDBOX:-}" >> "$log"\n'
        'printf \'stdin=%s\\n\' "$(cat)" >> "$log"\n'
        f"printf '%s\\n' {shlex.quote(answer)}",
    )
    return invocation_log


def get_login_home() -> Path:
    """The invoking user's real home, where a subscription Claude login lives, whatever ``HOME`` says."""
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


def is_local_claude_login_present() -> bool:
    """Whether a local ``claude`` can authenticate without ``ANTHROPIC_API_KEY``, through a subscription login."""
    home = get_login_home()
    if (home / ".claude" / ".credentials.json").exists():
        return True
    if sys.platform == "darwin":
        probe = subprocess.run(
            ["security", "find-generic-password", "-s", "Claude Code-credentials"],
            capture_output=True,
            check=False,
            env={**os.environ, "HOME": str(home)},
        )
        if probe.returncode == 0:
            return True
    return False


def _init_claude_workspace(path: Path) -> None:
    """Init a git repo whose own .gitignore excludes .claude/settings.local.json, as mngr's preflight requires."""
    init_git_repo(path, initial_commit=False)
    (path / ".gitignore").write_text(".claude/settings.local.json\n")
    run_git_command(path, "add", ".gitignore")
    run_git_command(path, "commit", "-m", "Add .gitignore")


def is_queue_operation_carrying(record: Mapping[str, Any], operation: str, token: str) -> bool:
    """Whether a raw session record is a ``queue-operation`` of ``operation`` whose content carries ``token``."""
    return (
        record.get("type") == "queue-operation"
        and record.get("operation") == operation
        and token in str(record.get("content", ""))
    )


def is_stop_hook_summary(record: Mapping[str, Any]) -> bool:
    """Whether a raw session record is the ``system``/``stop_hook_summary`` record of a Stop hook pass."""
    return record.get("type") == "system" and record.get("subtype") == "stop_hook_summary"


class ClaudeReleaseProfile(AgentReleaseProfile):
    """The release tests' claude plumbing: a real haiku claude run under ``ANTHROPIC_API_KEY``."""

    agent_type = "claude"
    common_transcript_subdir = "claude"
    forces_tool_call = True
    asserts_usage = True
    clear_slash_command = "/clear"
    native_session_preserved_relpaths = (_CLAUDE_PROJECTS_RELPATH,)
    unknown_slash_command = "/mngr-invalid-command-probe"
    model = RELEASE_TEST_MODEL

    def count_injected_deliveries(self, host_dir: Path, token: str) -> int:
        """Count the raw transcript's ``queue-operation``/``remove`` records carrying ``token``."""
        return sum(
            1
            for events_path in host_dir.glob(f"agents/*/{RAW_TRANSCRIPT_RELPATH}")
            for record in read_session_records(events_path)
            if is_queue_operation_carrying(record, "remove", token)
        )

    def adopt_session_arg(self, preserved_dir: Path) -> str:
        # Shallow, so subagent transcripts at ``<sid>/subagents/*.jsonl`` are not matched.
        projects_root = preserved_dir / _CLAUDE_PROJECTS_RELPATH
        matches = list(projects_root.glob("*/*.jsonl"))
        assert len(matches) == 1, (
            f"expected exactly one preserved claude session JSONL under {projects_root}, found {matches}"
        )
        return str(matches[0])

    def unavailable_reason(self) -> str | None:
        if shutil.which("claude") is None or not os.environ.get("ANTHROPIC_API_KEY"):
            return "Release test requires ANTHROPIC_API_KEY in the environment and `claude` on PATH."
        return None

    def setup(self, tmp_path: Path) -> AgentReleaseContext:
        env = get_subprocess_test_env(root_name="mngr-claude-release-test")

        # Disable the remote providers, which would probe Modal/Docker and reject the autouse test prefix.
        project_config_dir = tmp_path / ".mngr-claude-test"
        project_config_dir.mkdir(parents=True, exist_ok=True)
        (project_config_dir / "settings.local.toml").write_text(
            "is_allowed_in_pytest = true\n\n[providers.modal]\nis_enabled = false\n\n[providers.docker]\nis_enabled = false\n"
        )
        env["MNGR_PROJECT_CONFIG_DIR"] = str(project_config_dir)

        work_dir = tmp_path / "claude-source"
        _init_claude_workspace(work_dir)
        return AgentReleaseContext(env=env, project_dir=work_dir, host_dir=Path(env["MNGR_HOST_DIR"]))

    def prepare_adoption_project_dir(self, work_dir: Path) -> None:
        _init_claude_workspace(work_dir)

    def create_extra_args(self, ctx: AgentReleaseContext) -> Sequence[str]:
        # ``--dangerously-skip-permissions``: the forced bash tool call must not pause on a permission dialog.
        return [
            "--no-ensure-clean",
            "--source",
            str(ctx.project_dir),
            "--pass-env",
            "ANTHROPIC_API_KEY",
            "--",
            "--dangerously-skip-permissions",
            "--model",
            self.model,
        ]

    def run_mngr(self, ctx: AgentReleaseContext, *args: str, timeout: float) -> subprocess.CompletedProcess[str]:
        return run_mngr_subprocess(*args, env=dict(ctx.env), timeout=timeout)


class _ProxiedClaudeReleaseProfile(ClaudeReleaseProfile):
    """A claude release profile whose agent calls the API through ``base_url``."""

    def __init__(self, base_url: str) -> None:
        self._base_url = base_url

    def setup(self, tmp_path: Path) -> AgentReleaseContext:
        ctx = super().setup(tmp_path)
        return AgentReleaseContext(
            env={**ctx.env, "ANTHROPIC_BASE_URL": self._base_url},
            project_dir=ctx.project_dir,
            host_dir=ctx.host_dir,
            teardown=ctx.teardown,
        )

    def create_extra_args(self, ctx: AgentReleaseContext) -> Sequence[str]:
        args = list(super().create_extra_args(ctx))
        separator_index = args.index("--")
        return [*args[:separator_index], "--pass-env", "ANTHROPIC_BASE_URL", *args[separator_index:]]


_ANTHROPIC_API_BASE_URL: Final[str] = "https://api.anthropic.com"
_MESSAGES_API_PATH: Final[str] = "/v1/messages"
_UPSTREAM_TIMEOUT_SECONDS: Final[float] = 600.0
_UNRELAYED_HEADERS: Final[frozenset[str]] = frozenset(
    {"connection", "keep-alive", "transfer-encoding", "content-length", "host"}
)


class _RecordedApiRequest(FrozenModel):
    """One request the recording proxy relayed to the Anthropic API."""

    path: str = Field(description="The request target, e.g. ``/v1/messages?beta=true``")
    body: bytes = Field(description="The raw request body")


def _is_last_message_carrying(body: bytes, token: str) -> bool:
    """Whether a ``/v1/messages`` request body's last message carries ``token``."""
    return token in json.dumps(json.loads(body)["messages"][-1])


class ApiRequestHold(MutableModel):
    """Holds each ``/v1/messages`` request whose last message carries ``token`` until the test releases it."""

    token: str = Field(frozen=True, description="The text a request's last message carries to be held")
    _held: threading.Event = PrivateAttr(default_factory=threading.Event)
    _released: threading.Event = PrivateAttr(default_factory=threading.Event)

    def hold_if_carrying_token(self, body: bytes) -> None:
        if _is_last_message_carrying(body, self.token):
            self._held.set()
            self._released.wait()

    def wait_until_held(self, timeout: float) -> bool:
        return self._held.wait(timeout)

    def release(self) -> None:
        self._released.set()


@contextmanager
def _recording_anthropic_proxy(
    *,
    hold: ApiRequestHold | None,
) -> Generator[tuple[str, list[_RecordedApiRequest]], None, None]:
    """Run a local proxy to the Anthropic API that records each request; yield its base URL and the requests."""
    recorded: list[_RecordedApiRequest] = []

    class _RelayHandler(BaseHTTPRequestHandler):
        """Relays each request to the Anthropic API and records its path and body."""

        def _relay(self) -> None:
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            recorded.append(_RecordedApiRequest(path=self.path, body=body))
            if hold is not None and urlsplit(self.path).path == _MESSAGES_API_PATH:
                hold.hold_if_carrying_token(body)
            headers = {k: v for k, v in self.headers.items() if k.lower() not in _UNRELAYED_HEADERS}
            with httpx2.stream(
                self.command,
                f"{_ANTHROPIC_API_BASE_URL}{self.path}",
                content=body,
                headers=headers,
                timeout=_UPSTREAM_TIMEOUT_SECONDS,
            ) as response:
                # Raw, so the bytes stay encoded as the relayed content-encoding header says.
                payload = b"".join(response.iter_raw())
            self.send_response(response.status_code)
            for key, value in response.headers.multi_items():
                if key.lower() not in _UNRELAYED_HEADERS:
                    self.send_header(key, value)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        do_GET = _relay
        do_POST = _relay

        def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _RelayHandler)
    threading.Thread(target=server.serve_forever, daemon=True, name="anthropic-recording-proxy").start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", recorded
    finally:
        if hold is not None:
            hold.release()
        server.shutdown()
        server.server_close()


@contextmanager
def claude_release_profile_with_request_hold(hold: ApiRequestHold) -> Generator[ClaudeReleaseProfile, None, None]:
    """Yield a claude release profile whose agent calls the API through a proxy that applies ``hold``."""
    with _recording_anthropic_proxy(hold=hold) as (base_url, _):
        yield _ProxiedClaudeReleaseProfile(base_url)


def _recorded_messages_request_bodies(recorded: Sequence[_RecordedApiRequest]) -> list[dict[str, Any]]:
    """The JSON bodies of the recorded ``/v1/messages`` requests, without ``count_tokens`` or any other endpoint's."""
    bodies = []
    for request in list(recorded):
        if urlsplit(request.path).path != _MESSAGES_API_PATH:
            continue
        body = json.loads(request.body)
        assert isinstance(body, dict), f"a {request.path} request body is not a JSON object: {request.body[:200]!r}"
        bodies.append(body)
    return bodies


AGENT_CREATE_TIMEOUT_SECONDS: Final[float] = 600.0
AGENT_DESTROY_TIMEOUT_SECONDS: Final[float] = 300.0
# How long a real haiku turn may take to reach its next observable point.
TURN_PROGRESS_TIMEOUT_SECONDS: Final[float] = 180.0
SESSION_RECORD_TIMEOUT_SECONDS: Final[float] = 90.0
_TURN_END_POLL_INTERVAL_SECONDS: Final[float] = 1.0


@contextmanager
def created_agent(
    profile: ClaudeReleaseProfile, ctx: AgentReleaseContext, agent_name: str, *, destroy_timeout: float
) -> Generator[None, None, None]:
    """Create the agent, and on exit force-destroy it and tear ``ctx`` down, including after a create that failed part-way."""
    try:
        create = profile.run_mngr(
            ctx,
            "create",
            agent_name,
            profile.agent_type,
            "--no-connect",
            "--yes",
            *profile.create_extra_args(ctx),
            timeout=AGENT_CREATE_TIMEOUT_SECONDS,
        )
        assert create.returncode == 0, f"create failed:\n{create.stdout}\n{create.stderr}"
        yield
    finally:
        try:
            profile.run_mngr(ctx, "destroy", agent_name, "--force", timeout=destroy_timeout)
        finally:
            if ctx.teardown is not None:
                ctx.teardown()


def read_claude_version_output(ctx: AgentReleaseContext) -> str:
    """What the installed claude prints for ``--version``, e.g. ``2.1.50 (Claude Code)``."""
    result = subprocess.run(["claude", "--version"], capture_output=True, text=True, env=dict(ctx.env), timeout=60.0)
    return result.stdout.strip()


def drift_note(ctx: AgentReleaseContext, subject: str) -> str:
    """A failure-message suffix naming the installed claude, e.g. ``(claude version: <version>; a failure here means <subject> drifted)``."""
    claude_version = read_claude_version_output(ctx) or "unknown"
    return f"(claude version: {claude_version}; a failure here means {subject} drifted)"


def wait_for_agent_to_stop_running(
    profile: ClaudeReleaseProfile, ctx: AgentReleaseContext, *, timeout: float, failure: str
) -> None:
    """Wait until the agent stops reporting RUNNING, failing with ``failure`` if it still does after ``timeout``."""
    assert poll_until(
        lambda: not profile.is_reporting_running(ctx.host_dir),
        timeout=timeout,
        poll_interval=_TURN_END_POLL_INTERVAL_SECONDS,
    ), failure


ACTIVITY_EVENTS_RELPATH: Final[str] = "events/mngr/activity/events.jsonl"
INTERRUPT_HEAL_ACTIVITY_REASON: Final[str] = "interrupt_heal"


def read_activity_events(ctx: AgentReleaseContext) -> list[dict[str, Any]]:
    """The host's mngr activity events."""
    events_file = ctx.host_dir / ACTIVITY_EVENTS_RELPATH
    return read_session_records(events_file) if events_file.exists() else []


NOTIFICATION_HOOK_EVENT: Final[str] = "Notification"
# The notification claude raises for an idle agent, which mngr's Notification hook also clears RUNNING on.
IDLE_PROMPT_NOTIFICATION_TYPE: Final[str] = "idle_prompt"


def wait_for_agent_to_stop_running_before_idle_notification(
    profile: ClaudeReleaseProfile,
    ctx: AgentReleaseContext,
    # Holds every ``Notification`` hook payload, as ``commit_hook_payload_saver`` saves them.
    payload_dump_dir: Path,
    *,
    after: str,
    drift: str,
    consumer: str,
) -> None:
    """Wait until the agent stops reporting RUNNING after ``after``; fail if claude's idle notification fired first."""
    wait_for_agent_to_stop_running(
        profile,
        ctx,
        timeout=TURN_PROGRESS_TIMEOUT_SECONDS,
        failure=f"the agent still reports RUNNING {TURN_PROGRESS_TIMEOUT_SECONDS:.0f}s after {after} {drift}; "
        f"consumer: {consumer}",
    )
    assert poll_until(
        lambda: len(read_saved_payloads(payload_dump_dir)) == len(list(payload_dump_dir.glob("payload.*"))),
        timeout=SESSION_RECORD_TIMEOUT_SECONDS,
        poll_interval=0.2,
    ), f"a hook payload saved in {payload_dump_dir} never finished writing"
    notification_types = [payload.get("notification_type") for payload in read_saved_payloads(payload_dump_dir)]
    assert IDLE_PROMPT_NOTIFICATION_TYPE not in notification_types, (
        f"after {after} the agent left RUNNING only through claude's {IDLE_PROMPT_NOTIFICATION_TYPE} notification "
        f"{drift}; consumer: {consumer}"
    )


def wait_for_turn_to_end(
    profile: ClaudeReleaseProfile, ctx: AgentReleaseContext, prompt_text: str, drift: str
) -> None:
    """Wait until the turn ``prompt_text`` started has run its Stop hooks and the agent stops reporting RUNNING.

    A send can return before claude starts the turn, so RUNNING being clear does not show the turn ended.
    """
    session_file = wait_for_native_session_file(ctx)
    assert poll_until(
        lambda: any(
            is_stop_hook_summary(record)
            for record in records_after_user_prompt(read_session_records(session_file), prompt_text)
        ),
        timeout=TURN_PROGRESS_TIMEOUT_SECONDS,
        poll_interval=_TURN_END_POLL_INTERVAL_SECONDS,
    ), (
        f"no stop_hook_summary record follows the user record carrying {prompt_text!r} {drift}; "
        "consumer: wait_for_stop_hook.sh, which reads it as the turn end"
    )
    wait_for_agent_to_stop_running(
        profile,
        ctx,
        timeout=TURN_PROGRESS_TIMEOUT_SECONDS,
        failure=f"the agent still reports RUNNING after the turn {prompt_text!r} started ran its Stop hooks {drift}; "
        "consumer: wait_for_stop_hook.sh",
    )


def held_tool_command(start_marker: Path, release: Path) -> str:
    """A shell command that touches ``start_marker``, then waits until ``release`` exists.

    claude's Bash tool kills a command after its 2-minute default timeout.
    """
    return f"touch {shlex.quote(str(start_marker))} && until [ -e {shlex.quote(str(release))} ]; do sleep 1; done"


def start_held_tool_call(
    profile: ClaudeReleaseProfile, ctx: AgentReleaseContext, agent_name: str, tool_marker: Path
) -> Path:
    """Send a turn whose Bash call holds until the returned release path exists, and wait until that call runs."""
    release = tool_marker.with_name(f"{tool_marker.name}-release")
    send_expecting_success(
        profile,
        ctx,
        agent_name,
        f"Use the Bash tool to run exactly: {held_tool_command(tool_marker, release)}. Then reply with just DONE.",
    )
    assert poll_until(tool_marker.exists, timeout=TURN_PROGRESS_TIMEOUT_SECONDS, poll_interval=1.0), (
        "the turn never started its Bash call that holds it open until the test releases it"
    )
    return release


def append_project_settings(ctx: AgentReleaseContext, settings_toml: str) -> None:
    """Append ``settings_toml`` to the project ``settings.local.toml`` that ``ctx`` runs mngr with."""
    settings_path = Path(ctx.env["MNGR_PROJECT_CONFIG_DIR"]) / "settings.local.toml"
    with settings_path.open("a") as settings_file:
        settings_file.write(settings_toml)


class LocalLoginClaudeProfile(ClaudeReleaseProfile):
    """A Claude release profile that also runs on a locally-logged-in (no API key) machine.

    Reuses ``ClaudeReleaseProfile``'s workspace/config plumbing, but widens the
    availability gate to accept a local Claude login. With an ``ANTHROPIC_API_KEY``
    set it behaves exactly like the parent profile (isolated config dir, key passed
    into the agent), so its tests still run in the key-based release
    pipeline. Without one it authenticates from the developer's existing local
    Claude login (a subscription/OAuth login, as minds users have):

    * The ``mngr`` subprocesses run under the *real* login home, since the harness
      isolates ``HOME`` to a temp dir and the macOS login keychain / ``~/.claude``
      credentials live under the real home.
    * The agent is provisioned in *shared* config-dir mode
      (``isolate_local_config_dir = false``) so it reuses that login directly. This
      is the mode mngr itself recommends for macOS subscription users (isolated
      mode copies the credentials into a separate keychain entry that goes stale).
      As a result the agent shares the developer's ``~/.claude`` while it runs, and
      whatever session a test drives stays behind there. mngr's own state stays
      isolated via ``MNGR_HOST_DIR`` and the per-test tmux server.
    """

    def unavailable_reason(self) -> str | None:
        if shutil.which("claude") is None:
            return "Requires `claude` on PATH."
        if os.environ.get("ANTHROPIC_API_KEY") or is_local_claude_login_present():
            return None
        return "Requires ANTHROPIC_API_KEY or a local Claude login (~/.claude credentials or macOS keychain)."

    def setup(self, tmp_path: Path) -> AgentReleaseContext:
        ctx = super().setup(tmp_path)
        if not os.environ.get("ANTHROPIC_API_KEY"):
            append_project_settings(ctx, "\n[agent_types.claude]\nisolate_local_config_dir = false\n")
        return ctx

    def run_mngr(self, ctx: AgentReleaseContext, *args: str, timeout: float) -> subprocess.CompletedProcess[str]:
        env = dict(ctx.env)
        if not os.environ.get("ANTHROPIC_API_KEY"):
            # Point at the real login home so keychain / ~/.claude auth resolves.
            env["HOME"] = str(get_login_home())
        return run_mngr_subprocess(*args, env=env, timeout=timeout)

    def create_extra_args(self, ctx: AgentReleaseContext) -> Sequence[str]:
        args: list[str] = ["--no-ensure-clean", "--source", str(ctx.project_dir)]
        if os.environ.get("ANTHROPIC_API_KEY"):
            args += ["--pass-env", "ANTHROPIC_API_KEY"]
        args += ["--", "--dangerously-skip-permissions", "--model", RELEASE_TEST_MODEL]
        return args


_PROXIED_TURN_PROMPT: Final[str] = "Reply with just OK."


def record_one_proxied_turn(
    tmp_path: Path, settings_toml: str, drift_subject: str
) -> tuple[list[dict[str, Any]], str]:
    """Run one turn on a fresh agent that calls the API through a recording proxy.

    The agent runs with ``settings_toml`` appended to its project settings. Returns the turn's
    ``/v1/messages`` request bodies and a ``drift_note`` for ``drift_subject``.
    """
    with _recording_anthropic_proxy(hold=None) as (base_url, recorded):
        profile = _ProxiedClaudeReleaseProfile(base_url)
        ctx = profile.setup(tmp_path)
        append_project_settings(ctx, settings_toml)
        drift = drift_note(ctx, drift_subject)
        agent_name = f"claude-proxied-{get_short_random_string()}"
        with created_agent(profile, ctx, agent_name, destroy_timeout=AGENT_DESTROY_TIMEOUT_SECONDS):
            send_expecting_success(profile, ctx, agent_name, _PROXIED_TURN_PROMPT)
            wait_for_turn_to_end(profile, ctx, _PROXIED_TURN_PROMPT, drift)
    return _recorded_messages_request_bodies(recorded), drift


# Wider than the ``POST_SUBMIT_DIALOG_OBSERVE_SECONDS`` default, so a slow host's redraw after each key mngr presses
# into a dialog is waited for.
_WIDENED_DIALOG_OBSERVE_SECONDS: Final[float] = 4.0


def setup_ctx_that_answers_dialogs(profile: ClaudeReleaseProfile, tmp_path: Path) -> AgentReleaseContext:
    """Set up a release ctx whose agent answers every dialog mngr has a sensible answer for."""
    ctx = profile.setup(tmp_path)
    append_project_settings(
        ctx,
        f"\n[agent_types.claude]\n"
        f'sensibly_deal_with_dialogs = ["ALL_KNOWN_DIALOGS"]\n'
        f"post_submit_dialog_observe_seconds = {_WIDENED_DIALOG_OBSERVE_SECONDS}\n",
    )
    return ctx


_TMUX_COMMAND_TIMEOUT_SECONDS: Final[float] = 30.0


def _capture_agent_pane_output(
    ctx: AgentReleaseContext,
    agent_name: str,
    *,
    is_scrollback_included: bool,
    is_styled: bool,
    is_wrapped_lines_joined: bool,
) -> str:
    """The output of ``tmux capture-pane`` on the agent's primary tmux window pane, with ``-J`` when ``is_wrapped_lines_joined``."""
    capture_command = build_tmux_capture_pane_command(
        agent_primary_window_target(ctx.env, agent_name),
        include_scrollback=is_scrollback_included,
        include_styles=is_styled,
    )
    capture_args = [*shlex.split(capture_command), *(["-J"] if is_wrapped_lines_joined else [])]
    result = subprocess.run(
        capture_args,
        capture_output=True,
        text=True,
        check=False,
        timeout=_TMUX_COMMAND_TIMEOUT_SECONDS,
    )
    assert result.returncode == 0, f"`{shlex.join(capture_args)}` failed: {result.stderr.strip()}"
    return result.stdout


def capture_agent_pane(ctx: AgentReleaseContext, agent_name: str) -> str:
    """Capture the agent's primary tmux window pane as plain text (colors stripped, like mngr)."""
    return _capture_agent_pane_output(
        ctx, agent_name, is_scrollback_included=False, is_styled=False, is_wrapped_lines_joined=False
    )


def capture_agent_pane_as_reply_stream(ctx: AgentReleaseContext, agent_name: str) -> str:
    """Capture the agent's primary tmux window pane as the reply stream does (``tmux capture-pane -e -J -p``).

    ``-J`` changes which escapes tmux writes: a row that starts in the color the row above ended in carries none.
    """
    return _capture_agent_pane_output(
        ctx, agent_name, is_scrollback_included=False, is_styled=True, is_wrapped_lines_joined=True
    )


def capture_agent_pane_with_scrollback(ctx: AgentReleaseContext, agent_name: str) -> str:
    """Capture the agent's primary tmux window pane as plain text, including the scrollback above the fold."""
    return _capture_agent_pane_output(
        ctx, agent_name, is_scrollback_included=True, is_styled=False, is_wrapped_lines_joined=False
    )


def capture_agent_pane_without_input_row_hints(ctx: AgentReleaseContext, agent_name: str) -> str:
    """Capture the agent's primary tmux window pane as mngr reads it for dialogs: without the input row's hints."""
    return get_pane_text_without_input_row_hints(
        _capture_agent_pane_output(
            ctx, agent_name, is_scrollback_included=False, is_styled=True, is_wrapped_lines_joined=False
        )
    )


def wait_for_agent_pane(
    ctx: AgentReleaseContext,
    agent_name: str,
    is_shown: Callable[[str], bool],
    *,
    capture: Callable[[AgentReleaseContext, str], str],
    timeout: float,
    poll_interval: float,
    failure: str,
) -> str:
    """Poll ``capture`` of the agent's pane until ``is_shown`` holds and return that pane, failing with the last one."""
    captured: list[str] = []

    def shown() -> bool:
        captured.append(capture(ctx, agent_name))
        return is_shown(captured[-1])

    assert poll_until(shown, timeout=timeout, poll_interval=poll_interval), f"{failure}; last pane:\n{captured[-1]}"
    return captured[-1]


_INPUT_PROMPT_TIMEOUT_SECONDS: Final[float] = 60.0


def wait_for_agent_prompt(ctx: AgentReleaseContext, agent_name: str, *, failure: str) -> str:
    """Poll the agent pane until claude draws its ``❯`` input prompt; return that pane.

    ``mngr create`` returns once the launch command has been sent, a beat before the TUI draws its prompt.
    """
    return wait_for_agent_pane(
        ctx,
        agent_name,
        has_input_prompt_line,
        capture=capture_agent_pane,
        timeout=_INPUT_PROMPT_TIMEOUT_SECONDS,
        poll_interval=1.0,
        failure=failure,
    )


def send_keys_to_agent_pane(ctx: AgentReleaseContext, agent_name: str, key: str, *, is_literal: bool) -> None:
    """Send ``key`` to the agent's primary tmux window pane, as literal text when ``is_literal``."""
    literal_flag = ("-l",) if is_literal else ()
    send_tmux_keys_to_agent(ctx.env, agent_name, *literal_flag, key)


# The ``message.usage`` counters whose sum is a reply's prompt tokens.
PROMPT_TOKEN_USAGE_FIELDS: Final[tuple[str, ...]] = (
    "input_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
)


def read_session_records(session_file: Path) -> list[dict[str, Any]]:
    """The JSON object records of a JSONL file, skipping any other line, such as a last line still being written."""
    records = []
    for line in session_file.read_text(errors="replace").splitlines():
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def wait_for_session_record(
    session_file: Path, predicate: Callable[[dict[str, Any]], bool], *, failure: str
) -> dict[str, Any]:
    assert poll_until(
        lambda: any(predicate(record) for record in read_session_records(session_file)),
        timeout=SESSION_RECORD_TIMEOUT_SECONDS,
        poll_interval=2.0,
    ), failure
    return next(record for record in read_session_records(session_file) if predicate(record))


def content_text(content: Any) -> str:
    """Flatten a content value (str or block-array) to text."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(str(block.get("text", "")) for block in content if isinstance(block, dict))
    return ""


def session_message_text(record: Mapping[str, Any]) -> str:
    """Flatten a user/assistant record's message.content (str or block-array) to text."""
    return content_text((record.get("message") or {}).get("content"))


def records_after_user_prompt(records: Sequence[Mapping[str, Any]], prompt_text: str) -> list[Mapping[str, Any]]:
    """The records after the first user record carrying ``prompt_text``; empty while there is none."""
    for index, record in enumerate(records):
        if record.get("type") == "user" and prompt_text in session_message_text(record):
            return list(records[index + 1 :])
    return []


def wait_for_native_session_file(ctx: AgentReleaseContext) -> Path:
    """Wait for the agent's native session JSONL, named by its claude_session_id marker, and return it.

    Claude writes the file lazily on the first prompt, so call this after a send.
    """
    agent_dir = agent_state_dir(ctx.host_dir)
    session_id = (agent_dir / "claude_session_id").read_text().strip()
    assert session_id != "", "claude_session_id marker is empty"
    session_glob = f"{_CLAUDE_PROJECTS_RELPATH}/*/{session_id}.jsonl"
    assert poll_until(lambda: len(list(agent_dir.glob(session_glob))) == 1, timeout=60.0, poll_interval=2.0), (
        f"native session JSONL not at <config-dir>/projects/<encoded-cwd>/{session_id}.jsonl "
        f"{drift_note(ctx, 'the native session file layout')}; "
        "consumers: every probe's native-transcript path expression"
    )
    return next(agent_dir.glob(session_glob))


def commit_project_claude_settings(project_dir: Path, settings: Mapping[str, Any], commit_message: str) -> None:
    """Commit ``settings`` as the project's ``.claude/settings.json``."""
    (project_dir / ".claude").mkdir(exist_ok=True)
    (project_dir / ".claude" / "settings.json").write_text(json.dumps(settings))
    run_git_command(project_dir, "add", ".claude")
    run_git_command(project_dir, "commit", "-m", commit_message)


def build_payload_saving_command(dump_dir: Path) -> str:
    """A shell command that saves its stdin to a new ``payload.*`` file in ``dump_dir``."""
    return f'cat > "$(mktemp {shlex.quote(str(dump_dir))}/payload.XXXXXX)"'


def commit_hook_payload_saver(project_dir: Path, dump_dir: Path, events: Sequence[str], matcher: str | None) -> None:
    """Commit a project hook for each of ``events`` that saves each stdin payload to its own file in ``dump_dir``."""
    dump_dir.mkdir()
    hook: dict[str, Any] = {"hooks": [{"type": "command", "command": build_payload_saving_command(dump_dir)}]}
    if matcher is not None:
        hook["matcher"] = matcher
    commit_project_claude_settings(
        project_dir,
        {"hooks": {event: [hook] for event in events}},
        f"Add {', '.join(events)} hooks that save their stdin",
    )


def read_saved_payloads(dump_dir: Path) -> list[dict[str, Any]]:
    """The JSON object payloads saved in ``dump_dir``, skipping any still being written."""
    payloads = []
    for path in dump_dir.glob("payload.*"):
        try:
            payload = json.loads(path.read_text(errors="replace"))
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            payloads.append(payload)
    return payloads
