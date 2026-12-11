import os
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Final

import pytest
from pydantic import Field

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.mngr.utils.polling import poll_until
from imbue.mngr_imbue_cloud.slices.gen2_scripts.layout import GEN2_INSTANCES_DIR
from imbue.mngr_imbue_cloud.slices.gen2_scripts.transfer import TRANSFER_DIR_ROOT
from imbue.mngr_imbue_cloud.slices.gen2_scripts.transfer import parse_status_text
from imbue.mngr_imbue_cloud.slices.gen2_scripts.transfer_diagnostics import TransferDiagnosticsSettings

# A transfer script's sampler reads /proc and its log follower needs GNU
# tail's --pid, so the scripts only run for real on Linux.
requires_linux_box_tools = pytest.mark.skipif(sys.platform != "linux", reason="transfer scripts read /proc")

# The address the stand-in resolver hands out for the storage endpoint, and
# the source address the stand-in ``ip route get`` reports for it.
STUB_ENDPOINT_ADDRESS: Final[str] = "203.0.113.7"
STUB_SOURCE_ADDRESS: Final[str] = "198.51.100.23"

# What ``ss -tinH`` prints for two connections to the stand-in endpoint (one
# healthy, one backing off with unacknowledged and unsent data) and one
# connection to an unrelated address on the same port.
STUB_SS_OUTPUT: Final[str] = (
    f"ESTAB 0      0      {STUB_SOURCE_ADDRESS}:44518 {STUB_ENDPOINT_ADDRESS}:443\n"
    "\t cubic wscale:7,7 rto:204 rtt:1.5/0.75 ato:40 mss:1448 pmtu:1500 rcvmss:536 advmss:1448 cwnd:10 "
    "ssthresh:7 bytes_sent:52429508 bytes_retrans:5242 bytes_acked:52424267 bytes_received:3000 segs_out:36212 "
    "segs_in:1803 data_segs_out:36210 send 77.2Mbps lastsnd:4 lastrcv:5 lastack:4 pacing_rate 92.6Mbps "
    "delivery_rate 30.5Mbps delivered:36207 busy:500ms retrans:0/34 rcv_space:14480 rcv_ssthresh:64088 "
    "minrtt:0.9 snd_wnd:65535\n"
    f"ESTAB 0      2389120 {STUB_SOURCE_ADDRESS}:44520 {STUB_ENDPOINT_ADDRESS}:443\n"
    "\t cubic wscale:7,7 rto:13056 backoff:6 rtt:1.6/0.8 mss:1448 pmtu:1500 cwnd:1 ssthresh:2 "
    "bytes_sent:10485760 bytes_retrans:86880 bytes_acked:10398880 segs_out:7300 lastsnd:9120 lastrcv:41830 "
    "lastack:41830 pacing_rate 1.2Mbps delivery_rate 9.1Mbps app_limited busy:41830ms unacked:60 "
    "retrans:1/66 lost:59 notsent:2302240 minrtt:0.9\n"
    f"ESTAB 0      0      {STUB_SOURCE_ADDRESS}:51000 192.0.2.99:443\n"
    "\t cubic wscale:7,7 rto:201 rtt:0.4/0.2 cwnd:10 bytes_sent:77 bytes_acked:78 lastsnd:11 lastrcv:11 lastack:11\n"
)

# A sampler that ticks every second and calls one flat second a stall, so a
# test sees both within its time budget.
FAST_SAMPLER_SETTINGS: Final[TransferDiagnosticsSettings] = TransferDiagnosticsSettings(
    sample_interval_seconds=1, stall_threshold_seconds=1, path_trace_timeout_seconds=7
)
# A sampler whose first tick is far beyond any test: only an explicit stop ends it.
SLOW_SAMPLER_SETTINGS: Final[TransferDiagnosticsSettings] = TransferDiagnosticsSettings(
    sample_interval_seconds=47, stall_threshold_seconds=97, path_trace_timeout_seconds=7
)

