import shlex
import time
from pathlib import Path
from typing import Final

import pytest

from imbue.mngr.api.testing import created_host
from imbue.mngr.errors import HostNotFoundError
from imbue.mngr.errors import SnapshotNotFoundError
from imbue.mngr.interfaces.agent import AgentInterface
from imbue.mngr.interfaces.volume import HostVolume
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import HostName
from imbue.mngr.primitives import HostState
from imbue.mngr.primitives import SnapshotId
from imbue.mngr.primitives import SnapshotName
from imbue.mngr.utils.polling import wait_for
from imbue.mngr.utils.testing import get_short_random_string
from imbue.mngr_modal.errors import NoSnapshotsModalMngrError
from imbue.mngr_modal.instance import ModalProviderInstance
from imbue.mngr_modal.instance import SandboxConfig
from imbue.mngr_modal.instance import _SANDBOX_LIVENESS_PROBE_COMMAND
from imbue.mngr_modal.volume import ModalVolume
from imbue.mngr_recursive.provisioning import _upload_deploy_files
from imbue.modal_proxy.direct import BUILD_TERMINATION_MARKER
from imbue.modal_proxy.errors import ModalProxyError
from imbue.modal_proxy.errors import ModalProxyImageBuildError
from imbue.modal_proxy.errors import ModalProxySandboxGoneError
from imbue.modal_proxy.interface import SandboxInterface

pytestmark = [pytest.mark.modal]

# Placeholder for the agent parameter in on_agent_created calls.
# The method doesn't use the agent, but the type signature requires AgentInterface.
_UNUSED_AGENT: AgentInterface = None  # ty: ignore[invalid-assignment]


# Flaky while MIND-480 is open: Modal's logs API answers the build-log fetch with
# a rate limit, and fetch_build_logs does not retry one.
@pytest.mark.flaky
@pytest.mark.acceptance
@pytest.mark.timeout(300)
def test_modal_still_reports_a_failed_build_terminating(real_modal_provider: ModalProviderInstance) -> None:
    """Modal still ends a failed build's log with the line mngr waits for.

    Fetching a failed build's logs means waiting for Modal to finish writing
    them, and Modal offers nothing structural to wait on -- no eof, no task
    state -- only a line its builder writes as it terminates the task. Waiting
    on prose is a standing bet on an upstream string, so this test is where
    that bet is settled: if Modal rewords the line, this fails and names the
    marker, rather than build logs quietly arriving truncated.
    """
    marker = f"build-terminates-{get_short_random_string()}"
    image = real_modal_provider._modal_interface.image_from_registry("debian:bookworm-slim").dockerfile_commands(
        [f'RUN echo "{marker}" >&2 && exit 9']
    )

    with pytest.raises(ModalProxyImageBuildError):
        image.build(real_modal_provider._get_modal_app())

    build_log = image.fetch_build_logs()
    assert marker in build_log, f"the failing command's own output is missing from the build log:\n{build_log}"
    assert BUILD_TERMINATION_MARKER in build_log, (
        f"Modal no longer writes {BUILD_TERMINATION_MARKER!r} when a build terminates, so "
        f"fetch_build_logs can no longer tell a finished build log from a half-written one. "
        f"Update BUILD_TERMINATION_MARKER in modal_proxy/direct.py to whatever Modal now "
        f"writes at the end of this log:\n{build_log}"
    )


def _probe_sandbox(sandbox: SandboxInterface) -> ModalProxyError | int:
    """Run mngr's liveness probe at a sandbox and return Modal's answer, however it answers.

    An exit code is as much an answer as a refusal, so returning either lets the
    caller name what actually came back.
    """
    try:
        return sandbox.exec("sh", "-c", _SANDBOX_LIVENESS_PROBE_COMMAND).wait()
    except ModalProxyError as e:
        return e


@pytest.mark.acceptance
@pytest.mark.flaky
@pytest.mark.timeout(300)
def test_modal_refuses_a_command_for_a_sandbox_it_has_ended(real_modal_provider: ModalProviderInstance) -> None:
    """Modal still refuses a command for an ended sandbox in the words mngr reads as "gone".

    Creating a host discards and replaces a sandbox Modal lost on the way up, and
    a refusal is one of the answers it recognizes such a sandbox by. Modal sends
    that refusal as a plain NOT_FOUND, so only its wording tells it from a resource
    that genuinely never existed -- a standing bet on an upstream string, and this
    test is where that bet is settled.
    """
    sandbox = real_modal_provider._create_running_sandbox(
        image=real_modal_provider._modal_interface.image_from_registry("debian:bookworm-slim"),
        app=real_modal_provider._get_modal_app(),
        config=SandboxConfig(),
        volumes={},
    )
    sandbox.terminate()

    probe_answer = _probe_sandbox(sandbox)

    assert isinstance(probe_answer, ModalProxySandboxGoneError), (
        f"Modal no longer refuses an ended sandbox's commands in words is_sandbox_gone_error "
        f"recognizes, so creating a host will fail outright on a sandbox it should have replaced. "
        f"Update _SANDBOX_GONE_RE in modal_proxy/errors.py to match what Modal now says. "
        f"The probe came back with: {probe_answer!r}"
    )


