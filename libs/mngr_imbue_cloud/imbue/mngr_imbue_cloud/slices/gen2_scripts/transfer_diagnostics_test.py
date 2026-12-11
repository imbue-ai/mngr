import os
import shutil
import signal
from pathlib import Path

import pytest
from inline_snapshot import snapshot

from imbue.mngr.utils.polling import poll_until
from imbue.mngr_imbue_cloud.slices.gen2_scripts.testing import FAST_SAMPLER_SETTINGS
from imbue.mngr_imbue_cloud.slices.gen2_scripts.testing import SLOW_SAMPLER_SETTINGS
from imbue.mngr_imbue_cloud.slices.gen2_scripts.testing import STUB_ENDPOINT_ADDRESS
from imbue.mngr_imbue_cloud.slices.gen2_scripts.testing import STUB_SOURCE_ADDRESS
from imbue.mngr_imbue_cloud.slices.gen2_scripts.testing import TransferScriptSandbox
from imbue.mngr_imbue_cloud.slices.gen2_scripts.testing import assert_valid_bash
from imbue.mngr_imbue_cloud.slices.gen2_scripts.testing import make_transfer_script_sandbox
from imbue.mngr_imbue_cloud.slices.gen2_scripts.testing import read_run_log
from imbue.mngr_imbue_cloud.slices.gen2_scripts.testing import read_transfer_status
from imbue.mngr_imbue_cloud.slices.gen2_scripts.testing import requires_linux_box_tools
from imbue.mngr_imbue_cloud.slices.gen2_scripts.testing import run_transfer_script
from imbue.mngr_imbue_cloud.slices.gen2_scripts.testing import wait_for_script_session_to_end
from imbue.mngr_imbue_cloud.slices.gen2_scripts.testing import wait_for_shipped_log
from imbue.mngr_imbue_cloud.slices.gen2_scripts.testing import write_journal_sink_stub
from imbue.mngr_imbue_cloud.slices.gen2_scripts.testing import write_stub_command
from imbue.mngr_imbue_cloud.slices.gen2_scripts.transfer import script_prelude
from imbue.mngr_imbue_cloud.slices.gen2_scripts.transfer_diagnostics import STATUS_KEY_STALL_COUNT
from imbue.mngr_imbue_cloud.slices.gen2_scripts.transfer_diagnostics import STATUS_KEY_STALL_MAX_SECONDS
from imbue.mngr_imbue_cloud.slices.gen2_scripts.transfer_diagnostics import TRANSFER_LOG_IDENTIFIER
from imbue.mngr_imbue_cloud.slices.gen2_scripts.transfer_diagnostics import TransferDiagnosticsSettings
from imbue.mngr_imbue_cloud.slices.gen2_scripts.transfer_diagnostics import TransferKind
from imbue.mngr_imbue_cloud.slices.gen2_scripts.transfer_diagnostics import _PROGRESS_FLOOR_BYTES
from imbue.mngr_imbue_cloud.slices.gen2_scripts.transfer_diagnostics import render_transfer_diagnostics_lines

_INSTANCE = "mngr-slice-test-" + "d" * 32
_TRANSITION_ID = "7d0c2f6e-51a4-4c0b-9a57-3f1e8b6a2c94"

# What the log follower puts in front of every line it ships.
_SHIPPED_LINE_TAG = f"kind=upload instance={_INSTANCE} transition={_TRANSITION_ID}"

# The last step of a script under test: a stage only a script that ran to its
# end publishes.
_FINAL_STAGE = "finished-under-test"
_RECORD_FINAL_STAGE = f"status_kv STAGE {_FINAL_STAGE}\nstatus_flush\n"

# Holds a tracked stand-in for s5cmd until the log names the wanted event,
# then lets the pipeline end.
_HOLD_PIPELINE_UNTIL_LOGGED = (
    """\
start_sampler DISK
( exec_tracked "$TRACKED_ROLE_S5CMD" {held_command} ) > /dev/null &
held_pid=$!
for _ in $(seq 1 80); do
    grep -q "^{awaited}" "$TD/run.log" && break
    sleep 0.1
done
kill "$held_pid"
wait "$held_pid" || true
stop_sampler
"""
    + _RECORD_FINAL_STAGE
)

