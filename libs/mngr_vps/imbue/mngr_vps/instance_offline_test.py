"""Tests for the offline VPS provider subsystem (external HostStateStore mirror)."""

import threading
from collections.abc import Generator
from collections.abc import Mapping
from collections.abc import Sequence
from contextlib import contextmanager
from datetime import datetime
from datetime import timezone
from pathlib import Path
from typing import Any
from typing import Final
from typing import cast

import pytest
from paramiko import AuthenticationException
from pydantic import PrivateAttr

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.errors import HostAuthenticationError
from imbue.mngr.errors import HostConnectionError
from imbue.mngr.errors import HostCreationError
from imbue.mngr.errors import HostKeyMismatchError
from imbue.mngr.errors import HostNotFoundError
from imbue.mngr.errors import MngrError
from imbue.mngr.errors import PublishedPortUnsupportedError
from imbue.mngr.interfaces.data_types import CertifiedHostData
from imbue.mngr.interfaces.data_types import CommandResult
from imbue.mngr.interfaces.host import HostInterface
from imbue.mngr.interfaces.host import OuterHostInterface
from imbue.mngr.interfaces.volume import Volume
from imbue.mngr.interfaces.volume_test import InMemoryVolume
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import DiscoveredHost
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import HostName
from imbue.mngr.primitives import HostState
from imbue.mngr.primitives import PortProtocol
from imbue.mngr.primitives import ProviderBackendName
from imbue.mngr.primitives import ProviderInstanceName
from imbue.mngr.primitives import PublishedPortDeclaration
from imbue.mngr_vps.bare_realizer import BareRealizer
from imbue.mngr_vps.build_args import ParsedVpsBuildOptions
from imbue.mngr_vps.config import OfflineCapableVpsProviderConfig
from imbue.mngr_vps.config import VpsProviderConfig
from imbue.mngr_vps.docker_realizer import DockerRealizer
from imbue.mngr_vps.errors import VpsProvisioningError
from imbue.mngr_vps.host_setup import SCALED_RESERVE_VM_MEMORY_GUARD
from imbue.mngr_vps.host_setup import build_host_setup_steps
from imbue.mngr_vps.host_setup import expected_container_memory_cap_bytes
from imbue.mngr_vps.host_setup_test import _decode_remote_command
from imbue.mngr_vps.host_setup_test import _outer
from imbue.mngr_vps.host_setup_test import _stub
from imbue.mngr_vps.host_state_store import BucketHostStateStore
from imbue.mngr_vps.host_state_store import HostStateStore
from imbue.mngr_vps.host_state_store import NullHostDirBackend
from imbue.mngr_vps.host_state_store import StateBucket
from imbue.mngr_vps.host_store import VpsHostConfig
from imbue.mngr_vps.host_store import VpsHostRecord
from imbue.mngr_vps.host_store import VpsHostStore
from imbue.mngr_vps.host_store_test import _LocalFakeOuter
from imbue.mngr_vps.host_store_test import _make_local_connector
from imbue.mngr_vps.instance_offline import BucketHostDirBackend
from imbue.mngr_vps.instance_offline import OfflineCapableVpsProvider
from imbue.mngr_vps.instance_offline import _HOST_DIR_UPLOAD_CONCURRENCY
from imbue.mngr_vps.instance_offline import _write_files_concurrently
from imbue.mngr_vps.interfaces import HostRealizer
from imbue.mngr_vps.primitives import ISOLATION_TAG_KEY
from imbue.mngr_vps.primitives import IsolationMode
from imbue.mngr_vps.primitives import VpsInstanceId
from imbue.mngr_vps.published_ports import vps_published_endpoints
from imbue.mngr_vps.vps_client import ExternallyManagedVpsClient

# Shared cloud stop/start lifecycle: resume mirrors the record externally


class _MirrorCalled(Exception):
    """Raised by the test's mirror spy to capture the resumed record and stop
    ``start_host`` right after the external mirror -- before the heavily
    I/O-bound ``super().start_host`` placement restart, which is out of scope."""


class _FakeRealizer:
    """Minimal ``HostRealizer`` stand-in: only the two methods the resume path
    reaches before the mirror are implemented (the rest are never called here)."""

    def __init__(self, store: VpsHostStore) -> None:
        self._store = store

    def open_host_store(self, outer: OuterHostInterface, host_id: HostId) -> VpsHostStore:
        return self._store

    def host_dir_path_on_outer(self, host_id: HostId) -> Path:
        return Path("/srv") / host_id.get_uuid().hex / "host_dir"


class _CapturingHostStore:
    """``VpsHostStore`` stand-in that serves a seeded record and captures the write."""

    def __init__(self, record: VpsHostRecord) -> None:
        self._record = record
        self.written: VpsHostRecord | None = None

    def read_host_record(self) -> VpsHostRecord | None:
        return self._record

    def write_host_record(self, host_record: VpsHostRecord) -> None:
        self.written = host_record


class _ResumeMirrorProvider(OfflineCapableVpsProvider):
    """Concrete ``OfflineCapableVpsProvider`` that stubs the resume I/O boundary so
    a test can assert the *shared* ``start_host`` mirrors the resumed record."""

    _mirrored_record: VpsHostRecord | None = PrivateAttr(default=None)

    def _resume_cloud_instance(self, instance_id: VpsInstanceId) -> str:
        return "10.0.0.9"

    def _find_instance_for_host(self, host_id: HostId) -> dict[str, Any] | None:
        return {"id": "i-resume"}

    def _rebind_known_hosts_pre_connect(self, host_id: HostId, new_ip: str) -> None:
        pass

    def _rebind_known_hosts(self, record: VpsHostRecord, new_ip: str) -> None:
        pass

    def _wait_for_sshd_on_vps(self, vps_ip: str, timeout_seconds: float) -> None:
        pass

    @contextmanager
    def _make_outer_for_vps_ip(self, vps_ip: str, host_id: HostId) -> Generator[OuterHostInterface, None, None]:
        yield _LocalFakeOuter(id=HostId.generate(), connector=_make_local_connector())

    def _persist_host_record_externally(self, record: VpsHostRecord) -> None:
        self._mirrored_record = record
        raise _MirrorCalled

    # abstract hooks not exercised by the resume path under test
    @property
    def _state_store(self) -> HostStateStore:
        raise AssertionError("not exercised by this test")

    def _pause_cloud_instance(self, instance_id: VpsInstanceId) -> None:
        raise AssertionError("not exercised by this test")

    def _parse_build_args(self, build_args: Sequence[str] | None) -> ParsedVpsBuildOptions:
        raise AssertionError("not exercised by this test")

    def _offline_discovered_host_from_instance(self, instance: Mapping[str, Any]) -> DiscoveredHost | None:
        raise AssertionError("not exercised by this test")

    def _is_instance_offline(self, instance: Mapping[str, Any]) -> bool:
        raise AssertionError("not exercised by this test")


