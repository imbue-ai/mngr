"""Integration tests for the pair CLI command."""

import json
import os
import shutil
import signal
import socket
import threading
import time
from collections.abc import Callable
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from typing import Final

import pluggy
import pytest
from click.testing import CliRunner

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.mngr.config.data_types import OutputOptions
from imbue.mngr.interfaces.host import OnlineHostInterface
from imbue.mngr.primitives import OutputFormat
from imbue.mngr.utils.polling import poll_until
from imbue.mngr.utils.polling import wait_for
from imbue.mngr_pair.api import HostLockFileAgeReader
from imbue.mngr_pair.api import LockFileAgeReader
from imbue.mngr_pair.api import UnisonSyncer
from imbue.mngr_pair.cli import PairActivityReporter
from imbue.mngr_pair.cli import STALE_LOCK_AGE_SECONDS
from imbue.mngr_pair.cli import SyncStopSignal
from imbue.mngr_pair.cli import _HOST_PROBE_INTERVAL_SECONDS
from imbue.mngr_pair.cli import describe_unison_exit
from imbue.mngr_pair.cli import pair
from imbue.mngr_pair.cli import supervise_sync
from imbue.mngr_pair.mock_lock_file_age_reader_test import FixedLockFileAgeReader
from imbue.mngr_pair.remote import SshEndpoint
from imbue.mngr_pair.remote import UnisonRoot
from imbue.mngr_pair.remote import UnisonVersionError
from imbue.mngr_pair.remote import check_local_unison_version
from imbue.mngr_pair.remote import write_ssh_wrapper_script
from imbue.mngr_pair.testing import FAKE_STALE_LOCK_HOST
from imbue.mngr_pair.testing import FAKE_UNISON_EVERY_RUN
from imbue.mngr_pair.testing import fake_stale_lock_path
from imbue.mngr_pair.testing import read_fake_ssh_server_pid
from imbue.mngr_pair.testing import read_fake_unison_run_arguments
from imbue.mngr_pair.testing import read_fake_unison_run_count
from imbue.mngr_pair.testing import write_fake_ssh_that_serves_unison_locally
from imbue.mngr_pair.testing import write_fake_unison_that_finds_a_stale_lock
from imbue.mngr_pair.testing import write_fake_unison_that_loses_its_connection_once
from imbue.mngr_pair.testing import write_fake_unison_that_says_its_archives_are_locked_naming_no_file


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
    syncer: UnisonSyncer,
    stop_signal: SyncStopSignal,
    output_opts: OutputOptions,
    cg: ConcurrencyGroup,
    age_reader: LockFileAgeReader,
    stale_lock_age_seconds: float = STALE_LOCK_AGE_SECONDS,
) -> tuple[threading.Thread, list[int | None]]:
    outcome: list[int | None] = []
    supervisor = threading.Thread(
        target=lambda: outcome.append(
            supervise_sync(syncer, stop_signal, output_opts, cg, age_reader, stale_lock_age_seconds)
        ),
        daemon=True,
    )
    return supervisor, outcome


def _emitted_event_kinds(capsys: pytest.CaptureFixture[str]) -> tuple[list[dict[str, Any]], list[str]]:
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    return events, [event["event"] for event in events]


_JSONL_OUTPUT: Final[OutputOptions] = OutputOptions(output_format=OutputFormat.JSONL)
# For a supervisor that will never be asked about a lock.
_NO_LOCK_READER: Final[LockFileAgeReader] = FixedLockFileAgeReader(age_seconds=None)


def _syncer_reaching(endpoint: SshEndpoint, tmp_path: Path, cg: ConcurrencyGroup) -> UnisonSyncer:
    """A syncer for a remote replica at ``endpoint``, announcing its runs as the command does; which unison it runs is whatever PATH says."""
    return UnisonSyncer(
        source_root=UnisonRoot(path=tmp_path / "source", ssh=endpoint),
        target_root=UnisonRoot(path=tmp_path / "target"),
        on_sync_up=PairActivityReporter(output_opts=_JSONL_OUTPUT).on_sync_up,
        cg=cg,
    )


