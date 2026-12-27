"""Release test: full end-to-end flow for the antigravity (``agy``) agent type.

Drives the real ``mngr`` CLI against the real ``agy`` binary through the shared agent
release lifecycle (create -> WAITING -> message -> transcript -> stop/start resume ->
destroy). The arc and assertions live in ``imbue.mngr.agents.agent_release_testing``;
this file supplies antigravity's plumbing via an :class:`AgentReleaseProfile`.

antigravity authenticates from ``$HOME/.gemini`` (it has no config-dir override -- the
plugin relocates ``$HOME`` per agent and shares the oauth token by symlink). The autouse
``setup_test_mngr_env`` fixture redirects ``$HOME`` to a temp dir, so this test seeds the
real ``~/.gemini`` auth (including the shared oauth token, when agy wrote one rather than
keeping it in the macOS keychain) and a ``settings.json`` into that redirected home for the
plugin to find. On macOS it also seeds ``Library/Keychains`` (a symlink to the real one) so the
plugin's keychain symlink resolves -- without it agy's os_crypt blocks on a "keychain
cannot be found" dialog. Everything else agy needs -- HOME relocation, the non-dotted
workspace symlink, trust seeding, NUX skip -- the plugin handles itself.

The model is pinned to a Claude model via the seeded ``settings.json`` (agy reads its
model from settings, so the spaces/parens in the display name never reach a shell): agy's
default Gemini model can hit per-account usage limits, whereas a Claude model is reliable.

Requires the ``agy`` binary on PATH and a signed-in agy: ``~/.gemini/oauth_creds.json``, or
``MNGR_AGY_TEST_SIGNED_IN=1`` where agy keeps its sign-in in the OS keyring and writes no file (macOS);
skipped otherwise. Not run in CI.

The immediate-refusal and session_title tests are the exception: they run offline in agy's Gemini API-key mode
against a local HTTP stub that rejects every request, so they need only the ``agy`` binary on PATH (no
sign-in, no pinned model).
"""

from __future__ import annotations

import http.server
import json
import os
import shutil
import socketserver
import subprocess
import threading
import time
from collections.abc import Generator
from collections.abc import Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from typing import ClassVar
from typing import Final

import psutil
import pytest

from imbue.mngr.agents.agent_release_testing import AgentReleaseContext
from imbue.mngr.agents.agent_release_testing import AgentReleaseProfile
from imbue.mngr.agents.agent_release_testing import agent_state_dir
from imbue.mngr.agents.agent_release_testing import is_step_from
from imbue.mngr.agents.agent_release_testing import marker_path
from imbue.mngr.agents.agent_release_testing import read_common_records
from imbue.mngr.agents.agent_release_testing import run_agent_release_lifecycle
from imbue.mngr.agents.agent_release_testing import run_message_delivery_journey
from imbue.mngr.agents.agent_release_testing import run_question_mark_message_delivery
from imbue.mngr.agents.agent_release_testing import send_expecting_success
from imbue.mngr.agents.agent_release_testing import step_message
from imbue.mngr.agents.agent_release_testing import wait_for_records
from imbue.mngr.primitives import AgentLifecycleState
from imbue.mngr.primitives import BackgroundTaskKind
from imbue.mngr.utils.polling import poll_until
from imbue.mngr.utils.testing import get_short_random_string
from imbue.mngr.utils.testing import init_git_repo
from imbue.mngr.utils.testing import mngr_agent_cleanup
from imbue.mngr.utils.testing import read_session_title_in
from imbue.mngr.utils.testing import run_mngr_subprocess
from imbue.mngr.utils.testing import send_tmux_keys_to_agent
from imbue.mngr_antigravity.antigravity_config import PERMISSIONS_WAITING_FILENAME
from imbue.mngr_antigravity.antigravity_config import READY_MARKER_FILENAME
from imbue.mngr_antigravity.antigravity_config import get_antigravity_hooks_config_path
from imbue.mngr_antigravity.antigravity_config import get_antigravity_oauth_token_path
from imbue.mngr_antigravity.antigravity_config import get_antigravity_settings_path
from imbue.mngr_antigravity.resources.testing import build_release_test_env
from imbue.mngr_antigravity.resources.testing import read_installed_agy_version
from imbue.mngr_antigravity.resources.testing import seed_macos_keychains

# Resolved at import time, before the autouse fixture redirects $HOME: the real ~/.gemini
# auth the plugin reads and shares into each per-agent home. agy signs in from the
# top-level oauth creds (``oauth_creds.json``/``google_accounts.json``), not just the
# antigravity-cli token -- whichever of them exist must be seeded into the redirected HOME
# or the agent comes up unauthenticated and can't run a turn.
_REAL_GEMINI = Path.home() / ".gemini"
_REAL_OAUTH_TOKEN = get_antigravity_oauth_token_path(Path.home())
_REAL_SETTINGS = get_antigravity_settings_path(Path.home())
_TOP_LEVEL_AUTH_FILES = ("oauth_creds.json", "google_accounts.json")

