"""Tests for the shared listing data collection utilities."""

import fcntl
import json
import os
import shlex
import shutil
import subprocess
from collections.abc import Mapping
from datetime import datetime
from datetime import timezone
from pathlib import Path
from typing import Any
from typing import Final

import pytest

from imbue.mngr.hosts.background_tasks import CREATE_LOCK_GENERATION_FILE_NAME
from imbue.mngr.hosts.background_tasks import TURN_END_FILE_NAME
from imbue.mngr.hosts.background_tasks import build_lifecycle_probe_read_command
from imbue.mngr.hosts.background_tasks import determine_agent_probe_result
from imbue.mngr.hosts.background_tasks import parse_background_tasks
from imbue.mngr.hosts.background_tasks import parse_lifecycle_probe_reading
from imbue.mngr.hosts.host import HOST_LOCK_GENERATION_FILENAME
from imbue.mngr.hosts.tmux import AGENT_ID_OPTION
from imbue.mngr.primitives import AgentLifecycleState
from imbue.mngr.primitives import BackgroundTask
from imbue.mngr.primitives import BackgroundTaskKind
from imbue.mngr.primitives import LifecycleProbeReading
from imbue.mngr.providers.listing_utils import SEP_AGENT_END
from imbue.mngr.providers.listing_utils import _build_agents_section_script
from imbue.mngr.providers.listing_utils import build_lifecycle_probe_reading
from imbue.mngr.providers.listing_utils import build_listing_collection_script
from imbue.mngr.providers.listing_utils import build_outer_listing_collection_script
from imbue.mngr.providers.listing_utils import extract_agent_data_from_parsed_listing
from imbue.mngr.providers.listing_utils import parse_listing_collection_output
from imbue.mngr.providers.listing_utils import parse_optional_float
from imbue.mngr.providers.listing_utils import parse_optional_int
from imbue.mngr.utils.testing import FAILED_TURN_END_LINE
from imbue.mngr.utils.testing import RAW_LINE_SEPARATOR_BY_NAME
from imbue.mngr.utils.testing import write_executable_script


def test_parse_optional_int_valid() -> None:
    assert parse_optional_int("42") == 42


def test_parse_optional_int_empty() -> None:
    assert parse_optional_int("") is None


def test_parse_optional_int_invalid() -> None:
    assert parse_optional_int("abc") is None


def test_parse_optional_float_valid() -> None:
    assert parse_optional_float("3.14") == 3.14


def test_parse_optional_float_empty() -> None:
    assert parse_optional_float("") is None


def test_parse_optional_float_invalid() -> None:
    assert parse_optional_float("xyz") is None


def test_build_listing_collection_script_contains_key_sections() -> None:
    script = build_listing_collection_script("/mngr", "mngr-")
    assert "UPTIME=" in script
    assert "BTIME=" in script
    assert "LOCK_MTIME=" in script
    assert "SSH_ACTIVITY_MTIME=" in script
    assert "data.json" in script
    assert "ps -e" in script
    # The agents loop reads the host_dir the prelude resolved, which for a
    # single candidate is the one passed in.
    assert "HOST_DIR=/mngr" in script
    assert '"$HOST_DIR/agents"' in script


def _run_listing_script(script: str) -> dict[str, Any]:
    """Execute a generated listing script and parse what it emitted.

    The resolution logic is shell, so asserting on the generated text would
    only restate the implementation; running it against a real directory tree
    is what proves it picks the right candidate.
    """
    finished = subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=60)
    assert finished.returncode == 0, finished.stderr
    return parse_listing_collection_output(finished.stdout)


def test_listing_script_falls_back_to_the_candidate_holding_the_host_record(tmp_path: Path) -> None:
    """A host_dir with no data.json must lose to a later candidate that has one.

    This is the pre-declutter workspace case: the client is configured for the
    current layout, but the container was baked with the old one and keeps its
    state there.
    """
    configured = tmp_path / "home" / "user" / ".mngr"
    legacy = tmp_path / "mngr"
    configured.mkdir(parents=True)
    legacy.mkdir(parents=True)
    (legacy / "data.json").write_text(json.dumps({"host_id": "host-legacy"}))

    result = _run_listing_script(build_listing_collection_script(str(configured), "mngr-", "agent", (str(legacy),)))

    assert result["host_dir"] == str(legacy)
    assert result["certified_data"] == {"host_id": "host-legacy"}


@pytest.mark.tmux
def test_listing_script_enumerates_agents_from_the_fallback_host_dir(tmp_path: Path) -> None:
    """Agents must come from the resolved host_dir, not the configured one.

    Reading agents from the wrong layout is what made a healthy pre-declutter
    workspace list zero agents, which in turn stripped its ``is_primary`` label
    and dropped it out of the minds sidebar. Marked ``tmux`` because the agent
    branch shells out to ``tmux list-panes`` for lifecycle detection.
    """
    configured = tmp_path / "home" / "user" / ".mngr"
    legacy = tmp_path / "mngr"
    configured.mkdir(parents=True)
    (legacy / "agents" / "agent-abc").mkdir(parents=True)
    (legacy / "data.json").write_text(json.dumps({"host_id": "host-legacy"}))
    (legacy / "agents" / "agent-abc" / "data.json").write_text(json.dumps({"id": "agent-abc", "name": "old"}))

    result = _run_listing_script(build_listing_collection_script(str(configured), "mngr-", "agent", (str(legacy),)))

    assert result["host_dir"] == str(legacy)
    assert [agent["data"]["id"] for agent in result["agents"]] == ["agent-abc"]