def test_offline_resume_mirrors_record_with_cleared_stop_reason(temp_mngr_ctx: MngrContext) -> None:
    """The shared ``OfflineCapableVpsProvider.start_host`` mirrors the resumed record externally.

    Regression guard for the bug where a per-provider ``start_host`` wrote the
    resumed record on-volume but skipped ``_persist_host_record_externally``,
    leaving the external (bucket) view reporting the just-resumed host as STOPPED.
    The shared base now does the on-volume write *and* the external mirror in one
    place; here we assert that on resume it clears ``stop_reason``, rewrites
    ``vps_ip``, and mirrors that same record. Every provider inherits this, so the
    mirror can no longer be dropped from one provider's copy.
    """
    host_id = HostId.generate()
    config = VpsHostConfig(vps_instance_id=VpsInstanceId("i-resume"), region="r", plan="p")
    certified = CertifiedHostData(
        host_id=str(host_id),
        host_name="resumed-host",
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        stop_reason=HostState.STOPPED.value,
    )
    store = _CapturingHostStore(VpsHostRecord(certified_host_data=certified, vps_ip=None, config=config))
    provider = _ResumeMirrorProvider(
        name=ProviderInstanceName("offline-test"),
        host_dir=temp_mngr_ctx.config.default_host_dir,
        mngr_ctx=temp_mngr_ctx,
        config=VpsProviderConfig(backend=ProviderBackendName("offline-test")),
        vps_client=ExternallyManagedVpsClient(),
    )
    provider._realizer_cache = {IsolationMode.CONTAINER: cast(HostRealizer, _FakeRealizer(cast(VpsHostStore, store)))}

    with pytest.raises(_MirrorCalled):
        provider.start_host(host_id)

    # The resumed record was written on-volume and then mirrored externally -- both
    # with stop_reason cleared and the fresh vps_ip.
    assert store.written is not None
    assert store.written.certified_host_data.stop_reason is None
    assert store.written.vps_ip == "10.0.0.9"
    assert provider._mirrored_record is store.written


def test_offline_resume_moves_published_endpoints_to_the_fresh_address(temp_mngr_ctx: MngrContext) -> None:
    """A resume on an ephemeral-IP cloud answers a fresh address; the published endpoints are reachable
    at the VM's address, so the resumed record names the new one beside ``vps_ip``."""
    host_id = HostId.generate()
    declaration = PublishedPortDeclaration(guest_port=59000, protocol=PortProtocol.UDP)
    config = VpsHostConfig(
        vps_instance_id=VpsInstanceId("i-resume"), region="r", plan="p", published_ports=(declaration,)
    )
    certified = CertifiedHostData(
        host_id=str(host_id),
        host_name="resumed-host",
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        stop_reason=HostState.STOPPED.value,
        published_endpoints=tuple(vps_published_endpoints("10.0.0.1", (declaration,))),
    )
    store = _CapturingHostStore(VpsHostRecord(certified_host_data=certified, vps_ip=None, config=config))
    provider = _ResumeMirrorProvider(
        name=ProviderInstanceName("offline-test"),
        host_dir=temp_mngr_ctx.config.default_host_dir,
        mngr_ctx=temp_mngr_ctx,
        config=VpsProviderConfig(backend=ProviderBackendName("offline-test")),
        vps_client=ExternallyManagedVpsClient(),
    )
    provider._realizer_cache = {IsolationMode.CONTAINER: cast(HostRealizer, _FakeRealizer(cast(VpsHostStore, store)))}

    with pytest.raises(_MirrorCalled):
        provider.start_host(host_id)

    assert store.written is not None
    assert store.written.vps_ip == "10.0.0.9"
    assert store.written.certified_host_data.published_endpoints == tuple(
        vps_published_endpoints("10.0.0.9", (declaration,))
    )


class _HostKeyWaitProvider(_ResumeMirrorProvider):
    """Records the resume readiness-wait sequence so a test can assert the resume
    path waits for the *expected* host key (not just any sshd) before connecting."""

    _calls: list[str] = PrivateAttr(default_factory=list)
    _expected_key_arg: str | None = PrivateAttr(default=None)

    def _wait_for_sshd_on_vps(self, vps_ip: str, timeout_seconds: float) -> None:
        self._calls.append("wait_sshd")

    def _wait_for_expected_host_key(self, vps_ip: str, expected_host_public_key: str, timeout_seconds: float) -> None:
        self._calls.append("wait_host_key")
        self._expected_key_arg = expected_host_public_key

    @contextmanager
    def _make_outer_for_vps_ip(self, vps_ip: str, host_id: HostId) -> Generator[OuterHostInterface, None, None]:
        self._calls.append("open_outer")
        yield _LocalFakeOuter(id=HostId.generate(), connector=_make_local_connector())


def test_offline_resume_waits_for_expected_host_key_before_connecting(temp_mngr_ctx: MngrContext) -> None:
    """Resume must poll for mngr's *exact* VPS host key (port 22) before the strict connect.

    Regression guard for the GCP-bare resume failure: GCP's GCE startup-script
    re-runs on every boot and ``systemctl restart ssh``s partway through, so a
    plain ``wait_for_sshd`` (any-key handshake) can return while sshd is about to
    be restarted, and the strict-checked connect then hits a refused/mismatched
    port 22. The shared base now mirrors create's host-key wait on resume -- after
    ``_wait_for_sshd_on_vps`` and before ``_make_outer_for_vps_ip`` -- using the VPS
    host public key (port 22's key, which is the bare agent endpoint). Cloud-init
    backends inherit the no-op default, so they return on the first poll.
    """
    host_id = HostId.generate()
    config = VpsHostConfig(vps_instance_id=VpsInstanceId("i-resume"), region="r", plan="p")
    certified = CertifiedHostData(
        host_id=str(host_id),
        host_name="resumed-host",
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        stop_reason=HostState.STOPPED.value,
    )
    store = _CapturingHostStore(VpsHostRecord(certified_host_data=certified, vps_ip=None, config=config))
    provider = _HostKeyWaitProvider(
        name=ProviderInstanceName("offline-test"),
        host_dir=temp_mngr_ctx.config.default_host_dir,
        mngr_ctx=temp_mngr_ctx,
        config=VpsProviderConfig(backend=ProviderBackendName("offline-test")),
        vps_client=ExternallyManagedVpsClient(),
    )
    provider._realizer_cache = {IsolationMode.CONTAINER: cast(HostRealizer, _FakeRealizer(cast(VpsHostStore, store)))}
    # Materialize this host's per-host VPS host key, as create would have, so resume
    # has a key to wait for (resume reads the per-host key for this host_id).
    expected_vps_host_key = provider._get_vps_host_keypair(host_id)[1]

    with pytest.raises(_MirrorCalled):
        provider.start_host(host_id)

    # The host-key wait happens, after the sshd wait and before the strict connect.
    assert provider._calls == ["wait_sshd", "wait_host_key", "open_outer"]
    # It waits for mngr's locally-held VPS host public key (the key sshd serves on
    # port 22 -- the bare agent endpoint), not a record/account-sourced value.
    assert provider._expected_key_arg == expected_vps_host_key


# Instance-marker realizer selection (discover/connect a bare host with the
# right realizer before any on-host store is opened)