# An agy "models" display name for a Claude model. agy's default Gemini model can hit
# per-account usage limits; a Claude model is reliable. Seeded into settings.json, so the
# spaces/parens never reach a shell (unlike a model passed as a cli_arg). Overridable via
# MNGR_AGY_TEST_MODEL so a run can switch to a model that still has quota (agy quotas are
# per-model) -- must be an exact `agy models` display name. Update the default if the
# account's available models change.
_MODEL = os.environ.get("MNGR_AGY_TEST_MODEL", "Claude Sonnet 4.6 (Thinking)")

# Set to 1 to vouch that agy is signed in where it keeps its sign-in in the OS keyring and writes no file to check.
_SIGNED_IN_ENV_VAR: Final[str] = "MNGR_AGY_TEST_SIGNED_IN"

# Outlasts the turn that starts the command, which the test then ends itself.
_BACKGROUND_SLEEP_SECONDS: Final[int] = 317
_BACKGROUND_SLEEP_PROMPT: Final[str] = (
    f"Use your command tool to run exactly `sleep {_BACKGROUND_SLEEP_SECONDS}`, with nothing else on the command "
    "line (no `&`), and let the tool leave it running in the background: do not wait for it to finish and do not "
    "check on it. Then reply with just OK."
)
_CREATE_TIMEOUT_SECONDS: Final[float] = 600.0
_TURN_TIMEOUT_SECONDS: Final[float] = 300.0
_LIST_TIMEOUT_SECONDS: Final[float] = 120.0
_UPGRADE_TIMEOUT_SECONDS: Final[float] = 300.0


class _AntigravityReleaseProfile(AgentReleaseProfile):
    agent_type = "antigravity"
    common_transcript_subdir = "antigravity"
    # agy observes the RUNNING marker (it sets the marker on PreInvocation and its Enter path
    # waits on the busy-signal, so the marker is present once `message` returns). The decoder
    # maps agy's per-step ModelUsageStats onto agent-step metrics, but the usage assertion stays
    # off until a live agy run confirms the seed turn's planner steps carry it.
    # FIXME(agy-forces-tool-call): forces_tool_call stays False because a single forced-tool
    # turn never carries a tool_result. agy DOES make the call (the converter surfaces the
    # nested assistant tool_call), but agy runs the command async (WaitMsBeforeAsync) and ends
    # the turn before the GENERIC result step settles, so the result lands only after the
    # turn. Capture is a live ~1s SQLite poll plus a turn-end flush, not a turn snapshot.
    # Confirmed independent of quota (reproduced on a quota-healthy Gemini model) and prompt.
    # Enabling this needs agy to persist a settled result in-turn.
    forces_tool_call = False
    asserts_usage = False
    # This is the store the adopt-from-preserved arc adopts: after destroy, the harness
    # creates a fresh agent in a new worktree that adopts the just-preserved conversation
    # (via --adopt) and asserts it recalls the secret.
    native_session_preserved_relpaths = ("plugin/antigravity/home/.gemini/antigravity-cli/conversations",)

    def adopt_session_arg(self, preserved_dir: Path) -> str:
        # agy resumes by conversation id (directory-agnostic), so hand the adopting create the
        # root conversation id -- the plugin resolves it against the preserved store and copies
        # it into the new agent's home. The preserved dir mirrors the agent state dir, so the
        # root_conversation pointer file sits at its top level.
        return (preserved_dir / "root_conversation").read_text().strip()

    def unavailable_reason(self) -> str | None:
        is_signed_in = (_REAL_GEMINI / "oauth_creds.json").exists() or os.environ.get(_SIGNED_IN_ENV_VAR) == "1"
        if shutil.which("agy") is None or not is_signed_in:
            return (
                "Release test requires the `agy` binary on PATH and a signed-in agy: ~/.gemini/oauth_creds.json, or "
                f"{_SIGNED_IN_ENV_VAR}=1 where agy keeps its sign-in in the OS keyring."
            )
        return None

    def setup(self, tmp_path: Path) -> AgentReleaseContext:
        env = build_release_test_env(tmp_path)

        # Seed the real ~/.gemini auth + a settings.json (pinning a Claude model) into the
        # autouse-redirected $HOME, where the plugin reads them to authenticate and share:
        # the top-level oauth creds (so agy is actually signed in), the antigravity-cli
        # token when agy wrote one, and settings.
        seeded_token = get_antigravity_oauth_token_path(Path(env["HOME"]))
        seeded_token.parent.mkdir(parents=True, exist_ok=True)
        seeded_gemini = Path(env["HOME"]) / ".gemini"
        for name in _TOP_LEVEL_AUTH_FILES:
            source = _REAL_GEMINI / name
            if source.exists():
                shutil.copy2(source, seeded_gemini / name)
        # agy stores its token in the OS keyring when one exists, so on macOS the file may be
        # absent and the keychain seeded below is what signs the agent in.
        if _REAL_OAUTH_TOKEN.exists():
            shutil.copy2(_REAL_OAUTH_TOKEN, seeded_token)
        settings = json.loads(_REAL_SETTINGS.read_text()) if _REAL_SETTINGS.exists() else {}
        settings["model"] = _MODEL
        get_antigravity_settings_path(Path(env["HOME"])).write_text(json.dumps(settings))

        seed_macos_keychains(Path(env["HOME"]))

        work_dir = tmp_path / "work"
        init_git_repo(work_dir, initial_commit=True)
        return AgentReleaseContext(env=env, project_dir=work_dir, host_dir=Path(env["MNGR_HOST_DIR"]))

    def create_extra_args(self, ctx: AgentReleaseContext) -> Sequence[str]:
        return ["--no-ensure-clean", "--source", str(ctx.project_dir)]

    def run_mngr(self, ctx: AgentReleaseContext, *args: str, timeout: float) -> subprocess.CompletedProcess[str]:
        return run_mngr_subprocess(*args, env=dict(ctx.env), timeout=timeout)