# A stand-in s5cmd that moves no byte at all, and one that moves none of the
# object either but keeps printing the errors it retries. The second is a
# single process on purpose: a reaped child's io is added to its parent's
# counters, which a shell loop around ``sleep`` would trip over.
_IDLE_S5CMD = "sleep 41.7"
_RETRYING_S5CMD = (
    "python3 -c 'import time\nwhile True:\n"
    '    print("DEBUG retryable error: RequestTimeout 8c2e", flush=True)\n    time.sleep(0.2)\''
)

# A sampled pipeline whose tracked stand-in for s5cmd outlasts any test: it
# only ends when the test ends that stand-in.
_HELD_PIPELINE = 'start_sampler DISK\nexec_tracked "$TRACKED_ROLE_S5CMD" sleep 43.9 < /dev/null | cat\nstop_sampler\n'

# A sampled pipeline whose tracked stand-in for s5cmd moves exactly the bytes a
# test writes to a FIFO, and ends when the test closes it. The stand-in is dd
# because a cat may splice its input, which the io counters do not count.
_FEED_FILE_NAME = "feed-under-test"
_FED_PIPELINE = (
    "start_sampler DISK\n"
    f'exec_tracked "$TRACKED_ROLE_S5CMD" dd if="$TD/{_FEED_FILE_NAME}" of=/dev/null status=none | cat\n'
    "stop_sampler\n"
) + _RECORD_FINAL_STAGE


def _diagnostics_script(settings: TransferDiagnosticsSettings, body: str) -> str:
    return script_prelude(_INSTANCE) + render_transfer_diagnostics_lines(TransferKind.UPLOAD, settings) + body


def _wait_for_tracked_s5cmd_pid(sandbox: TransferScriptSandbox) -> int:
    """The pid of the pipeline's stand-in for s5cmd, once ``exec_tracked`` has recorded it."""
    pid_path = sandbox.transfer_dir / "s5cmd.pid"
    is_recorded = poll_until(lambda: pid_path.exists() and pid_path.read_text().strip().isdigit(), timeout=5.0)
    assert is_recorded, "the pipeline never recorded the pid of its s5cmd"
    return int(pid_path.read_text())


def _logged_events(sandbox: TransferScriptSandbox) -> list[str]:
    """The first word of every line the script has logged so far."""
    return [line.split(" ", 1)[0] for line in read_run_log(sandbox).splitlines()]


def _run_to_completion(sandbox: TransferScriptSandbox, script: str) -> int:
    process = run_transfer_script(sandbox, script)
    return process.wait(timeout=9)


def _make_needed_tools_dir(tmp_path: Path) -> Path:
    """A directory of only the real tools the block calls: a PATH of it and the stand-ins finds nothing else."""
    tool_dir = tmp_path / "only-needed-tools"
    tool_dir.mkdir()
    for name in ("cat", "rm", "mv", "sleep", "seq", "grep", "awk", "timeout", "wc", "tail"):
        real_path = shutil.which(name)
        assert real_path is not None
        (tool_dir / name).symlink_to(real_path)
    return tool_dir


def _hide_systemd_cat(sandbox: TransferScriptSandbox, tmp_path: Path) -> None:
    """Take the journal's own tool away from the script, the test machine's real one included."""
    (sandbox.stub_dir / "systemd-cat").unlink()
    # The prelude sources the env file before the block looks for a sink.
    env_path = sandbox.transfer_dir / "env"
    env_path.write_text(env_path.read_text() + f'PATH="{sandbox.stub_dir}:{_make_needed_tools_dir(tmp_path)}"\n')


def test_diagnostics_block_is_valid_bash_and_carries_its_settings() -> None:
    block = render_transfer_diagnostics_lines(
        TransferKind.DOWNLOAD,
        TransferDiagnosticsSettings(
            sample_interval_seconds=13, stall_threshold_seconds=71, path_trace_timeout_seconds=29
        ),
    )
    assert_valid_bash(script_prelude(_INSTANCE) + block)
    assert "TRANSFER_KIND=download\n" in block
    assert "SAMPLE_INTERVAL_SECONDS=13\n" in block
    assert "STALL_THRESHOLD_SECONDS=71\n" in block
    assert "PATH_TRACE_TIMEOUT_SECONDS=29\n" in block