class _MarkerProvider(OfflineCapableVpsProvider):
    """Offline provider whose cached instance listing is supplied directly, so a
    test can assert the realizer is selected from the instance ``mngr-isolation``
    marker (no SSH) -- the path that makes a bare host discoverable."""

    _instances: list[dict[str, Any]] = PrivateAttr(default_factory=list)

    @property
    def _state_store(self) -> HostStateStore:
        raise AssertionError("not exercised by this test")

    def _pause_cloud_instance(self, instance_id: VpsInstanceId) -> None:
        raise AssertionError("not exercised by this test")

    def _resume_cloud_instance(self, instance_id: VpsInstanceId) -> str:
        raise AssertionError("not exercised by this test")

    def _parse_build_args(self, build_args: Sequence[str] | None) -> ParsedVpsBuildOptions:
        raise AssertionError("not exercised by this test")

    def _offline_discovered_host_from_instance(self, instance: Mapping[str, Any]) -> DiscoveredHost | None:
        raise AssertionError("not exercised by this test")

    def _is_instance_offline(self, instance: Mapping[str, Any]) -> bool:
        raise AssertionError("not exercised by this test")

    def _fetch_provider_instances(self) -> list[dict[str, Any]]:
        return self._instances


def _marker_provider(temp_mngr_ctx: MngrContext, instances: list[dict[str, Any]]) -> _MarkerProvider:
    provider = _MarkerProvider(
        name=ProviderInstanceName("offline-test"),
        host_dir=temp_mngr_ctx.config.default_host_dir,
        # The provider config defaults to CONTAINER isolation; the whole point is
        # that an existing bare host is still reached via the bare realizer.
        config=VpsProviderConfig(backend=ProviderBackendName("offline-test")),
        mngr_ctx=temp_mngr_ctx,
        vps_client=ExternallyManagedVpsClient(),
    )
    provider._instances = instances
    return provider


def test_realizer_for_host_id_picks_bare_from_isolation_none_marker(temp_mngr_ctx: MngrContext) -> None:
    """Discovery probes a bare host's VPS with the BARE realizer when its instance
    carries ``mngr-isolation=none`` -- even though the provider config defaults to
    CONTAINER.

    This is the core fix for the connect/discovery bug: ``_read_records_from_vps``
    has only the listing entry (not yet the record), so it resolves the realizer
    from the instance's marker via ``_realizer_for_host_id``. Without this a bare
    host probed by the default container realizer finds no container and is
    invisible. Asserting the realizer type AND its port-22 endpoint captures the
    exact wrong behavior.
    """
    host_id = HostId.generate()
    instances = [
        {"id": "i-bare", "main_ip": "10.0.0.5", "tags": [f"mngr-host-id={host_id}", f"{ISOLATION_TAG_KEY}=none"]}
    ]
    provider = _marker_provider(temp_mngr_ctx, instances)
    # The create-time default realizer is unchanged (still the container one).
    assert isinstance(provider._realizer, DockerRealizer)
    realizer = provider._realizer_for_host_id(host_id)
    assert isinstance(realizer, BareRealizer)


def test_realizer_for_host_id_picks_container_from_isolation_container_marker(temp_mngr_ctx: MngrContext) -> None:
    """An instance marked ``mngr-isolation=container`` probes with the container realizer."""
    host_id = HostId.generate()
    instances = [
        {"id": "i-ctr", "main_ip": "10.0.0.6", "tags": [f"mngr-host-id={host_id}", f"{ISOLATION_TAG_KEY}=container"]}
    ]
    provider = _marker_provider(temp_mngr_ctx, instances)
    realizer = provider._realizer_for_host_id(host_id)
    assert isinstance(realizer, DockerRealizer)


def test_realizer_for_host_id_defaults_untagged_instance_to_container(temp_mngr_ctx: MngrContext) -> None:
    """A pre-marker instance (no ``mngr-isolation`` tag) defaults to the container realizer.

    Backward-compat guard: hosts created before the marker existed were all
    container placements, so an absent marker preserves the prior behavior.
    """
    host_id = HostId.generate()
    instances = [{"id": "i-old", "main_ip": "10.0.0.7", "tags": [f"mngr-host-id={host_id}"]}]
    provider = _marker_provider(temp_mngr_ctx, instances)
    realizer = provider._realizer_for_host_id(host_id)
    assert isinstance(realizer, DockerRealizer)


def test_realizer_for_host_id_falls_back_to_create_time_realizer_for_unknown_host(
    temp_mngr_ctx: MngrContext,
) -> None:
    """A host id not in the listing (e.g. a just-created host) uses the create-time realizer."""
    provider = _marker_provider(temp_mngr_ctx, instances=[])
    assert provider._realizer_for_host_id(HostId.generate()) is provider._realizer


def test_realizer_for_host_id_raises_mngr_error_on_corrupt_marker(temp_mngr_ctx: MngrContext) -> None:
    """A corrupt ``mngr-isolation`` marker raises an ``MngrError`` (not a bare ``ValueError``).

    The marker is an account-writable tag, so a corrupt value is a realistic input.
    Discovery's per-VPS error isolation only catches ``MngrError``; if marker parsing
    leaked a bare ``ValueError`` it would escape that handling and abort the whole
    discovery sweep, dropping every other VPS's hosts. Asserting ``MngrError`` here
    pins the failure into the family that per-VPS degradation handles.
    """
    host_id = HostId.generate()
    instances = [
        {"id": "i-bad", "main_ip": "10.0.0.8", "tags": [f"mngr-host-id={host_id}", f"{ISOLATION_TAG_KEY}=gvisor"]}
    ]
    provider = _marker_provider(temp_mngr_ctx, instances)
    with pytest.raises(MngrError):
        provider._realizer_for_host_id(host_id)


def test_list_provider_vps_entries_pairs_reachable_instances_with_their_host_ids(
    temp_mngr_ctx: MngrContext,
) -> None:
    """The shared listing yields one entry per instance with an IP and a parseable host-id tag.

    Discovery opens each VPS with that host's own key, so an instance without a
    usable host id (missing or a non-HostId value) has nothing to open it with
    and is skipped; a stopped instance with no IP is skipped as before.
    """
    host_a, host_b = HostId.generate(), HostId.generate()
    instances = [
        {"id": "i-a", "main_ip": "10.0.0.1", "tags": [f"mngr-host-id={host_a}"]},
        {"id": "i-b", "main_ip": "10.0.0.2", "tags": [f"mngr-host-id={host_b}"]},
        {"id": "i-no-ip", "main_ip": "", "tags": [f"mngr-host-id={HostId.generate()}"]},
        {"id": "i-untagged", "main_ip": "10.0.0.3", "tags": ["mngr-provider=offline-test"]},
        {"id": "i-garbage", "main_ip": "10.0.0.4", "tags": ["mngr-host-id=not-a-host-id"]},
    ]
    provider = _marker_provider(temp_mngr_ctx, instances)

    entries = provider._list_provider_vps_entries()

    assert [(entry.hostname, entry.host_id) for entry in entries] == [("10.0.0.1", host_a), ("10.0.0.2", host_b)]


# Post-finalize idle-watcher invariant (_on_host_finalized)


class _FinalizeProvider(_MarkerProvider):
    """Drives ``_on_host_finalized``: the host-record presence is injected and the
    idle-watcher install is recorded rather than run (so no SSH happens)."""

    _record: VpsHostRecord | None = PrivateAttr(default=None)
    _watcher_installed: bool = PrivateAttr(default=False)

    def _find_host_record(self, host: HostId | HostName) -> VpsHostRecord | None:
        return self._record

    def _install_idle_watcher(self, *, host_id: HostId, vps_ip: str) -> None:
        self._watcher_installed = True