def _run_supervised_until_start(
    fake_unison: Path,
    syncer: UnisonSyncer,
    cg: ConcurrencyGroup,
    age_reader: LockFileAgeReader,
    run: int,
    is_first_run_over: Callable[[], bool],
    before_second_start: Callable[[], None],
    stale_lock_age_seconds: float = STALE_LOCK_AGE_SECONDS,
) -> list[int | None]:
    """Start ``syncer`` under the supervisor, run ``before_second_start`` once ``is_first_run_over`` says the first run has ended, and stop once unison's ``run``-th run is up."""
    stop_signal = SyncStopSignal(syncer=syncer)
    supervisor, outcome = _supervising_thread(
        syncer, stop_signal, _JSONL_OUTPUT, cg, age_reader, stale_lock_age_seconds
    )
    try:
        syncer.start(is_ignoring_locks=False)
        supervisor.start()
        wait_for(is_first_run_over, timeout=30.0, error_message="The first run never ended the way it was expected to")
        before_second_start()
        wait_for(
            lambda: read_fake_unison_run_count(fake_unison) == run and syncer.is_connected_in_this_run,
            timeout=30.0,
            error_message=f"unison was not started a {run}th time",
        )
        assert supervisor.is_alive(), "the supervisor must still be watching the sync"
    finally:
        stop_signal.on_signal(signal.SIGTERM, None)
        supervisor.join(timeout=30.0)
        syncer.stop()
    return outcome