@requires_linux_box_tools
@pytest.mark.parametrize(
    ("endpoint", "expected"),
    [
        ("https://s3.us-east-va.io.cloud.ovh.us", "s3.us-east-va.io.cloud.ovh.us:443"),
        ("http://plain.stand-in.example/", "plain.stand-in.example:80"),
        ("http://127.0.0.1:9123/some/path", "127.0.0.1:9123"),
        ("https://[2001:db8::7]:8443", "2001:db8::7:8443"),
        ("https://[2001:db8::7]", "2001:db8::7:443"),
    ],
)
def test_diagnostics_derive_the_sampled_host_and_port_from_the_endpoint_url(
    tmp_path: Path, endpoint: str, expected: str
) -> None:
    sandbox = make_transfer_script_sandbox(tmp_path, _INSTANCE, _TRANSITION_ID)
    env_path = sandbox.transfer_dir / "env"
    env_path.write_text(env_path.read_text() + f"export WS_S3_ENDPOINT='{endpoint}'\n")

    assert _run_to_completion(sandbox, _diagnostics_script(SLOW_SAMPLER_SETTINGS, "")) == 0

    assert f"transfer_start endpoint={expected}\n" in read_run_log(sandbox)


@requires_linux_box_tools
def test_sample_connections_reports_the_tcp_state_of_the_endpoints_connections_only(tmp_path: Path) -> None:
    sandbox = make_transfer_script_sandbox(tmp_path, _INSTANCE, _TRANSITION_ID)
    body = f'sample_connections "{STUB_ENDPOINT_ADDRESS}" > "$TD/fragment"\n'

    assert _run_to_completion(sandbox, _diagnostics_script(SLOW_SAMPLER_SETTINGS, body)) == 0

    # The unrelated connection on the same port is left out; each kept one
    # carries what tells a path stall (unacked data, a backed-off rto) from an
    # idle sender (nothing unsent) from a silent peer (lastrcv far behind lastsnd).
    assert (sandbox.transfer_dir / "fragment").read_text() == snapshot(
        "conns=2 | peer=203.0.113.7:443 local=198.51.100.23:44518 state=ESTAB sendq=0 rto=204 rtt=1.5/0.75 "
        "cwnd=10 bytes_sent=52429508 bytes_acked=52424267 bytes_retrans=5242 bytes_received=3000 retrans=0/34 "
        "lastsnd=4 lastrcv=5 lastack=4 delivery_rate=30.5Mbps | peer=203.0.113.7:443 local=198.51.100.23:44520 "
        "state=ESTAB sendq=2389120 rto=13056 backoff=6 rtt=1.6/0.8 cwnd=1 bytes_sent=10485760 "
        "bytes_acked=10398880 bytes_retrans=86880 unacked=60 retrans=1/66 lost=59 notsent=2302240 lastsnd=9120 "
        "lastrcv=41830 lastack=41830 delivery_rate=9.1Mbps"
    )


@requires_linux_box_tools
def test_sample_connections_survives_a_missing_or_silent_ss(tmp_path: Path) -> None:
    sandbox = make_transfer_script_sandbox(tmp_path, _INSTANCE, _TRANSITION_ID)
    write_stub_command(sandbox.stub_dir, "ss", "exit 1")
    empty_dir = tmp_path / "no-tools"
    empty_dir.mkdir()
    body = (
        f'sample_connections "{STUB_ENDPOINT_ADDRESS}" > "$TD/silent"\n'
        f'PATH="{empty_dir}" sample_connections "{STUB_ENDPOINT_ADDRESS}" > "$TD/missing"\n' + _RECORD_FINAL_STAGE
    )

    assert _run_to_completion(sandbox, _diagnostics_script(SLOW_SAMPLER_SETTINGS, body)) == 0

    assert (sandbox.transfer_dir / "silent").read_text() == "conns=0"
    assert (sandbox.transfer_dir / "missing").read_text() == "conns=unavailable"
    # Neither tripped the script's ERR trap.
    assert read_transfer_status(sandbox) == {"STAGE": _FINAL_STAGE}


