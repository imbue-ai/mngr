import os
import subprocess
import time
from pathlib import Path
from typing import cast

import pytest

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.mngr.api.testing import FakeHost
from imbue.mngr.hosts.host import Host
from imbue.mngr.interfaces.host import OnlineHostInterface
from imbue.mngr.primitives import ConflictMode
from imbue.mngr.primitives import SyncDirection
from imbue.mngr.utils.testing import init_git_repo
from imbue.mngr.utils.testing import run_git_command
from imbue.mngr_pair.api import GitSyncAction
from imbue.mngr_pair.api import HostLockFileAgeReader
from imbue.mngr_pair.api import StaleLockFile
from imbue.mngr_pair.api import UnisonSyncer
from imbue.mngr_pair.api import determine_git_sync_actions
from imbue.mngr_pair.api import parse_stale_lock_file
from imbue.mngr_pair.api import parse_transfer_progress
from imbue.mngr_pair.remote import SshEndpoint
from imbue.mngr_pair.remote import SshWrapper
from imbue.mngr_pair.remote import UnisonRoot

# Test: UnisonSyncer


def test_unison_syncer_builds_basic_command(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    """Test that UnisonSyncer builds a valid unison command."""
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    target.mkdir()

    syncer = UnisonSyncer(
        source_root=UnisonRoot(path=source),
        target_root=UnisonRoot(path=target),
        sync_direction=SyncDirection.BOTH,
        conflict_mode=ConflictMode.NEWER,
        cg=cg,
    )

    cmd = syncer._build_unison_command(is_ignoring_locks=False)

    assert "unison" in cmd
    assert str(source) in cmd
    assert str(target) in cmd
    assert "-repeat" in cmd
    assert "watch" in cmd
    assert "-auto" in cmd
    assert "-batch" in cmd


def test_unison_syncer_builds_command_with_forward_direction(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    """Test that UnisonSyncer adds force flag for forward direction."""
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    target.mkdir()

    syncer = UnisonSyncer(
        source_root=UnisonRoot(path=source),
        target_root=UnisonRoot(path=target),
        sync_direction=SyncDirection.FORWARD,
        conflict_mode=ConflictMode.NEWER,
        cg=cg,
    )

    cmd = syncer._build_unison_command(is_ignoring_locks=False)

    assert "-force" in cmd
    force_idx = cmd.index("-force")
    assert cmd[force_idx + 1] == str(source)


def test_unison_syncer_builds_command_with_reverse_direction(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    """Test that UnisonSyncer adds force flag for reverse direction."""
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    target.mkdir()

    syncer = UnisonSyncer(
        source_root=UnisonRoot(path=source),
        target_root=UnisonRoot(path=target),
        sync_direction=SyncDirection.REVERSE,
        conflict_mode=ConflictMode.NEWER,
        cg=cg,
    )

    cmd = syncer._build_unison_command(is_ignoring_locks=False)

    assert "-force" in cmd
    force_idx = cmd.index("-force")
    assert cmd[force_idx + 1] == str(target)


def test_unison_syncer_builds_command_with_exclude_patterns(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    """Test that UnisonSyncer adds exclude patterns to command."""
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    target.mkdir()

    syncer = UnisonSyncer(
        source_root=UnisonRoot(path=source),
        target_root=UnisonRoot(path=target),
        sync_direction=SyncDirection.BOTH,
        conflict_mode=ConflictMode.NEWER,
        exclude_patterns=("*.pyc", "__pycache__"),
        cg=cg,
    )

    cmd = syncer._build_unison_command(is_ignoring_locks=False)

    # Check that exclude patterns are added
    cmd_str = " ".join(cmd)
    assert "*.pyc" in cmd_str
    assert "__pycache__" in cmd_str


def test_unison_syncer_excludes_nothing_it_was_not_asked_to(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    """``.git`` is the caller's decision, not the syncer's.

    It used to be excluded here unconditionally, which was right only for the
    git-reconciling mode -- ``pair_files`` adds it for that mode now. A caller
    that opted out of the git pass was still having ``.git`` dropped from a
    folder nothing else was reconciling.
    """
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    target.mkdir()

    syncer = UnisonSyncer(
        source_root=UnisonRoot(path=source),
        target_root=UnisonRoot(path=target),
        sync_direction=SyncDirection.BOTH,
        conflict_mode=ConflictMode.NEWER,
        cg=cg,
    )

    cmd = syncer._build_unison_command(is_ignoring_locks=False)

    assert ".git" not in " ".join(cmd)


def test_unison_syncer_is_not_running_initially(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    """Test that UnisonSyncer is_running is False before start."""
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    target.mkdir()

    syncer = UnisonSyncer(
        source_root=UnisonRoot(path=source),
        target_root=UnisonRoot(path=target),
        sync_direction=SyncDirection.BOTH,
        conflict_mode=ConflictMode.NEWER,
        cg=cg,
    )

    assert syncer.is_running is False


# Test: determine_git_sync_actions


def test_determine_git_sync_returns_none_for_non_git_directories(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    """Test that determine_git_sync_actions returns None for non-git directories."""
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    target.mkdir()

    result = determine_git_sync_actions(source, target, cast(OnlineHostInterface, FakeHost()), cg)

    assert result is None


def test_determine_git_sync_returns_none_when_only_source_is_git(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    """Test that returns None when only source is a git repo."""
    source = tmp_path / "source"
    target = tmp_path / "target"
    init_git_repo(source)
    target.mkdir()

    result = determine_git_sync_actions(source, target, cast(OnlineHostInterface, FakeHost()), cg)

    assert result is None


def test_determine_git_sync_returns_none_when_only_target_is_git(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    """Test that returns None when only target is a git repo."""
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    init_git_repo(target)

    result = determine_git_sync_actions(source, target, cast(OnlineHostInterface, FakeHost()), cg)

    assert result is None


def test_determine_git_sync_returns_no_action_when_both_in_sync(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    """Test that returns no action needed when repos have same commit."""
    source = tmp_path / "source"
    target = tmp_path / "target"

    # Create source repo
    init_git_repo(source)

    # Clone source to target (same commit)
    subprocess.run(
        ["git", "clone", str(source), str(target)],
        capture_output=True,
        check=True,
    )

    result = determine_git_sync_actions(source, target, cast(OnlineHostInterface, FakeHost()), cg)

    assert result is not None
    assert result.agent_is_ahead is False
    assert result.local_is_ahead is False


def test_determine_git_sync_detects_source_ahead(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    """Test that detects when source has commits not in target."""
    source = tmp_path / "source"
    target = tmp_path / "target"

    # Create source repo
    init_git_repo(source)

    # Clone source to target
    subprocess.run(
        ["git", "clone", str(source), str(target)],
        capture_output=True,
        check=True,
    )

    # Add a commit to source
    (source / "new_file.txt").write_text("new content")
    run_git_command(source, "add", "new_file.txt")
    run_git_command(source, "commit", "-m", "Add new file")

    result = determine_git_sync_actions(source, target, cast(OnlineHostInterface, FakeHost()), cg)

    assert result is not None
    assert result.agent_is_ahead is True
    assert result.local_is_ahead is False


def test_determine_git_sync_detects_source_ahead_from_an_agent_subdirectory(
    tmp_path: Path, cg: ConcurrencyGroup
) -> None:
    """``mngr pair my-agent:/subdir`` pairs a subdirectory, which is not a repository.

    The reconciliation fetch has to name the agent's worktree root: ``git fetch``
    against a subdirectory fails outright, which would silently downgrade the whole
    comparison to "neither side is ahead".
    """
    source = tmp_path / "source"
    target = tmp_path / "target"

    init_git_repo(source)
    subprocess.run(
        ["git", "clone", str(source), str(target)],
        capture_output=True,
        check=True,
    )

    subdir = source / "subdir"
    subdir.mkdir()
    (subdir / "new_file.txt").write_text("new content")
    run_git_command(source, "add", "subdir/new_file.txt")
    run_git_command(source, "commit", "-m", "Add new file")

    result = determine_git_sync_actions(subdir, target, cast(OnlineHostInterface, FakeHost()), cg)

    assert result is not None
    assert result.agent_is_ahead is True
    assert result.local_is_ahead is False


def test_determine_git_sync_detects_target_ahead(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    """Test that detects when target has commits not in source."""
    source = tmp_path / "source"
    target = tmp_path / "target"

    # Create source repo
    init_git_repo(source)

    # Clone source to target
    subprocess.run(
        ["git", "clone", str(source), str(target)],
        capture_output=True,
        check=True,
    )
    run_git_command(target, "config", "user.email", "test@example.com")
    run_git_command(target, "config", "user.name", "Test User")

    # Add a commit to target
    (target / "new_file.txt").write_text("new content")
    run_git_command(target, "add", "new_file.txt")
    run_git_command(target, "commit", "-m", "Add new file")

    result = determine_git_sync_actions(source, target, cast(OnlineHostInterface, FakeHost()), cg)

    assert result is not None
    assert result.agent_is_ahead is False
    assert result.local_is_ahead is True


def test_determine_git_sync_detects_both_diverged(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    """Test that detects when both repos have diverged."""
    source = tmp_path / "source"
    target = tmp_path / "target"

    # Create source repo
    init_git_repo(source)

    # Clone source to target
    subprocess.run(
        ["git", "clone", str(source), str(target)],
        capture_output=True,
        check=True,
    )
    run_git_command(target, "config", "user.email", "test@example.com")
    run_git_command(target, "config", "user.name", "Test User")

    # Add a commit to source
    (source / "source_file.txt").write_text("source content")
    run_git_command(source, "add", "source_file.txt")
    run_git_command(source, "commit", "-m", "Add source file")

    # Add a different commit to target
    (target / "target_file.txt").write_text("target content")
    run_git_command(target, "add", "target_file.txt")
    run_git_command(target, "commit", "-m", "Add target file")

    result = determine_git_sync_actions(source, target, cast(OnlineHostInterface, FakeHost()), cg)

    assert result is not None
    assert result.agent_is_ahead is True
    assert result.local_is_ahead is True


# Test: GitSyncAction


def _make_syncer(
    tmp_path: Path,
    cg: ConcurrencyGroup,
    conflict_mode: ConflictMode = ConflictMode.NEWER,
    include_patterns: tuple[str, ...] = (),
) -> UnisonSyncer:
    """Create a UnisonSyncer with source/target dirs for testing."""
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir(exist_ok=True)
    target.mkdir(exist_ok=True)
    return UnisonSyncer(
        source_root=UnisonRoot(path=source),
        target_root=UnisonRoot(path=target),
        sync_direction=SyncDirection.BOTH,
        conflict_mode=conflict_mode,
        include_patterns=include_patterns,
        cg=cg,
    )


def test_unison_syncer_builds_command_with_source_conflict_mode(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    """Test that UnisonSyncer adds -prefer <source root> for SOURCE conflict mode."""
    syncer = _make_syncer(tmp_path, cg, conflict_mode=ConflictMode.SOURCE)
    cmd = syncer._build_unison_command(is_ignoring_locks=False)
    assert "-prefer" in cmd
    assert cmd[cmd.index("-prefer") + 1] == str(syncer.source_root.path)


def test_unison_syncer_builds_command_with_target_conflict_mode(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    """Test that UnisonSyncer adds -prefer <target root> for TARGET conflict mode."""
    syncer = _make_syncer(tmp_path, cg, conflict_mode=ConflictMode.TARGET)
    cmd = syncer._build_unison_command(is_ignoring_locks=False)
    assert "-prefer" in cmd
    assert cmd[cmd.index("-prefer") + 1] == str(syncer.target_root.path)


def test_unison_syncer_builds_command_with_include_patterns(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    """Test that UnisonSyncer adds include patterns as -path arguments."""
    syncer = _make_syncer(tmp_path, cg, include_patterns=("src", "lib"))
    cmd = syncer._build_unison_command(is_ignoring_locks=False)
    path_indices = [i for i, arg in enumerate(cmd) if arg == "-path"]
    assert len(path_indices) == 2
    assert cmd[path_indices[0] + 1] == "src"
    assert cmd[path_indices[1] + 1] == "lib"


def test_unison_syncer_wait_returns_zero_when_not_started(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    """Test that wait() returns 0 when no process has been started."""
    syncer = _make_syncer(tmp_path, cg)
    assert syncer.wait() == 0


def test_unison_syncer_stop_is_noop_when_not_started(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    """Test that stop() is a no-op when no process has been started."""
    syncer = _make_syncer(tmp_path, cg)
    syncer.stop()


def test_git_sync_action_default_values() -> None:
    """Test that GitSyncAction has correct default values."""
    action = GitSyncAction(
        agent_branch="main",
        local_branch="main",
    )

    assert action.agent_is_ahead is False
    assert action.local_is_ahead is False
    assert action.agent_branch == "main"
    assert action.local_branch == "main"


# Test: UnisonSyncer against a remote replica


def _remote_syncer(
    tmp_path: Path, cg: ConcurrencyGroup, conflict_mode: ConflictMode = ConflictMode.NEWER
) -> UnisonSyncer:
    """A syncer whose source replica lives on a remote host."""
    local = tmp_path / "local"
    local.mkdir(exist_ok=True)
    endpoint = SshEndpoint(user="root", hostname="10.0.0.4", port=2222, key_path=tmp_path / "id")
    return UnisonSyncer(
        source_root=UnisonRoot(path=Path("/work/repo"), ssh=endpoint),
        target_root=UnisonRoot(path=local),
        ssh_wrapper=SshWrapper(script_path=tmp_path / "ssh-wrapper.sh", stderr_log_path=tmp_path / "ssh-stderr.log"),
        remote_unison_path=Path("/root/.mngr/bin/unison"),
        sync_direction=SyncDirection.BOTH,
        conflict_mode=conflict_mode,
        cg=cg,
    )


def test_remote_syncer_uses_an_ssh_root_and_names_the_transport(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    """A remote replica needs the ssh:// root plus both transport flags."""
    syncer = _remote_syncer(tmp_path, cg)

    cmd = syncer._build_unison_command(is_ignoring_locks=False)

    assert "ssh://root@10.0.0.4//work/repo" in cmd
    # -sshcmd carries the key and port, which the root syntax cannot express.
    assert cmd[cmd.index("-sshcmd") + 1] == str(tmp_path / "ssh-wrapper.sh")
    # -servercmd pins which unison answers, so a too-old one on PATH is never used.
    assert cmd[cmd.index("-servercmd") + 1] == "/root/.mngr/bin/unison"


def test_local_syncer_passes_no_transport_flags(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    """Both replicas local means a single unison process and no SSH at all."""
    syncer = _make_syncer(tmp_path, cg)

    cmd = syncer._build_unison_command(is_ignoring_locks=False)

    assert "-sshcmd" not in cmd
    assert "-servercmd" not in cmd


def test_remote_syncer_reports_what_ssh_wrote(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    """The wrapper keeps ssh's stderr in a file, and the syncer is where a caller reads it from."""
    syncer = _remote_syncer(tmp_path, cg)
    (tmp_path / "ssh-stderr.log").write_text("Connection closed by 10.0.0.4 port 2222\n")

    assert syncer.read_ssh_stderr() == "Connection closed by 10.0.0.4 port 2222\n"


def test_local_syncer_has_nothing_from_ssh_to_report(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    syncer = _make_syncer(tmp_path, cg)

    assert syncer.read_ssh_stderr() == ""


def test_remote_syncer_prefer_names_the_full_ssh_root(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    """unison resolves -prefer against the roots it was given, so a bare path would not match."""
    syncer = _remote_syncer(tmp_path, cg, conflict_mode=ConflictMode.SOURCE)

    cmd = syncer._build_unison_command(is_ignoring_locks=False)

    assert cmd[cmd.index("-prefer") + 1] == "ssh://root@10.0.0.4//work/repo"


def test_remote_syncer_force_names_the_full_ssh_root(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    """Same for -force, which drives --sync-direction."""
    local = tmp_path / "local"
    local.mkdir(exist_ok=True)
    endpoint = SshEndpoint(user="root", hostname="10.0.0.4", port=2222, key_path=tmp_path / "id")
    syncer = UnisonSyncer(
        source_root=UnisonRoot(path=Path("/work/repo"), ssh=endpoint),
        target_root=UnisonRoot(path=local),
        sync_direction=SyncDirection.FORWARD,
        conflict_mode=ConflictMode.NEWER,
        cg=cg,
    )

    cmd = syncer._build_unison_command(is_ignoring_locks=False)

    assert cmd[cmd.index("-force") + 1] == "ssh://root@10.0.0.4//work/repo"


def test_progress_is_read_from_unisons_own_narration() -> None:
    """Taken from a real 2.54 run, so the shape is unison's rather than one we invented."""
    progress = parse_transfer_progress(" 70%  1/3  (12.0 MiB of 17.0 MiB)  --:-- ETA")
    assert progress is not None
    assert progress.bytes_done == 12 * 1024**2
    assert progress.bytes_total == 17 * 1024**2


def test_progress_in_bytes_is_read_without_a_unit_prefix() -> None:
    progress = parse_transfer_progress("100%  1/1  (5 B of 5 B)  00:00:00 ETA")
    assert progress is not None
    assert (progress.bytes_done, progress.bytes_total) == (5, 5)


@pytest.mark.parametrize(
    "line",
    [
        "Looking for changes",
        "Synchronization complete at 13:09:34  (3 items transferred, 0 skipped, 0 failed)",
        "17.0 MiB to be synced from sz1 to sz2",
        "",
    ],
)
def test_lines_that_carry_no_progress_are_ignored(line: str) -> None:
    """Nearly every line, so this must be cheap and quiet rather than a parse failure."""
    assert parse_transfer_progress(line) is None


def _recording_syncer(tmp_path: Path, cg: ConcurrencyGroup, reports: list[bool]) -> UnisonSyncer:
    return UnisonSyncer(
        source_root=UnisonRoot(path=tmp_path / "source"),
        target_root=UnisonRoot(path=tmp_path / "target"),
        sync_direction=SyncDirection.BOTH,
        conflict_mode=ConflictMode.NEWER,
        on_transfer_change=lambda is_transferring, _progress: reports.append(is_transferring),
        cg=cg,
    )


def test_a_first_pass_with_nothing_to_move_still_reports_that_it_settled(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    """Without it a caller never learns that two already-level replicas were compared."""
    reports: list[bool] = []
    syncer = _recording_syncer(tmp_path, cg, reports)

    syncer._on_output("Looking for changes", True)
    syncer._on_output("Nothing to do: replicas have not changed since last sync.", True)

    assert reports == [False]


def test_later_passes_with_nothing_to_move_report_nothing(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    """Only the first quiet pass is news; after it a consumer wants the edges alone."""
    reports: list[bool] = []
    syncer = _recording_syncer(tmp_path, cg, reports)

    syncer._on_output("Nothing to do: replicas have not changed since last sync.", True)
    syncer._on_output("Nothing to do: replicas have not changed since last sync.", True)
    syncer._on_output("Propagating updates", True)
    syncer._on_output("Synchronization complete at 13:09:34  (1 item transferred, 0 skipped, 0 failed)", True)
    syncer._on_output("Nothing to do: replicas have not changed since last sync.", True)

    assert reports == [False, True, False]


def test_a_first_pass_that_moves_bytes_settles_once(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    reports: list[bool] = []
    syncer = _recording_syncer(tmp_path, cg, reports)

    syncer._on_output("Propagating updates", True)
    syncer._on_output("Synchronization complete at 13:09:34  (3 items transferred, 0 skipped, 0 failed)", True)

    assert reports == [True, False]


# Test: what a syncer learns about its connection, for the caller deciding whether to start it again


def test_a_connection_that_never_came_up_is_lost_but_was_never_connected(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    """unison says the same thing about a refused key as about a dropped line; the difference is what came before."""
    syncer = _remote_syncer(tmp_path, cg)

    syncer._on_output("Unison 2.54.0 (ocaml 5.4.1): Contacting server...", False)
    syncer._on_output("Error: Lost connection with the server", False)

    assert syncer.is_connection_lost
    assert not syncer.has_ever_connected
    assert not syncer.is_connected_in_this_run


def test_a_connection_that_answered_and_then_went_away_is_lost_and_had_connected(
    tmp_path: Path, cg: ConcurrencyGroup
) -> None:
    syncer = _remote_syncer(tmp_path, cg)

    syncer._on_output("Connected [//host//work/repo -> //here//local]", False)
    syncer._on_output("Looking for changes", False)
    syncer._on_output("Error: Lost connection with the server", False)

    assert syncer.is_connection_lost
    assert syncer.has_ever_connected
    assert syncer.is_connected_in_this_run


def test_a_syncer_that_ended_without_losing_its_connection_says_so(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    syncer = _remote_syncer(tmp_path, cg)

    syncer._on_output("Connected [//host//work/repo -> //here//local]", False)
    syncer._on_output("Fatal error: Server: No file monitoring helper program found", False)

    assert not syncer.is_connection_lost
    assert syncer.has_ever_connected


# Test: what a syncer learns about a lock file in unison's way


def test_a_run_that_stopped_at_a_lock_says_so_and_names_the_files(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    syncer = _remote_syncer(tmp_path, cg)

    syncer._on_output("Connected [//host//work/repo -> //here//local]", False)
    syncer._on_output("Looking for changes", False)
    syncer._on_output("Error: Warning: the archives are locked.  ", False)
    syncer._on_output("If no other instance of unison is running, the locks should be removed.", False)
    syncer._on_output(
        "The file /home/agent/.unison/lk0c81f6e07d0bffc1b23b56b34fc030f3 on host box should be deleted", False
    )
    syncer._on_output(
        "The file /Users/me/.unison/lk8bd8f559276289e3e836a29493ad990c on host laptop should be deleted", False
    )
    syncer._on_output("Please delete lock files as appropriate and try again.", False)

    assert syncer.is_archive_locked
    assert syncer.stale_lock_files == [
        StaleLockFile(path=Path("/home/agent/.unison/lk0c81f6e07d0bffc1b23b56b34fc030f3"), host="box"),
        StaleLockFile(path=Path("/Users/me/.unison/lk8bd8f559276289e3e836a29493ad990c"), host="laptop"),
    ]
    assert not syncer.is_connection_lost


def test_a_run_that_lost_its_connection_did_not_stop_at_a_lock(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    syncer = _remote_syncer(tmp_path, cg)

    syncer._on_output("Connected [//host//work/repo -> //here//local]", False)
    syncer._on_output("Error: Lost connection with the server", False)

    assert not syncer.is_archive_locked
    assert syncer.stale_lock_files == []


@pytest.mark.parametrize(
    "line",
    [
        "Looking for changes",
        "Please delete lock files as appropriate and try again.",
        "Error: the archives are locked.",
    ],
)
def test_lines_that_name_no_lock_file_are_ignored(line: str) -> None:
    assert parse_stale_lock_file(line) is None


def test_a_lock_file_line_is_read_as_a_path_on_a_host() -> None:
    parsed = parse_stale_lock_file("The file /home/agent/.unison/lkabc on host my box should be deleted")

    assert parsed == StaleLockFile(path=Path("/home/agent/.unison/lkabc"), host="my box")


def test_ignoring_locks_is_asked_for_per_run(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    syncer = _make_syncer(tmp_path, cg)

    assert "-ignorelocks" not in syncer._build_unison_command(is_ignoring_locks=False)
    assert "-ignorelocks" in syncer._build_unison_command(is_ignoring_locks=True)


# Test: how old the lock files unison named are, read from the file system


def _lock_file_taken(path: Path, age_seconds: float) -> StaleLockFile:
    """An empty lock file at ``path`` whose mtime says a unison took it ``age_seconds`` ago."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("")
    taken_at = time.time() - age_seconds
    os.utime(path, (taken_at, taken_at))
    return StaleLockFile(path=path, host="box")


def _age_now(lock_file: StaleLockFile) -> float:
    return time.time() - lock_file.path.stat().st_mtime


def test_a_lock_file_that_is_there_reports_how_long_ago_it_was_taken(tmp_path: Path, local_host: Host) -> None:
    """The host reads whole seconds and may be up to one under, so the reading is bracketed by the true age before and after it."""
    lock_file = _lock_file_taken(tmp_path / ".unison" / "lk1", age_seconds=100.0)
    before = _age_now(lock_file)
    [age] = HostLockFileAgeReader(host=local_host).read([lock_file])
    after = _age_now(lock_file)
    assert age.lock_file == lock_file
    assert age.is_present
    assert age.age_seconds is not None and before - 1.0 <= age.age_seconds <= after


def test_a_lock_file_dated_ahead_of_the_clock_is_as_young_as_a_lock_gets(tmp_path: Path, local_host: Host) -> None:
    lock_file = _lock_file_taken(tmp_path / ".unison" / "lk1", age_seconds=-3600.0)
    [age] = HostLockFileAgeReader(host=local_host).read([lock_file])
    assert age.age_seconds == 0.0


def test_a_lock_file_that_is_gone_has_no_age(tmp_path: Path, local_host: Host) -> None:
    lock_file = StaleLockFile(path=tmp_path / ".unison" / "lk-gone", host="box")
    [age] = HostLockFileAgeReader(host=local_host).read([lock_file])
    assert not age.is_present
    assert age.age_seconds is None


def test_lock_file_paths_reach_the_host_intact_whatever_they_contain(tmp_path: Path, local_host: Host) -> None:
    """The host is asked in a shell command, so a path with a space or a quote in it has to be quoted for it."""
    odd = _lock_file_taken(tmp_path / "dir with space" / "it's.unison" / "lk1", age_seconds=50.0)
    gone = StaleLockFile(path=tmp_path / "dir with space" / "lk-gone", host="box")
    before = _age_now(odd)
    ages = HostLockFileAgeReader(host=local_host).read([odd, gone])
    after = _age_now(odd)
    assert [age.lock_file for age in ages] == [odd, gone]
    assert ages[0].age_seconds is not None and before - 1.0 <= ages[0].age_seconds <= after
    assert ages[1].age_seconds is None


def test_no_lock_files_means_nothing_to_measure(local_host: Host) -> None:
    assert HostLockFileAgeReader(host=local_host).read([]) == []


# Test: a syncer says when a run has reached both replicas


def test_a_run_is_up_once_unison_looks_for_changes_and_says_so_once(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    """A remote run says it connected first and a local one does not, so the line both print is the one that counts."""
    ups: list[bool] = []
    syncer = UnisonSyncer(
        source_root=UnisonRoot(path=tmp_path / "source"),
        target_root=UnisonRoot(path=tmp_path / "target"),
        on_sync_up=lambda: ups.append(True),
        cg=cg,
    )

    syncer._on_output("Unison 2.54.0 (ocaml 5.4.1): Contacting server...", False)
    assert ups == [], "a run that is still contacting the server is not up"
    syncer._on_output("Looking for changes", False)
    syncer._on_output("Looking for changes", False)

    assert ups == [True]


def test_ignoring_archives_lasts_only_until_a_first_pass_has_settled(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    """unison writes its archive at the end of the first pass; a restart that ignored it would undo deletions."""
    syncer = UnisonSyncer(
        source_root=UnisonRoot(path=tmp_path / "source"),
        target_root=UnisonRoot(path=tmp_path / "target"),
        is_ignoring_archives=True,
        cg=cg,
    )
    assert "-ignorearchives" in syncer._build_unison_command(is_ignoring_locks=False)

    syncer._on_output("Propagating updates", True)
    assert "-ignorearchives" in syncer._build_unison_command(is_ignoring_locks=False), (
        "a pass that is still moving bytes has written nothing"
    )

    syncer._on_output("Synchronization complete at 13:09:34  (3 items transferred, 0 skipped, 0 failed)", True)
    assert "-ignorearchives" not in syncer._build_unison_command(is_ignoring_locks=False)


def test_a_syncer_never_told_to_ignore_archives_does_not_start_doing_so(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    syncer = _make_syncer(tmp_path, cg)
    syncer._on_output("Nothing to do: replicas have not changed since last sync.", True)
    assert "-ignorearchives" not in syncer._build_unison_command(is_ignoring_locks=False)


def test_unison_syncer_never_deletes_in_a_target_whose_deletions_are_blocked(
    tmp_path: Path, cg: ConcurrencyGroup
) -> None:
    syncer = UnisonSyncer(
        source_root=UnisonRoot(path=tmp_path / "source"),
        target_root=UnisonRoot(path=tmp_path / "target"),
        sync_direction=SyncDirection.BOTH,
        conflict_mode=ConflictMode.NEWER,
        is_target_deletion_blocked=True,
        cg=cg,
    )
    cmd = syncer._build_unison_command(is_ignoring_locks=False)
    assert cmd[cmd.index("-nodeletion") + 1] == syncer.target_root.as_root_arg()


def test_unison_syncer_carries_deletions_by_default(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    assert "-nodeletion" not in _make_syncer(tmp_path, cg)._build_unison_command(is_ignoring_locks=False)