def _finalize_provider(temp_mngr_ctx: MngrContext, isolation: IsolationMode) -> _FinalizeProvider:
    return _FinalizeProvider(
        name=ProviderInstanceName("offline-test"),
        host_dir=temp_mngr_ctx.config.default_host_dir,
        config=VpsProviderConfig(backend=ProviderBackendName("offline-test"), isolation=isolation),
        mngr_ctx=temp_mngr_ctx,
        vps_client=ExternallyManagedVpsClient(),
    )


def _record_with_config(host_id: HostId) -> VpsHostRecord:
    return VpsHostRecord(
        certified_host_data=CertifiedHostData(
            host_id=str(host_id),
            host_name="finalize-host",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        ),
        vps_ip="10.0.0.1",
        config=VpsHostConfig(vps_instance_id=VpsInstanceId("i-finalize"), region="r", plan="p"),
    )


def test_on_host_finalized_raises_when_record_missing_blocks_watcher(temp_mngr_ctx: MngrContext) -> None:
    """A missing host record at post-finalize, when the idle watcher is due (a container
    placement that cannot stop its own host), is a broken invariant -- the record was
    just made durable. ``_on_host_finalized`` must raise (failing create, whose cleanup
    tears the VPS back down) rather than silently skip the watcher and ship a host that
    can never auto-stop on idle.
    """
    provider = _finalize_provider(temp_mngr_ctx, IsolationMode.CONTAINER)
    assert not provider._realizer.idle_shutdown_stops_host
    provider._record = None
    with pytest.raises(HostCreationError):
        provider._on_host_finalized(host_id=HostId.generate(), vps_ip="10.0.0.1")
    assert not provider._watcher_installed


def test_on_host_finalized_installs_watcher_when_record_present(temp_mngr_ctx: MngrContext) -> None:
    """With the record durable, finalize proceeds to install the watcher (no raise)."""
    provider = _finalize_provider(temp_mngr_ctx, IsolationMode.CONTAINER)
    host_id = HostId.generate()
    provider._record = _record_with_config(host_id)
    provider._on_host_finalized(host_id=host_id, vps_ip="10.0.0.1")
    assert provider._watcher_installed


def test_on_host_finalized_skips_record_check_for_self_stopping_placement(temp_mngr_ctx: MngrContext) -> None:
    """A bare placement self-stops on idle, so no host-side watcher is installed and the
    record invariant does not apply -- a missing record there must not fail finalize.
    """
    provider = _finalize_provider(temp_mngr_ctx, IsolationMode.NONE)
    assert provider._realizer.idle_shutdown_stops_host
    provider._record = None
    provider._on_host_finalized(host_id=HostId.generate(), vps_ip="10.0.0.1")
    assert not provider._watcher_installed


# rename_host re-mirrors the cheap host-name identity (_remirror_host_name)


class _RenameProvider(_MarkerProvider):
    """Captures the ``_remirror_host_name`` call ``rename_host`` makes, and stubs
    ``get_host`` so the rename path needs no reachable host."""

    _record: VpsHostRecord | None = PrivateAttr(default=None)
    _remirror_calls: list[tuple[str, str]] = PrivateAttr(default_factory=list)

    def _find_host_record(self, host: HostId | HostName) -> VpsHostRecord | None:
        return self._record

    def _remirror_host_name(self, host_record: VpsHostRecord, name: HostName) -> None:
        self._remirror_calls.append((host_record.certified_host_data.host_id, str(name)))

    def get_host(self, host: HostId | HostName) -> HostInterface:
        return cast(HostInterface, object())


def test_rename_host_remirrors_updated_name(temp_mngr_ctx: MngrContext) -> None:
    """rename_host re-stamps the cheap host-name identity (via _remirror_host_name) with
    the NEW name, so a renamed-then-stopped host stops listing under its old name. A
    stopped record (vps_ip=None) is used so the rename needs no reachable volume.
    """
    provider = _RenameProvider(
        name=ProviderInstanceName("offline-test"),
        host_dir=temp_mngr_ctx.config.default_host_dir,
        config=VpsProviderConfig(backend=ProviderBackendName("offline-test")),
        mngr_ctx=temp_mngr_ctx,
        vps_client=ExternallyManagedVpsClient(),
    )
    host_id = HostId.generate()
    provider._record = VpsHostRecord(
        certified_host_data=CertifiedHostData(
            host_id=str(host_id),
            host_name="oldname",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
            stop_reason=HostState.STOPPED.value,
        ),
        vps_ip=None,
        config=VpsHostConfig(vps_instance_id=VpsInstanceId("i-rename"), region="r", plan="p"),
    )
    provider.rename_host(host_id, HostName("newname"))
    assert provider._remirror_calls == [(str(host_id), "newname")]


# Shared tag-based offline discovery default (_offline_discovered_host_from_instance)


class _TagDiscoveryProvider(_MarkerProvider):
    """Exercises the base ``_offline_discovered_host_from_instance`` over a custom name-tag key."""

    def _offline_discovered_host_from_instance(self, instance: Mapping[str, Any]) -> DiscoveredHost | None:
        return OfflineCapableVpsProvider._offline_discovered_host_from_instance(self, instance)

    def _host_name_tag_key(self) -> str:
        return "DisplayName"


def test_offline_discovered_host_from_instance_default_uses_name_tag_hook(temp_mngr_ctx: MngrContext) -> None:
    """The shared default reads the host id and the ``_host_name_tag_key()`` name tag (mngr- stripped)."""
    provider = _TagDiscoveryProvider(
        name=ProviderInstanceName("offline-test"),
        host_dir=temp_mngr_ctx.config.default_host_dir,
        config=VpsProviderConfig(backend=ProviderBackendName("offline-test")),
        mngr_ctx=temp_mngr_ctx,
        vps_client=ExternallyManagedVpsClient(),
    )
    host_id = HostId.generate()
    instance = {"id": "i-1", "tags": [f"mngr-host-id={host_id}", "DisplayName=mngr-myhost"]}
    discovered = provider._offline_discovered_host_from_instance(instance)
    assert discovered is not None
    assert discovered.host_id == host_id
    assert str(discovered.host_name) == "myhost"
    assert discovered.host_state == HostState.STOPPED


def test_offline_discovered_host_from_instance_default_returns_none_without_host_id(
    temp_mngr_ctx: MngrContext,
) -> None:
    """An instance with no ``mngr-host-id`` tag is not a mngr host (returns None)."""
    provider = _TagDiscoveryProvider(
        name=ProviderInstanceName("offline-test"),
        host_dir=temp_mngr_ctx.config.default_host_dir,
        config=VpsProviderConfig(backend=ProviderBackendName("offline-test")),
        mngr_ctx=temp_mngr_ctx,
        vps_client=ExternallyManagedVpsClient(),
    )
    assert provider._offline_discovered_host_from_instance({"id": "i-2", "tags": ["DisplayName=mngr-x"]}) is None


# Shared bucket-store / host_dir-backend selection helpers


class _FakeStateBucket:
    """``StateBucket`` Protocol stand-in (structurally satisfies it; no method is exercised here)."""

    def write_host_record_json(self, host_id: HostId, record_json: str) -> None:
        raise AssertionError("not exercised")

    def read_host_record_json(self, host_id: HostId) -> str | None:
        raise AssertionError("not exercised")

    def write_agent_record(self, host_id: HostId, agent_id: str, data: Mapping[str, object]) -> None:
        raise AssertionError("not exercised")

    def list_agent_records(self, host_id: HostId) -> list[dict]:
        raise AssertionError("not exercised")

    def remove_agent_record(self, host_id: HostId, agent_id: str) -> None:
        raise AssertionError("not exercised")

    def delete_host_state(self, host_id: HostId) -> None:
        raise AssertionError("not exercised")

    def host_dir_prefix_has_objects(self, host_id: HostId) -> bool:
        raise AssertionError("not exercised")

    def volume_for_host(self, host_id: HostId) -> Volume:
        raise AssertionError("not exercised")