@requires_linux_box_tools
def test_sampler_reports_one_stall_traces_the_path_once_and_records_it_in_the_status(tmp_path: Path) -> None:
    sandbox = make_transfer_script_sandbox(tmp_path, _INSTANCE, _TRANSITION_ID)
    script = _diagnostics_script(
        FAST_SAMPLER_SETTINGS, _HOLD_PIPELINE_UNTIL_LOGGED.format(held_command=_IDLE_S5CMD, awaited="path_trace ")
    )

    assert _run_to_completion(sandbox, script) == 0

    log_lines = read_run_log(sandbox).splitlines()
    stall_lines = [line for line in log_lines if line.startswith("stall ")]
    assert len(stall_lines) == 1
    assert stall_lines[0].startswith("stall object=DISK idle_s=")
    assert stall_lines[0].endswith(
        f"endpoint=s3.stand-in.example:443 endpoint_addresses={STUB_ENDPOINT_ADDRESS} "
        f"source_address={STUB_SOURCE_ADDRESS}"
    )
    assert f"path_trace_started object=DISK tool=mtr target={STUB_ENDPOINT_ADDRESS}" in log_lines
    assert f"path_trace   2.|-- {STUB_ENDPOINT_ADDRESS}  40.0%     5    0.9   0.9   0.8   1.1   0.1" in log_lines
    # Every sample is one line: progress counters, then the endpoint's connections.
    sample_lines = [line for line in log_lines if line.startswith("sample ")]
    assert sample_lines
    assert all(
        line.startswith("sample object=DISK elapsed_s=") and " s5cmd_written_bytes=" in line and " conns=2 | " in line
        for line in sample_lines
    )
    status = read_transfer_status(sandbox)
    assert status[STATUS_KEY_STALL_COUNT] == "1"
    assert int(status[STATUS_KEY_STALL_MAX_SECONDS]) >= FAST_SAMPLER_SETTINGS.stall_threshold_seconds
    # The stall only got recorded: the script still ran to its end.
    assert status["STAGE"] == _FINAL_STAGE


@requires_linux_box_tools
def test_sampler_reports_the_end_of_a_stall_counts_the_next_one_and_traces_the_path_only_once(tmp_path: Path) -> None:
    sandbox = make_transfer_script_sandbox(tmp_path, _INSTANCE, _TRANSITION_ID)
    feed_path = sandbox.transfer_dir / _FEED_FILE_NAME
    os.mkfifo(feed_path)
    process = run_transfer_script(sandbox, _diagnostics_script(FAST_SAMPLER_SETTINGS, _FED_PIPELINE))

    # Opened for reading as well, so that the open never waits for the stand-in.
    with feed_path.open("r+b", buffering=0) as feed:
        assert poll_until(lambda: "stall" in _logged_events(sandbox), timeout=5.0)
        feed.write(bytes(_PROGRESS_FLOOR_BYTES))
        assert poll_until(lambda: "stall_end" in _logged_events(sandbox), timeout=5.0)
        assert poll_until(lambda: _logged_events(sandbox).count("stall") == 2, timeout=5.0)

    assert process.wait(timeout=9) == 0
    # The second stall is reported and counted like the first, but the run's
    # one path trace is already spent.
    stall_events = [
        event for event in _logged_events(sandbox) if event in ("stall", "stall_end", "path_trace_started")
    ]
    assert stall_events == ["stall", "path_trace_started", "stall_end", "stall"]
    assert "\nstall_end object=DISK stalled_s=" in read_run_log(sandbox)
    status = read_transfer_status(sandbox)
    assert status[STATUS_KEY_STALL_COUNT] == "2"
    assert status["STAGE"] == _FINAL_STAGE
    wait_for_script_session_to_end(process)


@requires_linux_box_tools
def test_sampler_does_not_take_the_lines_s5cmd_logs_for_progress(tmp_path: Path) -> None:
    sandbox = make_transfer_script_sandbox(tmp_path, _INSTANCE, _TRANSITION_ID)
    script = _diagnostics_script(
        FAST_SAMPLER_SETTINGS, _HOLD_PIPELINE_UNTIL_LOGGED.format(held_command=_RETRYING_S5CMD, awaited="stall ")
    )

    assert _run_to_completion(sandbox, script) == 0

    # The stand-in's io counters kept moving with every line it printed, yet
    # the stall was reported: only the object's own bytes count.
    assert "stall object=DISK" in read_run_log(sandbox)
    assert read_transfer_status(sandbox)[STATUS_KEY_STALL_COUNT] == "1"


