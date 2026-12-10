"""Integration tests for the pair CLI command."""

import json
import os
import shutil
import signal
import socket
import threading
from collections.abc import Callable
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pluggy
import pytest
from click.testing import CliRunner

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.mngr.config.data_types import OutputOptions
from imbue.mngr.primitives import OutputFormat
from imbue.mngr.utils.polling import poll_until
from imbue.mngr.utils.polling import wait_for
from imbue.mngr_pair.api import UnisonSyncer
from imbue.mngr_pair.cli import SyncStopSignal
from imbue.mngr_pair.cli import _HOST_PROBE_INTERVAL_SECONDS
from imbue.mngr_pair.cli import pair
from imbue.mngr_pair.cli import supervise_sync
from imbue.mngr_pair.remote import SshEndpoint
from imbue.mngr_pair.remote import UnisonRoot
from imbue.mngr_pair.remote import UnisonVersionError
from imbue.mngr_pair.remote import check_local_unison_version
from imbue.mngr_pair.remote import write_ssh_wrapper_script
from imbue.mngr_pair.testing import read_fake_ssh_server_pid
from imbue.mngr_pair.testing import read_fake_unison_run_count
from imbue.mngr_pair.testing import write_fake_ssh_that_serves_unison_locally
from imbue.mngr_pair.testing import write_fake_unison_that_loses_its_connection_once