_STUB_PATH_TRACE_OUTPUT: Final[str] = (
    "HOST: stand-in-box  Loss%   Snt   Last   Avg  Best  Wrst StDev\n"
    f"  1.|-- 198.51.100.1  0.0%     5    0.3   0.3   0.2   0.4   0.1\n  2.|-- {STUB_ENDPOINT_ADDRESS}  40.0%     5    0.9   0.9   0.8   1.1   0.1\n"
)


def assert_valid_bash(script: str) -> None:
    """Fail when ``bash -n`` rejects the rendered script (a syntax error in a box-side script)."""
    result = subprocess.run(["bash", "-n"], input=script, capture_output=True, text=True)
    assert result.returncode == 0, f"bash -n rejected the rendered script: {result.stderr}"


class TransferScriptSandbox(FrozenModel):
    """A throwaway stand-in for a box, laid out the way a transfer script expects it."""

    instance_name: str = Field(description="The slice instance the script transfers")
    home: Path = Field(description="The service user's home")
    stub_dir: Path = Field(description="Directory of stand-in commands, first on the script's PATH")
    instances_dir: Path = Field(description="Stand-in for the box's slice instances directory")
    store_dir: Path = Field(description="Where the stand-in s5cmd keeps the objects it is piped")
    journal_path: Path = Field(description="Everything the stand-in systemd-cat received, as journald would")

    @property
    def transfer_dir(self) -> Path:
        return self.home / TRANSFER_DIR_ROOT / self.instance_name

    @property
    def slice_dir(self) -> Path:
        return self.instances_dir / self.instance_name


def write_stub_command(stub_dir: Path, name: str, body: str) -> None:
    """Install (or replace) a bash stand-in for a box tool."""
    path = stub_dir / name
    path.write_text(f"#!/bin/bash\n{body}\n")
    path.chmod(0o755)


def write_journal_sink_stub(sandbox: TransferScriptSandbox, name: str) -> None:
    """Install a stand-in journal sink under ``name``: it records its arguments, then every line it is fed."""
    write_stub_command(
        sandbox.stub_dir,
        name,
        f"printf 'ARGS %s\\n' \"$*\" >> {sandbox.journal_path}\nexec cat >> {sandbox.journal_path}",
    )


def make_transfer_script_sandbox(tmp_path: Path, instance_name: str, transition_id: str) -> TransferScriptSandbox:
    """A sandbox whose stand-in tools pass data through unchanged and never touch the network.

    ``zstd`` and ``age`` copy their input, ``s5cmd pipe`` / ``cat`` keep the
    objects in a local directory, and the tools the diagnostics probe for
    (``systemd-cat``, ``ss``, ``getent``, ``ip``, ``mtr``) print fixed output.
    """
    sandbox = TransferScriptSandbox(
        instance_name=instance_name,
        home=tmp_path / "home",
        stub_dir=tmp_path / "stubs",
        instances_dir=tmp_path / "instances",
        store_dir=tmp_path / "store",
        journal_path=tmp_path / "journal.txt",
    )
    for directory in (sandbox.transfer_dir, sandbox.stub_dir, sandbox.slice_dir, sandbox.store_dir):
        directory.mkdir(parents=True)
    (sandbox.transfer_dir / "token").write_text(transition_id)
    (sandbox.transfer_dir / "env").write_text(
        "export WS_S3_ENDPOINT=https://s3.stand-in.example\n"
        "export WS_BUCKET=stand-in-bucket\n"
        "export WS_KEY_PREFIX=host-stand-in/gen-1\n"
        f"export WS_INSTANCE={instance_name}\n"
        "export WS_AGE_RECIPIENT=age1standin\n"
        "export WS_AGE_IDENTITY=AGE-SECRET-KEY-1STANDIN\n"
        # The prelude puts /usr/local/bin ahead of the PATH it inherits and
        # sources this file next: a real tool installed there must not win
        # over its stand-in.
        f'PATH="{sandbox.stub_dir}:$PATH"\n'
    )
    (tmp_path / "ss_output.txt").write_text(STUB_SS_OUTPUT)
    write_journal_sink_stub(sandbox, "systemd-cat")
    stub_body_by_name = {
        "ss": f"exec cat {tmp_path / 'ss_output.txt'}",
        "getent": f'printf \'%s STREAM stand-in\\n%s DGRAM\\n\' "{STUB_ENDPOINT_ADDRESS}" "{STUB_ENDPOINT_ADDRESS}"',
        "ip": f'echo "{STUB_ENDPOINT_ADDRESS} via 198.51.100.1 dev eth0 src {STUB_SOURCE_ADDRESS} uid 1000"',
        "mtr": f"printf '%s' {shlex.quote(_STUB_PATH_TRACE_OUTPUT)}",
        "age": "exec cat",
        "zstd": 'if [[ " $* " == *" -d "* ]]; then exec cat > "${@: -1}"; fi\nexec cat "${@: -1}"',
        "qemu-img": 'echo \'{"virtual-size": 1048576, "format": "qcow2"}\'',
        "s5cmd": (
            f"printf '%s\\n' \"$*\" >> {sandbox.store_dir}/s5cmd.args\n"
            'object="${@: -1}"\n'
            f'if [[ " $* " == *" pipe "* ]]; then exec cat > "{sandbox.store_dir}/${{object##*/}}"; fi\n'
            f'exec cat "{sandbox.store_dir}/${{object##*/}}"'
        ),
    }
    for name, body in stub_body_by_name.items():
        write_stub_command(sandbox.stub_dir, name, body)
    return sandbox