@requires_linux_box_tools
def test_sampler_does_not_end_a_stall_when_the_counters_of_s5cmd_become_unreadable(tmp_path: Path) -> None:
    sandbox = make_transfer_script_sandbox(tmp_path, _INSTANCE, _TRANSITION_ID)
    script = _diagnostics_script(
        FAST_SAMPLER_SETTINGS,
        _HOLD_PIPELINE_UNTIL_LOGGED.format(held_command=_IDLE_S5CMD, awaited="sample .* s5cmd_written_bytes=unknown "),
    )
    process = run_transfer_script(sandbox, script)
    assert poll_until(lambda: "stall object=DISK" in read_run_log(sandbox), timeout=5.0)

    # The sampler loses sight of s5cmd, as when the in-place restart removes
    # the transfer directory under a stalled upload.
    (sandbox.transfer_dir / "s5cmd.pid").unlink()

    assert process.wait(timeout=9) == 0
    log = read_run_log(sandbox)
    assert " s5cmd_written_bytes=unknown " in log
    assert "stall_end" not in log
    assert read_transfer_status(sandbox)[STATUS_KEY_STALL_COUNT] == "1"


@requires_linux_box_tools
def test_sampler_skips_the_path_trace_when_no_tracing_tool_is_installed(tmp_path: Path) -> None:
    sandbox = make_transfer_script_sandbox(tmp_path, _INSTANCE, _TRANSITION_ID)
    # ``command -v`` must not find a tracing tool.
    body = f'PATH="{sandbox.stub_dir}:{_make_needed_tools_dir(tmp_path)}"\n' + _HOLD_PIPELINE_UNTIL_LOGGED.format(
        held_command=_IDLE_S5CMD, awaited="stall "
    )
    (sandbox.stub_dir / "mtr").unlink()

    assert _run_to_completion(sandbox, _diagnostics_script(FAST_SAMPLER_SETTINGS, body)) == 0

    log = read_run_log(sandbox)
    assert "stall object=DISK" in log
    assert "path_trace" not in log
    assert read_transfer_status(sandbox)[STATUS_KEY_STALL_COUNT] == "1"


@requires_linux_box_tools
def test_path_trace_still_running_when_its_pipeline_ends_is_stopped_with_the_sampler(tmp_path: Path) -> None:
    sandbox = make_transfer_script_sandbox(tmp_path, _INSTANCE, _TRANSITION_ID)
    # A tracing tool that reports one hop, says so in the script's log, and
    # then hangs far beyond the test; so does the bound on the trace, which
    # leaves the sampler's own stop as the only thing that can end it in time.
    write_stub_command(
        sandbox.stub_dir,
        "mtr",
        f'echo "1.|-- 198.51.100.1  0.0%"\necho "trace-tool-reported" >> "{sandbox.transfer_dir}/run.log"\nexec sleep 37.3',
    )
    settings = TransferDiagnosticsSettings(
        sample_interval_seconds=1, stall_threshold_seconds=1, path_trace_timeout_seconds=59
    )
    script = _diagnostics_script(
        settings, _HOLD_PIPELINE_UNTIL_LOGGED.format(held_command=_IDLE_S5CMD, awaited="trace-tool-reported")
    )
    process = run_transfer_script(sandbox, script)

    assert process.wait(timeout=9) == 0

    assert read_transfer_status(sandbox)["STAGE"] == _FINAL_STAGE
    # What the tool had printed is kept, and a trace cut short does not use
    # up the run's one trace.
    assert "path_trace 1.|-- 198.51.100.1  0.0%" in read_run_log(sandbox).splitlines()
    assert not (sandbox.transfer_dir / "path_trace.done").exists()
    wait_for_script_session_to_end(process)