def test_select_bucket_store_builds_bucket_store_when_present(temp_mngr_ctx: MngrContext) -> None:
    """``_select_bucket_store`` wraps a present bucket in a ``BucketHostStateStore`` with the label."""
    provider = _marker_provider(temp_mngr_ctx, instances=[])
    bucket = cast(StateBucket, _FakeStateBucket())
    store = provider._select_bucket_store(bucket, store_label="Test state bucket", prepare_command="mngr test prepare")
    assert isinstance(store, BucketHostStateStore)
    assert store.bucket is bucket
    assert store.bucket_label == "Test state bucket"


def test_select_bucket_store_raises_actionable_error_when_absent(temp_mngr_ctx: MngrContext) -> None:
    """A ``None`` bucket raises the actionable prepare-pointer error (the bucket is required)."""
    provider = _marker_provider(temp_mngr_ctx, instances=[])
    with pytest.raises(MngrError, match="mngr test prepare"):
        provider._select_bucket_store(None, store_label="Test state bucket", prepare_command="mngr test prepare")


def test_select_bucket_host_dir_backend_is_bucket_backed_when_enabled_and_present(
    temp_mngr_ctx: MngrContext,
) -> None:
    """Enabled + a present bucket selects the bucket-backed host_dir backend bound to that bucket."""
    provider = _marker_provider(temp_mngr_ctx, instances=[])
    bucket = cast(StateBucket, _FakeStateBucket())
    backend = provider._select_bucket_host_dir_backend(bucket, enabled=True)
    assert isinstance(backend, BucketHostDirBackend)
    assert backend.bucket is bucket
    assert backend.provider is provider


def test_select_bucket_host_dir_backend_is_null_when_disabled(temp_mngr_ctx: MngrContext) -> None:
    """The feature flag off selects the no-op backend even when a bucket is present."""
    provider = _marker_provider(temp_mngr_ctx, instances=[])
    bucket = cast(StateBucket, _FakeStateBucket())
    assert isinstance(provider._select_bucket_host_dir_backend(bucket, enabled=False), NullHostDirBackend)


def test_select_bucket_host_dir_backend_is_null_when_no_bucket(temp_mngr_ctx: MngrContext) -> None:
    """No bucket selects the no-op backend even when the feature flag is on."""
    provider = _marker_provider(temp_mngr_ctx, instances=[])
    assert isinstance(provider._select_bucket_host_dir_backend(None, enabled=True), NullHostDirBackend)


# Shared known_hosts add helper (resume rebind)


def test_add_known_hosts_for_ip_adds_both_endpoints(temp_mngr_ctx: MngrContext) -> None:
    """Both keys present: the VPS (port 22) and container (config port) endpoints are added."""
    provider = _marker_provider(temp_mngr_ctx, instances=[])
    provider._add_known_hosts_for_ip(
        "10.0.0.5",
        host_id=HostId.generate(),
        vps_public_key="ssh-ed25519 AAAAVPS",
        container_public_key="ssh-ed25519 AAAACTR",
    )
    vps_lines = provider._vps_known_hosts_path().read_text()
    container_lines = provider._container_known_hosts_path().read_text()
    assert "10.0.0.5 ssh-ed25519 AAAAVPS" in vps_lines
    assert f"[10.0.0.5]:{provider.config.container_ssh_port} ssh-ed25519 AAAACTR" in container_lines


def test_add_known_hosts_for_ip_skips_endpoint_with_absent_key(temp_mngr_ctx: MngrContext) -> None:
    """An absent (None) key skips that endpoint and leaves its known_hosts file untouched."""
    provider = _marker_provider(temp_mngr_ctx, instances=[])
    provider._add_known_hosts_for_ip(
        "10.0.0.6", host_id=HostId.generate(), vps_public_key="ssh-ed25519 AAAAVPS", container_public_key=None
    )
    assert "10.0.0.6 ssh-ed25519 AAAAVPS" in provider._vps_known_hosts_path().read_text()
    assert not provider._container_known_hosts_path().exists()


# Concurrent host_dir capture upload (_write_files_concurrently)


def test_write_files_concurrently_overlaps_writers_and_persists_all_files() -> None:
    """All files land regardless of chunking, and the per-file writes genuinely overlap."""
    file_count = _HOST_DIR_UPLOAD_CONCURRENCY * 3 + 1
    files = {f"projects/repo/.git/objects/{i:04d}": f"obj-{i}".encode() for i in range(file_count)}
    worker_count = min(_HOST_DIR_UPLOAD_CONCURRENCY, file_count)
    lock = threading.Lock()
    written: dict[str, bytes] = {}
    # Every worker must rendezvous at the barrier before any proceeds, so the upload
    # completes only if the workers truly run concurrently; a serialized
    # implementation would block the first worker forever and time out here.
    barrier = threading.Barrier(worker_count, timeout=30)

    class _BarrierVolume(InMemoryVolume):
        def write_files(self, file_contents_by_path: Mapping[str, bytes]) -> None:
            barrier.wait()
            with lock:
                written.update(file_contents_by_path)

    _write_files_concurrently(_BarrierVolume(), files)

    assert written == files


def test_write_files_concurrently_empty_is_a_noop() -> None:
    """An empty mapping writes nothing and spawns no workers."""
    volume = InMemoryVolume()
    _write_files_concurrently(volume, {})
    assert volume.files == {}


def test_write_files_concurrently_surfaces_worker_failure() -> None:
    """A failure in any worker propagates out of the concurrent upload."""
    files: dict[str, bytes] = {f"f{i}": b"x" for i in range(_HOST_DIR_UPLOAD_CONCURRENCY * 2)}
    files["dir/boom"] = b"x"

    class _FailingVolume(InMemoryVolume):
        def write_files(self, file_contents_by_path: Mapping[str, bytes]) -> None:
            if any("boom" in path for path in file_contents_by_path):
                raise MngrError("upload failed")
            self.files.update(file_contents_by_path)

    with pytest.raises(MngrError, match="upload failed"):
        _write_files_concurrently(_FailingVolume(), files)


def test_validate_published_ports_for_create_refuses_a_port_the_firewall_was_not_prepared_for(
    temp_mngr_ctx: MngrContext,
) -> None:
    configured = _MarkerProvider(
        name=ProviderInstanceName("offline-test"),
        host_dir=temp_mngr_ctx.config.default_host_dir,
        config=OfflineCapableVpsProviderConfig(
            backend=ProviderBackendName("offline-test"), firewall_published_ports=("59000/udp",)
        ),
        mngr_ctx=temp_mngr_ctx,
        vps_client=ExternallyManagedVpsClient(),
    )

    configured._validate_published_ports_for_create(
        [PublishedPortDeclaration(guest_port=59000, protocol=PortProtocol.UDP)]
    )
    with pytest.raises(PublishedPortUnsupportedError, match="59000/tcp.*mngr offline-test prepare"):
        configured._validate_published_ports_for_create(
            [PublishedPortDeclaration(guest_port=59000, protocol=PortProtocol.TCP)]
        )