@pytest.mark.release
@pytest.mark.tmux
@pytest.mark.rsync
# Known-flaky: the post-resume "recall" step occasionally hits agy's TUI "Timeout waiting for
# message submission signal (waited 90.0s)" and fails -- the conversation restores correctly,
# only the message submit into the resumed TUI hangs. Seen once in two local runs on agy 1.0.8.
@pytest.mark.flaky
# Outer wall-clock safety net around the harness's per-phase poll timeouts -- not a measure of
# expected runtime. A healthy run is ~25s (measured: one local run passed in 24s; a flaky run
# that hung 90s on the recall submit still finished in ~111s). Lowered from 1500s, which was
# copied from the opencode/pi sibling tests before this test had ever completed a run.
@pytest.mark.timeout(600)
def test_antigravity_agent_full_lifecycle(tmp_path: Path) -> None:
    """The antigravity agent survives the full real-CLI release lifecycle end to end.

    Drives ``mngr`` against the real ``agy`` binary through every stage of the shared agent
    release arc and asserts each stage's effect: create reaches WAITING; a ``message`` turn
    completes and sets the RUNNING marker; the transcript surfaces the assistant's reply; a
    stop/start cycle resumes the same conversation so the agent still recalls a secret given
    before the restart; and an ``--adopt`` create in a fresh worktree, fed the preserved
    conversation id, recalls that same secret -- proving the native session was preserved and
    re-adopted. Each assertion fails if its stage were a no-op (auth not seeded, turn not run,
    transcript not decoded, resume/adopt not carrying conversation state forward).
    """
    run_agent_release_lifecycle(_AntigravityReleaseProfile(), tmp_path)


@pytest.mark.release
@pytest.mark.tmux
@pytest.mark.rsync
@pytest.mark.flaky
@pytest.mark.timeout(900)
def test_antigravity_message_delivery_journey(tmp_path: Path) -> None:
    """Drive the evidence-confirmed send pipeline through its racey delivery scenarios.

    agy confirms sends via its ``active`` marker (maintained by the statusLine
    on every busy sample), so this proves the marker-probe path: idle delivery,
    send-while-busy, rapid sequential sends, and a long buffer-pasted message
    -- each delivered exactly once. Marked flaky like the lifecycle test: agy
    shares its infrastructure-level startup variance.
    """
    run_message_delivery_journey(_AntigravityReleaseProfile(), tmp_path)


@pytest.mark.release
@pytest.mark.tmux
@pytest.mark.rsync
@pytest.mark.flaky
@pytest.mark.timeout(900)
def test_antigravity_question_mark_messages_are_delivered_whole(tmp_path: Path) -> None:
    """A lone ``?`` and a message starting with ``?`` each land as one whole turn.

    Typed into an empty input box, agy takes a ``?`` as its help key and the help screen
    swallows the keys after it, so these messages are pasted.
    """
    run_question_mark_message_delivery(_AntigravityReleaseProfile(), tmp_path)


def _read_listed_agent(profile: AgentReleaseProfile, ctx: AgentReleaseContext, agent_name: str) -> dict[str, Any]:
    """The agent as ``mngr list`` reports it."""
    listing = profile.run_mngr(ctx, "list", "--provider", "local", "--format", "json", timeout=_LIST_TIMEOUT_SECONDS)
    assert listing.returncode == 0, f"mngr list failed:\n{listing.stdout}\n{listing.stderr}"
    (listed_agent,) = [agent for agent in json.loads(listing.stdout)["agents"] if agent["name"] == agent_name]
    return listed_agent


