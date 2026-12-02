import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from typing import cast

import pytest

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.mngr.api.testing import FakeAgent
from imbue.mngr.api.testing import FakeHost
from imbue.mngr.api.testing import SyncTestContext
from imbue.mngr.errors import BinaryNotInstalledError
from imbue.mngr.errors import MngrError
from imbue.mngr.interfaces.agent import AgentInterface
from imbue.mngr.interfaces.host import OnlineHostInterface
from imbue.mngr.primitives import ConflictMode
from imbue.mngr.primitives import SyncDirection
from imbue.mngr.primitives import UncommittedChangesMode
from imbue.mngr.utils.polling import wait_for
from imbue.mngr.utils.testing import init_git_repo
from imbue.mngr.utils.testing import run_git_command
from imbue.mngr_pair.api import UnisonSyncer
from imbue.mngr_pair.api import determine_git_sync_actions
from imbue.mngr_pair.api import pair_files
from imbue.mngr_pair.api import sync_git_state
from imbue.mngr_pair.remote import SshEndpoint
from imbue.mngr_pair.remote import UnisonRoot
from imbue.mngr_pair.remote import write_ssh_wrapper_script


@pytest.fixture
def pair_ctx(tmp_path: Path) -> SyncTestContext:
    """Create a test context with agent and local directories as git repos."""
    agent_dir = tmp_path / "source"
    local_dir = tmp_path / "target"

    # Initialize both as git repos with shared history
    init_git_repo(agent_dir)
    subprocess.run(
        ["git", "clone", str(agent_dir), str(local_dir)],
        capture_output=True,
        check=True,
    )
    run_git_command(local_dir, "config", "user.email", "test@example.com")
    run_git_command(local_dir, "config", "user.name", "Test User")

    return SyncTestContext(
        agent_dir=agent_dir,
        local_dir=local_dir,
        agent=cast(AgentInterface, FakeAgent(work_dir=agent_dir)),
        host=cast(OnlineHostInterface, FakeHost()),
    )


# Test: sync_git_state


def test_sync_git_state_performs_push_when_local_is_ahead(pair_ctx: SyncTestContext, cg: ConcurrencyGroup) -> None:
    """Test that sync_git_state pushes commits from local to agent when local is ahead."""
    # Add a commit to target (local) that needs to be pushed to source (agent)
    (pair_ctx.local_dir / "new_file.txt").write_text("new content")
    run_git_command(pair_ctx.local_dir, "add", "new_file.txt")
    run_git_command(pair_ctx.local_dir, "commit", "-m", "Add new file")

    git_action = determine_git_sync_actions(
        pair_ctx.agent_dir, pair_ctx.local_dir, cast(OnlineHostInterface, FakeHost()), cg
    )
    assert git_action is not None
    assert git_action.local_is_ahead is True

    git_pull_performed, git_push_performed = sync_git_state(
        agent=pair_ctx.agent,
        host=pair_ctx.host,
        local_path=pair_ctx.local_dir,
        git_sync_action=git_action,
        uncommitted_changes=UncommittedChangesMode.CLOBBER,
        cg=cg,
    )

    assert git_push_performed is True
    assert git_pull_performed is False
    # Verify the file now exists in source (agent)
    assert (pair_ctx.agent_dir / "new_file.txt").exists()


def test_sync_git_state_performs_pull_when_agent_is_ahead(pair_ctx: SyncTestContext, cg: ConcurrencyGroup) -> None:
    """Test that sync_git_state pulls commits from agent to local when agent is ahead."""
    # Add a commit to source (agent) that needs to be pulled to target (local)
    (pair_ctx.agent_dir / "agent_file.txt").write_text("agent content")
    run_git_command(pair_ctx.agent_dir, "add", "agent_file.txt")
    run_git_command(pair_ctx.agent_dir, "commit", "-m", "Add agent file")

    git_action = determine_git_sync_actions(
        pair_ctx.agent_dir, pair_ctx.local_dir, cast(OnlineHostInterface, FakeHost()), cg
    )
    assert git_action is not None
    assert git_action.agent_is_ahead is True

    git_pull_performed, git_push_performed = sync_git_state(
        agent=pair_ctx.agent,
        host=pair_ctx.host,
        local_path=pair_ctx.local_dir,
        git_sync_action=git_action,
        uncommitted_changes=UncommittedChangesMode.CLOBBER,
        cg=cg,
    )

    assert git_pull_performed is True
    assert git_push_performed is False
    # Verify the file now exists in target (local)
    assert (pair_ctx.local_dir / "agent_file.txt").exists()