def test_listing_script_prefers_the_configured_host_dir_over_an_older_candidate(tmp_path: Path) -> None:
    """With both candidates populated, the configured layout wins."""
    configured = tmp_path / "home" / "user" / ".mngr"
    legacy = tmp_path / "mngr"
    for host_dir, host_id in ((configured, "host-current"), (legacy, "host-legacy")):
        host_dir.mkdir(parents=True)
        (host_dir / "data.json").write_text(json.dumps({"host_id": host_id}))

    result = _run_listing_script(build_listing_collection_script(str(configured), "mngr-", "agent", (str(legacy),)))

    assert result["host_dir"] == str(configured)
    assert result["certified_data"] == {"host_id": "host-current"}


def test_listing_script_ignores_an_empty_husk_directory(tmp_path: Path) -> None:
    """An existing-but-empty configured host_dir must not beat a populated fallback.

    A failed read against the wrong layout leaves exactly this husk behind (mngr
    mkdir -p's the state dir), so resolving on directory existence would lock a
    healthy host onto the empty one.
    """
    configured = tmp_path / "home" / "user" / ".mngr"
    legacy = tmp_path / "mngr"
    (configured / "agents").mkdir(parents=True)
    legacy.mkdir(parents=True)
    (legacy / "data.json").write_text(json.dumps({"host_id": "host-legacy"}))

    result = _run_listing_script(build_listing_collection_script(str(configured), "mngr-", "agent", (str(legacy),)))

    assert result["host_dir"] == str(legacy)
    assert result["certified_data"] == {"host_id": "host-legacy"}


def test_listing_script_keeps_the_configured_host_dir_when_no_candidate_has_a_record(tmp_path: Path) -> None:
    """A host mid-bootstrap (no data.json anywhere) reports the configured layout.

    Falling through to a fallback here would misfile a brand-new host under the
    old layout on the strength of no evidence at all.
    """
    configured = tmp_path / "home" / "user" / ".mngr"
    configured.mkdir(parents=True)

    result = _run_listing_script(
        build_listing_collection_script(str(configured), "mngr-", "agent", (str(tmp_path / "mngr"),))
    )

    assert result["host_dir"] == str(configured)
    assert result["certified_data"] == {}


def test_outer_listing_script_follows_the_host_dir_symlink_out_of_a_stopped_container() -> None:
    """A VPS container's host_dir is a symlink into its volume; ``docker cp`` without ``-L`` copies the link."""
    script = build_outer_listing_collection_script("host-abc", "/mngr", "mngr-")
    assert 'docker cp -L "$CID":"$_mngr_candidate"' in script
    assert 'docker cp "$CID"' not in script


def test_parse_listing_collection_output_basic() -> None:
    output = "\n".join(
        [
            "UPTIME=12345.67",
            "BTIME=1700000000",
            "LOCK_HELD=true",
            "LOCK_MTIME=",
            "SSH_ACTIVITY_MTIME=1700000100",
            "---MNGR_DATA_JSON_START---",
            json.dumps({"host_id": "host-abc", "host_name": "test-host"}),
            "---MNGR_DATA_JSON_END---",
            "---MNGR_PS_START---",
            "  1     0 init",
            " 42     1 sshd",
            "---MNGR_PS_END---",
        ]
    )
    result = parse_listing_collection_output(output)
    assert result["uptime_seconds"] == 12345.67
    assert result["btime"] == 1700000000
    assert result["is_lock_held"] is True
    assert result["lock_mtime"] is None
    assert result["ssh_activity_mtime"] == 1700000100
    assert result["certified_data"]["host_id"] == "host-abc"
    assert "init" in result["ps_output"]
    assert result["agents"] == []


@pytest.mark.tmux
def test_listing_script_reports_each_agents_activity_active_marker_and_url(tmp_path: Path) -> None:
    """The fields collected for all agents at once land on the right agent.

    Marked ``tmux`` because the agent branch lists the tmux server's panes.
    """
    host_dir = tmp_path / "mngr"
    busy_dir = host_dir / "agents" / "agent-busy"
    idle_dir = host_dir / "agents" / "agent-idle"
    (busy_dir / "activity").mkdir(parents=True)
    (busy_dir / "status").mkdir()
    (idle_dir / "activity").mkdir(parents=True)
    (host_dir / "data.json").write_text(json.dumps({"host_id": "host-abc"}))
    (busy_dir / "data.json").write_text(json.dumps({"id": "agent-busy", "name": "busy"}))
    (idle_dir / "data.json").write_text(json.dumps({"id": "agent-idle", "name": "idle"}))
    for activity_path, mtime in (
        (busy_dir / "activity" / "user", 1700000301),
        (busy_dir / "activity" / "agent", 1700000302),
        (busy_dir / "activity" / "start", 1700000303),
        (idle_dir / "activity" / "start", 1700000404),
    ):
        activity_path.write_text("")
        os.utime(activity_path, (mtime, mtime))
    (busy_dir / "active").write_text("")
    (busy_dir / "status" / "url").write_text("http://localhost:8123\n")

    result = _run_listing_script(build_listing_collection_script(str(host_dir), "mngr-"))
    agents_by_id = {agent["data"]["id"]: agent for agent in result["agents"]}

    assert agents_by_id["agent-busy"]["user_activity_mtime"] == 1700000301
    assert agents_by_id["agent-busy"]["agent_activity_mtime"] == 1700000302
    assert agents_by_id["agent-busy"]["start_activity_mtime"] == 1700000303
    assert agents_by_id["agent-busy"]["is_active"] is True
    assert agents_by_id["agent-busy"]["url"] == "http://localhost:8123"
    assert agents_by_id["agent-idle"]["user_activity_mtime"] is None
    assert agents_by_id["agent-idle"]["agent_activity_mtime"] is None
    assert agents_by_id["agent-idle"]["start_activity_mtime"] == 1700000404
    assert agents_by_id["agent-idle"]["is_active"] is False
    assert agents_by_id["agent-idle"]["url"] is None