# Flaky while MIND-633 and MIND-351 are open: teardown's sandbox terminate or volume
# delete can block past the test's timeout, or Modal can refuse the CI identity
# access to resources it just created.
@pytest.mark.flaky
@pytest.mark.acceptance
@pytest.mark.timeout(180)
def test_create_host_creates_sandbox_with_ssh(real_modal_provider: ModalProviderInstance) -> None:
    """Creating a host should create a Modal sandbox with SSH access."""
    with created_host(real_modal_provider, HostName("test-host")) as host:
        # Verify host was created
        assert host.id is not None
        assert host.connector is not None

        # Verify SSH connector type
        assert host.connector.connector_cls_name == "SSHConnector"

        # Verify we can execute commands via SSH
        result = host.execute_idempotent_command("echo 'hello from modal'")
        assert result.success
        assert "hello from modal" in result.stdout

        # Verify output capture is working (Modal should emit some output during host creation)
        captured_output = real_modal_provider.get_captured_output()
        assert isinstance(captured_output, str)


@pytest.mark.acceptance
@pytest.mark.flaky
@pytest.mark.timeout(300)
def test_persistent_host_creates_shutdown_script(
    persistent_modal_provider: ModalProviderInstance,
) -> None:
    """Persistent Modal host should have a shutdown script created.

    This test verifies that when using a persistent Modal app (is_persistent=True),
    the snapshot_and_shutdown function is deployed and a shutdown script is written
    to the host at <host_dir>/commands/shutdown.sh.
    """
    with created_host(persistent_modal_provider, HostName("test-host")) as host:
        # Verify host was created
        assert host.id is not None

        # Check that the shutdown script exists on the host
        result = host.execute_idempotent_command("test -f /mngr/commands/shutdown.sh && echo 'exists'")
        assert result.success
        assert "exists" in result.stdout

        # Verify the script content contains expected values
        result = host.execute_idempotent_command("cat /mngr/commands/shutdown.sh")
        assert result.success
        script_content = result.stdout

        # Check script has expected structure
        assert "#!/bin/bash" in script_content
        assert "curl" in script_content
        assert "snapshot_and_shutdown" in script_content or "modal.run" in script_content
        assert str(host.id) in script_content

        # Verify the script is executable
        result = host.execute_idempotent_command("test -x /mngr/commands/shutdown.sh && echo 'executable'")
        assert result.success
        assert "executable" in result.stdout


@pytest.mark.acceptance
@pytest.mark.flaky
@pytest.mark.timeout(300)
def test_get_host_by_id(real_modal_provider: ModalProviderInstance) -> None:
    """Should be able to get a host by its ID."""
    with created_host(real_modal_provider, HostName("test-host")) as host:
        host_id = host.id

        # Get the same host by ID
        retrieved_host = real_modal_provider.get_host(host_id)
        assert retrieved_host.id == host_id


@pytest.mark.acceptance
# Creating the host can lose to a Modal control-plane failure that outlasts its
# retries; offload retries the test while MIND-274 is open.
@pytest.mark.flaky
@pytest.mark.timeout(180)
def test_get_host_by_name(real_modal_provider: ModalProviderInstance) -> None:
    """Should be able to get a host by its name."""
    with created_host(real_modal_provider, HostName("test-host")) as host:
        host_id = host.id

        # Get the same host by name
        retrieved_host = real_modal_provider.get_host(HostName("test-host"))
        assert retrieved_host.id == host_id


@pytest.mark.acceptance
@pytest.mark.flaky
@pytest.mark.timeout(300)
def test_discover_hosts_includes_created_host(real_modal_provider: ModalProviderInstance) -> None:
    """Created host should appear in discover_hosts."""
    with created_host(real_modal_provider, HostName("test-host")) as host:
        # Modal's sandbox listing is eventually consistent: a just-created
        # sandbox can be briefly absent from the control plane's list (CI has
        # seen discovery return an empty list right after create), so poll
        # discovery rather than asserting a single snapshot. The provider keeps
        # the first listing it reads until its caches are reset, so each poll
        # resets them; a stale first listing would otherwise answer every poll.
        def _host_is_discovered() -> bool:
            real_modal_provider.reset_caches()
            hosts = real_modal_provider.discover_hosts(cg=real_modal_provider.mngr_ctx.concurrency_group)
            return host.id in [h.host_id for h in hosts]

        # CI has observed the listing stay stale for over a minute, so the cap
        # is generous; the surrounding test timeout (300s) still bounds it.
        wait_for(
            _host_is_discovered,
            timeout=150.0,
            poll_interval=5.0,
            error_message=f"Created host {host.id} was not in discover_hosts after 150s",
        )


