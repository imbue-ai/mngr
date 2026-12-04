"""Test helpers for pairing: stand-ins for the parts of a remote pairing a test cannot have."""

import sys
from pathlib import Path


def write_fake_ssh_that_serves_unison_locally(directory: Path) -> Path:
    """A stand-in ssh that does what OpenSSH does to its stdio, then runs the server end here.

    OpenSSH's client session puts each non-tty stdio descriptor it inherited into
    non-blocking mode, its stderr included, and then relays the remote command's
    stdio. This one sets that flag and execs the unison server it was asked to
    start, so the "remote" replica is a local directory and the only ssh
    behaviour in play is the one that matters. It writes its pid to ``server.pid``
    beside itself first; after the exec that is the server unison's pid, which is
    how a test cuts the connection the way a dead network does.
    """
    directory.mkdir(parents=True, exist_ok=True)
    fake_ssh = directory / "ssh"
    pid_path = directory / "server.pid"
    fake_ssh.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "os.set_blocking(2, False)\n"
        f"open({str(pid_path)!r}, 'w').write(str(os.getpid()))\n"
        "args = sys.argv[1:]\n"
        "server = args.index('-server') - 1\n"
        "os.execv(args[server], args[server:])\n"
    )
    fake_ssh.chmod(0o755)
    return fake_ssh


def read_fake_ssh_server_pid(fake_ssh: Path) -> int | None:
    """The pid of the unison server the fake ssh last started, or None before it has."""
    pid_path = fake_ssh.parent / "server.pid"
    if not pid_path.exists():
        return None
    text = pid_path.read_text().strip()
    return int(text) if text else None


def write_fake_unison_that_loses_its_connection_once(directory: Path) -> Path:
    """A stand-in unison whose first run loses its connection and whose later runs stay up.

    Every run says it connected, as unison does on stderr. The first then reports
    the lost connection and exits 3, the way unison does when the server end goes
    away; each later one settles and waits to be terminated. How many runs there
    have been is in ``runs`` beside it, for :func:`read_fake_unison_run_count`.
    """
    directory.mkdir(parents=True, exist_ok=True)
    fake_unison = directory / "unison"
    runs_path = directory / "runs"
    runs_path.write_text("0")
    fake_unison.write_text(
        f"#!{sys.executable}\n"
        "import signal, sys\n"
        f"runs_path = {str(runs_path)!r}\n"
        "runs = int(open(runs_path).read()) + 1\n"
        "open(runs_path, 'w').write(str(runs))\n"
        "sys.stderr.write('Connected [//fakehost//remote -> //here//local]\\n')\n"
        "sys.stderr.flush()\n"
        "if runs == 1:\n"
        "    sys.stderr.write('Fatal error: Lost connection with the server\\n')\n"
        "    sys.stderr.flush()\n"
        "    sys.exit(3)\n"
        "sys.stderr.write('Nothing to do: replicas have not changed since last sync.\\n')\n"
        "sys.stderr.flush()\n"
        "signal.pause()\n"
    )
    fake_unison.chmod(0o755)
    return fake_unison


def read_fake_unison_run_count(fake_unison: Path) -> int:
    """How many times the stand-in unison has been started."""
    return int((fake_unison.parent / "runs").read_text())
