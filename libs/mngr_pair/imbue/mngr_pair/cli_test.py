"""Unit tests for the pair CLI command."""

import json
import os
import signal
import socket
from pathlib import Path

import pytest
from click.testing import CliRunner

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.mngr.config.data_types import OutputOptions
from imbue.mngr.errors import UserInputError
from imbue.mngr.primitives import HostAddress
from imbue.mngr.primitives import HostName
from imbue.mngr.primitives import OutputFormat
from imbue.mngr_pair.api import LockFileAge
from imbue.mngr_pair.api import StaleLockFile
from imbue.mngr_pair.api import UnisonSyncer
from imbue.mngr_pair.cli import PairCliOptions
from imbue.mngr_pair.cli import SyncStopSignal
from imbue.mngr_pair.cli import _emit_pair_clearing_stale_locks
from imbue.mngr_pair.cli import _emit_pair_reconnecting
from imbue.mngr_pair.cli import _emit_pair_started
from imbue.mngr_pair.cli import _emit_pair_stopped
from imbue.mngr_pair.cli import _emit_pair_syncing
from imbue.mngr_pair.cli import _emit_pair_waiting_for_lock
from imbue.mngr_pair.cli import _resolve_source
from imbue.mngr_pair.cli import _sigterm_requests_stop
from imbue.mngr_pair.cli import describe_lost_connection
from imbue.mngr_pair.cli import describe_unison_exit
from imbue.mngr_pair.cli import has_stopped_at_a_lock
from imbue.mngr_pair.cli import is_worth_reconnecting
from imbue.mngr_pair.cli import judge_lock_files
from imbue.mngr_pair.cli import pair
from imbue.mngr_pair.cli import reconnect_delay_seconds
from imbue.mngr_pair.cli import wait_until_host_answers
from imbue.mngr_pair.remote import SshEndpoint
from imbue.mngr_pair.remote import UnisonRoot


def test_pair_cli_options_has_all_fields() -> None:
    """Test that PairCliOptions has all required fields."""
    assert hasattr(PairCliOptions, "__annotations__")
    annotations = PairCliOptions.__annotations__
    assert "source" in annotations
    assert "source_agent" in annotations
    assert "source_host" in annotations
    assert "sync_direction" in annotations
    assert "conflict" in annotations
    assert "exclude" in annotations
    assert "require_git" in annotations
    assert "uncommitted_changes" in annotations


def test_pair_command_is_registered() -> None:
    """Test that the pair command is properly registered."""
    assert pair is not None
    assert pair.name == "pair"


def test_pair_command_help_shows_options() -> None:
    """Test that --help shows all expected options."""
    runner = CliRunner()
    result = runner.invoke(pair, ["--help"])
    assert result.exit_code == 0
    assert "--source" in result.output or "-s" in result.output
    assert "--source-agent" in result.output
    assert "--source-host" in result.output
    assert "--sync-direction" in result.output
    assert "--conflict" in result.output
    assert "--exclude" in result.output
    assert "--require-git" in result.output or "--no-require-git" in result.output
    assert "--uncommitted-changes" in result.output


def test_pair_sync_direction_choices() -> None:
    """Test that direction option has expected choices."""
    runner = CliRunner()
    result = runner.invoke(pair, ["--help"])
    assert result.exit_code == 0
    assert "both" in result.output.lower() or "source" in result.output.lower()


def test_pair_conflict_choices() -> None:
    """Test that conflict option has expected choices."""
    runner = CliRunner()
    result = runner.invoke(pair, ["--help"])
    assert result.exit_code == 0
    assert "conflict" in result.output.lower()


def test_pair_uncommitted_changes_choices() -> None:
    """Test that uncommitted-changes option has expected choices."""
    runner = CliRunner()
    result = runner.invoke(pair, ["--help"])
    assert result.exit_code == 0
    assert "uncommitted" in result.output.lower()