@pytest.mark.acceptance
@pytest.mark.flaky
@pytest.mark.timeout(300)
def test_destroy_host_stops_sandbox_and_delete_host_removes_record(
    real_modal_provider: ModalProviderInstance,
) -> None:
    """destroy_host stops the sandbox; delete_host removes the host record."""
    host = real_modal_provider.create_host(HostName("test-host"))
    host_id = host.id

    try:
        real_modal_provider.destroy_host(host)

        # Host record still exists (as an offline host) after destroy
        found_host = real_modal_provider.get_host(host_id)
        assert found_host.id == host_id

        # delete_host permanently removes the record
        real_modal_provider.delete_host(found_host)

        with pytest.raises(HostNotFoundError):
            real_modal_provider.get_host(host_id)
    finally:
        real_modal_provider.destroy_host(host)


# Flaky while MIND-477 is open: a Modal storage 503 can outlast the retry budget.
@pytest.mark.flaky
@pytest.mark.acceptance
@pytest.mark.timeout(180)
def test_get_host_resources(real_modal_provider: ModalProviderInstance) -> None:
    """Should be able to get resource information for a host."""
    with created_host(real_modal_provider, HostName("test-host")) as host:
        resources = real_modal_provider.get_host_resources(host)

        assert resources.cpu.count >= 1
        assert resources.memory_gb >= 0.5


# Flaky while MIND-633 and MIND-477 are open: teardown's sandbox terminate can block
# past the test's timeout, or a Modal 503 can outlast the retry budget.
@pytest.mark.flaky
@pytest.mark.acceptance
@pytest.mark.timeout(180)
def test_get_and_set_host_tags(real_modal_provider: ModalProviderInstance) -> None:
    """Should be able to get and set tags on a host."""
    with created_host(real_modal_provider, HostName("test-host")) as host:
        # Initially no tags
        tags = real_modal_provider.get_host_tags(host)
        assert tags == {}

        # Set some tags
        real_modal_provider.set_host_tags(host, {"env": "test", "team": "backend"})
        tags = real_modal_provider.get_host_tags(host)
        assert tags == {"env": "test", "team": "backend"}

        # Add a tag
        real_modal_provider.add_tags_to_host(host, {"version": "1.0"})
        tags = real_modal_provider.get_host_tags(host)
        assert len(tags) == 3
        assert tags["version"] == "1.0"

        # Remove a tag
        real_modal_provider.remove_tags_from_host(host, ["team"])
        tags = real_modal_provider.get_host_tags(host)
        assert "team" not in tags
        assert len(tags) == 2


# Flaky while MIND-351 and MIND-296 are open: Modal can refuse the CI identity access
# to resources it just created, or a process in the fresh sandbox can be killed
# with exit 137.
@pytest.mark.flaky
@pytest.mark.acceptance
@pytest.mark.timeout(300)
def test_create_and_list_snapshots(real_modal_provider: ModalProviderInstance) -> None:
    """Should be able to create and list snapshots, over the caller's own connection."""
    with created_host(real_modal_provider, HostName("test-host")) as host:
        # Initially there are no snapshots (is_snapshotted_after_create=False by default in tests)
        snapshots = real_modal_provider.list_snapshots(host)
        assert len(snapshots) == 0

        # Create a snapshot
        snapshot_id = real_modal_provider.create_snapshot(host, SnapshotName("test-snapshot"))
        assert snapshot_id is not None

        # Verify it appears in the list
        snapshots = real_modal_provider.list_snapshots(host)
        assert len(snapshots) == 1
        assert snapshots[0].id == snapshot_id
        assert snapshots[0].name == SnapshotName("test-snapshot")
        assert snapshots[0].recency_idx == 0

        assert real_modal_provider._host_by_id_cache == {}, (
            "Snapshotting resolved a host of its own instead of using the caller's, so it "
            "opened a second SSH connection through the tunnel it had just disrupted"
        )
        assert host.execute_idempotent_command("true").success


# Flaky on main under causes of its own: creating the host records strands
# (StrandTimedOutError out of _create_host_data_records_in_modal), and a resumed
# sandbox can drop the first SSH connection before its banner.
@pytest.mark.flaky
@pytest.mark.acceptance
@pytest.mark.timeout(300)
def test_list_snapshots_returns_initial_snapshot(initial_snapshot_provider: ModalProviderInstance) -> None:
    """list_snapshots should return the initial snapshot when is_snapshotted_after_create=True."""
    with created_host(initial_snapshot_provider, HostName("test-host")) as host:
        # we have to manually trigger the on_agent_created hook to create the initial snapshot (this is normally done automatically during the api::create_host call as a plugin callback)
        initial_snapshot_provider.on_agent_created(_UNUSED_AGENT, host)
        snapshots = initial_snapshot_provider.list_snapshots(host)
        assert len(snapshots) == 1
        assert snapshots[0].name == "initial"