def _read_state_and_background_tasks(
    profile: AgentReleaseProfile, ctx: AgentReleaseContext, agent_name: str
) -> tuple[str, list[tuple[str, str]]]:
    """The agent's state and the kind and native type of each of its background tasks, as ``mngr list`` reports them."""
    listed_agent = _read_listed_agent(profile, ctx, agent_name)
    return listed_agent["state"], [(task["kind"], task["native_type"]) for task in listed_agent["background_tasks"]]


@pytest.mark.release
@pytest.mark.harness_internals(harness="antigravity")
@pytest.mark.tmux
@pytest.mark.rsync
@pytest.mark.timeout(900)
def test_antigravity_agent_reads_running_background_while_a_backgrounded_command_runs(tmp_path: Path) -> None:
    """A turn that leaves a command running reads RUNNING_BACKGROUND with one SHELL task, then WAITING once it ends.

    Pins that agy's statusLine payload counts the command in ``task_count`` and stops counting it when it ends.
    """
    profile = _AntigravityReleaseProfile()
    reason = profile.unavailable_reason()
    if reason is not None:
        pytest.skip(reason)

    ctx = profile.setup(tmp_path)
    agent_name = f"antigravity-background-{get_short_random_string()}"
    drift = (
        f"(agy version: {read_installed_agy_version()}; consumer: statusline.sh, which writes one agy-task-<n> "
        "record per task the statusLine payload's task_count counts)"
    )
    with mngr_agent_cleanup(agent_name, env=dict(ctx.env)):
        create = profile.run_mngr(
            ctx,
            "create",
            agent_name,
            profile.agent_type,
            "--no-connect",
            "--yes",
            *profile.create_extra_args(ctx),
            "-S",
            "agent_types.antigravity.auto_allow_permissions=true",
            timeout=_CREATE_TIMEOUT_SECONDS,
        )
        assert create.returncode == 0, f"create failed:\n{create.stdout}\n{create.stderr}"

        send_expecting_success(profile, ctx, agent_name, _BACKGROUND_SLEEP_PROMPT)
        assert poll_until(
            lambda: _read_state_and_background_tasks(profile, ctx, agent_name)
            == (AgentLifecycleState.RUNNING_BACKGROUND, [(BackgroundTaskKind.SHELL, "task_count")]),
            timeout=_TURN_TIMEOUT_SECONDS,
            poll_interval=2.0,
        ), (
            f"after the turn that backgrounded `sleep {_BACKGROUND_SLEEP_SECONDS}` the agent never read "
            "RUNNING_BACKGROUND with one SHELL task of native type task_count; mngr list reports "
            f"{_read_state_and_background_tasks(profile, ctx, agent_name)} {drift}"
        )

        agy_pid = _read_listed_agent(profile, ctx, agent_name)["pid"]
        sleep_processes = [
            process
            for process in psutil.Process(agy_pid).children(recursive=True)
            if process.as_dict(["cmdline"])["cmdline"] == ["sleep", str(_BACKGROUND_SLEEP_SECONDS)]
        ]
        assert len(sleep_processes) == 1, (
            f"expected one `sleep {_BACKGROUND_SLEEP_SECONDS}` under the agent's process {agy_pid}, "
            f"found {sleep_processes}"
        )
        sleep_processes[0].terminate()
        assert poll_until(
            lambda: _read_state_and_background_tasks(profile, ctx, agent_name) == (AgentLifecycleState.WAITING, []),
            timeout=_TURN_TIMEOUT_SECONDS,
            poll_interval=2.0,
        ), (
            "the agent never read WAITING with no background task after its backgrounded command ended; mngr list "
            f"reports {_read_state_and_background_tasks(profile, ctx, agent_name)} {drift}"
        )


def _list_pids_running(script_path: Path) -> list[str]:
    """The pids of the processes whose command line names ``script_path``."""
    result = subprocess.run(["pgrep", "-f", str(script_path)], capture_output=True, text=True, check=False)
    return result.stdout.split()


def _send_and_wait_for_reply_with(
    profile: AgentReleaseProfile, ctx: AgentReleaseContext, agent_name: str, prompt: str, reply_text: str
) -> None:
    """Send ``prompt``, then wait until a later agent step carrying ``reply_text`` reaches the transcript and the turn ends."""
    prior_record_count = len(read_common_records(ctx.host_dir, profile.common_transcript_subdir))
    send_expecting_success(profile, ctx, agent_name, prompt)
    wait_for_records(
        ctx.host_dir,
        profile.common_transcript_subdir,
        lambda records: any(
            is_step_from(record, "agent") and reply_text in step_message(record)
            for record in records[prior_record_count:]
        ),
        timeout=_TURN_TIMEOUT_SECONDS,
        description=f"no reply carrying {reply_text!r} to {prompt!r}",
    )
    assert poll_until(
        lambda: not marker_path(ctx.host_dir).exists(), timeout=_TURN_TIMEOUT_SECONDS, poll_interval=1.0
    ), f"the turn {prompt!r} did not end within {_TURN_TIMEOUT_SECONDS:.0f}s: the `active` marker is still set"


