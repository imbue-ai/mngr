"""Test helpers for pairing: stand-ins for the parts of a remote pairing a test cannot have."""

import sys
from pathlib import Path
from typing import Final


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

    Every run says it connected and started looking for changes, as unison does
    on stderr. The first then reports the lost connection and exits 3, the way
    unison does when the server end goes away; each later one settles and waits
    to be terminated. How many runs there have been is in ``runs`` beside it,
    for :func:`read_fake_unison_run_count`.
    """
    return _write_fake_unison(
        directory, failure_lines=("Fatal error: Lost connection with the server",), failing_run_count=1
    )


# The lock file the stand-in below names, beside itself; what unison 2.54 prints
# before exiting 3 when a lock file is beside its archive.
FAKE_STALE_LOCK_NAME: Final[str] = "lk0c81f6e07d0bffc1b23b56b34fc030f3"
FAKE_STALE_LOCK_HOST: Final[str] = "fakehost"
# A ``failing_run_count`` no test reaches: every run fails.
FAKE_UNISON_EVERY_RUN: Final[int] = 1_000_000


def write_fake_unison_that_finds_a_stale_lock(directory: Path, locked_run_count: int) -> Path:
    """A stand-in unison whose first ``locked_run_count`` runs refuse to run over an archive lock, as unison does, and exit 3.

    The lock file it names is :func:`fake_stale_lock_path`, which a test
    creates, or not, with the age it wants the supervisor to find. Later runs
    settle and wait, which is what real unison does once the lock is gone or it
    is told to ignore it. :data:`FAKE_UNISON_EVERY_RUN` makes every run refuse,
    which real unison never does when told to ignore locks; it is for checking
    that the supervisor gives up rather than starting it again forever. The
    arguments each run was given are in ``args-<run>`` beside it, for
    :func:`read_fake_unison_run_arguments`.
    """
    lock_path = directory / FAKE_STALE_LOCK_NAME
    return _write_fake_unison(
        directory,
        failure_lines=(
            "Error: Warning: the archives are locked.  ",
            "If no other instance of unison is running, the locks should be removed.",
            f"The file {lock_path} on host {FAKE_STALE_LOCK_HOST} should be deleted",
            "Please delete lock files as appropriate and try again.",
        ),
        failing_run_count=locked_run_count,
    )


def write_fake_unison_that_says_its_archives_are_locked_naming_no_file(directory: Path) -> Path:
    """A stand-in unison that refuses to run over a lock on every run without saying which file, which real unison always does."""
    return _write_fake_unison(
        directory,
        failure_lines=(
            "Error: Warning: the archives are locked.  ",
            "Please delete lock files as appropriate and try again.",
        ),
        failing_run_count=FAKE_UNISON_EVERY_RUN,
    )


def fake_stale_lock_path(fake_unison: Path) -> Path:
    """Where the stand-in unison from :func:`write_fake_unison_that_finds_a_stale_lock` says its lock file is."""
    return fake_unison.parent / FAKE_STALE_LOCK_NAME


def _write_fake_unison(directory: Path, failure_lines: tuple[str, ...], failing_run_count: int) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    fake_unison = directory / "unison"
    runs_path = directory / "runs"
    runs_path.write_text("0")
    failure_output = "".join(f"{line}\n" for line in failure_lines)
    fake_unison.write_text(
        f"#!{sys.executable}\n"
        "import os, signal, sys\n"
        f"runs_path = {str(runs_path)!r}\n"
        "runs = int(open(runs_path).read()) + 1\n"
        # Written whole and renamed into place: a test polls this file while the run starts.
        "open(runs_path + '.new', 'w').write(str(runs))\n"
        "os.replace(runs_path + '.new', runs_path)\n"
        f"open({str(directory)!r} + '/args-' + str(runs), 'w').write('\\0'.join(sys.argv[1:]))\n"
        "sys.stderr.write('Connected [//fakehost//remote -> //here//local]\\n')\n"
        "sys.stderr.write('Looking for changes\\n')\n"
        "sys.stderr.flush()\n"
        f"if runs <= {failing_run_count!r}:\n"
        f"    sys.stderr.write({failure_output!r})\n"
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


def read_fake_unison_run_arguments(fake_unison: Path, run: int) -> list[str]:
    """The arguments the stand-in unison was started with on its ``run``-th run, counted from 1."""
    return (fake_unison.parent / f"args-{run}").read_text().split("\0")