def run_transfer_script(sandbox: TransferScriptSandbox, script: str) -> subprocess.Popen[str]:
    """Start a rendered transfer script in the sandbox, in its own session as the detached launch runs it."""
    script_path = sandbox.transfer_dir / "script.sh"
    script_path.write_text(script.replace(GEN2_INSTANCES_DIR, str(sandbox.instances_dir)))
    return subprocess.Popen(
        ["bash", str(script_path)],
        env={"HOME": str(sandbox.home), "PATH": os.environ.get("PATH", "")},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        text=True,
        start_new_session=True,
    )


def read_transfer_status(sandbox: TransferScriptSandbox) -> dict[str, str]:
    return parse_status_text((sandbox.transfer_dir / "status").read_text())


def read_run_log(sandbox: TransferScriptSandbox) -> str:
    """The script's own log so far (empty before the script has opened it)."""
    return _read_text_or_empty(sandbox.transfer_dir / "run.log")


def wait_for_shipped_log(sandbox: TransferScriptSandbox, text: str) -> str:
    """Everything shipped to the stand-in journal, once it holds ``text`` (the follower trails the script)."""
    is_shipped = poll_until(lambda: text in _read_text_or_empty(sandbox.journal_path), timeout=5.0)
    shipped = _read_text_or_empty(sandbox.journal_path)
    assert is_shipped, f"the journal never received {text!r}: {shipped!r}"
    return shipped


def _read_text_or_empty(path: Path) -> str:
    return path.read_text() if path.exists() else ""


def wait_for_script_session_to_end(process: subprocess.Popen[str]) -> None:
    """Fail unless every process the script started ends soon after the script itself.

    ``run_transfer_script`` starts the script as a session leader, so its
    session holds all of them: the sampler and its sleep, the log follower,
    and what the sampler runs under ``timeout`` (a path trace), which leaves
    the script's process group but not its session.
    """
    is_ended = poll_until(lambda: not _live_session_processes(process.pid), timeout=5.0)
    assert is_ended, f"still running in the script's session: {_live_session_processes(process.pid)}"


def _live_session_processes(session_id: int) -> list[str]:
    """The live processes of a session, each as ``<pid> (<command name>)``.

    A zombie does not count: the helpers outlive the script by a moment, and
    whether anything reaps them afterwards is up to the machine's init.
    """
    processes: list[str] = []
    for stat_path in Path("/proc").glob("[0-9]*/stat"):
        try:
            stat_text = stat_path.read_text()
        except OSError:
            continue
        # The command name may itself hold spaces and parentheses; the fields
        # after its closing parenthesis are state, parent pid, process group
        # and session.
        pid_and_name, _closing_parenthesis, fields_text = stat_text.rpartition(")")
        state, _parent_pid, _group_id, process_session_id = fields_text.split()[:4]
        if int(process_session_id) == session_id and state != "Z":
            processes.append(f"{pid_and_name})")
    return processes
