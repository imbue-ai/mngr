"""Release tests: real mngr-managed grok agents, driven through the ``mngr`` CLI.

The agents run the pinned grok (``resources/test_fixtures/grok_version.txt``) on the stub model server, configured as
the agent type's custom model, with every proxy and xAI origin in their environment pointing at the stub;
trigger words in the prompts script the replies. With ``MNGR_GROK_REQUIRE_PINNED_BINARY=1`` (``release-tests.yml``
sets it) they never skip: ``mngr create --yes`` installs a missing grok at the pinned version, and a grok of another
version fails them. Elsewhere they skip unless the pinned grok is first on PATH.
"""

import json
import os
import shlex
import shutil
import subprocess
from collections.abc import Callable
from collections.abc import Generator
from collections.abc import Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from typing import Final

import pytest
import tomlkit

from imbue.imbue_common.primitives import PositiveFloat
from imbue.mngr.agents.agent_release_testing import AgentReleaseContext
from imbue.mngr.agents.agent_release_testing import AgentReleaseProfile
from imbue.mngr.agents.agent_release_testing import agent_state_dir_by_name
from imbue.mngr.agents.agent_release_testing import run_agent_release_lifecycle
from imbue.mngr.agents.agent_release_testing import run_concurrent_message_delivery
from imbue.mngr.agents.agent_release_testing import run_message_delivery_journey
from imbue.mngr.hosts.tmux import LONG_MESSAGE_THRESHOLD
from imbue.mngr.hosts.tmux import TmuxWindowTarget
from imbue.mngr.utils.polling import wait_for
from imbue.mngr.utils.testing import capture_tmux_pane_contents
from imbue.mngr.utils.testing import get_short_random_string
from imbue.mngr.utils.testing import get_subprocess_test_env
from imbue.mngr.utils.testing import init_git_repo
from imbue.mngr.utils.testing import mngr_agent_cleanup
from imbue.mngr.utils.testing import run_git_command
from imbue.mngr.utils.testing import run_mngr_subprocess
from imbue.mngr.utils.testing import write_executable_script
from imbue.mngr_grok.grok_config import GROK_HOME_RELATIVE_PATH
from imbue.mngr_grok.grok_config import GROK_PLUGIN_STATE_RELATIVE_PATH
from imbue.mngr_grok.grok_config import LAUNCH_SCRIPT_NAME
from imbue.mngr_grok.grok_config import SESSION_ID_RELATIVE_PATH
from imbue.mngr_grok.grok_sessions import GROK_PROJECTS_RELATIVE_PATH
from imbue.mngr_grok.grok_sessions import GROK_SESSIONS_RELATIVE_PATH
from imbue.mngr_grok.grok_sessions import ROOTS_RELATIVE_PATH
from imbue.mngr_grok.resources.common_transcript_convert import unwrap_user_text
from imbue.mngr_grok.resources.grok_hook import ACTIVE_MARKER_FILENAME
from imbue.mngr_grok.resources.grok_hook import SUBMISSIONS_LOG_FILENAME
from imbue.mngr_grok.resources.grok_hook import TURN_END_FILENAME
from imbue.mngr_grok.resources.grok_hook import normalized_prompt_tail
from imbue.mngr_grok.resources.grok_transcript_streamer import find_root_transcript_path
from imbue.mngr_grok.resources.testing import read_common_transcript_records
from imbue.mngr_grok.resources.testing import read_launch_log_messages
from imbue.mngr_grok.testing import FOREGROUND_SUBAGENT_TRIGGER
from imbue.mngr_grok.testing import GrokStubModelServer
from imbue.mngr_grok.testing import GrokStubScenario
from imbue.mngr_grok.testing import GrokStubServerConfig
from imbue.mngr_grok.testing import HELD_REPLY_TRIGGER
from imbue.mngr_grok.testing import SLOW_REPLY_TRIGGER
from imbue.mngr_grok.testing import SUBAGENT_PROMPT
from imbue.mngr_grok.testing import TOOL_CALL_COMMAND
from imbue.mngr_grok.testing import TOOL_CALL_MARKER_FILENAME
from imbue.mngr_grok.testing import TOOL_CALL_MARKER_TEXT
from imbue.mngr_grok.testing import TOOL_CALL_TRIGGER
from imbue.mngr_grok.testing import build_stub_custom_model_settings_overrides
from imbue.mngr_grok.testing import find_pinned_grok_mismatch
from imbue.mngr_grok.testing import is_pinned_grok_required
from imbue.mngr_grok.testing import list_session_folders_by_id
from imbue.mngr_grok.testing import read_pinned_grok_version

_PROJECT_INSTRUCTIONS: Final[str] = "# Project instructions\n\nThis file makes grok ask whether to trust the folder.\n"
_CREATE_TIMEOUT_SECONDS: Final[float] = 600.0
_MESSAGE_TIMEOUT_SECONDS: Final[float] = 180.0
_LIFECYCLE_TIMEOUT_SECONDS: Final[float] = 150.0
_RESPONSE_TIMEOUT_SECONDS: Final[float] = 120.0
_TMUX_COMMAND_TIMEOUT_SECONDS: Final[float] = 10.0
# Makes grok switch screen mode by re-executing itself in place.
_SCREEN_MODE_SWITCH_BY_RE_EXECUTING: Final[str] = "GROK_SCREEN_MODE_SWITCH=exec"
# Part of the status line grok draws once its minimal screen is up.
_MINIMAL_MODE_STATUS_TEXT: Final[str] = "/fullscreen to go back"
# A launcher prefix that fails a `--resume` launch with status 3 while the file `{flag_path}` exists, and runs the
# launch otherwise.
_RESUME_FAILING_LAUNCHER_SCRIPT: Final[str] = """#!/usr/bin/env bash
if [ -e {flag_path} ]; then
    for argument in "$@"; do
        if [ "$argument" = "--resume" ]; then
            exit 3
        fi
    done
fi
exec "$@"
"""