@pytest.mark.parametrize("output_format", [OutputFormat.HUMAN, OutputFormat.JSON, OutputFormat.JSONL])
def test_emit_pair_started_exercises_all_format_branches(
    output_format: OutputFormat,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """_emit_pair_started should handle all output formats without error."""
    output_opts = OutputOptions(output_format=output_format)
    _emit_pair_started(Path("/src"), Path("/dst"), output_opts)
    captured = capsys.readouterr()
    if output_format == OutputFormat.HUMAN:
        assert "/src" in captured.out
        assert "/dst" in captured.out


@pytest.mark.parametrize("output_format", [OutputFormat.HUMAN, OutputFormat.JSON, OutputFormat.JSONL])
def test_emit_pair_stopped_exercises_all_format_branches(
    output_format: OutputFormat,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """_emit_pair_stopped should handle all output formats without error."""
    output_opts = OutputOptions(output_format=output_format)
    _emit_pair_stopped(output_opts)
    captured = capsys.readouterr()
    if output_format == OutputFormat.HUMAN:
        assert "stopped" in captured.out.lower()


@pytest.mark.parametrize("output_format", [OutputFormat.HUMAN, OutputFormat.JSON, OutputFormat.JSONL])
def test_emit_pair_syncing_exercises_all_format_branches(
    output_format: OutputFormat,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """_emit_pair_syncing announces the live sync in each format."""
    output_opts = OutputOptions(output_format=output_format)
    _emit_pair_syncing(output_opts)
    captured = capsys.readouterr()
    if output_format == OutputFormat.HUMAN:
        assert "Sync started" in captured.out
    elif output_format == OutputFormat.JSONL:
        assert json.loads(captured.out)["event"] == "pair_syncing"
    else:
        assert captured.out == ""


def _stop_signal(cg: ConcurrencyGroup) -> SyncStopSignal:
    """A stop signal over a syncer that was never started, which it never touches."""
    return SyncStopSignal(
        syncer=UnisonSyncer(
            source_root=UnisonRoot(path=Path("/src")),
            target_root=UnisonRoot(path=Path("/dst")),
            cg=cg,
        )
    )


def test_sigterm_asks_the_sync_to_stop_instead_of_raising() -> None:
    """The handler must not raise.

    Raising out of it lands the exception inside the ``Thread.join`` the
    command blocks in, and CPython then marks that thread stopped while it is
    still running -- after which the teardown never signals unison. Nothing is
    raised here, so the join, and the teardown behind it, stay intact.
    """
    with ConcurrencyGroup(name="pair-cli-test") as cg:
        stop_signal = _stop_signal(cg)
        with _sigterm_requests_stop(stop_signal):
            os.kill(os.getpid(), signal.SIGTERM)
            stop_signal.wait()
        assert stop_signal.is_stop_requested
        # Nothing ended on its own, so there is no exit code to report on.
        assert stop_signal.exit_code is None


def test_the_previous_sigterm_handler_is_restored_on_the_way_out() -> None:
    with ConcurrencyGroup(name="pair-cli-test") as cg:
        before = signal.getsignal(signal.SIGTERM)
        with _sigterm_requests_stop(_stop_signal(cg)):
            assert signal.getsignal(signal.SIGTERM) is not before
        assert signal.getsignal(signal.SIGTERM) is before


def _host_only_options(
    *, source_path: str | None, is_require_git: bool = False, is_start: bool = True
) -> PairCliOptions:
    """Options naming a host and no agent, which is what pairing with a host looks like."""
    return PairCliOptions(
        source_pos=None,
        source=None,
        source_agent=None,
        source_host=HostAddress(host=HostName("some-host"), provider=None),
        source_path=source_path,
        target=None,
        require_git=is_require_git,
        ignore_archives=False,
        links=True,
        local_deletions=True,
        start=is_start,
        sync_direction="both",
        conflict="newer",
        uncommitted_changes="fail",
        include=(),
        exclude=(),
        output_format="human",
        quiet=False,
        verbose=0,
        log_file=None,
        log_commands=None,
        plugin=(),
        disable_plugin=(),
    )


def test_pairing_with_a_host_refuses_a_relative_source_path() -> None:
    """Without an agent there is no work directory for a relative path to be relative to."""
    with pytest.raises(UserInputError, match="absolute --source-path"):
        _resolve_source(
            source_address=None,
            source_subpath=Path("relative/dir"),
            opts=_host_only_options(source_path="relative/dir"),
            mngr_ctx=None,  # ty: ignore[invalid-argument-type]
        )


def test_pairing_with_a_host_refuses_no_source_path_at_all() -> None:
    with pytest.raises(UserInputError, match="absolute --source-path"):
        _resolve_source(
            source_address=None,
            source_subpath=None,
            opts=_host_only_options(source_path=None),
            mngr_ctx=None,  # ty: ignore[invalid-argument-type]
        )


def test_pairing_with_a_host_refuses_git_sync() -> None:
    """Git sync reconciles an agent's repository, so a host on its own cannot do it."""
    with pytest.raises(UserInputError, match="needs an agent"):
        _resolve_source(
            source_address=None,
            source_subpath=Path("/absolute/dir"),
            opts=_host_only_options(source_path="/absolute/dir", is_require_git=True),
            mngr_ctx=None,  # ty: ignore[invalid-argument-type]
        )


def test_pair_help_offers_the_standard_start_flag() -> None:
    """Pairing starts an offline host by default, and --no-start is how a caller declines."""
    result = CliRunner().invoke(pair, ["--help"])
    assert result.exit_code == 0
    assert "--start" in result.output
    assert "--no-start" in result.output


# Test: describing a unison that ended on its own


def test_unison_exit_is_described_by_its_code_alone_when_ssh_said_nothing() -> None:
    assert describe_unison_exit(3, "", ()) == "Unison exited with code 3"
    assert describe_unison_exit(3, "  \n", ()) == "Unison exited with code 3"


def test_unison_exit_quotes_what_ssh_said() -> None:
    message = describe_unison_exit(3, "kex_exchange_identification: Connection closed by remote host\n", ())

    assert message == (
        "Unison exited with code 3. ssh reported:\nkex_exchange_identification: Connection closed by remote host"
    )


def test_unison_exit_quotes_only_the_end_of_a_long_ssh_log() -> None:
    ssh_stderr = "".join(f"line {i}\n" for i in range(50))

    message = describe_unison_exit(1, ssh_stderr, ())

    assert "line 29" not in message
    assert message.endswith("line 30\n" + "\n".join(f"line {i}" for i in range(31, 50)))


def test_unison_exit_over_a_lock_names_the_lock_files_and_their_hosts() -> None:
    """unison explains the lock only on its stderr, which goes no further than the debug log."""
    message = describe_unison_exit(
        3,
        "",
        (
            StaleLockFile(path=Path("/home/agent/.unison/lkabc"), host="box"),
            StaleLockFile(path=Path("/Users/me/.unison/lkdef"), host="laptop"),
        ),
    )

    assert message == (
        "Unison exited with code 3 because its archives are locked. Lock files:\n"
        "/home/agent/.unison/lkabc on host box\n"
        "/Users/me/.unison/lkdef on host laptop"
    )


def test_unison_exit_over_a_lock_still_quotes_what_ssh_said() -> None:
    message = describe_unison_exit(3, "Connection closed\n", (StaleLockFile(path=Path("/h/.unison/lk1"), host="b"),))

    assert message.startswith("Unison exited with code 3 because its archives are locked.")
    assert message.endswith(". ssh reported:\nConnection closed")


# Test: starting unison again after it lost its connection


@pytest.mark.parametrize("output_format", [OutputFormat.HUMAN, OutputFormat.JSON, OutputFormat.JSONL])
def test_emit_pair_reconnecting_exercises_all_format_branches(
    output_format: OutputFormat,
    capsys: pytest.CaptureFixture[str],
) -> None:
    output_opts = OutputOptions(output_format=output_format)
    _emit_pair_reconnecting("Unison exited with code 3. ssh reported:\nBroken pipe", output_opts)
    captured = capsys.readouterr()
    if output_format == OutputFormat.HUMAN:
        assert "reconnecting once it answers again" in captured.out
        assert "Broken pipe" in captured.out
    elif output_format == OutputFormat.JSONL:
        event = json.loads(captured.out)
        assert event["event"] == "pair_reconnecting"
        assert "Broken pipe" in event["reason"]
    else:
        assert captured.out == ""


def _remote_syncer_that_said(lines: tuple[str, ...], cg: ConcurrencyGroup) -> UnisonSyncer:
    syncer = UnisonSyncer(
        source_root=UnisonRoot(
            path=Path("/work/repo"),
            ssh=SshEndpoint(user="root", hostname="10.0.0.4", port=22, key_path=Path("/keys/id")),
        ),
        target_root=UnisonRoot(path=Path("/dst")),
        cg=cg,
    )
    for line in lines:
        syncer._on_output(line, False)
    return syncer


def test_a_connection_that_worked_and_went_away_is_worth_reconnecting() -> None:
    with ConcurrencyGroup(name="pair-cli-test") as cg:
        syncer = _remote_syncer_that_said(
            ("Connected [//h//work/repo -> //here//dst]", "Error: Lost connection with the server"), cg
        )
        assert is_worth_reconnecting(syncer)


def test_a_connection_that_never_came_up_is_not_worth_reconnecting() -> None:
    """A refused key reads the same to unison as a dropped line, and starting again will not fix a key."""
    with ConcurrencyGroup(name="pair-cli-test") as cg:
        syncer = _remote_syncer_that_said(("Error: Lost connection with the server",), cg)
        assert not is_worth_reconnecting(syncer)


def test_a_unison_that_died_of_something_else_is_not_worth_reconnecting() -> None:
    with ConcurrencyGroup(name="pair-cli-test") as cg:
        syncer = _remote_syncer_that_said(
            (
                "Connected [//h//work/repo -> //here//dst]",
                "Fatal error: Server: No file monitoring helper program found",
            ),
            cg,
        )
        assert not is_worth_reconnecting(syncer)


def test_the_delay_grows_with_every_run_that_could_not_reach_the_host_and_then_stops_growing() -> None:
    delays = [reconnect_delay_seconds(failed_runs) for failed_runs in range(8)]

    assert delays[0] == 1.0, "a run that had the host and lost it is tried again almost at once"
    assert delays == sorted(delays)
    assert delays[-1] == delays[-2] == 10.0


def test_a_stop_asked_for_before_the_next_run_is_prepared_is_not_lost() -> None:
    """The reset clears the event a signal sets; the stop it carried must survive that."""
    with ConcurrencyGroup(name="pair-cli-test") as cg:
        stop_signal = _stop_signal(cg)
        stop_signal.exit_code = 3
        stop_signal.on_signal(signal.SIGTERM, None)

        stop_signal.reset_for_next_run()

        assert stop_signal.exit_code is None
        assert stop_signal.wait_for_stop(timeout=10.0), "the wait must return at once, not after the whole delay"


def test_preparing_the_next_run_without_a_stop_waits_out_the_whole_delay() -> None:
    with ConcurrencyGroup(name="pair-cli-test") as cg:
        stop_signal = _stop_signal(cg)
        stop_signal.exit_code = 3

        stop_signal.reset_for_next_run()

        assert not stop_signal.wait_for_stop(timeout=0.01)


def test_a_lost_connection_is_described_with_what_ssh_said() -> None:
    assert describe_lost_connection("") == "Unison lost its connection to the host"
    assert describe_lost_connection("client_loop: send disconnect: Broken pipe\n") == (
        "Unison lost its connection to the host. ssh reported:\nclient_loop: send disconnect: Broken pipe"
    )


# Test: starting unison again past a lock file an interrupted earlier run left


_ARCHIVES_LOCKED_OUTPUT = (
    "Connected [//h//work/repo -> //here//dst]",
    "Looking for changes",
    "Error: Warning: the archives are locked.  ",
    "If no other instance of unison is running, the locks should be removed.",
    "The file /home/agent/.unison/lk0c81f6e07d0bffc1b23b56b34fc030f3 on host box should be deleted",
    "Please delete lock files as appropriate and try again.",
)


def test_a_run_that_stopped_at_a_lock_has_a_lock_to_examine() -> None:
    with ConcurrencyGroup(name="pair-cli-test") as cg:
        syncer = _remote_syncer_that_said(_ARCHIVES_LOCKED_OUTPUT, cg)
        assert has_stopped_at_a_lock(syncer, was_ignoring_locks=False)
        assert not is_worth_reconnecting(syncer), "a lock is not a lost connection"


def test_a_run_told_to_ignore_locks_that_still_stopped_has_nothing_to_examine() -> None:
    """Real unison never does this; the check is what keeps the supervisor from looping if something did."""
    with ConcurrencyGroup(name="pair-cli-test") as cg:
        syncer = _remote_syncer_that_said(_ARCHIVES_LOCKED_OUTPUT, cg)
        assert not has_stopped_at_a_lock(syncer, was_ignoring_locks=True)


def test_a_run_that_lost_its_connection_did_not_stop_at_a_lock() -> None:
    with ConcurrencyGroup(name="pair-cli-test") as cg:
        syncer = _remote_syncer_that_said(
            ("Connected [//h//work/repo -> //here//dst]", "Error: Lost connection with the server"), cg
        )
        assert not has_stopped_at_a_lock(syncer, was_ignoring_locks=False)


_OLD_LOCK = LockFileAge(lock_file=StaleLockFile(path=Path("/home/agent/.unison/lkabc"), host="box"), age_seconds=95.0)
_YOUNG_LOCK = LockFileAge(
    lock_file=StaleLockFile(path=Path("/Users/me/.unison/lkdef"), host="laptop"), age_seconds=1.5
)
_GONE_LOCK = LockFileAge(
    lock_file=StaleLockFile(path=Path("/Users/me/.unison/lk000"), host="laptop"), age_seconds=None
)


@pytest.mark.parametrize("output_format", [OutputFormat.HUMAN, OutputFormat.JSON, OutputFormat.JSONL])
def test_emit_pair_clearing_stale_locks_exercises_all_format_branches(
    output_format: OutputFormat,
    capsys: pytest.CaptureFixture[str],
) -> None:
    output_opts = OutputOptions(output_format=output_format)
    _emit_pair_clearing_stale_locks((_OLD_LOCK,), output_opts)
    captured = capsys.readouterr()
    if output_format == OutputFormat.HUMAN:
        assert "left by an interrupted earlier run" in captured.out
        assert "/home/agent/.unison/lkabc on host box, 95.0 s old" in captured.out
    elif output_format == OutputFormat.JSONL:
        event = json.loads(captured.out)
        assert event["event"] == "pair_clearing_stale_locks"
        assert event["lock_files"] == [{"path": "/home/agent/.unison/lkabc", "host": "box", "age_seconds": 95.0}]
    else:
        assert captured.out == ""


@pytest.mark.parametrize("output_format", [OutputFormat.HUMAN, OutputFormat.JSON, OutputFormat.JSONL])
def test_emit_pair_waiting_for_lock_exercises_all_format_branches(
    output_format: OutputFormat,
    capsys: pytest.CaptureFixture[str],
) -> None:
    output_opts = OutputOptions(output_format=output_format)
    _emit_pair_waiting_for_lock((_YOUNG_LOCK, _GONE_LOCK), 28.5, output_opts)
    captured = capsys.readouterr()
    if output_format == OutputFormat.HUMAN:
        assert "another unison may still hold" in captured.out
        assert "trying again in 28.5 s" in captured.out
        assert "/Users/me/.unison/lkdef on host laptop, 1.5 s old" in captured.out
        assert "/Users/me/.unison/lk000 on host laptop, gone" in captured.out
    elif output_format == OutputFormat.JSONL:
        event = json.loads(captured.out)
        assert event["event"] == "pair_waiting_for_lock"
        assert event["wait_seconds"] == 28.5
        assert [lock_file["age_seconds"] for lock_file in event["lock_files"]] == [1.5, None]
    else:
        assert captured.out == ""


# Test: judging the lock files unison named by their age


def test_lock_files_older_than_any_save_are_stale() -> None:
    verdict = judge_lock_files((_OLD_LOCK,), stale_after_seconds=30.0)
    assert verdict.is_stale
    assert verdict.wait_seconds == 0.0


def test_a_young_lock_file_is_waited_for_until_it_would_be_stale() -> None:
    verdict = judge_lock_files((_OLD_LOCK, _YOUNG_LOCK), stale_after_seconds=30.0)
    assert not verdict.is_stale
    assert verdict.wait_seconds == 28.5


def test_a_lock_file_exactly_at_the_threshold_is_stale() -> None:
    at_threshold = LockFileAge(lock_file=_YOUNG_LOCK.lock_file, age_seconds=30.0)
    assert judge_lock_files((at_threshold,), stale_after_seconds=30.0).is_stale


def test_lock_files_that_are_all_gone_need_no_wait_and_are_not_stale() -> None:
    verdict = judge_lock_files((_GONE_LOCK,), stale_after_seconds=30.0)
    assert not verdict.is_stale
    assert verdict.wait_seconds == 0.0


def test_a_gone_lock_file_does_not_count_against_the_others() -> None:
    assert judge_lock_files((_OLD_LOCK, _GONE_LOCK), stale_after_seconds=30.0).is_stale


def _endpoint_on(port: int) -> SshEndpoint:
    return SshEndpoint(user="root", hostname="127.0.0.1", port=port, key_path=Path("/keys/id"))


def test_a_host_whose_port_accepts_connections_is_answered_for_at_once(cg: ConcurrencyGroup) -> None:
    stop_signal = SyncStopSignal(syncer=_make_local_syncer(cg))
    with socket.create_server(("127.0.0.1", 0)) as listener:
        assert wait_until_host_answers(_endpoint_on(listener.getsockname()[1]), stop_signal, delay_seconds=0.0)


def test_a_pairing_with_no_remote_host_is_ready_once_the_delay_has_passed(cg: ConcurrencyGroup) -> None:
    stop_signal = SyncStopSignal(syncer=_make_local_syncer(cg))
    assert wait_until_host_answers(None, stop_signal, delay_seconds=0.0)


def test_a_stop_asked_for_while_the_host_is_away_ends_the_wait(cg: ConcurrencyGroup) -> None:
    stop_signal = SyncStopSignal(syncer=_make_local_syncer(cg))
    with socket.create_server(("127.0.0.1", 0)) as listener:
        port = listener.getsockname()[1]
    stop_signal.on_signal(signal.SIGTERM, None)
    assert not wait_until_host_answers(_endpoint_on(port), stop_signal, delay_seconds=10.0), (
        "the wait must return at once, not after the delay or a probe"
    )


def _make_local_syncer(cg: ConcurrencyGroup) -> UnisonSyncer:
    return UnisonSyncer(source_root=UnisonRoot(path=Path("/a")), target_root=UnisonRoot(path=Path("/b")), cg=cg)