@requires_linux_box_tools
def test_healthy_pipeline_reports_no_stall_and_ships_its_log_to_the_journal(tmp_path: Path) -> None:
    sandbox = make_transfer_script_sandbox(tmp_path, _INSTANCE, _TRANSITION_ID)
    body = (
        "start_sampler META\n"
        'printf payload-61c3 | exec_tracked "$TRACKED_ROLE_S5CMD" cat > "$TD/received"\n'
        "stop_sampler\n"
        'echo "a line a child of the pipeline printed"\n' + _RECORD_FINAL_STAGE
    )
    process = run_transfer_script(sandbox, _diagnostics_script(SLOW_SAMPLER_SETTINGS, body))

    assert process.wait(timeout=9) == 0

    assert (sandbox.transfer_dir / "received").read_text() == "payload-61c3"
    assert read_transfer_status(sandbox) == {
        "STAGE": _FINAL_STAGE,
        STATUS_KEY_STALL_COUNT: "0",
        STATUS_KEY_STALL_MAX_SECONDS: "0",
    }
    # Each shipped line names its transfer, under the one journald identifier.
    shipped_lines = wait_for_shipped_log(sandbox, "transfer_exit status=0").splitlines()
    assert shipped_lines[0] == f"ARGS -t {TRANSFER_LOG_IDENTIFIER} -p info"
    assert shipped_lines[1] == f"{_SHIPPED_LINE_TAG} transfer_start endpoint=s3.stand-in.example:443"
    assert f"{_SHIPPED_LINE_TAG} a line a child of the pipeline printed" in shipped_lines
    assert shipped_lines[-1].startswith(f"{_SHIPPED_LINE_TAG} transfer_exit status=0 stage={_FINAL_STAGE} ")
    # The sampler was stopped (its first tick was far off) and the follower
    # ended by itself: nothing of the script's session is left.
    wait_for_script_session_to_end(process)


@requires_linux_box_tools
def test_log_is_shipped_through_logger_on_a_box_without_systemd_cat(tmp_path: Path) -> None:
    sandbox = make_transfer_script_sandbox(tmp_path, _INSTANCE, _TRANSITION_ID)
    _hide_systemd_cat(sandbox, tmp_path)
    write_journal_sink_stub(sandbox, "logger")
    script = _diagnostics_script(SLOW_SAMPLER_SETTINGS, _RECORD_FINAL_STAGE)
    process = run_transfer_script(sandbox, script)

    assert process.wait(timeout=9) == 0

    shipped_lines = wait_for_shipped_log(sandbox, "transfer_exit status=0").splitlines()
    assert shipped_lines[0] == f"ARGS -t {TRANSFER_LOG_IDENTIFIER} -p user.info"
    assert shipped_lines[1] == f"{_SHIPPED_LINE_TAG} transfer_start endpoint=s3.stand-in.example:443"
    assert shipped_lines[-1].startswith(f"{_SHIPPED_LINE_TAG} transfer_exit status=0 stage={_FINAL_STAGE} ")
    wait_for_script_session_to_end(process)


@requires_linux_box_tools
def test_log_stays_in_its_file_alone_on_a_box_without_any_journal_tool(tmp_path: Path) -> None:
    sandbox = make_transfer_script_sandbox(tmp_path, _INSTANCE, _TRANSITION_ID)
    _hide_systemd_cat(sandbox, tmp_path)
    script = _diagnostics_script(SLOW_SAMPLER_SETTINGS, _RECORD_FINAL_STAGE)
    process = run_transfer_script(sandbox, script)

    assert process.wait(timeout=9) == 0

    # The missing sink did not trip the script's ERR trap.
    assert read_transfer_status(sandbox) == {"STAGE": _FINAL_STAGE}
    log_lines = read_run_log(sandbox).splitlines()
    assert log_lines[0] == "transfer_start endpoint=s3.stand-in.example:443"
    assert log_lines[-1].startswith(f"transfer_exit status=0 stage={_FINAL_STAGE} ")
    wait_for_script_session_to_end(process)
    assert not sandbox.journal_path.exists()


@requires_linux_box_tools
def test_failed_pipeline_still_fails_the_transfer_and_leaves_no_sampler_behind(tmp_path: Path) -> None:
    sandbox = make_transfer_script_sandbox(tmp_path, _INSTANCE, _TRANSITION_ID)
    body = (
        "start_sampler DISK\n"
        'printf payload-9e17 | exec_tracked "$TRACKED_ROLE_S5CMD" false\n'
        "stop_sampler\n" + _RECORD_FINAL_STAGE
    )
    process = run_transfer_script(sandbox, _diagnostics_script(SLOW_SAMPLER_SETTINGS, body))

    assert process.wait(timeout=9) == 1

    status = read_transfer_status(sandbox)
    assert status["STAGE"] == "failed"
    assert status["FINISHED"] == "1"
    assert status["ERROR"].startswith("command failed: ")
    assert "transfer_exit status=1 stage=failed " in wait_for_shipped_log(sandbox, "transfer_exit")
    wait_for_script_session_to_end(process)