@pytest.mark.release
@pytest.mark.harness_internals(harness="antigravity")
@pytest.mark.tmux
@pytest.mark.rsync
@pytest.mark.timeout(900)
def test_antigravity_upgrade_moves_an_agent_onto_new_files_and_keeps_its_conversation(tmp_path: Path) -> None:
    """An agent with stale mngr files and config entries restarts on this mngr's, resumes its conversation, and runs the turn-end hook."""
    profile = _AntigravityReleaseProfile()
    reason = profile.unavailable_reason()
    if reason is not None:
        pytest.skip(reason)

    ctx = profile.setup(tmp_path)
    agent_name = f"antigravity-upgrade-{get_short_random_string()}"
    secret = f"SECRET-{get_short_random_string()}"
    with mngr_agent_cleanup(agent_name, env=dict(ctx.env)):
        create = profile.run_mngr(
            ctx,
            "create",
            agent_name,
            profile.agent_type,
            "--no-connect",
            "--yes",
            *profile.create_extra_args(ctx),
            timeout=_CREATE_TIMEOUT_SECONDS,
        )
        assert create.returncode == 0, f"create failed:\n{create.stdout}\n{create.stderr}"
        state_dir = agent_state_dir(ctx.host_dir)
        _send_and_wait_for_reply_with(profile, ctx, agent_name, profile.seed_prompt(secret), "OK")

        # Make it look like an older mngr created it: mngr's entries in agy's config files and its scripts are stale.
        agy_home = state_dir / "plugin" / "antigravity" / "home"
        hooks_path = get_antigravity_hooks_config_path(agy_home)
        settings_path = get_antigravity_settings_path(agy_home)
        created_hooks = json.loads(hooks_path.read_text())
        created_settings = json.loads(settings_path.read_text())
        hooks_path.write_text(json.dumps({"mngr": {"PreInvocation": created_hooks["mngr"]["PreInvocation"][:1]}}))
        settings_path.write_text(
            json.dumps({key: value for key, value in created_settings.items() if key != "statusLine"})
        )
        (state_dir / "commands" / "turn_end_hook.sh").unlink()
        (state_dir / "commands" / "mngr_background_task_lib.sh").unlink()
        (state_dir / "turn_end").unlink(missing_ok=True)
        data_before = (state_dir / "data.json").read_bytes()
        supervisor_path = state_dir / "commands" / "antigravity_background_tasks.sh"
        supervisor_pids_before = _list_pids_running(supervisor_path)

        upgrade = profile.run_mngr(ctx, "upgrade", agent_name, timeout=_UPGRADE_TIMEOUT_SECONDS)

        hooks_after_upgrade = json.loads(hooks_path.read_text())
        settings_after_upgrade = json.loads(settings_path.read_text())
        restored_paths = [
            path.name
            for path in (
                state_dir / "commands" / "turn_end_hook.sh",
                state_dir / "commands" / "mngr_background_task_lib.sh",
            )
            if path.is_file()
        ]
        data_after_upgrade = (state_dir / "data.json").read_bytes()
        supervisor_pids_after = _list_pids_running(supervisor_path)
        _send_and_wait_for_reply_with(profile, ctx, agent_name, profile.recall_prompt(), secret)
        turn_end_path = state_dir / "turn_end"
        is_turn_end_recorded = poll_until(
            lambda: turn_end_path.exists() and "kind:COMPLETED" in turn_end_path.read_text(),
            timeout=_TURN_TIMEOUT_SECONDS,
            poll_interval=1.0,
        )
        second_upgrade = profile.run_mngr(ctx, "upgrade", agent_name, timeout=_UPGRADE_TIMEOUT_SECONDS)

    assert upgrade.returncode == 0, f"upgrade failed:\n{upgrade.stdout}\n{upgrade.stderr}"
    assert f"upgraded {agent_name} (restarted)" in upgrade.stdout, upgrade.stdout
    assert hooks_after_upgrade == created_hooks
    assert settings_after_upgrade == created_settings
    assert restored_paths == ["turn_end_hook.sh", "mngr_background_task_lib.sh"]
    assert data_after_upgrade == data_before
    assert len(supervisor_pids_before) == 1, supervisor_pids_before
    assert len(supervisor_pids_after) == 1 and supervisor_pids_after != supervisor_pids_before, (
        f"expected one supervisor started by the upgrade, found {supervisor_pids_after} "
        f"(before the upgrade: {supervisor_pids_before})"
    )
    assert is_turn_end_recorded, "the turn-end hook recorded no completed turn after the upgrade"
    assert second_upgrade.returncode == 0, f"upgrade failed:\n{second_upgrade.stdout}\n{second_upgrade.stderr}"
    assert f"current {agent_name}" in second_upgrade.stdout, second_upgrade.stdout