# Flaky while MIND-633 and MIND-351 are open: teardown's sandbox terminate or volume
# delete can block past the test's timeout, or Modal can refuse the CI identity
# access to resources it just created.
@pytest.mark.flaky
@pytest.mark.acceptance
@pytest.mark.timeout(180)
def test_delete_snapshot(real_modal_provider: ModalProviderInstance) -> None:
    """Should be able to delete a snapshot."""
    with created_host(real_modal_provider, HostName("test-host")) as host:
        # Initially no snapshots (is_snapshotted_after_create=False by default in tests)
        assert len(real_modal_provider.list_snapshots(host)) == 0

        # Create a snapshot
        snapshot_id = real_modal_provider.create_snapshot(host)
        assert len(real_modal_provider.list_snapshots(host)) == 1

        # Delete the created snapshot
        real_modal_provider.delete_snapshot(host, snapshot_id)
        # Should be back to no snapshots
        assert len(real_modal_provider.list_snapshots(host)) == 0


@pytest.mark.acceptance
@pytest.mark.flaky
@pytest.mark.timeout(180)
def test_delete_nonexistent_snapshot_raises_error(real_modal_provider: ModalProviderInstance) -> None:
    """Deleting a nonexistent snapshot should raise SnapshotNotFoundError."""
    with created_host(real_modal_provider, HostName("test-host")) as host:
        fake_id = SnapshotId("snap-nonexistent")
        with pytest.raises(SnapshotNotFoundError):
            real_modal_provider.delete_snapshot(host, fake_id)


# Flaky while MIND-477 is open: Modal answers 503 for longer than the retry
# budget, which fails the restore outright or stalls it past its timeout.
@pytest.mark.flaky
@pytest.mark.acceptance
@pytest.mark.timeout(300)
def test_start_host_restores_from_snapshot(real_modal_provider: ModalProviderInstance) -> None:
    """start_host with a snapshot_id should restore a terminated host from the snapshot."""
    host = None
    restored_host = None
    try:
        # Create a host and write a marker file
        host = real_modal_provider.create_host(HostName("test-host"))
        host_id = host.id

        # Write a marker file to verify restoration
        result = host.execute_idempotent_command("echo 'snapshot-marker' > /tmp/marker.txt")
        assert result.success

        # Create a snapshot
        snapshot_id = real_modal_provider.create_snapshot(host, SnapshotName("test-restore"))

        # Verify snapshot exists
        snapshots = real_modal_provider.list_snapshots(host)
        assert len(snapshots) == 1
        assert snapshots[0].id == snapshot_id

        # Stop the host (terminates the sandbox)
        real_modal_provider.stop_host(host)

        # Restore from snapshot
        restored_host = real_modal_provider.start_host(host_id, snapshot_id=snapshot_id)

        # Verify the host was restored with the same ID
        assert restored_host.id == host_id

        # Verify the marker file exists (proving we restored from snapshot)
        result = restored_host.execute_idempotent_command("cat /tmp/marker.txt")
        assert result.success
        assert "snapshot-marker" in result.stdout

    finally:
        if restored_host:
            real_modal_provider.destroy_host(restored_host)
        elif host:
            real_modal_provider.destroy_host(host)
        else:
            pass


# Flaky when a sandbox is slow to accept connections under CI's parallel
# acceptance fan-out -- the same contention family as its marked siblings here.
@pytest.mark.flaky
@pytest.mark.acceptance
@pytest.mark.timeout(180)
def test_start_host_on_running_host(real_modal_provider: ModalProviderInstance) -> None:
    """start_host on a running host should return the same host."""
    with created_host(real_modal_provider, HostName("test-host")) as host:
        host_id = host.id

        # Starting a running host should just return it
        started_host = real_modal_provider.start_host(host)
        assert started_host.id == host_id


