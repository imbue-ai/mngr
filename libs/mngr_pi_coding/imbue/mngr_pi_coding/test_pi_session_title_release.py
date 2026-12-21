import re
import shutil
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Final

import pytest

from imbue.mngr.agents.agent_release_testing import agent_state_dir
from imbue.mngr.utils.polling import poll_until
from imbue.mngr.utils.testing import get_short_random_string
from imbue.mngr.utils.testing import read_session_title_in
from imbue.mngr.utils.testing import send_tmux_keys_to_agent
from imbue.mngr_pi_coding.testing import PiReleaseProfile

_CREATE_TIMEOUT_SECONDS: Final[float] = 600.0
_SESSION_TITLE_TIMEOUT_SECONDS: Final[float] = 30.0
_DESTROY_TIMEOUT_SECONDS: Final[float] = 150.0
_VERSION_PROBE_TIMEOUT_SECONDS: Final[float] = 60.0
_ENTER_ATTEMPTS: Final[int] = 4
_ENTER_CONFIRM_SECONDS: Final[float] = 8.0
# The first pi with session_info_changed; `--name` arrived earlier, in 0.78.0.
_MIN_PI_VERSION: Final[tuple[int, int, int]] = (0, 80, 3)
_VERSION_RE: Final[re.Pattern[str]] = re.compile(r"(\d+)\.(\d+)\.(\d+)")
_LAUNCH_NAME_CONSUMER: Final[str] = (
    "mngr_pi_lifecycle.ts's recordSessionTitle, which reads ctx.sessionManager.getSessionName() on session_start"
)
_RENAME_CONSUMER: Final[str] = "mngr_pi_lifecycle.ts's recordSessionTitle, which reads session_info_changed's name"


def _installed_pi_version() -> str:
    result = subprocess.run(
        ["pi", "--version"], capture_output=True, text=True, timeout=_VERSION_PROBE_TIMEOUT_SECONDS
    )
    return result.stdout.strip() or result.stderr.strip()


def _name_session_in_agent_pane(env: Mapping[str, str], agent_name: str, state_dir: Path, name: str) -> bool:
    """Type ``/name <name>`` into the agent's pi editor and press Enter until the session_title shows ``name``."""
    send_tmux_keys_to_agent(env, agent_name, "-l", f"/name {name}")
    for _ in range(_ENTER_ATTEMPTS):
        send_tmux_keys_to_agent(env, agent_name, "Enter")
        if poll_until(
            lambda: read_session_title_in(state_dir) == name, timeout=_ENTER_CONFIRM_SECONDS, poll_interval=0.3
        ):
            return True
    return False


@pytest.mark.release
@pytest.mark.harness_internals(harness="pi-coding")
@pytest.mark.tmux
@pytest.mark.timeout(900)
def test_the_session_name_from_name_flag_and_name_command_becomes_the_session_title(tmp_path: Path) -> None:
    if shutil.which("pi") is None:
        pytest.skip("Release test requires `pi` on PATH.")
    pi_version = _installed_pi_version()
    version_match = _VERSION_RE.search(pi_version)
    if version_match is None or tuple(int(part) for part in version_match.groups()) < _MIN_PI_VERSION:
        pytest.skip(
            f"Release test requires pi {'.'.join(map(str, _MIN_PI_VERSION))} or later; `pi --version` reports {pi_version!r}."
        )
    profile = PiReleaseProfile()
    ctx = profile.setup(tmp_path)
    agent_name = f"pi-session-title-{get_short_random_string()}"
    launch_name = f"Fix the  login bug: café {get_short_random_string()}"
    new_name = f"Refactor auth {get_short_random_string()}"
    is_destroyed = False
    try:
        create = profile.run_mngr(
            ctx,
            "create",
            agent_name,
            profile.agent_type,
            "--no-connect",
            "--yes",
            "--no-ensure-clean",
            "--source",
            str(ctx.project_dir),
            "--",
            "--name",
            launch_name,
            timeout=_CREATE_TIMEOUT_SECONDS,
        )
        assert create.returncode == 0, f"create failed:\n{create.stdout}\n{create.stderr}"
        state_dir = agent_state_dir(ctx.host_dir)

        assert poll_until(
            lambda: read_session_title_in(state_dir) == launch_name, timeout=_SESSION_TITLE_TIMEOUT_SECONDS
        ), (
            f"the --name session name never became the session_title; session_title is {read_session_title_in(state_dir)!r} under "
            f"pi {pi_version}; consumer: {_LAUNCH_NAME_CONSUMER}"
        )

        assert _name_session_in_agent_pane(ctx.env, agent_name, state_dir, new_name), (
            f"the /name session name never became the session_title after {_ENTER_ATTEMPTS} Enters; session_title is "
            f"{read_session_title_in(state_dir)!r} under pi {pi_version}; consumer: {_RENAME_CONSUMER}"
        )

        destroy = profile.run_mngr(ctx, "destroy", agent_name, "--force", timeout=_DESTROY_TIMEOUT_SECONDS)
        assert destroy.returncode == 0, f"destroy failed:\n{destroy.stdout}\n{destroy.stderr}"
        is_destroyed = True
    finally:
        try:
            if not is_destroyed:
                profile.run_mngr(ctx, "destroy", agent_name, "--force", timeout=_DESTROY_TIMEOUT_SECONDS)
        finally:
            if ctx.teardown is not None:
                ctx.teardown()