@requires_linux_box_tools
def test_run_that_ends_before_sampling_reports_no_stall_an_earlier_run_left_behind(tmp_path: Path) -> None:
    sandbox = make_transfer_script_sandbox(tmp_path, _INSTANCE, _TRANSITION_ID)
    # What a run killed outright leaves in the transfer directory: its EXIT
    # trap never collected the sampler's report.
    (sandbox.transfer_dir / "stall").write_text("3 250\n")

    assert _run_to_completion(sandbox, _diagnostics_script(SLOW_SAMPLER_SETTINGS, "false\n")) == 1

    [exit_line] = [line for line in read_run_log(sandbox).splitlines() if line.startswith("transfer_exit ")]
    assert " stall_count=0 stall_max_s=0 " in exit_line
    assert not (sandbox.transfer_dir / "stall").exists()


@requires_linux_box_tools
def test_sampler_stopped_as_soon_as_it_starts_never_runs_the_scripts_own_traps(tmp_path: Path) -> None:
    sandbox = make_transfer_script_sandbox(tmp_path, _INSTANCE, _TRANSITION_ID)
    # Until a subshell has dropped the script's traps, a signal makes it run
    # them. This stand-in for the prelude's fail records every run of the ERR
    # trap, in whichever process it happens.
    body = (
        'fail() { echo "$BASHPID: $1" >> "$TD/error_trap_runs"; exit 1; }\n'
        "for _ in $(seq 1 80); do\n"
        "    start_sampler DISK\n"
        "    stop_sampler\n"
        "done\n" + _RECORD_FINAL_STAGE
    )
    process = run_transfer_script(sandbox, _diagnostics_script(SLOW_SAMPLER_SETTINGS, body))

    assert process.wait(timeout=9) == 0

    assert not (sandbox.transfer_dir / "error_trap_runs").exists()
    assert read_transfer_status(sandbox)["STAGE"] == _FINAL_STAGE
    # None of the samplers left its far-off sleep behind either.
    wait_for_script_session_to_end(process)


@requires_linux_box_tools
def test_script_terminated_mid_pipeline_stops_its_sampler_and_logs_its_exit(tmp_path: Path) -> None:
    sandbox = make_transfer_script_sandbox(tmp_path, _INSTANCE, _TRANSITION_ID)
    script = _diagnostics_script(SLOW_SAMPLER_SETTINGS, "status_kv STAGE held-under-test\n" + _HELD_PIPELINE)
    process = run_transfer_script(sandbox, script)
    tracked_pid = _wait_for_tracked_s5cmd_pid(sandbox)

    # The in-place restart's bare kill: a TERM for the script alone, which
    # still runs its EXIT trap.
    process.send_signal(signal.SIGTERM)

    assert process.wait(timeout=5) == -signal.SIGTERM
    assert "transfer_exit status=0 stage=held-under-test " in wait_for_shipped_log(sandbox, "transfer_exit")
    # The sampler's first tick was far off, so only the EXIT trap can have
    # stopped it; the pipeline is what such a kill leaves running.
    os.kill(tracked_pid, signal.SIGKILL)
    wait_for_script_session_to_end(process)


@requires_linux_box_tools
def test_sampler_and_log_follower_end_by_themselves_when_the_script_is_killed(tmp_path: Path) -> None:
    sandbox = make_transfer_script_sandbox(tmp_path, _INSTANCE, _TRANSITION_ID)
    process = run_transfer_script(sandbox, _diagnostics_script(FAST_SAMPLER_SETTINGS, _HELD_PIPELINE))
    assert poll_until(lambda: "sample object=DISK" in read_run_log(sandbox), timeout=5.0)
    tracked_pid = _wait_for_tracked_s5cmd_pid(sandbox)

    # The script alone dies, and of a SIGKILL, so its EXIT trap never runs;
    # then the pipeline it left running ends.
    process.send_signal(signal.SIGKILL)
    process.wait(timeout=5)
    os.kill(tracked_pid, signal.SIGKILL)

    wait_for_script_session_to_end(process)