# Flaky: start_host's SSH wait (SSH_CONNECT_TIMEOUT, 60s) can time out when a
# resumed sandbox is slow to accept connections under CI's parallel
# acceptance fan-out (~50 sandboxes created at once) -- the same
# resource-contention family as the VolumeListFiles flakiness marked flaky
# elsewhere in this file, just a different Modal-side resource.
@pytest.mark.flaky
@pytest.mark.acceptance
@pytest.mark.timeout(300)
def test_start_host_on_stopped_host_uses_latest_resumable_snapshot(
    initial_snapshot_provider: ModalProviderInstance,
) -> None:
    """start_host on a gracefully-stopped host auto-restarts from the latest resumable snapshot.

    With is_snapshotted_after_create=True there is an "initial" snapshot, and a
    graceful stop_host() adds a "stop" snapshot. Auto-restart (no snapshot_id)
    skips the bare "initial" snapshot and uses the "stop" snapshot, which carries
    the host's state.
    """
    host = None
    restarted_host = None
    try:
        host = initial_snapshot_provider.create_host(HostName("test-host"))
        host_id = host.id

        # we have to manually trigger the on_agent_created hook to create the initial snapshot (this is normally done automatically during the api::create_host call as a plugin callback)
        initial_snapshot_provider.on_agent_created(_UNUSED_AGENT, host)

        # Verify an initial snapshot was created
        snapshots = initial_snapshot_provider.list_snapshots(host)
        assert len(snapshots) == 1
        assert snapshots[0].name == "initial"

        # Write a marker AFTER the initial snapshot was taken. The marker is only
        # captured by the later "stop" snapshot, so its presence after restart
        # proves auto-restart restored the "stop" snapshot, not the bare "initial"
        # one (the assertions below would pass either way without this marker).
        marker = host.execute_idempotent_command("echo 'post-initial-work' > /tmp/resume_marker.txt")
        assert marker.success

        # Stop the host -- this creates the "stop" snapshot auto-restart resumes from.
        initial_snapshot_provider.stop_host(host)

        # Start it again without specifying a snapshot - should use the latest
        # resumable ("stop") snapshot, not the bare "initial" one.
        restarted_host = initial_snapshot_provider.start_host(host_id)

        # Verify the host was restarted with the same ID
        assert restarted_host.id == host_id

        # The marker survives only if the "stop" snapshot (not "initial") was restored.
        marker_result = restarted_host.execute_idempotent_command("cat /tmp/resume_marker.txt")
        assert marker_result.success
        assert "post-initial-work" in marker_result.stdout

    finally:
        if restarted_host:
            initial_snapshot_provider.destroy_host(restarted_host)
        elif host:
            initial_snapshot_provider.destroy_host(host)
        else:
            pass


# Flaky while MIND-477 is open: the volume read behind the resume waits out a
# storage 503 and the test then overruns its timeout.
@pytest.mark.flaky
@pytest.mark.acceptance
@pytest.mark.timeout(300)
def test_start_host_clears_stop_reason_on_resume(
    initial_snapshot_provider: ModalProviderInstance,
) -> None:
    """Resuming a stopped host clears stop_reason on the persisted record.

    stop_host records stop_reason=STOPPED. After start_host restores the host
    into a running sandbox, the persisted host record must have stop_reason back
    to None. Otherwise a resumed host that is later hard-killed would be
    mis-derived as PAUSED/STOPPED (never GC'd, wrongly shows a Resume control)
    instead of CRASHED.
    """
    host = None
    restarted_host = None
    try:
        host = initial_snapshot_provider.create_host(HostName("test-host"))
        host_id = host.id

        # Create a resumable ("stop") snapshot via a graceful stop.
        initial_snapshot_provider.on_agent_created(_UNUSED_AGENT, host)
        initial_snapshot_provider.stop_host(host)

        # After stop, the persisted record should carry stop_reason=STOPPED.
        stopped_record = initial_snapshot_provider._read_host_record(host_id, use_cache=False)
        assert stopped_record is not None
        assert stopped_record.certified_host_data.stop_reason == HostState.STOPPED.value

        # Resume from the latest resumable snapshot.
        restarted_host = initial_snapshot_provider.start_host(host_id)
        assert restarted_host.id == host_id

        # The persisted record must no longer report a stop_reason.
        resumed_record = initial_snapshot_provider._read_host_record(host_id, use_cache=False)
        assert resumed_record is not None
        assert resumed_record.certified_host_data.stop_reason is None

    finally:
        if restarted_host:
            initial_snapshot_provider.destroy_host(restarted_host)
        elif host:
            initial_snapshot_provider.destroy_host(host)
        else:
            pass


@pytest.mark.acceptance
@pytest.mark.timeout(180)
def test_get_host_not_found_raises_error(real_modal_provider: ModalProviderInstance) -> None:
    """Getting a non-existent host should raise HostNotFoundError."""
    fake_id = HostId.generate()
    with pytest.raises(HostNotFoundError):
        real_modal_provider.get_host(fake_id)


@pytest.mark.acceptance
@pytest.mark.timeout(180)
def test_get_host_by_name_not_found_raises_error(real_modal_provider: ModalProviderInstance) -> None:
    """Getting a non-existent host by name should raise HostNotFoundError."""
    with pytest.raises(HostNotFoundError):
        real_modal_provider.get_host(HostName("nonexistent-host"))