def _init_grok_source_repo(work_dir: Path) -> None:
    """A git repo holding an AGENTS.md, so the agent starts only if mngr recorded grok's folder trust."""
    init_git_repo(work_dir, initial_commit=True)
    (work_dir / "AGENTS.md").write_text(_PROJECT_INSTRUCTIONS)
    run_git_command(work_dir, "add", "AGENTS.md")
    run_git_command(work_dir, "commit", "-m", "Add AGENTS.md")


class _GrokReleaseProfile(AgentReleaseProfile):
    """The grok agent type on the stub model; ``setup`` starts the stub and the teardown stops it."""

    agent_type = "grok"
    common_transcript_subdir = "grok"
    forces_tool_call = True
    asserts_usage = True
    native_session_preserved_relpaths = (
        GROK_SESSIONS_RELATIVE_PATH.as_posix(),
        GROK_PROJECTS_RELATIVE_PATH.as_posix(),
    )
    clear_slash_command = "/new"

    def __init__(
        self,
        build_agent_environment: Callable[[str], dict[str, str]],
        stub_config: GrokStubServerConfig,
    ) -> None:
        self._build_agent_environment = build_agent_environment
        self.stub_server = GrokStubModelServer(config=stub_config)

    def unavailable_reason(self) -> str | None:
        return None if is_pinned_grok_required() else find_pinned_grok_mismatch(shutil.which("grok"))

    def setup(self, tmp_path: Path) -> AgentReleaseContext:
        env = get_subprocess_test_env(root_name="mngr-grok-release-test")
        work_dir = tmp_path / "grok-source"
        _init_grok_source_repo(work_dir)
        project_config_dir = tmp_path / ".mngr-grok-test"
        project_config_dir.mkdir(parents=True, exist_ok=True)
        pinned_version = read_pinned_grok_version()
        self.stub_server.start()
        is_settings_written = False
        try:
            settings = {
                "is_allowed_in_pytest": True,
                "providers": {"modal": {"is_enabled": False}, "docker": {"is_enabled": False}},
                "agent_types": {
                    "grok": {
                        "version": pinned_version,
                        "auto_allow_permissions": True,
                        "env": [
                            f"{name}={value}"
                            for name, value in self._build_agent_environment(self.stub_server.get_origin_url()).items()
                        ],
                        "settings_overrides": build_stub_custom_model_settings_overrides(
                            self.stub_server.get_api_base_url()
                        ),
                    }
                },
            }
            (project_config_dir / "settings.local.toml").write_text(tomlkit.dumps(settings))
            is_settings_written = True
        finally:
            if not is_settings_written:
                self.stub_server.stop()
        env["MNGR_PROJECT_CONFIG_DIR"] = str(project_config_dir)
        return AgentReleaseContext(
            env=env, project_dir=work_dir, host_dir=Path(env["MNGR_HOST_DIR"]), teardown=self.stub_server.stop
        )

    def create_extra_args(self, ctx: AgentReleaseContext) -> Sequence[str]:
        return ["--no-ensure-clean", "--source", str(ctx.project_dir)]

    def seed_prompt(self, secret: str) -> str:
        """A seed whose turn runs a command and then streams its reply slowly, so the arc finds the agent RUNNING."""
        return f"{TOOL_CALL_TRIGGER} {SLOW_REPLY_TRIGGER} {super().seed_prompt(secret)}"

    def adopt_session_arg(self, preserved_dir: Path) -> str:
        return (preserved_dir / SESSION_ID_RELATIVE_PATH).read_text().strip()

    def prepare_adoption_project_dir(self, work_dir: Path) -> None:
        _init_grok_source_repo(work_dir)

    def run_mngr(self, ctx: AgentReleaseContext, *args: str, timeout: float) -> subprocess.CompletedProcess[str]:
        return run_mngr_subprocess(*args, env=dict(ctx.env), timeout=timeout)


def _read_agent_work_dir(state_dir: Path) -> Path:
    return Path(json.loads((state_dir / "data.json").read_text())["work_dir"])


def _read_session_id(state_dir: Path) -> str:
    return (state_dir / SESSION_ID_RELATIVE_PATH).read_text().strip()


def _steps_with(records: Sequence[dict[str, Any]], source: str, text: str) -> list[dict[str, Any]]:
    return [record for record in records if record.get("source") == source and text in str(record.get("message", ""))]


def _has_step_with(state_dir: Path, source: str, text: str) -> bool:
    return len(_steps_with(read_common_transcript_records(state_dir), source, text)) > 0