# Test: pair_files context manager


def test_pair_files_raises_when_unison_not_installed_and_mocked(
    pair_ctx: SyncTestContext,
    monkeypatch: pytest.MonkeyPatch,
    cg: ConcurrencyGroup,
) -> None:
    """Test that pair_files raises BinaryNotInstalledError when unison is not available."""
    monkeypatch.setattr("shutil.which", lambda _binary: None)

    with pytest.raises(BinaryNotInstalledError):
        with pair_files(
            agent=pair_ctx.agent,
            host=pair_ctx.host,
            agent_path=pair_ctx.agent_dir,
            local_path=pair_ctx.local_dir,
            sync_direction=SyncDirection.BOTH,
            conflict_mode=ConflictMode.NEWER,
            is_require_git=False,
            uncommitted_changes=UncommittedChangesMode.FAIL,
            exclude_patterns=(),
            include_patterns=(),
            cg=cg,
        ):
            pass


def test_pair_files_raises_when_git_required_but_not_present(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cg: ConcurrencyGroup,
) -> None:
    """Test that pair_files raises MngrError when git is required but directories are not repos."""
    # Make all system dependency checks (unison, etc.) pass so we reach the git check
    monkeypatch.setattr("shutil.which", lambda binary: "/tmp/fake/path/" + binary)

    source_dir = tmp_path / "source"
    target_dir = tmp_path / "target"
    source_dir.mkdir()
    target_dir.mkdir()

    agent = cast(AgentInterface, FakeAgent(work_dir=source_dir))
    host = cast(OnlineHostInterface, FakeHost())

    with pytest.raises(MngrError) as exc_info:
        with pair_files(
            agent=agent,
            host=host,
            agent_path=source_dir,
            local_path=target_dir,
            sync_direction=SyncDirection.BOTH,
            conflict_mode=ConflictMode.NEWER,
            is_require_git=True,
            uncommitted_changes=UncommittedChangesMode.FAIL,
            exclude_patterns=(),
            include_patterns=(),
            cg=cg,
        ):
            pass

    assert "Git repositories required" in str(exc_info.value)


@pytest.mark.unison
def test_pair_files_starts_and_stops_syncer(pair_ctx: SyncTestContext, cg: ConcurrencyGroup) -> None:
    """Test that pair_files properly starts and stops the unison syncer."""
    with pair_files(
        agent=pair_ctx.agent,
        host=pair_ctx.host,
        agent_path=pair_ctx.agent_dir,
        local_path=pair_ctx.local_dir,
        sync_direction=SyncDirection.BOTH,
        conflict_mode=ConflictMode.NEWER,
        is_require_git=True,
        uncommitted_changes=UncommittedChangesMode.CLOBBER,
        exclude_patterns=(),
        include_patterns=(),
        cg=cg,
    ) as syncer:
        # Wait for unison to start
        wait_for(
            lambda: syncer.is_running,
            error_message="Syncer did not start within timeout",
        )

        # Syncer should be running
        assert syncer.is_running is True

        # Stop it manually
        syncer.stop()

        # Wait for it to stop
        wait_for(
            lambda: not syncer.is_running,
            error_message="Syncer did not stop within timeout",
        )

        # Syncer should not be running
        assert syncer.is_running is False


@pytest.mark.unison
def test_pair_files_syncs_git_state_before_starting(pair_ctx: SyncTestContext, cg: ConcurrencyGroup) -> None:
    """Test that pair_files syncs git state before starting continuous sync."""
    # Add a commit to source (agent) that should be pulled to target
    (pair_ctx.agent_dir / "agent_commit.txt").write_text("agent content")
    run_git_command(pair_ctx.agent_dir, "add", "agent_commit.txt")
    run_git_command(pair_ctx.agent_dir, "commit", "-m", "Add agent commit")

    # Verify file doesn't exist in target yet
    assert not (pair_ctx.local_dir / "agent_commit.txt").exists()

    with pair_files(
        agent=pair_ctx.agent,
        host=pair_ctx.host,
        agent_path=pair_ctx.agent_dir,
        local_path=pair_ctx.local_dir,
        sync_direction=SyncDirection.BOTH,
        conflict_mode=ConflictMode.NEWER,
        is_require_git=True,
        uncommitted_changes=UncommittedChangesMode.CLOBBER,
        exclude_patterns=(),
        include_patterns=(),
        cg=cg,
    ) as syncer:
        # Git sync should have happened before unison started
        # The file should now exist in target
        assert (pair_ctx.local_dir / "agent_commit.txt").exists()

        # Wait for unison to actually start before stopping, otherwise the
        # resource guard fires because the unison binary was never invoked.
        syncer.wait_for_started(timeout=10.0)
        syncer.stop()