@pytest.mark.acceptance
@pytest.mark.flaky
@pytest.mark.timeout(300)
def test_restart_after_graceful_stop_without_initial_snapshot(
    real_modal_provider: ModalProviderInstance,
) -> None:
    """Host can restart after graceful stop even without initial snapshot.

    This tests scenario 2: is_snapshotted_after_create=False (the test default).
    When the host is stopped gracefully via stop_host(), a snapshot is created
    during the stop process, allowing the host to be restarted.
    """
    host = None
    restarted_host = None
    try:
        host = real_modal_provider.create_host(HostName("test-host"))
        host_id = host.id

        # Verify NO initial snapshot was created
        snapshots = real_modal_provider.list_snapshots(host)
        assert len(snapshots) == 0

        # Write a marker file to verify snapshot state
        result = host.execute_idempotent_command("echo 'before-stop' > /tmp/marker.txt")
        assert result.success

        # Graceful stop - should create a snapshot
        real_modal_provider.stop_host(host_id, create_snapshot=True)

        # Verify snapshot was created during stop
        snapshots = real_modal_provider.list_snapshots(host_id)
        assert len(snapshots) == 1
        assert snapshots[0].name == "stop"

        # Should be able to restart
        restarted_host = real_modal_provider.start_host(host_id)
        assert restarted_host.id == host_id

        # Verify the marker file exists (state was preserved)
        result = restarted_host.execute_idempotent_command("cat /tmp/marker.txt")
        assert result.success
        assert "before-stop" in result.stdout

    finally:
        if restarted_host:
            real_modal_provider.destroy_host(restarted_host)
        elif host:
            real_modal_provider.destroy_host(host)
        else:
            pass


# Flaky while MIND-351 and MIND-296 are open: Modal can refuse the CI identity access
# to resources it just created, or a process in the fresh sandbox can be killed
# with exit 137.
@pytest.mark.flaky
@pytest.mark.acceptance
@pytest.mark.timeout(180)
def test_restart_fails_after_hard_kill_without_initial_snapshot(
    real_modal_provider: ModalProviderInstance,
) -> None:
    """Host cannot restart after hard kill when no initial snapshot exists.

    This tests scenario 3: is_snapshotted_after_create=False (the test default) + hard kill.
    When the sandbox is terminated directly without stop_host() being called,
    no snapshot exists, and the host cannot be restarted.
    """
    host = None
    try:
        host = real_modal_provider.create_host(HostName("test-host"))
        host_id = host.id
        host_name = HostName("test-host")

        # Verify NO initial snapshot was created
        snapshots = real_modal_provider.list_snapshots(host)
        assert len(snapshots) == 0

        # Hard kill: directly terminate the sandbox without using stop_host
        sandbox = real_modal_provider._find_sandbox_by_host_id(host_id)
        assert sandbox is not None
        sandbox.terminate()
        real_modal_provider._uncache_sandbox(host_id, host_name)

        # Should fail to restart because no snapshots exist
        with pytest.raises(NoSnapshotsModalMngrError):
            real_modal_provider.start_host(host_id)

    finally:
        # Host record still exists on the volume, so clean up
        if host:
            real_modal_provider._delete_host_record(host.id)


# Dockerfile with all packages pre-installed for network-restricted tests.
# When --offline or restrictive --cidr-allowlist is used, the sandbox cannot
# apt-get install packages at runtime, so everything must be baked into the image.
_OFFLINE_DOCKERFILE_CONTENT = """\
FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends \
    openssh-server tmux curl rsync git jq ca-certificates xxd \
    && rm -rf /var/lib/apt/lists/*
"""


def _write_offline_dockerfile(tmp_path: Path) -> Path:
    """Write the pre-configured Dockerfile for network-restricted tests."""
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text(_OFFLINE_DOCKERFILE_CONTENT)
    return dockerfile


# Addressed literally, over plain HTTP, so that neither DNS nor TLS can affect the
# verdict: a CIDR allowlist governs which IPs a packet may reach, so resolving a name or
# validating a certificate only adds ways to fail for reasons unrelated to the allowlist.
_IN_RANGE_PROBE_IP: Final[str] = "1.1.1.1"
_OUT_OF_RANGE_PROBE_IP: Final[str] = "8.8.8.8"


def _curl_probe_command(ip: str, max_time_seconds: int) -> str:
    """Build a probe whose exit status reports whether traffic to ``ip`` was allowed.

    Modal blackholes traffic outside the allowlist rather than refusing it, so a blocked
    connection and a merely slow one both end as http_code 000. ``-S`` keeps curl's own
    account of which one happened on stderr, where a failing assertion prints it.
    """
    return f"curl -sS --max-time {max_time_seconds} -o /dev/null -w 'code=%{{http_code}}\\n' http://{ip}"


@pytest.mark.flaky
@pytest.mark.acceptance
@pytest.mark.timeout(180)
def test_cidr_allowlist_restricts_network_access(real_modal_provider: ModalProviderInstance, tmp_path: Path) -> None:
    """A sandbox created with --cidr-allowlist should block traffic to IPs outside the allowed ranges.

    Creates a sandbox allowing only 192.0.2.0/24 (TEST-NET-1, not routable), then
    verifies that an outbound HTTP request to a public IP fails.

    Uses a pre-built image because the sandbox cannot apt-get install packages
    when outbound network is restricted.
    """
    dockerfile = _write_offline_dockerfile(tmp_path)
    with created_host(
        real_modal_provider,
        HostName("test-cidr"),
        build_args=[f"--file={dockerfile}", "--cidr-allowlist=192.0.2.0/24"],
    ) as host:
        # curl to a public IP should fail because it's outside the allowlist
        result = host.execute_idempotent_command(
            "curl -s --max-time 5 -o /dev/null -w '%{http_code}' https://example.com || echo 'blocked'"
        )
        assert result.success
        assert "blocked" in result.stdout