def test_pair_source_and_source_agent_conflict(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """Test that providing both --source and --source-agent shows error."""
    result = cli_runner.invoke(
        pair,
        ["agent-name", "--source", "/some/path", "--source-agent", "other-agent"],
        obj=plugin_manager,
    )
    # Should fail because you can't provide both
    assert result.exit_code != 0
    assert "cannot" in result.output.lower() or "error" in result.output.lower()


def test_pair_source_as_path_raises_error(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """Test that using --source with a path correctly requires the path to exist."""
    result = cli_runner.invoke(
        pair,
        ["agent-name", "--source", "/nonexistent/path/12345"],
        obj=plugin_manager,
    )
    # Should fail because path doesn't exist
    assert result.exit_code != 0


def test_pair_nonexistent_agent(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """Test that pairing with nonexistent agent shows appropriate error."""
    result = cli_runner.invoke(
        pair,
        ["nonexistent-agent-12345"],
        obj=plugin_manager,
    )
    # Should fail because agent doesn't exist
    assert result.exit_code != 0


def test_pair_source_host_nonexistent_host(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """Test that --source-host with nonexistent host shows appropriate error."""
    result = cli_runner.invoke(
        pair,
        ["some-agent", "--source-host", "nonexistent-host-12345"],
        obj=plugin_manager,
    )
    # Should fail because host doesn't exist
    assert result.exit_code != 0
    assert "no host found" in result.output.lower() or "error" in result.output.lower()


def test_pair_source_host_with_local_host(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """Test that --source-host with 'localhost' (local host) works for filtering."""
    result = cli_runner.invoke(
        pair,
        ["nonexistent-agent", "--source-host", "localhost"],
        obj=plugin_manager,
    )
    # Should fail because the agent doesn't exist on the local host
    # But NOT because the host doesn't exist
    assert result.exit_code != 0
    # The error should be about the agent, not the host
    assert "no agent found" in result.output.lower() or "error" in result.output.lower()


def test_pair_source_host_agent_not_on_specified_host(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """Test that --source-host shows error when agent doesn't exist on that host."""
    result = cli_runner.invoke(
        pair,
        ["some-agent", "--source-host", "localhost"],
        obj=plugin_manager,
    )
    # Should fail because agent doesn't exist on the specified host
    assert result.exit_code != 0


# Test: a pairing whose connection is cut comes back on its own


@contextmanager
def _listening_endpoint(tmp_path: Path) -> Generator[SshEndpoint, None, None]:
    """An ssh endpoint whose port accepts connections, which is all the reconnect probe asks of it."""
    with socket.create_server(("127.0.0.1", 0)) as listener:
        yield SshEndpoint(user="root", hostname="127.0.0.1", port=listener.getsockname()[1], key_path=tmp_path / "id")


def _closed_endpoint(tmp_path: Path) -> SshEndpoint:
    """An ssh endpoint whose port refuses connections, as a host that is away does."""
    with socket.create_server(("127.0.0.1", 0)) as listener:
        port = listener.getsockname()[1]
    return SshEndpoint(user="root", hostname="127.0.0.1", port=port, key_path=tmp_path / "id")


def _supervising_thread(
    syncer: UnisonSyncer, stop_signal: SyncStopSignal, output_opts: OutputOptions, cg: ConcurrencyGroup
) -> tuple[threading.Thread, list[int | None]]:
    outcome: list[int | None] = []
    supervisor = threading.Thread(
        target=lambda: outcome.append(supervise_sync(syncer, stop_signal, output_opts, cg)), daemon=True
    )
    return supervisor, outcome


def _emitted_event_kinds(capsys: pytest.CaptureFixture[str]) -> tuple[list[dict[str, Any]], list[str]]:
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    return events, [event["event"] for event in events]


def _syncer_reaching(endpoint: SshEndpoint, tmp_path: Path, cg: ConcurrencyGroup) -> UnisonSyncer:
    """A syncer for a remote replica at ``endpoint``; which unison it runs is whatever PATH says."""
    return UnisonSyncer(
        source_root=UnisonRoot(path=tmp_path / "source", ssh=endpoint),
        target_root=UnisonRoot(path=tmp_path / "target"),
        cg=cg,
    )


def _run_supervised_until_second_start(
    fake_unison: Path, syncer: UnisonSyncer, cg: ConcurrencyGroup, before_second_start: Callable[[], None]
) -> list[int | None]:
    """Start ``syncer`` under the supervisor, run ``before_second_start`` once the first run has lost its connection, and stop once unison was started again."""
    stop_signal = SyncStopSignal(syncer=syncer)
    output_opts = OutputOptions(output_format=OutputFormat.JSONL)
    supervisor, outcome = _supervising_thread(syncer, stop_signal, output_opts, cg)
    try:
        syncer.start()
        supervisor.start()
        wait_for(
            lambda: syncer.is_connection_lost, timeout=30.0, error_message="The first run never lost its connection"
        )
        before_second_start()
        wait_for(
            lambda: read_fake_unison_run_count(fake_unison) == 2 and syncer.is_connected_in_this_run,
            timeout=30.0,
            error_message="unison was not started a second time",
        )
        assert supervisor.is_alive(), "the supervisor must still be watching the sync"
    finally:
        stop_signal.on_signal(signal.SIGTERM, None)
        supervisor.join(timeout=30.0)
        syncer.stop()
    return outcome


def test_the_supervisor_starts_unison_again_after_it_loses_its_connection(
    tmp_path: Path, cg: ConcurrencyGroup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A unison that connected and then exited 3 on a lost connection is started again, and said to be."""
    fake_unison = write_fake_unison_that_loses_its_connection_once(tmp_path / "bin")
    monkeypatch.setenv("PATH", f"{fake_unison.parent}{os.pathsep}{os.environ['PATH']}")
    with _listening_endpoint(tmp_path) as endpoint:
        syncer = _syncer_reaching(endpoint, tmp_path, cg)
        outcome = _run_supervised_until_second_start(fake_unison, syncer, cg, lambda: None)
    assert outcome == [None], "a stop that was asked for is not a failure"

    events, kinds = _emitted_event_kinds(capsys)
    assert kinds == ["pair_syncing", "pair_reconnecting", "pair_syncing"]
    assert events[1]["reason"] == "Unison lost its connection to the host"


def test_unison_is_not_started_again_until_the_host_answers(
    tmp_path: Path, cg: ConcurrencyGroup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Starting unison is an ssh handshake and a walk of both replicas, so it waits for the port to accept a connection."""
    fake_unison = write_fake_unison_that_loses_its_connection_once(tmp_path / "bin")
    monkeypatch.setenv("PATH", f"{fake_unison.parent}{os.pathsep}{os.environ['PATH']}")
    closed = _closed_endpoint(tmp_path)
    syncer = _syncer_reaching(closed, tmp_path, cg)
    listener = socket.socket()

    def hold_the_host_away_and_then_bring_it_back() -> None:
        assert not poll_until(
            lambda: read_fake_unison_run_count(fake_unison) == 2, timeout=_HOST_PROBE_INTERVAL_SECONDS * 2
        ), "unison was started while the host's port still refused connections"
        listener.bind(("127.0.0.1", closed.port))
        listener.listen()

    try:
        outcome = _run_supervised_until_second_start(
            fake_unison, syncer, cg, hold_the_host_away_and_then_bring_it_back
        )
    finally:
        listener.close()
    assert outcome == [None]


@pytest.mark.unison
def test_a_pairing_that_loses_its_connection_reconnects_and_keeps_syncing(
    tmp_path: Path, cg: ConcurrencyGroup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The server end is killed under a running pairing, as a dead network kills it.

    unison exits (from 2.54, the floor, on; before that it would start over by
    itself), so the command has to start it again: the sync must say it is
    reconnecting, come back, and carry a file written while it was down.
    """
    try:
        check_local_unison_version(cg)
    except UnisonVersionError as e:
        pytest.skip(str(e))
    remote = tmp_path / "remote"
    local = tmp_path / "local"
    remote.mkdir()
    local.mkdir()
    (remote / "before.txt").write_text("written before the connection was cut\n")

    # The wrapper resolves ssh from PATH, so the stand-in goes first on it.
    fake_ssh = write_fake_ssh_that_serves_unison_locally(tmp_path / "bin")
    monkeypatch.setenv("PATH", f"{fake_ssh.parent}{os.pathsep}{os.environ['PATH']}")
    unison_path = shutil.which("unison")
    assert unison_path is not None, "the unison mark means unison is installed"
    first_pass_settled = threading.Event()
    with _listening_endpoint(tmp_path) as endpoint:
        syncer = UnisonSyncer(
            source_root=UnisonRoot(path=remote, ssh=endpoint),
            target_root=UnisonRoot(path=local),
            ssh_wrapper=write_ssh_wrapper_script(endpoint, tmp_path / "transport"),
            remote_unison_path=Path(unison_path),
            is_ignoring_archives=True,
            on_transfer_change=lambda is_transferring, _progress: None
            if is_transferring
            else first_pass_settled.set(),
            cg=cg,
        )
        stop_signal = SyncStopSignal(syncer=syncer)
        output_opts = OutputOptions(output_format=OutputFormat.JSONL)
        supervisor, outcome = _supervising_thread(syncer, stop_signal, output_opts, cg)
        try:
            syncer.start()
            supervisor.start()
            # A server killed before the pass settles dies holding unison's archive lock, and the next run syncs nothing.
            wait_for(first_pass_settled.is_set, timeout=60.0, error_message="The first pass never settled")
            assert (local / "before.txt").exists()
            first_server_pid = read_fake_ssh_server_pid(fake_ssh)
            assert first_server_pid is not None

            # Cut the connection: the server end dies, and with it unison's link to it.
            os.kill(first_server_pid, signal.SIGKILL)
            (remote / "after.txt").write_text("written while the connection was down\n")
            wait_for(
                lambda: read_fake_ssh_server_pid(fake_ssh) not in (None, first_server_pid),
                timeout=60.0,
                error_message="No second unison server was started",
            )
            wait_for(
                lambda: (local / "after.txt").exists(),
                timeout=60.0,
                error_message="The reconnected sync moved nothing",
            )
            assert supervisor.is_alive(), "the supervisor must still be watching the sync"
        finally:
            stop_signal.on_signal(signal.SIGTERM, None)
            supervisor.join(timeout=30.0)
            syncer.stop()
    assert outcome == [None], "a stop that was asked for is not a failure"

    events, kinds = _emitted_event_kinds(capsys)
    assert kinds.count("pair_reconnecting") == 1, kinds
    assert kinds.count("pair_syncing") == 2, kinds
    assert kinds.index("pair_reconnecting") < kinds.index("pair_syncing", 1)
    reconnecting = next(event for event in events if event["event"] == "pair_reconnecting")
    assert reconnecting["reason"].startswith("Unison lost its connection to the host")
    # The archive written by the first pass is read by the second run.
    assert "-ignorearchives" not in syncer._build_unison_command()