# A host the cloud lists as up but that does not answer over SSH


class _InMemoryHostStateStore(HostStateStore):
    """``HostStateStore`` kept in memory, standing in for a bucket or instance metadata."""

    host_record_by_host_id: dict[HostId, VpsHostRecord] = {}
    agent_records_by_host_id: dict[HostId, dict[str, dict]] = {}

    def persist_host_record(self, record: VpsHostRecord) -> None:
        self.host_record_by_host_id[HostId(record.certified_host_data.host_id)] = record

    def delete_host_state(self, host_id: HostId) -> None:
        self.host_record_by_host_id.pop(host_id, None)
        self.agent_records_by_host_id.pop(host_id, None)

    def persist_agent_record(self, host_id: HostId, agent_id: str, agent_data: Mapping[str, object]) -> None:
        self.agent_records_by_host_id.setdefault(host_id, {})[agent_id] = dict(agent_data)

    def remove_agent_record(self, host_id: HostId, agent_id: str) -> None:
        self.agent_records_by_host_id.get(host_id, {}).pop(agent_id, None)

    def list_agent_records(self, host_id: HostId) -> list[dict]:
        return list(self.agent_records_by_host_id.get(host_id, {}).values())

    def read_host_record(self, host_id: HostId) -> VpsHostRecord | None:
        return self.host_record_by_host_id.get(host_id)


class _SshDeadProvider(_MarkerProvider):
    """Offline provider whose VPSes never yield a connection, with its state mirrored in memory.

    The outer connection resolves the host's key first, as the real one does, so a
    host this machine holds no key for fails on the key rather than on the wire.
    """

    _store: _InMemoryHostStateStore = PrivateAttr(default_factory=_InMemoryHostStateStore)
    _paused_instance_ids: list[VpsInstanceId] = PrivateAttr(default_factory=list)
    _connection_error: HostConnectionError = PrivateAttr(
        default_factory=lambda: HostConnectionError("Failed to connect to host: timed out")
    )

    @property
    def _state_store(self) -> HostStateStore:
        return self._store

    def _offline_discovered_host_from_instance(self, instance: Mapping[str, Any]) -> DiscoveredHost | None:
        return OfflineCapableVpsProvider._offline_discovered_host_from_instance(self, instance)

    def _is_instance_offline(self, instance: Mapping[str, Any]) -> bool:
        return instance.get("state") == "stopped"

    def _pause_cloud_instance(self, instance_id: VpsInstanceId) -> None:
        self._paused_instance_ids.append(instance_id)

    @contextmanager
    def _make_outer_for_vps_ip(self, vps_ip: str, host_id: HostId) -> Generator[OuterHostInterface, None, None]:
        self._resolve_vps_ssh_keypair(host_id)
        if vps_ip:
            raise self._connection_error
        yield _LocalFakeOuter(id=HostId.generate(), connector=_make_local_connector())


_MIRRORED_INSTANCE_ID: Final[VpsInstanceId] = VpsInstanceId("i-0c2f9a41d7")
_MIRRORED_VPS_IP: Final[str] = "203.0.113.9"


def _instance(host_id: HostId, *, state: str) -> dict[str, Any]:
    """The listing entry of the mirrored host's instance; only a running one has an address."""
    return {
        "id": str(_MIRRORED_INSTANCE_ID),
        "main_ip": _MIRRORED_VPS_IP if state == "running" else "",
        "state": state,
        "tags": [f"mngr-host-id={host_id}", "Name=mngr-myhost"],
    }


def _ssh_dead_provider_with_mirrored_host(
    temp_mngr_ctx: MngrContext, host_id: HostId, *, instance_state: str, is_key_held: bool = True
) -> _SshDeadProvider:
    """An SSH-dead provider listing one instance, its host record and one agent mirrored as a create leaves them."""
    provider = _SshDeadProvider(
        name=ProviderInstanceName("offline-test"),
        host_dir=temp_mngr_ctx.config.default_host_dir,
        config=VpsProviderConfig(backend=ProviderBackendName("offline-test")),
        mngr_ctx=temp_mngr_ctx,
        vps_client=ExternallyManagedVpsClient(),
    )
    provider._instances = [_instance(host_id, state=instance_state)]
    if is_key_held:
        provider._mint_vps_ssh_keypair(host_id)
    provider._store.persist_host_record(
        VpsHostRecord(
            certified_host_data=CertifiedHostData(
                host_id=str(host_id),
                host_name="myhost",
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            ),
            vps_ip=_MIRRORED_VPS_IP,
            config=VpsHostConfig(vps_instance_id=_MIRRORED_INSTANCE_ID, region="r", plan="p"),
        )
    )
    agent_id = AgentId.generate()
    provider._store.persist_agent_record(host_id, str(agent_id), {"id": str(agent_id), "name": "system-services"})
    return provider


def _cache_mirrored_record(provider: _SshDeadProvider, host_id: HostId) -> None:
    """Leave the host's record cached, as a read made while its VPS still answered does."""
    mirrored_record = provider._store.read_host_record(host_id)
    assert mirrored_record is not None
    provider._host_record_cache[host_id] = mirrored_record


def _authentication_timeout_error() -> HostAuthenticationError:
    """The error for an sshd that took the connection and then never answered authentication."""
    error = HostAuthenticationError("Authentication failed when connecting to host")
    error.__cause__ = AuthenticationException("Authentication timeout.")
    return error


def test_discovery_lists_a_running_instance_that_does_not_answer_as_unknown_with_its_agents(
    temp_mngr_ctx: MngrContext,
) -> None:
    """An error-free listing must not omit a live host: its consumers read absence as "gone"."""
    host_id = HostId.generate()
    provider = _ssh_dead_provider_with_mirrored_host(temp_mngr_ctx, host_id, instance_state="running")
    (mirrored_agent,) = provider._store.list_agent_records(host_id)

    discovered = provider.discover_hosts_and_agents(ConcurrencyGroup(name="test"))

    assert [(ref.host_id, str(ref.host_name), ref.host_state) for ref in discovered] == [
        (host_id, "myhost", HostState.UNKNOWN)
    ]
    (agent_refs,) = discovered.values()
    assert [str(ref.agent_id) for ref in agent_refs] == [mirrored_agent["id"]]


def test_discovery_still_lists_a_stopped_instance_as_stopped(temp_mngr_ctx: MngrContext) -> None:
    host_id = HostId.generate()
    provider = _ssh_dead_provider_with_mirrored_host(temp_mngr_ctx, host_id, instance_state="stopped")

    discovered = provider.discover_hosts_and_agents(ConcurrencyGroup(name="test"))

    assert [(ref.host_id, ref.host_state) for ref in discovered] == [(host_id, HostState.STOPPED)]


def test_discovery_leaves_out_a_running_instance_this_machine_holds_no_key_for(temp_mngr_ctx: MngrContext) -> None:
    """A machine that could never have read the host says nothing about whether it answers."""
    provider = _ssh_dead_provider_with_mirrored_host(
        temp_mngr_ctx, HostId.generate(), instance_state="running", is_key_held=False
    )

    assert provider.discover_hosts_and_agents(ConcurrencyGroup(name="test")) == {}