# Flaky while MIND-634 is open: the new sandbox's liveness probe can hang with no
# deadline of its own.
@pytest.mark.flaky
@pytest.mark.acceptance
@pytest.mark.timeout(180)
def test_cidr_allowlist_allows_traffic_within_range(
    real_modal_provider: ModalProviderInstance, tmp_path: Path
) -> None:
    """A sandbox should reach an IP inside its --cidr-allowlist, and only that IP.

    The complement of test_cidr_allowlist_restricts_network_access: the allowlist is
    pinned to a single address and the same sandbox probes both that address and one
    outside the range. Probing both is what gives the allowed case its meaning -- if the
    allowlist were not enforced at all, the out-of-range probe would connect too.

    Uses a pre-built image because the sandbox cannot apt-get install packages when
    outbound network is restricted.
    """
    dockerfile = _write_offline_dockerfile(tmp_path)
    with created_host(
        real_modal_provider,
        HostName("test-cidr-allow"),
        build_args=[f"--file={dockerfile}", f"--cidr-allowlist={_IN_RANGE_PROBE_IP}/32"],
    ) as host:
        in_range = host.execute_idempotent_command(_curl_probe_command(_IN_RANGE_PROBE_IP, 10))
        assert in_range.success, in_range

        out_of_range = host.execute_idempotent_command(_curl_probe_command(_OUT_OF_RANGE_PROBE_IP, 5))
        assert "code=000" in out_of_range.stdout, out_of_range


@pytest.mark.flaky
@pytest.mark.acceptance
@pytest.mark.timeout(180)
def test_offline_blocks_all_network_access(real_modal_provider: ModalProviderInstance, tmp_path: Path) -> None:
    """A sandbox created with --offline should block all outbound network traffic.

    Uses an empty cidr_allowlist under the hood, which Modal interprets as
    'no CIDRs allowed' = block all outbound traffic.

    Uses a pre-built image because the sandbox cannot apt-get install packages
    when outbound network is blocked.
    """
    dockerfile = _write_offline_dockerfile(tmp_path)
    with created_host(
        real_modal_provider,
        HostName("test-offline"),
        build_args=[f"--file={dockerfile}", "--offline"],
    ) as host:
        # curl to a public IP should fail because all outbound traffic is blocked
        result = host.execute_idempotent_command(
            "curl -s --max-time 5 -o /dev/null -w '%{http_code}' https://example.com || echo 'blocked'"
        )
        assert result.success
        assert "blocked" in result.stdout


# Flaky: a fresh sandbox can fail to come online inside the provider's bring-up
# budget under CI's parallel fan-out (MIND-234).
@pytest.mark.acceptance
@pytest.mark.flaky
@pytest.mark.timeout(180)
def test_host_volume_is_symlinked_and_persists_data(real_modal_provider: ModalProviderInstance) -> None:
    """Host dir should be symlinked to the host volume, and data should persist on the volume."""
    with created_host(real_modal_provider, HostName("test-host-vol")) as host:
        # Verify /mngr is a symlink to /host_volume
        result = host.execute_idempotent_command("readlink /mngr")
        assert result.success
        assert "/host_volume" in result.stdout.strip()

        # Verify data written to /mngr lands on the volume
        result = host.execute_idempotent_command(
            "echo 'test data' > /mngr/test_file.txt && cat /host_volume/test_file.txt"
        )
        assert result.success
        assert "test data" in result.stdout

        # Verify the volume sync script is running
        result = host.execute_idempotent_command("test -f /mngr/commands/volume_sync.sh && echo 'exists'")
        assert result.success
        assert "exists" in result.stdout

        # Creating the sandbox resolves every volume it mounts, so the host volume
        # exists on Modal's control plane by the time create_host returns.
        assert real_modal_provider.get_volume_for_host(host) is not None


# Flaky: fresh-sandbox bring-up (MIND-234).
@pytest.mark.flaky
@pytest.mark.acceptance
@pytest.mark.timeout(300)
def test_host_volume_data_readable_via_volume_interface(real_modal_provider: ModalProviderInstance) -> None:
    """Data written inside the sandbox should be readable via the Volume interface from outside.

    Since Modal V2 volumes auto-commit writes, data written inside the sandbox
    should be visible via the Volume API from outside after a sync.
    """
    host = None
    try:
        host = real_modal_provider.create_host(HostName("test-vol-read"))

        # Write a known file and explicitly sync the volume
        write_result = host.execute_idempotent_command(
            "echo 'volume test content' > /mngr/volume_test.txt && sync /host_volume"
        )
        assert write_result.success, write_result.stderr

        host_volume = real_modal_provider.get_volume_for_host(host)
        assert host_volume is not None
        assert isinstance(host_volume, HostVolume)
        assert isinstance(host_volume.volume, ModalVolume)

        # Poll until the file is visible (auto-commit may take a moment)
        def file_is_readable() -> bool:
            try:
                content = host_volume.volume.read_file("/volume_test.txt")
                return b"volume test content" in content
            except FileNotFoundError:
                return False

        wait_for(file_is_readable, timeout=30.0, error_message="Volume file not visible after 30s")

    finally:
        if host:
            real_modal_provider.destroy_host(host)

            # Verify the volume is gone
            volume_after = real_modal_provider.get_volume_for_host(host.id)
            assert volume_after is None