# Blocks on a confirmation dialog under _AntigravityPermissionReleaseProfile's ask policy.
_PERMISSION_PROMPT: Final[str] = (
    "Use your command tool to run exactly `echo probe-permission`, then reply with just the command's output."
)
_PERMISSION_DIALOG_TIMEOUT_SECONDS: Final[float] = 180.0


class _AntigravityPermissionReleaseProfile(_AntigravityReleaseProfile):
    """The base profile with an ``ask`` policy on ``echo``, so an echo tool call blocks on a confirmation dialog."""

    def setup(self, tmp_path: Path) -> AgentReleaseContext:
        ctx = super().setup(tmp_path)
        settings_path = get_antigravity_settings_path(Path(ctx.env["HOME"]))
        settings = json.loads(settings_path.read_text())
        settings["permissions"] = {"ask": ["command(echo)"]}
        settings_path.write_text(json.dumps(settings))
        return ctx


def _read_state_and_antigravity_waiting_reason(
    profile: AgentReleaseProfile, ctx: AgentReleaseContext, agent_name: str
) -> tuple[str, str | None]:
    """The agent's ``state`` and ``plugin.antigravity.waiting_reason`` as ``mngr list`` publishes them."""
    listed_agent = _read_listed_agent(profile, ctx, agent_name)
    return listed_agent["state"], listed_agent["plugin"].get("antigravity", {}).get("waiting_reason")


@pytest.mark.release
@pytest.mark.harness_internals(harness="antigravity")
@pytest.mark.tmux
@pytest.mark.rsync
@pytest.mark.timeout(900)
def test_antigravity_waiting_reason_reports_permissions_while_a_confirmation_dialog_is_open(tmp_path: Path) -> None:
    """An agy confirmation dialog reads WAITING on PERMISSIONS; an agent with no open turn reads END_OF_TURN."""
    profile = _AntigravityPermissionReleaseProfile()
    reason = profile.unavailable_reason()
    if reason is not None:
        pytest.skip(reason)

    ctx = profile.setup(tmp_path)
    agent_name = f"antigravity-permissions-{get_short_random_string()}"
    drift = (
        f"(agy version: {read_installed_agy_version()}; consumer: statusline.sh, which raises the "
        "permissions_waiting marker from the statusLine payload's tool_confirmation_pending)"
    )
    with mngr_agent_cleanup(agent_name, env=dict(ctx.env)):
        create = profile.run_mngr(
            ctx,
            "create",
            agent_name,
            profile.agent_type,
            "--no-connect",
            "--yes",
            *profile.create_extra_args(ctx),
            timeout=_CREATE_TIMEOUT_SECONDS,
        )
        assert create.returncode == 0, f"create failed:\n{create.stdout}\n{create.stderr}"
        state_dir = agent_state_dir(ctx.host_dir)
        permissions_marker = state_dir / PERMISSIONS_WAITING_FILENAME

        assert poll_until(
            lambda: _read_state_and_antigravity_waiting_reason(profile, ctx, agent_name) == ("WAITING", "END_OF_TURN"),
            timeout=_TURN_TIMEOUT_SECONDS,
            poll_interval=2.0,
        ), (
            "a freshly created agent with no open turn never read WAITING on END_OF_TURN; mngr list reports "
            f"{_read_state_and_antigravity_waiting_reason(profile, ctx, agent_name)} {drift}"
        )
        assert not permissions_marker.exists(), "no confirmation dialog should be open right after create"

        send_expecting_success(profile, ctx, agent_name, _PERMISSION_PROMPT)
        assert poll_until(permissions_marker.exists, timeout=_PERMISSION_DIALOG_TIMEOUT_SECONDS, poll_interval=0.5), (
            f"agy never reported a tool confirmation dialog for the echo call {drift}"
        )
        assert poll_until(
            lambda: _read_state_and_antigravity_waiting_reason(profile, ctx, agent_name) == ("WAITING", "PERMISSIONS"),
            timeout=_TURN_TIMEOUT_SECONDS,
            poll_interval=2.0,
        ), (
            "while agy's confirmation dialog was open the agent never read WAITING on PERMISSIONS; mngr list reports "
            f"{_read_state_and_antigravity_waiting_reason(profile, ctx, agent_name)} {drift}"
        )