@pytest.mark.parametrize("refusal_type", [HostAuthenticationError, HostKeyMismatchError])
def test_discovery_leaves_out_a_running_instance_whose_vps_refuses_this_machine(
    temp_mngr_ctx: MngrContext, refusal_type: type[HostConnectionError]
) -> None:
    """A VPS that answers to refuse this machine is up, which the refusal cannot tell from healthy."""
    provider = _ssh_dead_provider_with_mirrored_host(temp_mngr_ctx, HostId.generate(), instance_state="running")
    provider._connection_error = refusal_type("Refused when connecting to host")

    assert provider.discover_hosts_and_agents(ConcurrencyGroup(name="test")) == {}


@pytest.mark.parametrize(
    ("instance_state", "expected_observed_state"),
    [("running", HostState.UNKNOWN), ("stopped", None)],
)
def test_to_offline_host_marks_only_an_instance_the_cloud_lists_as_up_as_unknown(
    temp_mngr_ctx: MngrContext, instance_state: str, expected_observed_state: HostState | None
) -> None:
    """UNKNOWN is what lets ``mngr stop --stop-host`` tell a hung machine from a stopped one."""
    host_id = HostId.generate()
    provider = _ssh_dead_provider_with_mirrored_host(temp_mngr_ctx, host_id, instance_state=instance_state)

    offline_host = provider.to_offline_host(host_id)

    assert offline_host.observed_state == expected_observed_state
    assert str(offline_host.get_name()) == "myhost"


def test_stop_host_pauses_an_unanswering_instance_through_the_cloud_api(temp_mngr_ctx: MngrContext) -> None:
    host_id = HostId.generate()
    provider = _ssh_dead_provider_with_mirrored_host(temp_mngr_ctx, host_id, instance_state="running")

    provider.stop_host(host_id)

    assert provider._paused_instance_ids == [_MIRRORED_INSTANCE_ID]


def test_a_host_stopped_through_the_cloud_api_alone_reads_as_stopped_afterwards(temp_mngr_ctx: MngrContext) -> None:
    """The user asked for the stop, so the host must not read as CRASHED for want of a record write."""
    host_id = HostId.generate()
    provider = _ssh_dead_provider_with_mirrored_host(temp_mngr_ctx, host_id, instance_state="running")

    provider.stop_host(host_id)
    provider._instances = [_instance(host_id, state="stopped")]
    provider.reset_caches()

    assert provider.to_offline_host(host_id).get_state() == HostState.STOPPED


def test_stop_host_pauses_an_unanswering_instance_that_has_no_mirrored_record(temp_mngr_ctx: MngrContext) -> None:
    """With no mirrored record there is no stop reason to write, and the instance is paused all the same."""
    host_id = HostId.generate()
    provider = _ssh_dead_provider_with_mirrored_host(temp_mngr_ctx, host_id, instance_state="running")
    provider._store.delete_host_state(host_id)

    provider.stop_host(host_id)

    assert provider._paused_instance_ids == [_MIRRORED_INSTANCE_ID]
    assert provider._store.read_host_record(host_id) is None


def test_stop_host_pauses_through_the_cloud_api_when_the_connection_fails_after_the_record_was_read(
    temp_mngr_ctx: MngrContext,
) -> None:
    """A record cached while the host still answered does not stand in for reaching it now."""
    host_id = HostId.generate()
    provider = _ssh_dead_provider_with_mirrored_host(temp_mngr_ctx, host_id, instance_state="running")
    _cache_mirrored_record(provider, host_id)

    provider.stop_host(host_id)

    assert provider._paused_instance_ids == [_MIRRORED_INSTANCE_ID]


@pytest.mark.parametrize(("instance_state", "is_key_held"), [("stopped", True), ("running", False)])
def test_stop_host_does_not_force_an_instance_it_has_no_grounds_to_call_unreachable(
    temp_mngr_ctx: MngrContext, instance_state: str, is_key_held: bool
) -> None:
    """A stopped instance has nothing to pause, and a host with no key here was never readable from here."""
    host_id = HostId.generate()
    provider = _ssh_dead_provider_with_mirrored_host(
        temp_mngr_ctx, host_id, instance_state=instance_state, is_key_held=is_key_held
    )

    with pytest.raises(HostNotFoundError):
        provider.stop_host(host_id)

    assert provider._paused_instance_ids == []


@pytest.mark.parametrize("refusal_type", [HostAuthenticationError, HostKeyMismatchError])
@pytest.mark.parametrize("is_record_cached", [False, True])
def test_stop_host_does_not_force_an_instance_whose_vps_refuses_this_machine(
    temp_mngr_ctx: MngrContext, is_record_cached: bool, refusal_type: type[HostConnectionError]
) -> None:
    """A refusal must never power off a machine that may be serving its owner perfectly well."""
    host_id = HostId.generate()
    provider = _ssh_dead_provider_with_mirrored_host(temp_mngr_ctx, host_id, instance_state="running")
    provider._connection_error = refusal_type("Refused when connecting to host")
    if is_record_cached:
        _cache_mirrored_record(provider, host_id)

    with pytest.raises(refusal_type if is_record_cached else HostNotFoundError):
        provider.stop_host(host_id)

    assert provider._paused_instance_ids == []


def test_discovery_lists_a_running_instance_whose_sshd_never_answers_authentication_as_unknown(
    temp_mngr_ctx: MngrContext,
) -> None:
    """An sshd that stalls in authentication is not answering, though it is reported as an authentication failure."""
    host_id = HostId.generate()
    provider = _ssh_dead_provider_with_mirrored_host(temp_mngr_ctx, host_id, instance_state="running")
    provider._connection_error = _authentication_timeout_error()

    discovered = provider.discover_hosts_and_agents(ConcurrencyGroup(name="test"))

    assert [(ref.host_id, ref.host_state) for ref in discovered] == [(host_id, HostState.UNKNOWN)]


@pytest.mark.parametrize("is_record_cached", [False, True])
def test_stop_host_pauses_an_instance_whose_sshd_never_answers_authentication(
    temp_mngr_ctx: MngrContext, is_record_cached: bool
) -> None:
    host_id = HostId.generate()
    provider = _ssh_dead_provider_with_mirrored_host(temp_mngr_ctx, host_id, instance_state="running")
    provider._connection_error = _authentication_timeout_error()
    if is_record_cached:
        _cache_mirrored_record(provider, host_id)

    provider.stop_host(host_id)

    assert provider._paused_instance_ids == [_MIRRORED_INSTANCE_ID]


# Host setup on resume


class _SetupReached(Exception):
    """Raised to stop ``start_host`` once it reaches the host setup, before the placement restart."""


class _ResumeOrderProvider(_ResumeMirrorProvider):
    """Records the order of a resume's steps around the host setup."""

    _calls: list[str] = PrivateAttr(default_factory=list)

    def _refresh_bootstrap_before_resume(self, host_id: HostId, instance: Mapping[str, Any]) -> None:
        self._calls.append("refresh_bootstrap")

    def _resume_cloud_instance(self, instance_id: VpsInstanceId) -> str:
        self._calls.append("resume")
        return "10.0.0.9"

    def _persist_host_record_externally(self, record: VpsHostRecord) -> None:
        self._calls.append("mirror")

    def _bring_host_setup_up_to_date(self, outer: OuterHostInterface, record: VpsHostRecord) -> None:
        self._calls.append(f"host_setup:{record.vps_ip}")
        raise _SetupReached