def test_the_supervisor_starts_unison_again_after_it_loses_its_connection(
    tmp_path: Path,
    cg: ConcurrencyGroup,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A unison that connected and then exited 3 on a lost connection is started again, and said to be."""
    fake_unison = write_fake_unison_that_loses_its_connection_once(tmp_path / "bin")
    monkeypatch.setenv("PATH", f"{fake_unison.parent}{os.pathsep}{os.environ['PATH']}")
    with _listening_endpoint(tmp_path) as endpoint:
        syncer = _syncer_reaching(endpoint, tmp_path, cg)
        outcome = _run_supervised_until_start(
            fake_unison, syncer, cg, _NO_LOCK_READER, 2, lambda: syncer.is_connection_lost, lambda: None
        )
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
        outcome = _run_supervised_until_start(
            fake_unison,
            syncer,
            cg,
            _NO_LOCK_READER,
            2,
            lambda: syncer.is_connection_lost,
            hold_the_host_away_and_then_bring_it_back,
        )
    finally:
        listener.close()
    assert outcome == [None]


# Test: a pairing whose unison stops at an archive lock file


def _fake_unison_stopping_at_a_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, locked_run_count: int) -> Path:
    fake_unison = write_fake_unison_that_finds_a_stale_lock(tmp_path / "bin", locked_run_count=locked_run_count)
    monkeypatch.setenv("PATH", f"{fake_unison.parent}{os.pathsep}{os.environ['PATH']}")
    return fake_unison


# The threshold the young-lock test runs with. The reader reports the lock as
# age 0, so the wait is exactly this long and no clock is involved.
_YOUNG_LOCK_THRESHOLD_SECONDS: Final[float] = 0.2


def _run_supervised_past_the_lock(
    fake_unison: Path,
    tmp_path: Path,
    cg: ConcurrencyGroup,
    age_reader: LockFileAgeReader,
    run: int,
    stale_lock_age_seconds: float = STALE_LOCK_AGE_SECONDS,
) -> list[int | None]:
    with _listening_endpoint(tmp_path) as endpoint:
        syncer = _syncer_reaching(endpoint, tmp_path, cg)
        return _run_supervised_until_start(
            fake_unison, syncer, cg, age_reader, run, lambda: True, lambda: None, stale_lock_age_seconds
        )


def test_the_supervisor_starts_unison_again_past_a_lock_older_than_any_save_and_says_so(
    tmp_path: Path, cg: ConcurrencyGroup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A lock that has outlived any save was left by a killed unison: the next run is told to ignore it, and the file is named with its age."""
    fake_unison = _fake_unison_stopping_at_a_lock(tmp_path, monkeypatch, locked_run_count=1)
    reader = FixedLockFileAgeReader(age_seconds=STALE_LOCK_AGE_SECONDS * 2)
    outcome = _run_supervised_past_the_lock(fake_unison, tmp_path, cg, reader, run=2)
    assert outcome == [None], "a stop that was asked for is not a failure"

    assert "-ignorelocks" not in read_fake_unison_run_arguments(fake_unison, 1)
    assert "-ignorelocks" in read_fake_unison_run_arguments(fake_unison, 2)
    events, kinds = _emitted_event_kinds(capsys)
    assert kinds == ["pair_syncing", "pair_clearing_stale_locks", "pair_syncing"]
    assert events[1]["lock_files"] == [
        {
            "path": str(fake_stale_lock_path(fake_unison)),
            "host": FAKE_STALE_LOCK_HOST,
            "age_seconds": STALE_LOCK_AGE_SECONDS * 2,
        }
    ]


def test_a_lock_young_enough_to_be_held_is_waited_out_and_unison_is_then_started_again_plainly(
    tmp_path: Path, cg: ConcurrencyGroup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A fresh lock may be a live unison's, mid-save: the supervisor says it is waiting and the next run is not told to ignore anything."""
    fake_unison = _fake_unison_stopping_at_a_lock(tmp_path, monkeypatch, locked_run_count=1)
    outcome = _run_supervised_past_the_lock(
        fake_unison,
        tmp_path,
        cg,
        FixedLockFileAgeReader(age_seconds=0.0),
        run=2,
        stale_lock_age_seconds=_YOUNG_LOCK_THRESHOLD_SECONDS,
    )
    assert outcome == [None]

    assert "-ignorelocks" not in read_fake_unison_run_arguments(fake_unison, 2)
    events, kinds = _emitted_event_kinds(capsys)
    assert kinds == ["pair_syncing", "pair_waiting_for_lock", "pair_syncing"]
    assert events[1]["wait_seconds"] == _YOUNG_LOCK_THRESHOLD_SECONDS
    [named] = events[1]["lock_files"]
    assert named["age_seconds"] == 0.0


def test_a_lock_already_gone_when_examined_was_released_and_unison_is_started_again_plainly_at_once(
    tmp_path: Path, cg: ConcurrencyGroup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_unison = _fake_unison_stopping_at_a_lock(tmp_path, monkeypatch, locked_run_count=1)
    outcome = _run_supervised_past_the_lock(fake_unison, tmp_path, cg, _NO_LOCK_READER, run=2)
    assert outcome == [None]

    assert "-ignorelocks" not in read_fake_unison_run_arguments(fake_unison, 2)
    assert kinds_only(capsys) == ["pair_syncing", "pair_syncing"]


def _run_supervised_until_it_gives_up(
    fake_unison: Path, tmp_path: Path, cg: ConcurrencyGroup, age_reader: LockFileAgeReader
) -> tuple[UnisonSyncer, list[int | None]]:
    with _listening_endpoint(tmp_path) as endpoint:
        syncer = _syncer_reaching(endpoint, tmp_path, cg)
        stop_signal = SyncStopSignal(syncer=syncer)
        supervisor, outcome = _supervising_thread(syncer, stop_signal, _JSONL_OUTPUT, cg, age_reader)
        try:
            syncer.start(is_ignoring_locks=False)
            supervisor.start()
            supervisor.join(timeout=30.0)
            assert not supervisor.is_alive(), "the supervisor must give up on this unison"
        finally:
            stop_signal.on_signal(signal.SIGTERM, None)
            supervisor.join(timeout=30.0)
            syncer.stop()
    return syncer, outcome


def test_the_supervisor_gives_up_on_a_unison_that_stops_at_a_lock_it_was_told_to_ignore(
    tmp_path: Path,
    cg: ConcurrencyGroup,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Real unison never does this; if one did, the pairing must end with the lock named, not start it again forever."""
    fake_unison = _fake_unison_stopping_at_a_lock(tmp_path, monkeypatch, locked_run_count=FAKE_UNISON_EVERY_RUN)
    reader = FixedLockFileAgeReader(age_seconds=STALE_LOCK_AGE_SECONDS * 2)
    syncer, outcome = _run_supervised_until_it_gives_up(fake_unison, tmp_path, cg, reader)

    assert outcome == [3]
    assert read_fake_unison_run_count(fake_unison) == 2
    assert kinds_only(capsys) == ["pair_syncing", "pair_clearing_stale_locks", "pair_syncing"]
    assert str(fake_stale_lock_path(fake_unison)) in describe_unison_exit(
        3, syncer.read_ssh_stderr(), syncer.stale_lock_files
    )


def test_a_refusal_that_names_no_lock_file_cannot_be_judged_and_ends_the_pairing(
    tmp_path: Path,
    cg: ConcurrencyGroup,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_unison = write_fake_unison_that_says_its_archives_are_locked_naming_no_file(tmp_path / "bin")
    monkeypatch.setenv("PATH", f"{fake_unison.parent}{os.pathsep}{os.environ['PATH']}")
    syncer, outcome = _run_supervised_until_it_gives_up(fake_unison, tmp_path, cg, _NO_LOCK_READER)

    assert outcome == [3]
    assert read_fake_unison_run_count(fake_unison) == 1
    assert kinds_only(capsys) == ["pair_syncing"]
    assert describe_unison_exit(3, syncer.read_ssh_stderr(), syncer.stale_lock_files) == "Unison exited with code 3"


def kinds_only(capsys: pytest.CaptureFixture[str]) -> list[str]:
    return _emitted_event_kinds(capsys)[1]


def _stale_unison_lock_files(home: Path) -> list[Path]:
    """Every archive lock file in unison's directory under ``home``, where both ends of a pairing served locally keep theirs."""
    return sorted((home / ".unison").glob("lk*"))


@pytest.mark.unison
def test_a_pairing_blocked_by_a_lock_an_interrupted_run_left_clears_it_and_syncs(
    tmp_path: Path,
    tmp_home_dir: Path,
    cg: ConcurrencyGroup,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    local_host: OnlineHostInterface,
) -> None:
    """A unison killed outright while saving its archive leaves a lock file beside it, and every later run refuses to start.

    The lock is planted by hand beside the archives a first pairing wrote,
    exactly where and as a killed unison leaves it, because a kill timed to
    land inside the few milliseconds of the save is not reliable. The next
    pairing of the same two directories must get past it, carry a file across,
    and leave no lock behind.
    """
    try:
        check_local_unison_version(cg)
    except UnisonVersionError as e:
        pytest.skip(str(e))
    remote = tmp_path / "remote"
    local = tmp_path / "local"
    remote.mkdir()
    local.mkdir()
    (remote / "before.txt").write_text("written before the lock was left\n")
    fake_ssh = write_fake_ssh_that_serves_unison_locally(tmp_path / "bin")
    monkeypatch.setenv("PATH", f"{fake_ssh.parent}{os.pathsep}{os.environ['PATH']}")
    unison_path = shutil.which("unison")
    assert unison_path is not None, "the unison mark means unison is installed"

    def pairing(first_pass_settled: threading.Event, endpoint: SshEndpoint) -> UnisonSyncer:
        reporter = PairActivityReporter(output_opts=_JSONL_OUTPUT)
        return UnisonSyncer(
            source_root=UnisonRoot(path=remote, ssh=endpoint),
            target_root=UnisonRoot(path=local),
            ssh_wrapper=write_ssh_wrapper_script(endpoint, tmp_path / "transport"),
            remote_unison_path=Path(unison_path),
            on_transfer_change=lambda is_transferring, _progress: None
            if is_transferring
            else first_pass_settled.set(),
            on_sync_up=reporter.on_sync_up,
            cg=cg,
        )

    # A first pairing writes the archives both ends keep in ~/.unison.
    first_settled = threading.Event()
    with _listening_endpoint(tmp_path) as endpoint:
        first = pairing(first_settled, endpoint)
        first.start(is_ignoring_locks=False)
        try:
            wait_for(first_settled.is_set, timeout=60.0, error_message="The first pairing never settled")
            assert (local / "before.txt").exists()
        finally:
            first.stop()
    archives = sorted((tmp_home_dir / ".unison").glob("ar*"))
    assert len(archives) == 2, archives
    assert _stale_unison_lock_files(tmp_home_dir) == [], "a pairing stopped cleanly leaves no lock behind"

    # The lock a unison killed mid-save leaves: beside its archive, same hash, empty,
    # and here long enough ago that no save could still be holding it.
    taken_at = time.time() - STALE_LOCK_AGE_SECONDS * 2
    for archive in archives:
        lock_path = archive.parent / ("lk" + archive.name[len("ar") :])
        lock_path.write_text("")
        os.utime(lock_path, (taken_at, taken_at))
    capsys.readouterr()
    (remote / "after.txt").write_text("written while the lock was in the way\n")

    second_settled = threading.Event()
    with _listening_endpoint(tmp_path) as endpoint:
        syncer = pairing(second_settled, endpoint)
        stop_signal = SyncStopSignal(syncer=syncer)
        supervisor, outcome = _supervising_thread(
            syncer, stop_signal, _JSONL_OUTPUT, cg, HostLockFileAgeReader(host=local_host)
        )
        try:
            syncer.start(is_ignoring_locks=False)
            supervisor.start()
            wait_for(
                lambda: (local / "after.txt").exists(),
                timeout=60.0,
                error_message="The pairing never got past the lock",
            )
            wait_for(
                second_settled.is_set, timeout=60.0, error_message="The pass that got past the lock never settled"
            )
            assert supervisor.is_alive(), "the supervisor must still be watching the sync"
        finally:
            stop_signal.on_signal(signal.SIGTERM, None)
            supervisor.join(timeout=30.0)
            syncer.stop()
    assert outcome == [None], "a stop that was asked for is not a failure"
    assert _stale_unison_lock_files(tmp_home_dir) == [], (
        "unison deletes the lock it was told to ignore when it next saves"
    )

    events, kinds = _emitted_event_kinds(capsys)
    assert kinds == ["pair_syncing", "pair_clearing_stale_locks", "pair_syncing"], kinds
    named = sorted(Path(lock_file["path"]) for lock_file in events[1]["lock_files"])
    assert named == [archive.parent / ("lk" + archive.name[len("ar") :]) for archive in archives]


@pytest.mark.unison
def test_a_pairing_that_loses_its_connection_reconnects_and_keeps_syncing(
    tmp_path: Path,
    cg: ConcurrencyGroup,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    local_host: OnlineHostInterface,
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
            on_sync_up=PairActivityReporter(output_opts=_JSONL_OUTPUT).on_sync_up,
            cg=cg,
        )
        stop_signal = SyncStopSignal(syncer=syncer)
        supervisor, outcome = _supervising_thread(
            syncer, stop_signal, _JSONL_OUTPUT, cg, HostLockFileAgeReader(host=local_host)
        )
        try:
            syncer.start(is_ignoring_locks=False)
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
    assert "-ignorearchives" not in syncer._build_unison_command(is_ignoring_locks=False)