_REFUSED_ERROR_BODY: Final[bytes] = json.dumps(
    {
        "error": {
            "code": 400,
            "message": "API key not valid. Please pass a valid API key.",
            "status": "INVALID_ARGUMENT",
        }
    }
).encode()
_REFUSED_SEND_TIMEOUT_SECONDS: Final[float] = 30.0
_REFUSED_SEND_MAX_ELAPSED_SECONDS: Final[float] = 20.0


class _RefusingGeminiApiHandler(http.server.BaseHTTPRequestHandler):
    """HTTP handler that rejects every Gemini generateContent call immediately with HTTP 400."""

    _STATUS_CODE: ClassVar[int] = 400

    def do_POST(self) -> None:
        content_length = int(self.headers.get("Content-Length", "0"))
        if content_length > 0:
            self.rfile.read(content_length)
        self.send_response(self._STATUS_CODE)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(_REFUSED_ERROR_BODY)))
        self.end_headers()
        self.wfile.write(_REFUSED_ERROR_BODY)

    def log_message(self, format: str, *args: object) -> None:
        pass


class _ThreadedLocalHttpServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    """Local threaded HTTP server for offline Gemini API refusal tests."""

    daemon_threads = True


@contextmanager
def _refusing_gemini_api_server() -> Generator[str, None, None]:
    """Run a local HTTP stub that rejects every Gemini API request immediately and yield its base URL."""
    server = _ThreadedLocalHttpServer(("127.0.0.1", 0), _RefusingGeminiApiHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()


def _read_raw_antigravity_records(state_dir: Path) -> list[dict[str, Any]]:
    raw_path = state_dir / "logs" / "antigravity_transcript" / "events.jsonl"
    if not raw_path.exists():
        return []
    return [json.loads(line) for line in raw_path.read_text().splitlines() if line.strip()]


def _set_up_offline_agy(tmp_path: Path) -> tuple[dict[str, str], Path]:
    """A release test env whose agy uses Gemini API-key mode, and a git work dir to create the agent from."""
    env = build_release_test_env(tmp_path)
    settings_path = get_antigravity_settings_path(Path(env["HOME"]))
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(json.dumps({"modelProvider": "gemini"}))
    seed_macos_keychains(Path(env["HOME"]))
    work_dir = tmp_path / "work"
    init_git_repo(work_dir, initial_commit=True)
    return env, work_dir


def _create_offline_agent(env: dict[str, str], work_dir: Path, agent_name: str, base_url: str) -> None:
    """Create an antigravity agent whose model requests go to the local stub at ``base_url``."""
    create = run_mngr_subprocess(
        "create",
        agent_name,
        "antigravity",
        "--no-connect",
        "--yes",
        "--no-ensure-clean",
        "--source",
        str(work_dir),
        "--env",
        "GEMINI_API_KEY=fake-key-for-local-stub",
        "--env",
        f"GOOGLE_GEMINI_BASE_URL={base_url}",
        env=dict(env),
        timeout=_CREATE_TIMEOUT_SECONDS,
    )
    assert create.returncode == 0, f"create failed:\n{create.stdout}\n{create.stderr}"


@pytest.mark.release
@pytest.mark.harness_internals(harness="antigravity")
@pytest.mark.tmux
@pytest.mark.rsync
@pytest.mark.timeout(180)
def test_antigravity_message_confirms_promptly_when_model_refuses_immediately(tmp_path: Path) -> None:
    """A prompt refused at once by the model confirms promptly and records a failed turn end.

    Offline: points agy's Gemini API-key mode at a local HTTP stub returning HTTP 400 so agy never
    opens a browser sign-in or enters retry backoff. Sends three turns (plain ASCII on a fresh agent
    before ``root_conversation`` exists, a quoted multiline prompt with Unicode, and a Unicode-only
    prompt that exercises the short-needle fallback) and asserts each confirms well under the 90s
    timeout, lands in the raw transcript alongside its error, and records ``kind:FAILED`` in ``turn_end``.
    """
    if shutil.which("agy") is None:
        pytest.skip("Release test requires the `agy` binary on PATH.")

    env, work_dir = _set_up_offline_agy(tmp_path)
    host_dir = Path(env["MNGR_HOST_DIR"])
    agent_name = f"antigravity-refused-{get_short_random_string()}"
    drift = (
        f"(agy version: {read_installed_agy_version()}; consumer: AntigravityAgent._build_submission_evidence_probes "
        "raw-transcript USER_INPUT probe + decode_agy_transcript.py + turn_end_hook.sh)"
    )

    with _refusing_gemini_api_server() as base_url, mngr_agent_cleanup(agent_name, env=dict(env)):
        _create_offline_agent(env, work_dir, agent_name, base_url)
        state_dir = agent_state_dir(host_dir)
        turn_end_path = state_dir / "turn_end"

        prompts = (
            f"refused prompt turn 1 {get_short_random_string()}",
            f'refused "quoted" turn 2\n日本語 {get_short_random_string()}',
            "日本語のテスト",
        )
        for turn_index, prompt in enumerate(prompts, start=1):
            turn_end_path.unlink(missing_ok=True)
            started_at = time.monotonic()
            result = run_mngr_subprocess(
                "message",
                agent_name,
                "--message",
                prompt,
                env=dict(env),
                timeout=_REFUSED_SEND_TIMEOUT_SECONDS,
            )
            elapsed = time.monotonic() - started_at
            assert result.returncode == 0, (
                f"turn {turn_index} failed to confirm on an immediately-refused prompt in {elapsed:.1f}s "
                f"{drift}:\n{result.stdout}\n{result.stderr}"
            )
            assert elapsed < _REFUSED_SEND_MAX_ELAPSED_SECONDS, (
                f"turn {turn_index} took {elapsed:.1f}s to confirm (expected < {_REFUSED_SEND_MAX_ELAPSED_SECONDS:.0f}s) "
                f"{drift}"
            )
            assert poll_until(
                lambda expected_prompt=prompt: any(
                    record.get("type") == "USER_INPUT"
                    and record.get("source") == "USER_EXPLICIT"
                    and record.get("content") == expected_prompt
                    for record in _read_raw_antigravity_records(state_dir)
                ),
                timeout=10.0,
                poll_interval=0.5,
            ), f"turn {turn_index} produced no matching USER_INPUT record in raw transcript {drift}"
            assert poll_until(
                lambda expected=turn_index: sum(
                    1 for record in _read_raw_antigravity_records(state_dir) if record.get("type") == "ERROR_MESSAGE"
                )
                >= expected,
                timeout=10.0,
                poll_interval=0.5,
            ), f"turn {turn_index} produced no ERROR_MESSAGE step in raw transcript {drift}"
            assert poll_until(
                lambda: turn_end_path.exists() and "kind:FAILED native_type:ERROR" in turn_end_path.read_text(),
                timeout=10.0,
                poll_interval=0.5,
            ), f"turn {turn_index} did not record kind:FAILED native_type:ERROR in turn_end {drift}"


_SESSION_TITLE_TIMEOUT_SECONDS: Final[float] = 60.0


@pytest.mark.release
@pytest.mark.harness_internals(harness="antigravity")
@pytest.mark.tmux
@pytest.mark.rsync
@pytest.mark.timeout(180)
def test_antigravity_session_title_is_the_conversation_name_set_with_rename(tmp_path: Path) -> None:
    """A conversation named with agy's ``/rename`` becomes the agent's session_title, via the statusLine ``conversation_title``.

    Offline: ``/rename`` names the conversation before any message is sent, so agy makes no model request.
    """
    if shutil.which("agy") is None:
        pytest.skip("Release test requires the `agy` binary on PATH.")

    env, work_dir = _set_up_offline_agy(tmp_path)
    agent_name = f"antigravity-session-title-{get_short_random_string()}"
    title = f'Session title {get_short_random_string()} "quoted" & <angled> 日本語'
    drift = (
        f"(agy version: {read_installed_agy_version()}; consumer: statusline.sh, which writes the statusLine "
        "payload's conversation_title to status/session_title)"
    )

    with _refusing_gemini_api_server() as base_url, mngr_agent_cleanup(agent_name, env=dict(env)):
        _create_offline_agent(env, work_dir, agent_name, base_url)
        state_dir = agent_state_dir(Path(env["MNGR_HOST_DIR"]))
        assert poll_until(
            (state_dir / READY_MARKER_FILENAME).exists, timeout=_SESSION_TITLE_TIMEOUT_SECONDS, poll_interval=0.5
        ), f"agy never reported a state past startup to mngr's statusLine {drift}"

        send_tmux_keys_to_agent(env, agent_name, "-l", f"/rename {title}")
        send_tmux_keys_to_agent(env, agent_name, "Enter")

        assert poll_until(
            lambda: read_session_title_in(state_dir) == title,
            timeout=_SESSION_TITLE_TIMEOUT_SECONDS,
            poll_interval=0.5,
        ), (
            f"after `/rename {title}` the agent's status/session_title reads {read_session_title_in(state_dir)!r} {drift}"
        )
        listing = run_mngr_subprocess(
            "list", "--provider", "local", "--format", "json", env=dict(env), timeout=_LIST_TIMEOUT_SECONDS
        )
        assert listing.returncode == 0, f"mngr list failed:\n{listing.stdout}\n{listing.stderr}"
        (listed_agent,) = [agent for agent in json.loads(listing.stdout)["agents"] if agent["name"] == agent_name]
        assert listed_agent["session_title"] == title