# Wall-clock budget for the bulk upload itself (not host creation). rsync transfers
# 600 tiny files in a few seconds; a per-file SFTP upload would take ~0.7s/file (~400s),
# so this comfortably separates a single-rsync upload from a per-file regression while
# tolerating tunnel jitter.
_UPLOAD_BUDGET_SECONDS: Final[float] = 60.0


# Flaky: the fresh sandbox this test creates can accept TCP before sshd answers
# the handshake, so the connection fails outright ("No existing session") before
# the upload under test even starts -- the same fresh-sandbox sshd boot race its
# already-marked neighbours were marked for. The retry is a workaround for the
# race, not for the upload path this test guards.
@pytest.mark.flaky
@pytest.mark.acceptance
@pytest.mark.rsync
@pytest.mark.timeout(150)
def test_upload_deploy_files_handles_large_set_on_modal(
    real_modal_provider: ModalProviderInstance,
    tmp_path: Path,
) -> None:
    """Regression test for github issue 1825: a large deploy-file set must upload via one rsync.

    Uploading each deploy file through its own SFTP channel is a full round-trip over
    the Modal SSH tunnel (~0.7s/file measured), so a real user's ``~/.claude/plugins``
    tree (hundreds of files) would blow past the upload timeout or reset the connection
    ("Error reading SSH protocol banner"). The whole set must instead transfer with a
    single ``host.copy_local_directory`` (rsync) call.

    The real guard is the explicit ``_UPLOAD_BUDGET_SECONDS`` assertion on the upload
    call itself, decoupled from (variable) host-creation time: 600 files would take
    ~400s via a per-file path but only a few seconds via rsync. The mix of on-disk
    ``Path`` sources and in-memory string content exercises both staging branches; we
    then verify every file landed on the remote with the expected contents.
    """
    file_count = 600
    with created_host(real_modal_provider, HostName("rsync-deploy-test")) as host:
        home_result = host.execute_idempotent_command("echo $HOME")
        assert home_result.success
        remote_home = home_result.stdout.strip()

        # Pre-existing file in a target dir that is NOT in the upload set: the rsync
        # transfer must be additive (no --delete), so it must survive.
        sentinel = f"{remote_home}/.mngr/deploytest/sub0/preexisting.txt"
        host.execute_idempotent_command(f"mkdir -p {shlex.quote(remote_home)}/.mngr/deploytest/sub0")
        host.write_text_file(Path(sentinel), "do-not-delete")

        deploy_files: dict[Path, Path | str] = {}
        for i in range(file_count):
            dest = Path(f"~/.mngr/deploytest/sub{i % 20}/file_{i}.txt")
            if i % 2 == 0:
                source_file = tmp_path / f"src_{i}.txt"
                source_file.write_text(f"path-content-{i}")
                deploy_files[dest] = source_file
            else:
                deploy_files[dest] = f"str-content-{i}"

        start = time.monotonic()
        uploaded = _upload_deploy_files(host, deploy_files, remote_home)
        upload_elapsed = time.monotonic() - start
        assert uploaded == file_count
        assert upload_elapsed < _UPLOAD_BUDGET_SECONDS, (
            f"deploy-file upload took {upload_elapsed:.1f}s for {file_count} files "
            f"(budget {_UPLOAD_BUDGET_SECONDS:.0f}s) -- per-file-upload regression?"
        )

        # Every uploaded file plus the pre-existing sentinel must be present (rsync is
        # additive: the sentinel, absent from the upload set, must not be deleted).
        remote_dir = f"{remote_home}/.mngr/deploytest"
        count_result = host.execute_idempotent_command(f"find {shlex.quote(remote_dir)} -type f | wc -l")
        assert count_result.success
        assert int(count_result.stdout.strip()) == file_count + 1
        assert host.read_text_file(Path(sentinel)) == "do-not-delete"

        # Spot-check one Path-sourced and one string-sourced file's contents.
        assert host.read_text_file(Path(remote_home) / ".mngr/deploytest/sub0/file_0.txt") == "path-content-0"
        assert host.read_text_file(Path(remote_home) / ".mngr/deploytest/sub1/file_1.txt") == "str-content-1"