def test_offline_resume_refreshes_the_bootstrap_before_the_boot_and_the_host_setup_after_the_record(
    temp_mngr_ctx: MngrContext,
) -> None:
    """A stored payload must be current before the boot that runs it, and the setup must never delay the record."""
    host_id = HostId.generate()
    config = VpsHostConfig(vps_instance_id=VpsInstanceId("i-resume"), region="r", plan="p")
    certified = CertifiedHostData(
        host_id=str(host_id),
        host_name="resumed-host",
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        stop_reason=HostState.STOPPED.value,
    )
    store = _CapturingHostStore(VpsHostRecord(certified_host_data=certified, vps_ip=None, config=config))
    provider = _ResumeOrderProvider(
        name=ProviderInstanceName("offline-test"),
        host_dir=temp_mngr_ctx.config.default_host_dir,
        mngr_ctx=temp_mngr_ctx,
        config=VpsProviderConfig(backend=ProviderBackendName("offline-test")),
        vps_client=ExternallyManagedVpsClient(),
    )
    provider._realizer_cache = {IsolationMode.CONTAINER: cast(HostRealizer, _FakeRealizer(cast(VpsHostStore, store)))}

    with pytest.raises(_SetupReached):
        provider.start_host(host_id)

    assert provider._calls == ["refresh_bootstrap", "resume", "mirror", "host_setup:10.0.0.9"]


class _HostSetupProvider(_MarkerProvider):
    """Records what bringing a resumed VM's host setup up to date does, with each half able to fail."""

    _calls: list[str] = PrivateAttr(default_factory=list)
    _reapply_error: MngrError | None = PrivateAttr(default=None)
    _cap_error: MngrError | None = PrivateAttr(default=None)

    def _reapply_host_setup(self, outer: OuterHostInterface) -> None:
        self._calls.append("reapply")
        if self._reapply_error is not None:
            raise self._reapply_error

    def _apply_container_memory_cap(self, outer: OuterHostInterface, container_name: str) -> None:
        self._calls.append(f"cap:{container_name}")
        if self._cap_error is not None:
            raise self._cap_error


def _host_setup_provider(temp_mngr_ctx: MngrContext) -> _HostSetupProvider:
    return _HostSetupProvider(
        name=ProviderInstanceName("offline-test"),
        host_dir=temp_mngr_ctx.config.default_host_dir,
        config=VpsProviderConfig(backend=ProviderBackendName("offline-test")),
        mngr_ctx=temp_mngr_ctx,
        vps_client=ExternallyManagedVpsClient(),
    )


def _resumed_record(*, container_name: str | None, start_args: tuple[str, ...]) -> VpsHostRecord:
    host_id = HostId.generate()
    return VpsHostRecord(
        certified_host_data=CertifiedHostData(
            host_id=str(host_id),
            host_name="resumed-host",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        ),
        vps_ip="10.0.0.9",
        config=VpsHostConfig(
            vps_instance_id=VpsInstanceId("i-resume"),
            region="r",
            plan="p",
            container_name=container_name,
            start_args=start_args,
        ),
    )


@pytest.mark.parametrize(
    ("container_name", "start_args", "expected_calls"),
    [
        # A VM-sized container follows the VM, so it is capped again from the reconciler just installed.
        ("mngr-resumed-host", ("--restart=unless-stopped",), ["reapply", "cap:mngr-resumed-host"]),
        # A cap the caller chose is theirs, as at create.
        ("mngr-resumed-host", ("--memory=4g",), ["reapply"]),
        # A bare placement has no container to cap.
        (None, (), ["reapply"]),
    ],
)
def test_bring_host_setup_up_to_date_recaps_only_a_container_whose_cap_follows_the_vm(
    temp_mngr_ctx: MngrContext, container_name: str | None, start_args: tuple[str, ...], expected_calls: list[str]
) -> None:
    provider = _host_setup_provider(temp_mngr_ctx)

    provider._bring_host_setup_up_to_date(
        _outer(), _resumed_record(container_name=container_name, start_args=start_args)
    )

    assert provider._calls == expected_calls


def test_bring_host_setup_up_to_date_does_not_fail_a_start_when_the_setup_cannot_be_applied(
    temp_mngr_ctx: MngrContext, log_warnings: list[str]
) -> None:
    """The VM worked with the setup it has, so an unreachable package mirror must not keep it from starting."""
    provider = _host_setup_provider(temp_mngr_ctx)
    provider._reapply_error = VpsProvisioningError("Host-setup step 'Install base packages' failed")

    provider._bring_host_setup_up_to_date(_outer(), _resumed_record(container_name="mngr-resumed-host", start_args=()))

    # The cap is not re-run: nothing says the reconciler on the VM is the current one.
    assert provider._calls == ["reapply"]
    assert any("Failed to bring the host setup" in warning for warning in log_warnings)


def test_bring_host_setup_up_to_date_does_not_fail_a_start_when_the_cap_does_not_take(
    temp_mngr_ctx: MngrContext, log_warnings: list[str]
) -> None:
    provider = _host_setup_provider(temp_mngr_ctx)
    provider._cap_error = VpsProvisioningError("Container mngr-resumed-host memory cap is 1 bytes, expected 2 bytes")

    provider._bring_host_setup_up_to_date(_outer(), _resumed_record(container_name="mngr-resumed-host", start_args=()))

    assert provider._calls == ["reapply", "cap:mngr-resumed-host"]
    assert any("Failed to re-apply the memory cap" in warning for warning in log_warnings)


def test_reapply_host_setup_runs_the_shared_steps_with_the_scaled_memory_guard(temp_mngr_ctx: MngrContext) -> None:
    """This is how a VM created before the scaled reserve existed gets it: on its next start."""
    provider = _marker_provider(temp_mngr_ctx, instances=[])
    outer = _outer()

    provider._reapply_host_setup(outer)

    expected_steps = build_host_setup_steps(
        install_gvisor_runtime=False, is_qemu_purge_enabled=False, memory_guard=SCALED_RESERVE_VM_MEMORY_GUARD
    )
    assert [_decode_remote_command(command) for command in _stub(outer).recorded_commands] == [
        step.script for step in expected_steps
    ]


def test_an_offline_capable_provider_expects_the_container_capped_under_the_scaled_reserve(
    temp_mngr_ctx: MngrContext,
) -> None:
    """The cap a create verifies must be the one the reconciler it installed applies."""
    provider = _marker_provider(temp_mngr_ctx, instances=[])
    mem_total_kib = 32510820
    scaled_cap_bytes = expected_container_memory_cap_bytes(
        mem_total_kib, SCALED_RESERVE_VM_MEMORY_GUARD.reserve_policy
    )
    fixed_cap_bytes = 30724 * 1024 * 1024

    def probe(cap_bytes: int | None) -> CommandResult:
        return CommandResult(
            stdout=f"mngr-memory-unit=present\n{mem_total_kib}\n{cap_bytes}\n", stderr="", success=True
        )

    provider._apply_container_memory_cap(_outer(probe(scaled_cap_bytes)), "mngr-my-host")
    with pytest.raises(VpsProvisioningError, match=f"expected {scaled_cap_bytes} bytes"):
        provider._apply_container_memory_cap(_outer(probe(fixed_cap_bytes)), "mngr-my-host")