@pytest.mark.tmux
def test_listing_script_reports_the_pane_of_each_agents_named_window_on_a_real_tmux_server(tmp_path: Path) -> None:
    """tmux's own rendering of the pane listing joins to the agent whose session holds the configured window.

    The session of an agent whose window has another name reports no pane, so the window name
    passed to the script is what the join matches on; tmux renders the session's agent id option,
    so a session carrying an agent's id is that agent's even when its name no longer matches.
    """
    host_dir = tmp_path / "mngr"
    for agent_id, agent_name in (("agent-busy", "busy"), ("agent-renamed", "renamed"), ("agent-moved", "stale")):
        (host_dir / "agents" / agent_id).mkdir(parents=True)
        (host_dir / "agents" / agent_id / "data.json").write_text(json.dumps({"id": agent_id, "name": agent_name}))
    (host_dir / "data.json").write_text(json.dumps({"host_id": "host-abc"}))
    subprocess.run(["tmux", "new-session", "-d", "-s", "mngr-busy", "-n", "primary", "sleep 600"], check=True)
    subprocess.run(["tmux", "new-session", "-d", "-s", "mngr-renamed", "-n", "agent", "sleep 600"], check=True)
    subprocess.run(["tmux", "new-session", "-d", "-s", "mngr-mid-rename", "-n", "primary", "sleep 600"], check=True)
    subprocess.run(["tmux", "set-option", "-t", "=mngr-mid-rename:", AGENT_ID_OPTION, "agent-moved"], check=True)
    busy_pane_pid = subprocess.run(
        ["tmux", "display-message", "-p", "-t", "=mngr-busy:primary", "#{pane_pid}"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()

    result = _run_listing_script(build_listing_collection_script(str(host_dir), "mngr-", window_name="primary"))
    agents_by_id = {agent["data"]["id"]: agent for agent in result["agents"]}

    pane_dead, pane_command, pane_pid = agents_by_id["agent-busy"]["tmux_info"].split("|")
    assert (pane_dead, pane_pid) == ("0", busy_pane_pid)
    assert pane_command
    assert agents_by_id["agent-renamed"]["tmux_info"] is None
    assert agents_by_id["agent-moved"]["tmux_info"] is not None


@pytest.mark.parametrize(
    ("window_name", "expected_tmux_info"),
    [("agent", "0|claude|42"), ("primary", "0|bash|77")],
)
def test_parse_listing_collection_output_joins_each_agent_to_its_primary_windows_first_pane(
    window_name: str, expected_tmux_info: str
) -> None:
    """An agent's tmux info is the first pane of ITS session's primary window, whatever that window is named."""
    output = "\n".join(
        [
            "TMUX_SESSION_PREFIX=mngr-",
            f"TMUX_WINDOW_NAME={window_name}",
            "---MNGR_TMUX_PANES_START---",
            "mngr-other::MNGR::::MNGR::agent::MNGR::0|vim|11",
            "mngr-test-agent::MNGR::::MNGR::agent::MNGR::0|claude|42",
            "mngr-test-agent::MNGR::::MNGR::agent::MNGR::0|bash|43",
            "mngr-test-agent::MNGR::::MNGR::primary::MNGR::0|bash|77",
            "---MNGR_TMUX_PANES_END---",
            "---MNGR_AGENT_START:agent-123---",
            "---MNGR_AGENT_DATA_START---",
            json.dumps({"id": "agent-123", "name": "test-agent"}),
            "---MNGR_AGENT_DATA_END---",
            "---MNGR_AGENT_END---",
            "---MNGR_AGENT_START:agent-456---",
            "---MNGR_AGENT_DATA_START---",
            json.dumps({"id": "agent-456", "name": "no-session"}),
            "---MNGR_AGENT_DATA_END---",
            "---MNGR_AGENT_END---",
        ]
    )

    agents_by_id = {agent["data"]["id"]: agent for agent in parse_listing_collection_output(output)["agents"]}

    assert agents_by_id["agent-123"]["tmux_info"] == expected_tmux_info
    assert agents_by_id["agent-456"]["tmux_info"] is None


def test_parse_listing_collection_output_joins_an_agent_to_the_session_carrying_its_id_over_its_name() -> None:
    """A rename moves the session before it rewrites data.json, so the name a listing reads can name no session
    (or, for a swap, another agent's); the session stamped with the agent's id is the agent's whatever its name."""
    output = "\n".join(
        [
            "TMUX_SESSION_PREFIX=mngr-",
            "TMUX_WINDOW_NAME=agent",
            "---MNGR_TMUX_PANES_START---",
            "mngr-new-name::MNGR::agent-123::MNGR::agent::MNGR::0|claude|42",
            "mngr-old-name::MNGR::agent-456::MNGR::agent::MNGR::0|vim|11",
            "---MNGR_TMUX_PANES_END---",
            "---MNGR_AGENT_START:agent-123---",
            "---MNGR_AGENT_DATA_START---",
            json.dumps({"id": "agent-123", "name": "old-name"}),
            "---MNGR_AGENT_DATA_END---",
            "---MNGR_AGENT_END---",
        ]
    )

    (agent,) = parse_listing_collection_output(output)["agents"]

    assert agent["tmux_info"] == "0|claude|42"


def test_parse_listing_collection_output_reads_no_tmux_info_from_a_listing_without_panes() -> None:
    """A stopped host's listing carries no tmux block, so no agent gets pane info."""
    output = "\n".join(
        [
            "---MNGR_AGENT_START:agent-123---",
            "---MNGR_AGENT_DATA_START---",
            json.dumps({"id": "agent-123", "name": "test-agent"}),
            "---MNGR_AGENT_DATA_END---",
            "ACTIVE=false",
            "---MNGR_AGENT_END---",
        ]
    )

    agents = parse_listing_collection_output(output)["agents"]

    assert [agent["tmux_info"] for agent in agents] == [None]


def test_parse_listing_collection_output_empty() -> None:
    result = parse_listing_collection_output("")
    assert result.get("agents", []) == []


_LISTING_AGENT_IDS: Final[tuple[str, ...]] = ("agent-a", "agent-b", "agent-c")
_LABEL_CONTAINER_ID: Final[str] = "fake-cid"
_RUNNING_INSPECTION: Final[str] = "running 0"


def _make_listing_host_dir(tmp_path: Path) -> Path:
    """A host_dir holding a host record and three agent records, as the outer listing reads them."""
    host_dir = tmp_path / "home" / "user" / ".mngr"
    host_dir.mkdir(parents=True)
    (host_dir / "data.json").write_text(json.dumps({"host_id": "host-abc"}))
    for agent_id in _LISTING_AGENT_IDS:
        (host_dir / "agents" / agent_id).mkdir(parents=True)
        (host_dir / "agents" / agent_id / "data.json").write_text(json.dumps({"id": agent_id, "name": agent_id}))
    return host_dir


def _run_outer_listing_against_fake_docker(
    tmp_path: Path,
    host_dir: Path,
    *,
    is_exec_killed_after_first_agent: bool = False,
    known_container_id: str | None = None,
    unchanged_fingerprint: str | None = None,
    # What ``docker inspect`` answers per container id; an id missing here is one docker does not know.
    inspection_by_container_id: Mapping[str, str] | None = None,
) -> tuple[int, dict[str, Any], list[str]]:
    """Run the outer listing script with a fake ``docker`` whose label lookup finds a running container.

    The fake ``docker exec`` runs the real inner listing against ``host_dir``, with the
    environment the outer script hands it. When ``is_exec_killed_after_first_agent`` is
    set, it relays only the output up to the end of the first agent and then exits 137,
    as ``docker exec`` does when the container is killed mid-listing (a workspace being
    stopped). Returns the outer script's exit code, its parsed output, and the docker
    subcommands it ran, in order.
    """
    inspections = dict(inspection_by_container_id or {_LABEL_CONTAINER_ID: _RUNNING_INSPECTION})
    exec_body = (
        f'bash > "$0.out"; awk \'{{print}} /{SEP_AGENT_END}/{{exit}}\' "$0.out"; exit 137'
        if is_exec_killed_after_first_agent
        else "exec bash"
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    invocation_log = tmp_path / "docker-invocations.log"
    inspection_cases = " ".join(
        f"{shlex.quote(container_id)}) echo {shlex.quote(inspection)} ;;"
        for container_id, inspection in inspections.items()
    )
    write_executable_script(
        bin_dir / "docker",
        "#!/bin/bash\n"
        f'echo "$1" >> {shlex.quote(str(invocation_log))}\n'
        'case "$1" in\n'
        f"  ps) echo {_LABEL_CONTAINER_ID} ;;\n"
        f'  inspect) case "${{@: -1}}" in {inspection_cases} *) exit 1 ;; esac ;;\n'
        '  exec) shift; while [ "$1" != bash ]; do if [ "$1" = -e ]; then export "$2"; shift; fi; shift; done; '
        f"{exec_body} ;;\n"
        "esac\n",
    )
    script = build_outer_listing_collection_script(
        "host-abc",
        str(host_dir),
        "mngr-",
        window_name="agent",
        known_container_id=known_container_id,
        unchanged_fingerprint=unchanged_fingerprint,
    )
    finished = subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        timeout=60,
        env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"},
    )
    docker_subcommands = invocation_log.read_text().split()
    invocation_log.unlink()
    return finished.returncode, parse_listing_collection_output(finished.stdout), docker_subcommands


@pytest.mark.tmux
def test_outer_listing_of_a_running_container_reports_every_agent(tmp_path: Path) -> None:
    host_dir = _make_listing_host_dir(tmp_path)

    returncode, result, docker_subcommands = _run_outer_listing_against_fake_docker(tmp_path, host_dir)

    assert returncode == 0
    assert [agent["data"]["id"] for agent in result["agents"]] == list(_LISTING_AGENT_IDS)
    assert (result["container_id"], result["container_state"], result["container_exit_code"]) == (
        _LABEL_CONTAINER_ID,
        "running",
        0,
    )
    assert docker_subcommands == ["ps", "inspect", "exec"]


@pytest.mark.tmux
def test_outer_listing_fails_when_the_container_dies_mid_listing(tmp_path: Path) -> None:
    """A listing cut short by the container dying must fail, not pass as a shorter agent list.

    The truncated output still parses (here, as just the first agent), so the exit
    code is the only signal. A caller that took it as a successful listing would
    record the survivors as the host's complete agent set.
    """
    host_dir = _make_listing_host_dir(tmp_path)

    returncode, result, _docker_subcommands = _run_outer_listing_against_fake_docker(
        tmp_path, host_dir, is_exec_killed_after_first_agent=True
    )

    assert [agent["data"]["id"] for agent in result["agents"]] == ["agent-a"]
    assert returncode != 0


@pytest.mark.tmux
def test_outer_listing_inspects_a_known_running_container_without_the_label_lookup(tmp_path: Path) -> None:
    host_dir = _make_listing_host_dir(tmp_path)

    returncode, result, docker_subcommands = _run_outer_listing_against_fake_docker(
        tmp_path,
        host_dir,
        known_container_id="known-cid",
        inspection_by_container_id={"known-cid": _RUNNING_INSPECTION, _LABEL_CONTAINER_ID: _RUNNING_INSPECTION},
    )

    assert returncode == 0
    assert docker_subcommands == ["inspect", "exec"]
    assert result["container_id"] == "known-cid"
    assert [agent["data"]["id"] for agent in result["agents"]] == list(_LISTING_AGENT_IDS)


@pytest.mark.tmux
@pytest.mark.parametrize(
    "known_container_inspection",
    [None, "exited 137"],
    ids=["known container gone", "known container not running"],
)
def test_outer_listing_falls_back_to_the_label_lookup_and_lists_in_full_when_the_known_container_is_not_running(
    tmp_path: Path, known_container_inspection: str | None
) -> None:
    """A remembered container that is not the running one is not trusted, and neither is its fingerprint.

    The container found by label may be a replacement whose records happen to
    fingerprint the same (a restore), so the remembered fingerprint is only honored
    for the container it was taken from.
    """
    host_dir = _make_listing_host_dir(tmp_path)
    _returncode, first, _docker_subcommands = _run_outer_listing_against_fake_docker(tmp_path, host_dir)
    inspections = {_LABEL_CONTAINER_ID: _RUNNING_INSPECTION}
    if known_container_inspection is not None:
        inspections["stale-cid"] = known_container_inspection

    returncode, result, docker_subcommands = _run_outer_listing_against_fake_docker(
        tmp_path,
        host_dir,
        known_container_id="stale-cid",
        unchanged_fingerprint=first["listing_fingerprint"],
        inspection_by_container_id=inspections,
    )

    assert returncode == 0
    assert docker_subcommands == ["inspect", "ps", "inspect", "exec"]
    assert result["container_id"] == _LABEL_CONTAINER_ID
    assert "is_listing_unchanged" not in result
    assert [agent["data"]["id"] for agent in result["agents"]] == list(_LISTING_AGENT_IDS)


@pytest.mark.tmux
def test_outer_listing_ends_early_when_the_records_fingerprint_the_same(tmp_path: Path) -> None:
    host_dir = _make_listing_host_dir(tmp_path)
    _returncode, first, _docker_subcommands = _run_outer_listing_against_fake_docker(tmp_path, host_dir)
    fingerprint = first["listing_fingerprint"]
    assert all(str(host_dir / "agents" / agent_id / "data.json") in fingerprint for agent_id in _LISTING_AGENT_IDS)

    returncode, result, docker_subcommands = _run_outer_listing_against_fake_docker(
        tmp_path, host_dir, known_container_id=_LABEL_CONTAINER_ID, unchanged_fingerprint=fingerprint
    )

    assert returncode == 0
    assert docker_subcommands == ["inspect", "exec"]
    assert result["is_listing_unchanged"] is True
    assert result["agents"] == []
    assert "certified_data" not in result
    assert (result["container_id"], result["container_state"]) == (_LABEL_CONTAINER_ID, "running")


def _rewrite_record(path: Path, content: str) -> None:
    """Replace a record the way mngr writes one: a temp file renamed over it (a new inode)."""
    temp_path = path.with_suffix(".tmp")
    temp_path.write_text(content)
    temp_path.rename(path)


@pytest.mark.tmux
@pytest.mark.parametrize(
    "change_kind",
    [
        "agent record rewritten",
        "agent record edited in place",
        "agent added",
        "agent removed",
        "host record rewritten",
    ],
)
def test_outer_listing_lists_in_full_when_a_record_changed(tmp_path: Path, change_kind: str) -> None:
    host_dir = _make_listing_host_dir(tmp_path)
    _returncode, first, _docker_subcommands = _run_outer_listing_against_fake_docker(tmp_path, host_dir)
    agent_b_record = host_dir / "agents" / "agent-b" / "data.json"
    if change_kind == "agent record rewritten":
        _rewrite_record(agent_b_record, json.dumps({"id": "agent-b", "name": "agent-b-renamed"}))
        expected_agent_ids = list(_LISTING_AGENT_IDS)
    elif change_kind == "agent record edited in place":
        with agent_b_record.open("r+") as record_file:
            record_file.seek(0, os.SEEK_END)
            record_file.write("\n")
        expected_agent_ids = list(_LISTING_AGENT_IDS)
    elif change_kind == "agent added":
        (host_dir / "agents" / "agent-d").mkdir()
        (host_dir / "agents" / "agent-d" / "data.json").write_text(json.dumps({"id": "agent-d", "name": "agent-d"}))
        expected_agent_ids = [*_LISTING_AGENT_IDS, "agent-d"]
    elif change_kind == "agent removed":
        agent_b_record.unlink()
        expected_agent_ids = ["agent-a", "agent-c"]
    elif change_kind == "host record rewritten":
        _rewrite_record(host_dir / "data.json", json.dumps({"host_id": "host-abc", "name": "renamed"}))
        expected_agent_ids = list(_LISTING_AGENT_IDS)
    else:
        raise AssertionError(f"unknown change kind {change_kind}")

    returncode, result, _docker_subcommands = _run_outer_listing_against_fake_docker(
        tmp_path, host_dir, known_container_id=_LABEL_CONTAINER_ID, unchanged_fingerprint=first["listing_fingerprint"]
    )

    assert returncode == 0
    assert "is_listing_unchanged" not in result
    assert result["listing_fingerprint"] != first["listing_fingerprint"]
    assert [agent["data"]["id"] for agent in result["agents"]] == expected_agent_ids


def test_parse_listing_collection_output_reads_the_container_id_fingerprint_and_unchanged_marker() -> None:
    unchanged = parse_listing_collection_output(
        "CONTAINER_ID=abc123\nCONTAINER_STATE=running\nCONTAINER_EXIT_CODE=0\nHOST_DIR=/mngr\nLISTING_UNCHANGED=true\n"
    )
    listed = parse_listing_collection_output(
        "CONTAINER_ID=\nCONTAINER_STATE=running\nLISTING_FINGERPRINT=42 1.5 10 /mngr/data.json;\n"
    )

    assert (unchanged["container_id"], unchanged["is_listing_unchanged"], unchanged["agents"]) == ("abc123", True, [])
    assert "listing_fingerprint" not in unchanged
    assert (listed["container_id"], listed["listing_fingerprint"]) == (None, "42 1.5 10 /mngr/data.json;")
    assert "is_listing_unchanged" not in listed


@pytest.mark.allow_warnings(match=r"missing or non-object 'data'")
def test_extract_agent_data_returns_data_dicts_and_skips_malformed(log_warnings: list[str]) -> None:
    """Only well-formed ``{"data": {...}}`` entries contribute agent data; an entry with
    missing or non-object ``data`` (corrupt/hand-edited) is skipped with a warning."""
    parsed_listing = {
        "container_state": "running",
        "agents": [
            {"data": {"id": "a-1", "name": "system-services"}},
            {"data": {"id": "a-2", "name": "chat-host"}},
            {"user_activity_mtime": 123},
            {"data": ["not", "an", "object"]},
        ],
    }

    assert extract_agent_data_from_parsed_listing(parsed_listing) == [
        {"id": "a-1", "name": "system-services"},
        {"id": "a-2", "name": "chat-host"},
    ]
    assert sum("missing or non-object 'data'" in message for message in log_warnings) == 2


def _run_agents_section_script(host_dir: Path, is_host_running: bool = True) -> dict[str, Any]:
    """Execute just the agents section against a real tree and parse what it emitted.

    The section is shell, and the record scan's one awk derives each record's owner from the
    path it was handed, so running it against a real tree is what proves the attribution.
    """
    script = f"HOST_DIR={shlex.quote(str(host_dir))}\n{_build_agents_section_script(is_host_running=is_host_running)}"
    finished = subprocess.run(["sh", "-c", script], capture_output=True, timeout=60)
    assert finished.returncode == 0, finished.stderr
    return parse_listing_collection_output(finished.stdout.decode())


def _write_agent(host_dir: Path, agent_id: str) -> Path:
    agent_dir = host_dir / "agents" / agent_id
    agent_dir.mkdir(parents=True)
    (agent_dir / "data.json").write_text(json.dumps({"id": agent_id, "name": agent_id}))
    return agent_dir


def test_listing_script_gives_each_agent_the_records_under_its_own_record_dir(tmp_path: Path) -> None:
    """One awk covers every agent's records, so each record must carry its owner's id back.

    Attribution is the whole load the scan bears: read the wrong path component and every
    record lands under the literal ``background_tasks``, no agent ever holds one, and the listing
    silently never reports RUNNING_BACKGROUND.
    """
    host_dir = tmp_path / "mngr"
    busy = _write_agent(host_dir, "agent-busy")
    (busy / "background_tasks").mkdir()
    (busy / "background_tasks" / "task-one").write_text("seen:1767355200 kind:SHELL native_type:shell\n")
    (busy / "background_tasks" / "task-two").write_text("")
    _write_agent(host_dir, "agent-never-recorded")
    (_write_agent(host_dir, "agent-finished") / "background_tasks").mkdir()

    agents = {agent["data"]["id"]: agent for agent in _run_agents_section_script(host_dir)["agents"]}

    assert parse_background_tasks(agents["agent-busy"]["raw_background_tasks"]) == (
        BackgroundTask(
            name="task-one",
            kind=BackgroundTaskKind.SHELL,
            native_type="shell",
            last_seen_at=datetime(2026, 1, 2, 12, 0, 0, tzinfo=timezone.utc),
        ),
        BackgroundTask(name="task-two"),
    )
    assert agents["agent-never-recorded"]["raw_background_tasks"] == ""
    assert agents["agent-finished"]["raw_background_tasks"] == ""


@pytest.mark.parametrize(
    ("directory_name", "expected_state", "expected_names"),
    [
        pytest.param("background_tasks", AgentLifecycleState.RUNNING_BACKGROUND, ["task-abc"], id="background_tasks"),
        pytest.param("leases", AgentLifecycleState.WAITING, [], id="leases"),
    ],
)
def test_listing_script_reads_the_records_under_background_tasks_and_no_other_directory(
    directory_name: str, expected_state: AgentLifecycleState, expected_names: list[str], tmp_path: Path
) -> None:
    host_dir = tmp_path / "mngr"
    agent_dir = _write_agent(host_dir, "agent-only")
    (agent_dir / directory_name).mkdir()
    (agent_dir / directory_name / "task-abc").write_text("seen:1767355200 kind:SHELL native_type:shell\n")

    (agent,) = _run_agents_section_script(host_dir)["agents"]

    probe = determine_agent_probe_result(
        tmux_info="0|claude|123",
        is_blocked_on_dialog=False,
        expected_process_name="claude",
        ps_output="",
        reading=build_lifecycle_probe_reading(agent),
    )
    assert (probe.state, [background_task.name for background_task in probe.background_tasks]) == (
        expected_state,
        expected_names,
    )


@pytest.mark.parametrize("separator", RAW_LINE_SEPARATOR_BY_NAME.values(), ids=RAW_LINE_SEPARATOR_BY_NAME.keys())
def test_listing_script_reads_a_record_holding_a_raw_line_separator_as_one_record_of_its_own_agent(
    separator: str, tmp_path: Path
) -> None:
    host_dir = tmp_path / "mngr"
    writer = _write_agent(host_dir, "agent-aaa-writer")
    (writer / "background_tasks").mkdir()
    (writer / "background_tasks" / "task-real").write_bytes(
        f"seen:1767355200 kind:SHELL native_type:a{separator}"
        "BACKGROUND_TASK=agent-zzz-bystander\ttask-forged\tseen:1 since:1767351600\n".encode()
    )
    _write_agent(host_dir, "agent-zzz-bystander")

    agents = {agent["data"]["id"]: agent for agent in _run_agents_section_script(host_dir)["agents"]}

    background_tasks = parse_background_tasks(agents["agent-aaa-writer"]["raw_background_tasks"])
    assert [(background_task.name, background_task.started_at) for background_task in background_tasks] == [
        ("task-real", datetime(2026, 1, 2, 11, 0, 0, tzinfo=timezone.utc))
    ]
    assert agents["agent-zzz-bystander"]["raw_background_tasks"] == ""


@pytest.mark.parametrize(
    "whitespace",
    [
        pytest.param("\t", id="tab"),
        pytest.param("\x0b", id="vertical_tab"),
        pytest.param("\x0c", id="form_feed"),
        pytest.param("\u00a0", id="no_break_space"),
        pytest.param("\u2028", id="line_separator"),
    ],
)
def test_listing_script_reads_the_last_record_line_on_the_host_as_the_one_agent_probe_reads_it(
    whitespace: str, tmp_path: Path
) -> None:
    host_dir = tmp_path / "mngr"
    agent_dir = _write_agent(host_dir, "agent-only")
    (agent_dir / "background_tasks").mkdir()
    (agent_dir / "background_tasks" / "task-last").write_bytes(
        f"since:1767351600 seen:1767355200{whitespace}\n".encode()
    )
    probe = subprocess.run(
        ["sh", "-c", build_lifecycle_probe_read_command(str(agent_dir))], capture_output=True, timeout=30
    )

    (agent,) = _run_agents_section_script(host_dir)["agents"]

    assert agent["raw_background_tasks"] == parse_lifecycle_probe_reading(probe.stdout.decode()).raw_background_tasks
    assert parse_background_tasks(agent["raw_background_tasks"]) == (
        BackgroundTask(name="task-last", started_at=datetime(2026, 1, 2, 11, 0, 0, tzinfo=timezone.utc)),
    )


def test_listing_script_reports_every_agent_when_the_host_holds_no_record_at_all(tmp_path: Path) -> None:
    """The ordinary state of a host: the record glob matches nothing and must not cost the listing."""
    host_dir = tmp_path / "mngr"
    _write_agent(host_dir, "agent-one")
    _write_agent(host_dir, "agent-two")

    agents = {agent["data"]["id"]: agent for agent in _run_agents_section_script(host_dir)["agents"]}

    assert sorted(agents) == ["agent-one", "agent-two"]
    assert [agent["raw_background_tasks"] for agent in agents.values()] == ["", ""]


@pytest.mark.parametrize(
    "unreadable_record_shape",
    [
        pytest.param("dangling_symlink", id="record_cleared_mid_scan"),
        pytest.param("directory", id="record_name_taken_by_a_directory"),
    ],
)
def test_listing_script_keeps_one_agents_records_when_another_holds_one_it_cannot_read(
    tmp_path: Path, unreadable_record_shape: str
) -> None:
    """One scan carries the whole host, so a path it cannot read must cost only that path.

    Otherwise it takes down the records of every agent sorted after the bad one -- each
    reading WAITING while its work is in flight, with nothing in the output to say so. Both
    shapes reach the scan: a record disappears between the shell expanding the glob and the
    scan reaching it, because the stop hook clears an agent's record directory at each turn
    end; and a directory under a record's name is what a writer leaves when it cannot remove
    one. awk survives the first on its own, and dies on the second with an i/o error, so the
    scan hands it regular files alone.
    """
    host_dir = tmp_path / "mngr"
    broken = _write_agent(host_dir, "agent-aaa-broken")
    (broken / "background_tasks").mkdir()
    if unreadable_record_shape == "directory":
        (broken / "background_tasks" / "task-gone").mkdir()
    else:
        (broken / "background_tasks" / "task-gone").symlink_to(broken / "background_tasks" / "already-gone")
    later = _write_agent(host_dir, "agent-zzz-later")
    (later / "background_tasks").mkdir()
    (later / "background_tasks" / "task-one").write_text("seen:1767355260\n")

    agents = {agent["data"]["id"]: agent for agent in _run_agents_section_script(host_dir)["agents"]}

    assert agents["agent-aaa-broken"]["raw_background_tasks"] == ""
    assert agents["agent-zzz-later"]["raw_background_tasks"] == "task-one\tseen:1767355260"


def test_listing_script_reports_the_turn_marker_of_each_agent(tmp_path: Path) -> None:
    """The batched read's other half, which the lifecycle decision needs alongside the records.

    An agent whose marker went unread would report WAITING mid-turn, and one credited with
    another agent's marker would report RUNNING between turns.
    """
    host_dir = tmp_path / "mngr"
    busy = _write_agent(host_dir, "agent-mid-turn")
    (busy / "active").write_text("")
    _write_agent(host_dir, "agent-between-turns")

    agents = {agent["data"]["id"]: agent for agent in _run_agents_section_script(host_dir)["agents"]}

    mid_turn = build_lifecycle_probe_reading(agents["agent-mid-turn"])
    assert mid_turn.is_active is True
    assert build_lifecycle_probe_reading(agents["agent-between-turns"]) == LifecycleProbeReading()


@pytest.mark.parametrize("is_host_running", [True, False], ids=["running_host", "stopped_container"])
def test_listing_script_reports_the_turn_end_of_each_agent(is_host_running: bool, tmp_path: Path) -> None:
    host_dir = tmp_path / "mngr"
    (_write_agent(host_dir, "agent-failed") / TURN_END_FILE_NAME).write_text(
        f"{FAILED_TURN_END_LINE}\nkind:COMPLETED\n"
    )
    (_write_agent(host_dir, "agent-completed") / TURN_END_FILE_NAME).write_text("ended:1767355260 kind:COMPLETED")
    _write_agent(host_dir, "agent-never-ended")

    agents = {
        agent["data"]["id"]: agent
        for agent in _run_agents_section_script(host_dir, is_host_running=is_host_running)["agents"]
    }

    assert {agent_id: build_lifecycle_probe_reading(agent).raw_turn_end for agent_id, agent in agents.items()} == {
        "agent-failed": FAILED_TURN_END_LINE,
        "agent-completed": "ended:1767355260 kind:COMPLETED",
        "agent-never-ended": "",
    }


@pytest.mark.parametrize("is_host_running", [True, False], ids=["running_host", "stopped_container"])
def test_listing_script_reports_the_create_record_of_each_agent(is_host_running: bool, tmp_path: Path) -> None:
    host_dir = tmp_path / "mngr"
    (_write_agent(host_dir, "agent-created") / CREATE_LOCK_GENERATION_FILE_NAME).write_text("88213\n")
    _write_agent(host_dir, "agent-never-recorded")

    agents = {
        agent["data"]["id"]: agent
        for agent in _run_agents_section_script(host_dir, is_host_running=is_host_running)["agents"]
    }

    assert {
        agent_id: build_lifecycle_probe_reading(agent).create_lock_generation for agent_id, agent in agents.items()
    } == {"agent-created": 88213, "agent-never-recorded": None}


# The host lock generation a create holds in the listing tests below.
_LISTED_LOCK_GENERATION: Final[int] = 46219


@pytest.mark.tmux
@pytest.mark.skipif(shutil.which("flock") is None, reason="the listing probes the host lock with flock(1)")
@pytest.mark.parametrize(
    ("create_lock_generation", "expected_state"),
    [
        pytest.param(_LISTED_LOCK_GENERATION, AgentLifecycleState.STARTING, id="created_under_the_held_lock"),
        pytest.param(_LISTED_LOCK_GENERATION - 1, AgentLifecycleState.STOPPED, id="created_under_an_earlier_hold"),
    ],
)
def test_listing_script_reads_an_agent_whose_create_holds_the_host_lock_as_starting(
    create_lock_generation: int, expected_state: AgentLifecycleState, tmp_path: Path
) -> None:
    host_dir = tmp_path / "mngr"
    created_agent_dir = _write_agent(host_dir, "agent-created")
    (created_agent_dir / CREATE_LOCK_GENERATION_FILE_NAME).write_text(f"{create_lock_generation}\n")
    (host_dir / HOST_LOCK_GENERATION_FILENAME).write_text(f"{_LISTED_LOCK_GENERATION}\n")

    with open(host_dir / "host_lock", "a") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        listing = _run_listing_script(build_listing_collection_script(str(host_dir), "mngr-", "agent"))
    (agent,) = listing["agents"]
    probe = determine_agent_probe_result(
        tmux_info=agent["tmux_info"],
        is_blocked_on_dialog=False,
        expected_process_name="claude",
        ps_output=listing["ps_output"],
        reading=build_lifecycle_probe_reading(agent),
    )

    assert (listing["is_lock_held"], probe.state) == (True, expected_state)


@pytest.mark.parametrize("is_create_ending", [True, False], ids=["create_ending", "create_starting"])
def test_listing_script_reads_the_create_records_then_the_lock_then_the_panes(
    is_create_ending: bool, tmp_path: Path
) -> None:
    """A create ends right after the panes are listed, or starts right as the lock is probed.

    The fakes act those out: ``flock`` finds the lock held, a create that ends removes its record and the
    next acquirer bumps the counter, and a create that starts writes its record, data.json and counter.
    """
    host_dir = tmp_path / "mngr"
    (host_dir / "agents").mkdir(parents=True)
    (host_dir / "host_lock").touch()
    counter_path = shlex.quote(str(host_dir / HOST_LOCK_GENERATION_FILENAME))
    ending_agent_dir = host_dir / "agents" / "agent-ending"
    starting_agent_dir = host_dir / "agents" / "agent-starting"
    if is_create_ending:
        (_write_agent(host_dir, "agent-ending") / CREATE_LOCK_GENERATION_FILE_NAME).write_text(
            f"{_LISTED_LOCK_GENERATION}\n"
        )
        (host_dir / HOST_LOCK_GENERATION_FILENAME).write_text(f"{_LISTED_LOCK_GENERATION}\n")
    ending_create = (
        f"rm -f {shlex.quote(str(ending_agent_dir / CREATE_LOCK_GENERATION_FILE_NAME))}; "
        f"echo {_LISTED_LOCK_GENERATION + 1} > {counter_path}"
    )
    starting_create = (
        f"mkdir -p {shlex.quote(str(starting_agent_dir))}; "
        f"echo {_LISTED_LOCK_GENERATION} > {counter_path}; "
        f"echo {_LISTED_LOCK_GENERATION} > {shlex.quote(str(starting_agent_dir / CREATE_LOCK_GENERATION_FILE_NAME))}; "
        f"""echo '{{"id": "agent-starting", "name": "agent-starting"}}' > {shlex.quote(str(starting_agent_dir / "data.json"))}"""
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    write_executable_script(bin_dir / "flock", f"#!/bin/sh\n{'' if is_create_ending else starting_create}\nexit 1\n")
    write_executable_script(bin_dir / "tmux", f"#!/bin/sh\n{ending_create if is_create_ending else ''}\n")

    finished = subprocess.run(
        ["sh", "-c", build_listing_collection_script(str(host_dir), "mngr-", "agent")],
        capture_output=True,
        text=True,
        timeout=60,
        env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"},
    )
    assert finished.returncode == 0, finished.stderr
    listing = parse_listing_collection_output(finished.stdout)
    state_by_agent_id = {
        agent["data"]["id"]: determine_agent_probe_result(
            tmux_info=agent["tmux_info"],
            is_blocked_on_dialog=False,
            expected_process_name="claude",
            ps_output=listing["ps_output"],
            reading=build_lifecycle_probe_reading(agent),
        ).state
        for agent in listing["agents"]
    }

    assert listing["is_lock_held"]
    assert state_by_agent_id == ({"agent-ending": AgentLifecycleState.STARTING} if is_create_ending else {})