def _read_spawn_calls(records: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """The `Task` calls of the common records' agent steps, in order."""
    return [
        call
        for record in records
        if record.get("source") == "agent"
        for call in record.get("tool_calls", [])
        if call["function_name"] == "Task"
    ]


def _read_spawn_results(records: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """The results of the `Task` calls in the common records, in order."""
    return [
        result
        for record in records
        if record["type"] == "observation"
        for result in record["results"]
        if result["extra"]["tool_name"] == "Task"
    ]


def _run_mngr_expecting_success(
    profile: _GrokReleaseProfile, ctx: AgentReleaseContext, *args: str, timeout: float
) -> subprocess.CompletedProcess[str]:
    result = profile.run_mngr(ctx, *args, timeout=timeout)
    assert result.returncode == 0, f"mngr {' '.join(args)} failed:\n{result.stdout}\n{result.stderr}"
    return result


def _send(profile: _GrokReleaseProfile, ctx: AgentReleaseContext, agent_name: str, message: str) -> None:
    _run_mngr_expecting_success(
        profile, ctx, "message", agent_name, "--message", message, timeout=_MESSAGE_TIMEOUT_SECONDS
    )


def _wait_for_reply_with(state_dir: Path, text: str) -> None:
    wait_for(
        lambda: _has_step_with(state_dir, "agent", text),
        timeout=_RESPONSE_TIMEOUT_SECONDS,
        poll_interval=0.5,
        error_message=f"no agent step containing {text!r} reached the common transcript",
    )


def _wait_for_idle(state_dir: Path) -> None:
    wait_for(
        lambda: not (state_dir / ACTIVE_MARKER_FILENAME).exists(),
        timeout=_RESPONSE_TIMEOUT_SECONDS,
        poll_interval=0.2,
        error_message="the agent never reported WAITING",
    )


@contextmanager
def _running_grok_profile(
    build_agent_environment: Callable[[str], dict[str, str]],
    tmp_path: Path,
    stub_config: GrokStubServerConfig,
) -> Generator[tuple[_GrokReleaseProfile, AgentReleaseContext], None, None]:
    """A set-up profile and its context, torn down on exit; skips like the shared arcs when grok is absent.

    After a block that succeeded, it fails if the stub failed a request or grok reached past it.
    """
    profile = _GrokReleaseProfile(build_agent_environment, stub_config)
    reason = profile.unavailable_reason()
    if reason is not None:
        pytest.skip(reason)
    ctx = profile.setup(tmp_path)
    try:
        yield profile, ctx
    finally:
        if ctx.teardown is not None:
            ctx.teardown()
    profile.stub_server.check_no_egress_attempts_or_handler_errors()


@contextmanager
def _created_grok_agent(
    profile: _GrokReleaseProfile, ctx: AgentReleaseContext, agent_name: str, create_args: Sequence[str]
) -> Generator[Path, None, None]:
    """Create a grok agent with `create_args`, yield its state dir, and destroy it on exit."""
    with mngr_agent_cleanup(agent_name, env=dict(ctx.env)):
        _run_mngr_expecting_success(
            profile,
            ctx,
            "create",
            agent_name,
            profile.agent_type,
            "--no-connect",
            "--yes",
            *create_args,
            timeout=_CREATE_TIMEOUT_SECONDS,
        )
        yield agent_state_dir_by_name(ctx.host_dir, agent_name)


def _new_agent_name(label: str) -> str:
    return f"grok-{label}-{get_short_random_string()}"


@pytest.mark.release
@pytest.mark.tmux
@pytest.mark.rsync
@pytest.mark.timeout(900)
def test_grok_agent_full_lifecycle(
    build_hermetic_grok_agent_environment: Callable[[str], dict[str, str]], tmp_path: Path
) -> None:
    """The shared create, message, stop/start resume, destroy and adopt arc, with a forced tool call."""
    profile = _GrokReleaseProfile(build_hermetic_grok_agent_environment, GrokStubServerConfig())

    run_agent_release_lifecycle(profile, tmp_path)

    profile.stub_server.check_no_egress_attempts_or_handler_errors()


@pytest.mark.release
@pytest.mark.tmux
@pytest.mark.rsync
@pytest.mark.timeout(900)
def test_grok_message_delivery_journey(
    build_hermetic_grok_agent_environment: Callable[[str], dict[str, str]], tmp_path: Path
) -> None:
    """Idle, busy, rapid and long sends each confirm and land exactly once; a slash command sends without error."""
    profile = _GrokReleaseProfile(build_hermetic_grok_agent_environment, GrokStubServerConfig())

    run_message_delivery_journey(profile, tmp_path)

    profile.stub_server.check_no_egress_attempts_or_handler_errors()


@pytest.mark.release
@pytest.mark.tmux
@pytest.mark.rsync
@pytest.mark.timeout(900)
def test_grok_concurrent_message_delivery(
    build_hermetic_grok_agent_environment: Callable[[str], dict[str, str]], tmp_path: Path
) -> None:
    """Two grok agents on one tmux server, messaged at once, each get only their own message."""
    profile = _GrokReleaseProfile(build_hermetic_grok_agent_environment, GrokStubServerConfig())

    run_concurrent_message_delivery(profile, tmp_path)

    profile.stub_server.check_no_egress_attempts_or_handler_errors()


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
@pytest.mark.rsync
@pytest.mark.timeout(600)
def test_grok_send_while_busy_is_confirmed_by_its_queued_row_while_the_turn_runs(
    build_hermetic_grok_agent_environment: Callable[[str], dict[str, str]], tmp_path: Path
) -> None:
    run_id = get_short_random_string()
    busy_message = f"{SLOW_REPLY_TRIGGER} keep busy {run_id}"
    queued_message = f"Queued while busy {run_id}. Reply with just OK."
    stub_config = GrokStubServerConfig(slow_reply_seconds=PositiveFloat(40.0))

    with _running_grok_profile(build_hermetic_grok_agent_environment, tmp_path, stub_config) as (profile, ctx):
        agent_name = _new_agent_name("busy")
        with _created_grok_agent(profile, ctx, agent_name, profile.create_extra_args(ctx)) as state_dir:
            _send(profile, ctx, agent_name, busy_message)
            wait_for(
                lambda: (state_dir / ACTIVE_MARKER_FILENAME).exists(),
                timeout=_RESPONSE_TIMEOUT_SECONDS,
                error_message="the slow turn never started",
            )
            queued_send = run_mngr_subprocess(
                "message",
                agent_name,
                "--message",
                queued_message,
                env=dict(ctx.env),
                timeout=_MESSAGE_TIMEOUT_SECONDS,
                verbose=1,
            )
            is_active_after_queued_send = (state_dir / ACTIVE_MARKER_FILENAME).exists()
            assert queued_send.returncode == 0, queued_send.stdout + queued_send.stderr
            submitted_tails = [
                line.partition(" ")[2]
                for line in (state_dir / GROK_PLUGIN_STATE_RELATIVE_PATH / SUBMISSIONS_LOG_FILENAME)
                .read_text()
                .splitlines()
            ]
            wait_for(
                lambda: _has_step_with(state_dir, "user", queued_message),
                timeout=_RESPONSE_TIMEOUT_SECONDS,
                error_message="the queued message never ran",
            )

    assert "(confirmed by queued-row)" in queued_send.stdout + queued_send.stderr
    assert is_active_after_queued_send
    assert normalized_prompt_tail(queued_message) not in submitted_tails


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
@pytest.mark.rsync
@pytest.mark.timeout(600)
def test_grok_tool_call_runs_in_the_work_dir_and_reaches_the_common_transcript(
    build_hermetic_grok_agent_environment: Callable[[str], dict[str, str]], tmp_path: Path
) -> None:
    with _running_grok_profile(build_hermetic_grok_agent_environment, tmp_path, GrokStubServerConfig()) as (
        profile,
        ctx,
    ):
        agent_name = _new_agent_name("tool")
        with _created_grok_agent(profile, ctx, agent_name, profile.create_extra_args(ctx)) as state_dir:
            _send(profile, ctx, agent_name, f"{TOOL_CALL_TRIGGER} write the marker {get_short_random_string()}")
            _wait_for_reply_with(state_dir, "tool finished")
            _wait_for_idle(state_dir)
            records = read_common_transcript_records(state_dir)
            work_dir = _read_agent_work_dir(state_dir)
            tool_marker_text = (work_dir / TOOL_CALL_MARKER_FILENAME).read_text().strip()

    agent_steps = [record for record in records if record.get("source") == "agent"]
    tool_calls = [call for step in agent_steps for call in step.get("tool_calls", [])]
    assert [(call["function_name"], call["arguments"]["command"]) for call in tool_calls] == [
        ("Shell", TOOL_CALL_COMMAND)
    ]
    assert tool_marker_text == TOOL_CALL_MARKER_TEXT
    assert [step["extra"].get("finish_reason") for step in agent_steps] == [None, "end_turn"]
    assert "tool finished" in agent_steps[1]["message"]
    assert {"prompt_tokens", "completion_tokens", "cached_tokens"} <= set(agent_steps[1]["metrics"])
    (observation,) = [record for record in records if record["type"] == "observation"]
    assert [result["source_call_id"] for result in observation["results"]] == [tool_calls[0]["tool_call_id"]]
    assert records.index(observation) == records.index(agent_steps[0]) + 1


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
@pytest.mark.rsync
@pytest.mark.timeout(600)
def test_grok_subagent_is_tracked_while_it_runs_and_reaches_the_common_transcript(
    build_hermetic_grok_agent_environment: Callable[[str], dict[str, str]], tmp_path: Path
) -> None:
    stub_config = GrokStubServerConfig(slow_reply_seconds=PositiveFloat(8.0))

    with _running_grok_profile(build_hermetic_grok_agent_environment, tmp_path, stub_config) as (profile, ctx):
        profile.stub_server.set_scenario(GrokStubScenario(is_child_reply_slow=True))
        agent_name = _new_agent_name("subagent")
        with _created_grok_agent(profile, ctx, agent_name, profile.create_extra_args(ctx)) as state_dir:
            subagents_dir = state_dir / GROK_PLUGIN_STATE_RELATIVE_PATH / "subagents"
            _send(profile, ctx, agent_name, f"{FOREGROUND_SUBAGENT_TRIGGER} delegate {get_short_random_string()}")
            wait_for(
                lambda: subagents_dir.is_dir() and any(subagents_dir.iterdir()),
                timeout=_RESPONSE_TIMEOUT_SECONDS,
                error_message="mngr never registered the running subagent",
            )
            running_subagent_ids = [path.name for path in subagents_dir.iterdir()]
            wait_for(
                lambda: len(_read_spawn_calls(read_common_transcript_records(state_dir))) > 0,
                timeout=_RESPONSE_TIMEOUT_SECONDS,
                poll_interval=0.2,
                error_message="the running subagent's Task call never reached the common transcript",
            )
            records_while_it_runs = read_common_transcript_records(state_dir)
            is_running_at_its_call = any(subagents_dir.iterdir())
            transcript_path = find_root_transcript_path(state_dir, _read_session_id(state_dir))
            assert transcript_path is not None
            transcript_while_it_runs = transcript_path.read_text()
            _wait_for_reply_with(state_dir, "STUB_CHILD_REPLY")
            _wait_for_idle(state_dir)
            records = read_common_transcript_records(state_dir)
            remaining_subagents = list(subagents_dir.iterdir())

    # The Task call is out while its subagent runs, though grok's transcript holds no line of it then: mngr took the
    # call from the spawn's PreToolUse hook, or from its line when a stream pass fell in the ~50 ms grok keeps that
    # line. Its result, once the subagent ends, names the subagent.
    assert is_running_at_its_call
    assert _read_spawn_results(records_while_it_runs) == []
    assert remaining_subagents == []
    (spawn_call,) = _read_spawn_calls(records)
    assert spawn_call["tool_call_id"] not in transcript_while_it_runs, transcript_while_it_runs
    assert _read_spawn_calls(records_while_it_runs) == [spawn_call]
    (call_step,) = [record for record in records if spawn_call in record.get("tool_calls", [])]
    spawn_input = {"description": "stub subagent fg", "prompt": SUBAGENT_PROMPT}
    if "-start-" in call_step["event_id"]:
        assert spawn_call["arguments"] == spawn_input
    else:
        assert spawn_input.items() <= spawn_call["arguments"].items(), spawn_call
    (spawn_result,) = _read_spawn_results(records)
    assert "extra" not in spawn_call
    assert spawn_result["source_call_id"] == spawn_call["tool_call_id"]
    child_session_id = spawn_result["extra"]["subagent_session_id"]
    assert [child_session_id] == running_subagent_ids
    assert spawn_result["extra"]["subagent_type"] == "general-purpose"
    child_records = [record for record in records if record.get("extra", {}).get("session_id") == child_session_id]
    assert all(record["extra"]["is_sidechain"] for record in child_records)
    assert any(record.get("source") == "user" and SUBAGENT_PROMPT in record["message"] for record in child_records)
    assert any(record.get("source") == "agent" and "STUB_CHILD_REPLY" in record["message"] for record in child_records)


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
@pytest.mark.rsync
@pytest.mark.timeout(600)
def test_grok_prompt_reaches_the_common_transcript_before_grok_writes_it_at_its_turn_s_end(
    build_hermetic_grok_agent_environment: Callable[[str], dict[str, str]], tmp_path: Path
) -> None:
    run_id = get_short_random_string()
    lines = [f"Line {index} of a prompt with no tool call, {run_id}." for index in range(40)]
    message = "\n".join([f"{HELD_REPLY_TRIGGER} hold the reply {run_id}", *lines])

    with _running_grok_profile(
        build_hermetic_grok_agent_environment, tmp_path, GrokStubServerConfig(held_reply_seconds=PositiveFloat(15.0))
    ) as (profile, ctx):
        agent_name = _new_agent_name("prompt")
        with _created_grok_agent(profile, ctx, agent_name, profile.create_extra_args(ctx)) as state_dir:
            _send(profile, ctx, agent_name, message)
            wait_for(
                lambda: _has_step_with(state_dir, "user", run_id),
                timeout=_RESPONSE_TIMEOUT_SECONDS,
                poll_interval=0.2,
                error_message="the prompt never reached the common transcript",
            )
            records_while_held = read_common_transcript_records(state_dir)
            is_active_while_held = (state_dir / ACTIVE_MARKER_FILENAME).exists()
            transcript_path = find_root_transcript_path(state_dir, _read_session_id(state_dir))
            assert transcript_path is not None
            transcript_while_held = transcript_path.read_text()
            _wait_for_reply_with(state_dir, "STUB_HELD_REPLY")
            _wait_for_idle(state_dir)
            records = read_common_transcript_records(state_dir)
            transcript_text = transcript_path.read_text()

    # Grok writes a turn with no tool call into its transcript as it ends: the user step came from its submission.
    assert message.count("\n") > 0 and len(message) > LONG_MESSAGE_THRESHOLD
    assert is_active_while_held
    assert run_id not in transcript_while_held, transcript_while_held
    assert _steps_with(records_while_held, "agent", "STUB_HELD_REPLY") == []
    (user_step,) = _steps_with(records, "user", run_id)
    assert _steps_with(records_while_held, "user", run_id) == [user_step]
    assert _steps_with(records, "system", run_id) == []
    prompt_lines = [
        line for line in transcript_text.splitlines() if json.loads(line).get("role") == "user" and run_id in line
    ]
    (prompt_line,) = prompt_lines
    line_text = "\n".join(part["text"] for part in json.loads(prompt_line)["message"]["content"] if "text" in part)
    assert user_step["message"] == message
    assert unwrap_user_text(line_text) == message


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
@pytest.mark.rsync
@pytest.mark.timeout(600)
def test_grok_restart_after_new_resumes_the_new_session(
    build_hermetic_grok_agent_environment: Callable[[str], dict[str, str]], tmp_path: Path
) -> None:
    run_id = get_short_random_string()
    first_secret = f"SECRET-first{run_id}"
    second_secret = f"SECRET-second{run_id}"

    with _running_grok_profile(build_hermetic_grok_agent_environment, tmp_path, GrokStubServerConfig()) as (
        profile,
        ctx,
    ):
        agent_name = _new_agent_name("new")
        with _created_grok_agent(profile, ctx, agent_name, profile.create_extra_args(ctx)) as state_dir:
            first_session_id = _read_session_id(state_dir)
            _send(
                profile, ctx, agent_name, f"Remember this exact secret for later: {first_secret}. Reply with just OK."
            )
            _wait_for_idle(state_dir)
            _send(profile, ctx, agent_name, "/new")
            wait_for(
                lambda: _read_session_id(state_dir) != first_session_id,
                timeout=_RESPONSE_TIMEOUT_SECONDS,
                error_message="/new never started a new grok session",
            )
            new_session_id = _read_session_id(state_dir)
            _send(
                profile, ctx, agent_name, f"Remember this exact secret for later: {second_secret}. Reply with just OK."
            )
            _wait_for_idle(state_dir)
            _run_mngr_expecting_success(profile, ctx, "stop", agent_name, timeout=_LIFECYCLE_TIMEOUT_SECONDS)
            _run_mngr_expecting_success(
                profile, ctx, "start", agent_name, "--no-connect", timeout=_CREATE_TIMEOUT_SECONDS
            )
            _send(profile, ctx, agent_name, profile.recall_prompt())
            _wait_for_reply_with(state_dir, "STUB_RECALL")
            recall_replies = [
                str(record["message"])
                for record in read_common_transcript_records(state_dir)
                if record.get("source") == "agent" and "STUB_RECALL" in str(record.get("message"))
            ]
            session_id_after_restart = _read_session_id(state_dir)
            roots = (state_dir / ROOTS_RELATIVE_PATH).read_text().split()

    assert session_id_after_restart == new_session_id
    assert roots == [first_session_id, new_session_id]
    assert recall_replies == [f"STUB_RECALL: {second_secret}"]


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
@pytest.mark.rsync
@pytest.mark.timeout(900)
def test_grok_clone_and_adoption_resume_the_session_in_their_own_work_dirs(
    build_hermetic_grok_agent_environment: Callable[[str], dict[str, str]], tmp_path: Path
) -> None:
    secret = f"SECRET-{get_short_random_string()}"

    with _running_grok_profile(build_hermetic_grok_agent_environment, tmp_path, GrokStubServerConfig()) as (
        profile,
        ctx,
    ):
        source_name = _new_agent_name("source")
        with _created_grok_agent(profile, ctx, source_name, profile.create_extra_args(ctx)) as source_state_dir:
            _send(profile, ctx, source_name, f"Remember this exact secret for later: {secret}. Reply with just OK.")
            _wait_for_idle(source_state_dir)
            source_session_id = _read_session_id(source_state_dir)
            source_work_dir = os.path.realpath(_read_agent_work_dir(source_state_dir))

            clone_name = _new_agent_name("clone")
            with _created_grok_agent(profile, ctx, clone_name, ["--no-ensure-clean", "--from", source_name]) as (
                clone_state_dir
            ):
                _send(profile, ctx, clone_name, profile.recall_prompt())
                _wait_for_reply_with(clone_state_dir, secret)
                clone_session_id = _read_session_id(clone_state_dir)
                clone_work_dir = os.path.realpath(_read_agent_work_dir(clone_state_dir))
                clone_session_folders_by_id = list_session_folders_by_id(clone_state_dir)

            adopt_work_dir = tmp_path / "adopt-project"
            _init_grok_source_repo(adopt_work_dir)
            adopt_name = _new_agent_name("adopt")
            # The clone holds a copy of the source session under the same id, so the adoption names its directory.
            source_session_dir = source_state_dir / GROK_SESSIONS_RELATIVE_PATH / source_session_id
            adopt_args = ["--no-ensure-clean", "--source", str(adopt_work_dir), "--adopt", str(source_session_dir)]
            with _created_grok_agent(profile, ctx, adopt_name, adopt_args) as adopt_state_dir:
                _send(profile, ctx, adopt_name, profile.recall_prompt())
                _wait_for_reply_with(adopt_state_dir, secret)
                adopt_session_id = _read_session_id(adopt_state_dir)
                adopted_work_dir = os.path.realpath(_read_agent_work_dir(adopt_state_dir))
                adopt_session_folders_by_id = list_session_folders_by_id(adopt_state_dir)

            source_session_folders_by_id = list_session_folders_by_id(source_state_dir)

    assert len({source_work_dir, clone_work_dir, adopted_work_dir}) == 3
    assert (clone_session_id, adopt_session_id) == (source_session_id, source_session_id)
    assert clone_session_folders_by_id == {source_session_id: [clone_work_dir]}
    assert adopt_session_folders_by_id == {source_session_id: [adopted_work_dir]}
    assert source_session_folders_by_id == {source_session_id: [source_work_dir]}


def _list_agent_state_and_pid(
    profile: _GrokReleaseProfile, ctx: AgentReleaseContext, agent_name: str
) -> tuple[str, int | None]:
    """The agent's state and main process id, as ``mngr list`` reports them."""
    listing = _run_mngr_expecting_success(
        profile, ctx, "list", "--provider", "local", "--format", "json", timeout=_LIFECYCLE_TIMEOUT_SECONDS
    )
    (listed_agent,) = [agent for agent in json.loads(listing.stdout)["agents"] if agent["name"] == agent_name]
    return listed_agent["state"], listed_agent["pid"]


def _read_process_column(pid: int, column: str) -> str:
    """The process's ``ps`` column, e.g. ``comm``; empty when the process is gone."""
    listing = subprocess.run(["ps", "-o", f"{column}=", "-p", str(pid)], capture_output=True, text=True, check=False)
    return listing.stdout.strip()


def _agent_pane_target(ctx: AgentReleaseContext, agent_name: str) -> TmuxWindowTarget:
    """The tmux target of the agent's primary window."""
    return TmuxWindowTarget(session_name=f"{ctx.env['MNGR_PREFIX']}{agent_name}")


def _send_keys_to_agent_pane(ctx: AgentReleaseContext, agent_name: str, *key_args: str) -> None:
    subprocess.run(
        ["tmux", "send-keys", "-t", *shlex.split(_agent_pane_target(ctx, agent_name).as_shell_arg()), *key_args],
        check=True,
        timeout=_TMUX_COMMAND_TIMEOUT_SECONDS,
    )


def _switch_screen_mode(ctx: AgentReleaseContext, agent_name: str, pid: int, mode: str) -> None:
    """Enter grok's ``/<mode>`` command in the agent's pane, then wait until process ``pid`` runs with ``--<mode>``."""
    _send_keys_to_agent_pane(ctx, agent_name, "-l", f"/{mode}")
    _send_keys_to_agent_pane(ctx, agent_name, "Enter")
    wait_for(
        lambda: f"--{mode}" in _read_process_column(pid, "args"),
        timeout=_RESPONSE_TIMEOUT_SECONDS,
        poll_interval=0.2,
        error_message=f"grok never re-executed itself with --{mode} after /{mode}",
    )


@pytest.mark.release
@pytest.mark.flaky
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
@pytest.mark.rsync
@pytest.mark.timeout(600)
def test_grok_agent_keeps_its_state_and_pid_after_grok_re_executes_itself(
    build_hermetic_grok_agent_environment: Callable[[str], dict[str, str]], tmp_path: Path
) -> None:
    stub_config = GrokStubServerConfig(slow_reply_seconds=PositiveFloat(30.0))

    with _running_grok_profile(build_hermetic_grok_agent_environment, tmp_path, stub_config) as (profile, ctx):
        agent_name = _new_agent_name("reexec")
        create_args = [*profile.create_extra_args(ctx), "--env", _SCREEN_MODE_SWITCH_BY_RE_EXECUTING]
        with _created_grok_agent(profile, ctx, agent_name, create_args) as state_dir:
            state_before, pid_before = _list_agent_state_and_pid(profile, ctx, agent_name)
            assert pid_before is not None, f"mngr list reported no pid for the new agent (state {state_before})"
            _switch_screen_mode(ctx, agent_name, pid_before, "minimal")
            wait_for(
                lambda: _MINIMAL_MODE_STATUS_TEXT in capture_tmux_pane_contents(_agent_pane_target(ctx, agent_name)),
                timeout=_RESPONSE_TIMEOUT_SECONDS,
                poll_interval=0.2,
                error_message="the re-executed grok never drew its minimal screen",
            )
            _switch_screen_mode(ctx, agent_name, pid_before, "fullscreen")
            comm_after_re_executing = _read_process_column(pid_before, "comm")
            listed_after_re_executing = _list_agent_state_and_pid(profile, ctx, agent_name)
            assert listed_after_re_executing == ("WAITING", pid_before), (
                f"ps lists grok {read_pinned_grok_version()} after it re-executed itself as {comm_after_re_executing!r}"
            )
            _send(profile, ctx, agent_name, f"{SLOW_REPLY_TRIGGER} keep busy {get_short_random_string()}")
            wait_for(
                lambda: (state_dir / ACTIVE_MARKER_FILENAME).exists(),
                timeout=_RESPONSE_TIMEOUT_SECONDS,
                error_message="the turn after grok re-executed itself never started",
            )
            listed_during_turn = _list_agent_state_and_pid(profile, ctx, agent_name)
            _wait_for_idle(state_dir)
            listed_after_turn = _list_agent_state_and_pid(profile, ctx, agent_name)

    assert listed_during_turn == ("RUNNING", pid_before)
    assert listed_after_turn == ("WAITING", pid_before)


def _list_pids_running(script_path: Path) -> list[str]:
    """The pids of the processes whose command line names ``script_path``."""
    result = subprocess.run(["pgrep", "-f", str(script_path)], capture_output=True, text=True, check=False)
    return result.stdout.split()


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
@pytest.mark.rsync
@pytest.mark.timeout(900)
def test_grok_upgrade_moves_an_agent_onto_new_files_and_keeps_its_conversation(
    build_hermetic_grok_agent_environment: Callable[[str], dict[str, str]], tmp_path: Path
) -> None:
    secret = f"SECRET-{get_short_random_string()}"

    with _running_grok_profile(build_hermetic_grok_agent_environment, tmp_path, GrokStubServerConfig()) as (
        profile,
        ctx,
    ):
        agent_name = _new_agent_name("upgrade")
        with _created_grok_agent(profile, ctx, agent_name, profile.create_extra_args(ctx)) as state_dir:
            _send(profile, ctx, agent_name, f"Remember this exact secret for later: {secret}. Reply with just OK.")
            _wait_for_idle(state_dir)
            session_id_before = _read_session_id(state_dir)
            hook_handler_path = state_dir / GROK_HOME_RELATIVE_PATH / "hooks" / "grok_hook.py"
            created_hook_handler = hook_handler_path.read_text()
            # Make it look like an older mngr created it.
            hook_handler_path.write_text(created_hook_handler + "\n# an older handler\n")
            (state_dir / "commands" / "mngr_background_task_lib.sh").unlink()
            data_before = (state_dir / "data.json").read_bytes()
            supervisor_path = state_dir / "commands" / "grok_background_tasks.sh"
            streamer_path = state_dir / "commands" / "grok_transcript_streamer.py"
            supervisor_pids_before = _list_pids_running(supervisor_path)

            upgrade = _run_mngr_expecting_success(profile, ctx, "upgrade", agent_name, timeout=_CREATE_TIMEOUT_SECONDS)

            hook_handler_after_upgrade = hook_handler_path.read_text()
            is_background_task_lib_restored = (state_dir / "commands" / "mngr_background_task_lib.sh").is_file()
            data_after_upgrade = (state_dir / "data.json").read_bytes()
            supervisor_pids_after = _list_pids_running(supervisor_path)
            streamer_pids_after = _list_pids_running(streamer_path)
            _send(profile, ctx, agent_name, profile.recall_prompt())
            _wait_for_reply_with(state_dir, "STUB_RECALL")
            _wait_for_idle(state_dir)
            recall_replies = [
                str(record["message"])
                for record in read_common_transcript_records(state_dir)
                if record.get("source") == "agent" and "STUB_RECALL" in str(record.get("message"))
            ]
            session_id_after_upgrade = _read_session_id(state_dir)
            turn_end = (state_dir / TURN_END_FILENAME).read_text()
            second_upgrade = _run_mngr_expecting_success(
                profile, ctx, "upgrade", agent_name, timeout=_CREATE_TIMEOUT_SECONDS
            )

    assert f"upgraded {agent_name} (restarted)" in upgrade.stdout, upgrade.stdout
    assert hook_handler_after_upgrade == created_hook_handler
    assert is_background_task_lib_restored
    assert data_after_upgrade == data_before
    assert len(supervisor_pids_before) == 1, supervisor_pids_before
    assert len(supervisor_pids_after) == 1 and supervisor_pids_after != supervisor_pids_before, (
        f"expected one supervisor started by the upgrade, found {supervisor_pids_after} "
        f"(before the upgrade: {supervisor_pids_before})"
    )
    assert len(streamer_pids_after) == 1, streamer_pids_after
    assert session_id_after_upgrade == session_id_before
    assert recall_replies == [f"STUB_RECALL: {secret}"]
    assert "kind:COMPLETED" in turn_end
    assert f"current {agent_name}" in second_upgrade.stdout, second_upgrade.stdout


@pytest.mark.release
@pytest.mark.tmux
@pytest.mark.rsync
@pytest.mark.timeout(600)
def test_grok_start_whose_resume_fails_exits_non_zero_and_leaves_the_agent_done_on_its_session(
    build_hermetic_grok_agent_environment: Callable[[str], dict[str, str]], tmp_path: Path
) -> None:
    secret = f"SECRET-{get_short_random_string()}"
    resume_failure_flag = tmp_path / "fail_resume"
    launcher_path = tmp_path / "resume_failing_launcher.sh"
    write_executable_script(
        launcher_path, _RESUME_FAILING_LAUNCHER_SCRIPT.format(flag_path=shlex.quote(str(resume_failure_flag)))
    )

    with _running_grok_profile(build_hermetic_grok_agent_environment, tmp_path, GrokStubServerConfig()) as (
        profile,
        ctx,
    ):
        agent_name = _new_agent_name("resumefail")
        create_args = [
            *profile.create_extra_args(ctx),
            "--setting",
            f"agent_types.grok.command={shlex.quote(str(launcher_path))} grok",
        ]
        with _created_grok_agent(profile, ctx, agent_name, create_args) as state_dir:
            _send(profile, ctx, agent_name, f"Remember this exact secret for later: {secret}. Reply with just OK.")
            _wait_for_idle(state_dir)
            session_id = _read_session_id(state_dir)
            roots_before = (state_dir / ROOTS_RELATIVE_PATH).read_text()
            _run_mngr_expecting_success(profile, ctx, "stop", agent_name, timeout=_LIFECYCLE_TIMEOUT_SECONDS)
            resume_failure_flag.touch()
            failed_start = profile.run_mngr(ctx, "start", agent_name, "--no-connect", timeout=_CREATE_TIMEOUT_SECONDS)
            wait_for(
                lambda: len(read_launch_log_messages(state_dir)) >= 2
                and not _list_pids_running(state_dir / "commands" / LAUNCH_SCRIPT_NAME),
                timeout=_RESPONSE_TIMEOUT_SECONDS,
                poll_interval=0.5,
                error_message="the launch script did not end after its resume launch",
            )
            state_after_failure, _ = _list_agent_state_and_pid(profile, ctx, agent_name)
            launch_messages = read_launch_log_messages(state_dir)
            session_id_after_failure = _read_session_id(state_dir)
            roots_after_failure = (state_dir / ROOTS_RELATIVE_PATH).read_text()
            stored_session_ids = sorted(path.name for path in (state_dir / GROK_SESSIONS_RELATIVE_PATH).iterdir())

            resume_failure_flag.unlink()
            _run_mngr_expecting_success(profile, ctx, "stop", agent_name, timeout=_LIFECYCLE_TIMEOUT_SECONDS)
            _run_mngr_expecting_success(
                profile, ctx, "start", agent_name, "--no-connect", timeout=_CREATE_TIMEOUT_SECONDS
            )
            _send(profile, ctx, agent_name, profile.recall_prompt())
            _wait_for_reply_with(state_dir, "STUB_RECALL")
            recall_replies = [
                str(record["message"])
                for record in read_common_transcript_records(state_dir)
                if record.get("source") == "agent" and "STUB_RECALL" in str(record.get("message"))
            ]

    assert failed_start.returncode == 1, failed_start.stdout + failed_start.stderr
    assert f"Agent {agent_name} is not ready: grok's SessionStart hook did not run" in failed_start.stderr
    assert launch_messages == [
        f"Launching grok (new) with session {session_id}",
        f"Launching grok (resume) with session {session_id}",
    ]
    assert state_after_failure == "DONE"
    assert (session_id_after_failure, roots_after_failure) == (session_id, roots_before)
    assert stored_session_ids == [session_id]
    assert recall_replies == [f"STUB_RECALL: {secret}"]