@pytest.mark.unison
def test_pair_files_with_no_git_requirement(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    """Test that pair_files works without git when is_require_git=False."""
    source_dir = tmp_path / "source"
    target_dir = tmp_path / "target"
    source_dir.mkdir()
    target_dir.mkdir()

    # Create a file in source
    (source_dir / "test_file.txt").write_text("test content")

    agent = cast(AgentInterface, FakeAgent(work_dir=source_dir))
    host = cast(OnlineHostInterface, FakeHost())

    with pair_files(
        agent=agent,
        host=host,
        agent_path=source_dir,
        local_path=target_dir,
        sync_direction=SyncDirection.BOTH,
        conflict_mode=ConflictMode.NEWER,
        is_require_git=False,
        uncommitted_changes=UncommittedChangesMode.FAIL,
        exclude_patterns=(),
        include_patterns=(),
        cg=cg,
    ) as syncer:
        # Wait for unison to start
        wait_for(
            lambda: syncer.is_running,
            error_message="Syncer did not start within timeout",
        )

        # Syncer should be running
        assert syncer.is_running is True

        syncer.stop()


# Test: UnisonSyncer with actual unison


@pytest.mark.unison
def test_unison_syncer_start_and_stop(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    """Test that UnisonSyncer can start and stop unison process."""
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

    try:
        syncer.start()

        # Wait for unison to start
        wait_for(
            lambda: syncer.is_running,
            error_message="Syncer did not start within timeout",
        )

        assert syncer.is_running is True
    finally:
        syncer.stop()

    # Wait for it to fully stop
    wait_for(
        lambda: not syncer.is_running,
        timeout=5.0,
        error_message="Syncer did not stop within timeout",
    )
    assert syncer.is_running is False


@pytest.mark.unison
def test_unison_syncer_syncs_file_changes(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    """Test that UnisonSyncer actually syncs file changes."""
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    target.mkdir()

    # Create initial file in source
    (source / "initial.txt").write_text("initial content")

    syncer = UnisonSyncer(
        source_root=UnisonRoot(path=source),
        target_root=UnisonRoot(path=target),
        sync_direction=SyncDirection.BOTH,
        conflict_mode=ConflictMode.NEWER,
        cg=cg,
    )

    try:
        syncer.start()

        # Wait for initial sync to complete
        wait_for(
            lambda: (target / "initial.txt").exists(),
            error_message="File was not synced within timeout",
        )

        # File should be synced to target
        assert (target / "initial.txt").exists()
        assert (target / "initial.txt").read_text() == "initial content"
    finally:
        syncer.stop()


@pytest.mark.unison
def test_a_target_whose_deletions_are_blocked_keeps_what_the_source_deletes_or_moves(
    tmp_path: Path, cg: ConcurrencyGroup
) -> None:
    source = tmp_path / "source"
    target = tmp_path / "target"
    (source / "docs").mkdir(parents=True)
    (target / "docs").mkdir(parents=True)
    for name in ("deleted.txt", "moved.txt", "removed-on-target.txt"):
        (source / "docs" / name).write_text(name)

    first_pass_settled = threading.Event()
    syncer = UnisonSyncer(
        source_root=UnisonRoot(path=source),
        target_root=UnisonRoot(path=target),
        sync_direction=SyncDirection.BOTH,
        conflict_mode=ConflictMode.NEWER,
        is_target_deletion_blocked=True,
        # A restricted sync polls instead of watching, so the changes after the first pass
        # cross without unison-fsmonitor, which the test image does not have.
        include_patterns=("docs",),
        on_transfer_change=lambda is_transferring, _progress: None if is_transferring else first_pass_settled.set(),
        cg=cg,
    )
    try:
        syncer.start()
        # Changes made before unison has saved its archive would look like new files, not deletions.
        wait_for(first_pass_settled.is_set, timeout=30.0, error_message="The first pass never settled")
        assert (target / "docs" / "removed-on-target.txt").exists()

        (source / "docs" / "deleted.txt").unlink()
        (source / "docs" / "moved.txt").rename(source / "docs" / "renamed.txt")
        (target / "docs" / "removed-on-target.txt").unlink()
        wait_for(
            lambda: (target / "docs" / "renamed.txt").exists()
            and not (source / "docs" / "removed-on-target.txt").exists(),
            timeout=30.0,
            error_message="The changes after the first pass never crossed",
        )

        assert sorted(path.name for path in (target / "docs").iterdir()) == ["deleted.txt", "moved.txt", "renamed.txt"]
        assert sorted(path.name for path in (source / "docs").iterdir()) == ["renamed.txt"]
    finally:
        syncer.stop()


@pytest.mark.unison
def test_unison_syncer_syncs_symlinks(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    """Test that UnisonSyncer correctly syncs symlinks."""
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    target.mkdir()

    # Create a regular file and a symlink to it in source
    (source / "real_file.txt").write_text("real content")
    (source / "link_to_file.txt").symlink_to(source / "real_file.txt")

    syncer = UnisonSyncer(
        source_root=UnisonRoot(path=source),
        target_root=UnisonRoot(path=target),
        sync_direction=SyncDirection.BOTH,
        conflict_mode=ConflictMode.NEWER,
        cg=cg,
    )

    try:
        syncer.start()

        # link_to_file.txt.exists() follows the link to its absolute target inside
        # source (always present), so it is true as soon as the link syncs -- before
        # real_file.txt necessarily reaches target. Wait on the real file itself.
        wait_for(
            lambda: (target / "real_file.txt").exists() and (target / "link_to_file.txt").is_symlink(),
            error_message="Symlink and its target were not synced within timeout",
        )

        # Both files should exist in target
        assert (target / "real_file.txt").exists()
        assert (target / "link_to_file.txt").exists()

        # The symlink should still be a symlink (not dereferenced)
        assert (target / "link_to_file.txt").is_symlink()
    finally:
        syncer.stop()


@pytest.mark.unison
def test_unison_syncer_syncs_directory_symlinks(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    """Test that UnisonSyncer correctly syncs directory symlinks."""
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    target.mkdir()

    # Create a directory and a symlink to it in source
    (source / "real_dir").mkdir()
    (source / "real_dir" / "file.txt").write_text("content in dir")
    (source / "link_to_dir").symlink_to(source / "real_dir")

    syncer = UnisonSyncer(
        source_root=UnisonRoot(path=source),
        target_root=UnisonRoot(path=target),
        sync_direction=SyncDirection.BOTH,
        conflict_mode=ConflictMode.NEWER,
        cg=cg,
    )

    try:
        syncer.start()

        # Same trap as the file case: link_to_dir.exists() follows the link to its
        # absolute target inside source (always present), so it is true as soon as the
        # link syncs -- before real_dir necessarily reaches target. Wait on the dir.
        wait_for(
            lambda: (target / "real_dir").exists() and (target / "link_to_dir").is_symlink(),
            error_message="Directory symlink and its target were not synced within timeout",
        )

        # Both the directory and symlink should exist
        assert (target / "real_dir").exists()
        assert (target / "real_dir").is_dir()
        assert (target / "link_to_dir").exists()
        assert (target / "link_to_dir").is_symlink()
    finally:
        syncer.stop()


@pytest.mark.unison
def test_unison_syncer_handles_process_crash(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    """Test that UnisonSyncer handles unison process crash gracefully."""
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

    try:
        syncer.start()

        # Wait for unison to start
        wait_for(
            lambda: syncer.is_running,
            error_message="Syncer did not start within timeout",
        )

        assert syncer.is_running is True
        assert syncer._running_process is not None

        # Kill the unison process forcefully via SIGKILL (simulating a crash).
        # Use pkill to find the actual unison process by its unique tmp_path args,
        # since RunningProcess doesn't expose the underlying PID directly.
        subprocess.run(
            ["pkill", "-KILL", "-f", f"unison {source} {target}"],
            capture_output=True,
        )

        # is_running should eventually become False
        wait_for(
            lambda: not syncer.is_running,
            error_message="Syncer did not detect process crash",
        )

        assert syncer.is_running is False
    finally:
        # stop() should be safe to call even after process crash
        syncer.stop()


def _write_fake_ssh_that_serves_unison_locally(directory: Path) -> Path:
    """A stand-in ssh that does what OpenSSH does to its stdio, then runs the server end here.

    OpenSSH's client session puts each non-tty stdio descriptor it inherited into
    non-blocking mode, its stderr included, and then relays the remote command's
    stdio. This one sets that flag and execs the unison server it was asked to
    start, so the "remote" replica is a local directory and the only ssh
    behaviour in play is the one that matters.
    """
    directory.mkdir(parents=True, exist_ok=True)
    fake_ssh = directory / "ssh"
    fake_ssh.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "os.set_blocking(2, False)\n"
        "args = sys.argv[1:]\n"
        "server = args.index('-server') - 1\n"
        "os.execv(args[server], args[server:])\n"
    )
    fake_ssh.chmod(0o755)
    return fake_ssh


@pytest.mark.unison
def test_remote_syncer_survives_a_narration_burst_while_ssh_runs(
    tmp_path: Path, cg: ConcurrencyGroup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A remote first pass over thousands of files must not kill unison.

    unison narrates every item on its stderr faster than a reader drains it, so
    that pipe fills; and OpenSSH, having inherited that stderr, has made it
    non-blocking. A refused write there is fatal to unison (Sys_blocked_io),
    which is how pairing a large folder used to end with "exited with code 3"
    before the first pass was through. The wrapper keeps ssh's stderr elsewhere.
    """
    remote = tmp_path / "remote"
    local = tmp_path / "local"
    remote.mkdir()
    local.mkdir()
    file_count = 3000
    for i in range(file_count):
        (remote / f"f{i}.txt").write_text(f"file {i}\n")

    # The wrapper resolves ssh from PATH, so the stand-in goes first on it.
    fake_ssh = _write_fake_ssh_that_serves_unison_locally(tmp_path / "bin")
    monkeypatch.setenv("PATH", f"{fake_ssh.parent}{os.pathsep}{os.environ['PATH']}")
    unison_path = shutil.which("unison")
    assert unison_path is not None, "the unison mark means unison is installed"
    endpoint = SshEndpoint(user="root", hostname="fakehost", port=22, key_path=tmp_path / "id")

    settled = threading.Event()
    syncer = UnisonSyncer(
        source_root=UnisonRoot(path=remote, ssh=endpoint),
        target_root=UnisonRoot(path=local),
        ssh_wrapper=write_ssh_wrapper_script(endpoint, tmp_path / "transport"),
        remote_unison_path=Path(unison_path),
        is_ignoring_archives=True,
        sync_direction=SyncDirection.BOTH,
        conflict_mode=ConflictMode.NEWER,
        on_transfer_change=lambda is_transferring, _progress: None if is_transferring else settled.set(),
        cg=cg,
    )
    try:
        syncer.start()
        wait_for(
            lambda: settled.is_set() or syncer._running_process is not None and syncer._running_process.is_finished(),
            timeout=60.0,
            error_message="The first pass neither settled nor ended",
        )
        assert settled.is_set(), f"unison ended before its first pass settled; ssh said: {syncer.read_ssh_stderr()!r}"
        assert sorted(path.name for path in local.iterdir()) == sorted(f"f{i}.txt" for i in range(file_count))
    finally:
        syncer.stop()


@pytest.mark.acceptance
@pytest.mark.unison
def test_unison_syncer_handles_large_files(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    """Test that UnisonSyncer correctly syncs large files (50MB)."""
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    target.mkdir()

    # Create a 50MB file with random-ish content
    large_file = source / "large_file.bin"
    # 1MB chunks
    chunk_size = 1024 * 1024
    # 50MB
    total_size = 50 * chunk_size

    with open(large_file, "wb") as f:
        for i in range(50):
            # Use a repeating pattern based on chunk number for verification
            chunk = bytes([i % 256] * chunk_size)
            f.write(chunk)

    assert large_file.stat().st_size == total_size

    syncer = UnisonSyncer(
        source_root=UnisonRoot(path=source),
        target_root=UnisonRoot(path=target),
        sync_direction=SyncDirection.BOTH,
        conflict_mode=ConflictMode.NEWER,
        cg=cg,
    )

    try:
        syncer.start()

        # Wait for sync to complete (longer timeout for large file)
        wait_for(
            lambda: (target / "large_file.bin").exists() and (target / "large_file.bin").stat().st_size == total_size,
            timeout=60.0,
            error_message="Large file was not synced within timeout",
        )

        # Verify file size matches
        assert (target / "large_file.bin").stat().st_size == total_size

        # Verify content integrity by checking first and last chunks
        with open(target / "large_file.bin", "rb") as f:
            first_chunk = f.read(chunk_size)
            assert first_chunk == bytes([0] * chunk_size)

            # Seek to last chunk
            f.seek(-chunk_size, 2)
            last_chunk = f.read(chunk_size)
            assert last_chunk == bytes([49 % 256] * chunk_size)
    finally:
        syncer.stop()
