"""Unit tests for the imbue_cloud provider instance helpers."""

import json
import shutil
import subprocess
import time
from collections.abc import Callable
from collections.abc import Generator
from collections.abc import Mapping
from collections.abc import Sequence
from contextlib import closing
from contextlib import contextmanager
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from pathlib import Path
from threading import Event
from threading import Lock
from threading import Thread
from typing import Any
from typing import Final
from typing import cast

import gevent
import httpx2
import paramiko
import pytest
from gevent.hub import Hub
from loguru import logger
from pydantic import AnyUrl
from pydantic import ConfigDict
from pydantic import Field
from pydantic import PrivateAttr
from pydantic import SecretStr

from imbue.imbue_common.model_update import to_update
from imbue.imbue_common.mutable_model import MutableModel
from imbue.mngr.api.testing import VERSIONED_FILE_AGENT_PANE_INFO
from imbue.mngr.api.testing import VERSIONED_FILE_AGENT_PID
from imbue.mngr.api.testing import VERSIONED_FILE_AGENT_PS_OUTPUT
from imbue.mngr.api.testing import VERSIONED_FILE_AGENT_TYPE
from imbue.mngr.api.testing import versioned_file_agent_type_registered
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.errors import HostAuthenticationError
from imbue.mngr.errors import HostConnectionError
from imbue.mngr.errors import HostNotFoundError
from imbue.mngr.errors import MngrError
from imbue.mngr.errors import ProviderUnavailableError
from imbue.mngr.errors import PublishedPortUnsupportedError
from imbue.mngr.hosts.host import Host
from imbue.mngr.hosts.offline_host import OfflineHost
from imbue.mngr.interfaces.data_types import AgentDetails
from imbue.mngr.interfaces.data_types import CommandResult
from imbue.mngr.interfaces.data_types import HostDetails
from imbue.mngr.interfaces.host import HostInterface
from imbue.mngr.interfaces.host import OuterHostInterface
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import AgentLifecycleState
from imbue.mngr.primitives import AgentName
from imbue.mngr.primitives import DiscoveredAgent
from imbue.mngr.primitives import DiscoveredHost
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import HostName
from imbue.mngr.primitives import HostState
from imbue.mngr.primitives import ImageReference
from imbue.mngr.primitives import PortProtocol
from imbue.mngr.primitives import ProviderInstanceName
from imbue.mngr.primitives import PublishedEndpoint
from imbue.mngr.primitives import PublishedPortDeclaration
from imbue.mngr.primitives import parse_published_port_declarations
from imbue.mngr.providers.host_key_store import HostKeyOrigin
from imbue.mngr.providers.ssh_utils import add_host_to_known_hosts
from imbue.mngr.providers.ssh_utils import format_as_known_hosts_address
from imbue.mngr.utils.polling import wait_for
from imbue.mngr.utils.testing import FAILED_TURN_END
from imbue.mngr.utils.testing import FAILED_TURN_END_LINE
from imbue.mngr.utils.testing import allow_warnings
from imbue.mngr.utils.testing import build_test_known_hosts_file
from imbue.mngr.utils.testing import find_free_port
from imbue.mngr.utils.testing import in_process_paramiko_sshd
from imbue.mngr.utils.testing import make_client_and_host_ssh_keys
from imbue.mngr_imbue_cloud.config import ImbueCloudProviderConfig
from imbue.mngr_imbue_cloud.config import get_provider_data_dir
from imbue.mngr_imbue_cloud.connector.client import ImbueCloudConnectorClient
from imbue.mngr_imbue_cloud.connector.session_store import ImbueCloudSessionStore
from imbue.mngr_imbue_cloud.data_types import AuthSession
from imbue.mngr_imbue_cloud.data_types import LeaseAttributes
from imbue.mngr_imbue_cloud.errors import FastPathUnavailableError
from imbue.mngr_imbue_cloud.errors import ImbueCloudAuthError
from imbue.mngr_imbue_cloud.errors import ImbueCloudConnectorError
from imbue.mngr_imbue_cloud.errors import ImbueCloudError
from imbue.mngr_imbue_cloud.errors import ImbueCloudSessionExpiredError
from imbue.mngr_imbue_cloud.errors import ImbueCloudUnreachableError
from imbue.mngr_imbue_cloud.errors import ImbueCloudWorkspaceHeldError
from imbue.mngr_imbue_cloud.errors import ImbueCloudWorkspaceRetiredError
from imbue.mngr_imbue_cloud.errors import UnrecognizedWorkspaceStatusError
from imbue.mngr_imbue_cloud.errors import WORKSPACE_HELD_MESSAGE
from imbue.mngr_imbue_cloud.errors import WORKSPACE_RETIRED_MESSAGE
from imbue.mngr_imbue_cloud.errors import WorkspaceStartFailedError
from imbue.mngr_imbue_cloud.hosts.host import ImbueCloudHost
from imbue.mngr_imbue_cloud.primitives import ImbueCloudAccount
from imbue.mngr_imbue_cloud.primitives import LeaseDbId
from imbue.mngr_imbue_cloud.primitives import SuperTokensUserId
from imbue.mngr_imbue_cloud.providers.adoption import BoundEndpoints
from imbue.mngr_imbue_cloud.providers.adoption import bound_endpoints_path
from imbue.mngr_imbue_cloud.providers.adoption import load_bound_endpoints
from imbue.mngr_imbue_cloud.providers.adoption import record_bound_endpoints
from imbue.mngr_imbue_cloud.providers.instance import ImbueCloudProvider
from imbue.mngr_imbue_cloud.providers.instance import WORKSPACE_HOST_STATE_BY_STATUS
from imbue.mngr_imbue_cloud.providers.instance import _WorkspaceStartPollState
from imbue.mngr_imbue_cloud.providers.instance import _advance_workspace_start
from imbue.mngr_imbue_cloud.providers.instance import _connect_to_leased_container
from imbue.mngr_imbue_cloud.providers.instance import _read_first_existing_host_record
from imbue.mngr_imbue_cloud.providers.instance import _resolve_fast_path_attributes
from imbue.mngr_imbue_cloud.providers.instance import leased_info_from_workspace
from imbue.mngr_imbue_cloud.providers.instance import should_read_container_ca_trust_from_vm
from imbue.mngr_imbue_cloud.providers.testing import load_pins_by_endpoint
from imbue.mngr_imbue_cloud.providers.testing import make_workspace_info
from imbue.mngr_imbue_cloud.providers.testing import ssh_listener_that_hangs_up_after_its_banner
from imbue.mngr_imbue_cloud.wire_types import LeaseResult
from imbue.mngr_imbue_cloud.wire_types import LeasedHostInfo
from imbue.mngr_imbue_cloud.wire_types import PublishedPortInfo
from imbue.mngr_imbue_cloud.wire_types import PublishedPortProtocol
from imbue.mngr_imbue_cloud.wire_types import WorkspaceInfo
from imbue.mngr_imbue_cloud.wire_types import WorkspaceStatus
from imbue.mngr_vps.container_setup import RUNNING_CONTAINER_STATE


def test_resolve_fast_path_attributes_canonicalizes_remote_url_and_keeps_branch() -> None:
    resolved = _resolve_fast_path_attributes(
        LeaseAttributes(
            repo_url="git@github.com:imbue-ai/default-workspace-template.git",
            repo_branch_or_tag="v0.3.0",
            cpus=4,
        )
    )
    assert resolved.repo_url == "github.com/imbue-ai/default-workspace-template"
    assert resolved.repo_branch_or_tag == "v0.3.0"
    # Non-identity attributes are preserved.
    assert resolved.cpus == 4


@pytest.mark.parametrize(
    "attributes",
    [
        LeaseAttributes(repo_branch_or_tag="v0.3.0"),
        LeaseAttributes(repo_url="https://github.com/imbue-ai/default-workspace-template"),
        LeaseAttributes(),
    ],
)
def test_resolve_fast_path_attributes_requires_both_repo_and_branch(attributes: LeaseAttributes) -> None:
    with pytest.raises(FastPathUnavailableError):
        _resolve_fast_path_attributes(attributes)


@pytest.mark.skipif(shutil.which("git") is None, reason="git required")
def test_resolve_fast_path_attributes_errors_on_local_path_without_origin(tmp_path: Path) -> None:
    repo_dir = tmp_path / "no_origin"
    repo_dir.mkdir()
    subprocess.run(["git", "init", "-q", str(repo_dir)], check=True)
    with pytest.raises(FastPathUnavailableError):
        _resolve_fast_path_attributes(LeaseAttributes(repo_url=str(repo_dir), repo_branch_or_tag="main"))


class _NoWorkspacesMixin:
    """Makes a provider test double behave like an old connector: no /workspaces.

    The doubles below stub ``_list_leased_hosts_cached`` directly; without this
    the new full-lifecycle listing would try the real connector path.
    """

    def _list_workspaces_cached(self) -> list[WorkspaceInfo] | None:
        return None


class _StubImbueCloudProvider(_NoWorkspacesMixin, ImbueCloudProvider):
    """Test stub that supplies a tmp keypair path so we don't hit real disk paths."""

    _stub_keypair_dir: Path = Path("/tmp/stub-imbue-cloud-keypair")

    def _host_keypair_paths(self, host_id: HostId) -> tuple[Path, Path]:
        return self._stub_keypair_dir / "ssh_key", self._stub_keypair_dir / "ssh_key.pub"

    def _host_known_hosts_path(self, host_id: HostId) -> Path:
        return self._stub_keypair_dir / "known_hosts"


def test_build_offline_details_from_lease_preserves_host_and_failure_reason(tmp_path: Path) -> None:
    """When outer SSH is unreachable, the lease-only fallback must keep the host visible.

    Regression test for the branch's stated fix: even in the worst-case
    "no SSH at all" path, ``mngr list`` should still emit a HostDetails
    row with the SSH target populated (so the user can see what we tried
    to reach) and ``failure_reason`` carrying the underlying error.
    """
    provider_name = ProviderInstanceName("imbue-cloud-test")
    host_id = HostId.generate()
    agent_id = AgentId.generate()
    lease = LeasedHostInfo(
        host_db_id=LeaseDbId("lease-db-id"),
        vps_address="203.0.113.42",
        ssh_port=22,
        ssh_user="user1",
        container_ssh_port=2222,
        agent_id=str(agent_id),
        host_id=str(host_id),
        host_name="unreachable-host",
        attributes={"cpus": 2, "memory_gb": 8},
        leased_at="2025-01-01T00:00:00Z",
        published_ports=(
            PublishedPortInfo(guest_port=59000, protocol=PublishedPortProtocol.UDP, host_port=22012),
            PublishedPortInfo(guest_port=59000, protocol=PublishedPortProtocol.UNKNOWN, host_port=22012),
        ),
    )
    host_ref = DiscoveredHost(
        host_id=host_id,
        host_name=HostName("unreachable-host"),
        provider_name=provider_name,
        host_state=HostState.UNKNOWN,
    )
    agent_ref = DiscoveredAgent(
        host_id=host_id,
        agent_id=agent_id,
        agent_name=AgentName(str(agent_id)),
        provider_name=provider_name,
    )
    failure_message = "outer SSH unreachable: connect to host 203.0.113.42 port 22: Connection timed out"
    provider = _StubImbueCloudProvider.model_construct(
        name=provider_name,
        _stub_keypair_dir=tmp_path,
    )

    host_details, agent_details_list = provider._build_offline_details_from_lease(
        host_ref=host_ref,
        agent_refs=[agent_ref],
        lease=lease,
        failure_message=failure_message,
        offline_field_generators={},
    )

    # The host is NOT dropped from the listing -- this is the primary contract.
    assert host_details.id == host_id
    # SSH info is populated from the lease so the user can see what we tried
    # to connect to.
    assert host_details.ssh is not None
    assert host_details.ssh.user == lease.ssh_user
    assert host_details.ssh.host == lease.vps_address
    assert host_details.ssh.port == lease.container_ssh_port
    # State passes through from discovery's fallback (UNKNOWN: the host was
    # not observable, so no container-state verdict can be derived from it).
    assert host_details.state == HostState.UNKNOWN
    # ``failure_reason`` carries the underlying error.
    assert host_details.failure_reason == failure_message
    # The recorded size does not depend on reaching the box.
    assert host_details.resource is not None
    assert host_details.resource.cpu.count == 2
    assert host_details.resource.memory_gb == 8.0
    # The lease's published ports are reported at the box's address; an entry
    # whose protocol this client does not know is left out, never guessed.
    assert host_details.published_endpoints == [
        PublishedEndpoint(guest_port=59000, protocol=PortProtocol.UDP, host="203.0.113.42", host_port=22012)
    ]
    # One agent_details per agent_ref, all attached to the offline host.
    assert len(agent_details_list) == 1
    assert agent_details_list[0].id == agent_id
    assert agent_details_list[0].host == host_details


# _release_lease_on_failure -- the reliability invariant that a failure after a
# successful lease releases the host back to the pool exactly once (so failed
# fast/slow-path builds never leak a paid lease), while a success releases
# nothing and lets the wrapped result/exception flow through untouched.


class _RecordingReleaseClient:
    """Stub connector client that records release_host calls (and reports success)."""

    def __init__(self) -> None:
        self.release_calls: list[str] = []

    def release_host(self, access_token: SecretStr, host_db_id: str) -> bool:
        self.release_calls.append(host_db_id)
        return True


class _ReleaseGuardProvider(_NoWorkspacesMixin, ImbueCloudProvider):
    """Provider stub that records local-state cleanup instead of touching disk."""

    _cleanup_calls: list[HostId] = []

    def _cleanup_local_host_state(self, host_id: HostId) -> None:
        self._cleanup_calls.append(host_id)


def _make_release_guard_provider() -> tuple[_ReleaseGuardProvider, _RecordingReleaseClient]:
    client = _RecordingReleaseClient()
    provider = _ReleaseGuardProvider.model_construct(
        name=ProviderInstanceName("imbue-cloud-test"),
        client=client,
        _cleanup_calls=[],
    )
    return provider, client


def _make_lease_result(published_ports: list[PublishedPortInfo]) -> LeaseResult:
    return LeaseResult(
        host_db_id=LeaseDbId("lease-db-id"),
        vps_address="203.0.113.99",
        ssh_port=23010,
        ssh_user="root",
        container_ssh_port=23011,
        agent_id=str(AgentId.generate()),
        host_id=str(HostId.generate()),
        host_name="fresh-host",
        published_ports=tuple(published_ports),
    )


def test_ensure_lease_publishes_declared_ports_refuses_a_lease_lacking_a_declared_port() -> None:
    """A connector from before published ports ignores the declarations and leases any host; the
    client refuses such a lease rather than creating a host that publishes nothing."""
    provider, _client = _make_release_guard_provider()
    declarations = parse_published_port_declarations(["59000/udp", "59000/tcp"])
    lease_result = _make_lease_result(
        published_ports=[PublishedPortInfo(guest_port=59000, protocol=PublishedPortProtocol.UDP, host_port=22012)]
    )

    with pytest.raises(PublishedPortUnsupportedError, match="59000/tcp"):
        provider._ensure_lease_publishes_declared_ports(lease_result, declarations)

    provider._ensure_lease_publishes_declared_ports(lease_result, declarations[:1])
    provider._ensure_lease_publishes_declared_ports(_make_lease_result(published_ports=[]), ())


class _RefusableLeaseClient(_RecordingReleaseClient):
    """Stub connector client that leases a fixed host and records its release."""

    def __init__(self, lease_result: LeaseResult) -> None:
        super().__init__()
        self.lease_result = lease_result

    def lease_host(
        self,
        access_token: SecretStr,
        attributes: LeaseAttributes,
        ssh_public_key: str,
        host_name: str,
        region: str | None = None,
        published_ports: Sequence[PublishedPortDeclaration] = (),
    ) -> LeaseResult:
        return self.lease_result


class _OnDiskLeaseProvider(_NoWorkspacesMixin, ImbueCloudProvider):
    """Provider stub that keeps its real on-disk lease state but holds no host cache to reset."""

    def reset_caches(self) -> None:
        pass

    def _evict_cached_host(self, host_id: HostId, replacement: HostInterface | None = None) -> None:
        pass


def test_fast_path_refusing_a_lease_releases_it_and_removes_its_keypair(temp_mngr_ctx: MngrContext) -> None:
    """A lease refused for a missing declared port goes back to the pool and leaves no key material behind."""
    lease_result = _make_lease_result(published_ports=[])
    client = _RefusableLeaseClient(lease_result)
    provider = _OnDiskLeaseProvider.model_construct(
        name=ProviderInstanceName("imbue-cloud-test"), mngr_ctx=temp_mngr_ctx, client=client
    )

    with pytest.raises(PublishedPortUnsupportedError, match="59000/udp"):
        provider._create_host_fast_path(
            name=HostName("fresh-host"),
            attributes=LeaseAttributes(),
            token=SecretStr("tok"),
            region=None,
            published_ports=parse_published_port_declarations(["59000/udp"]),
        )

    assert client.release_calls == ["lease-db-id"]
    data_dir = get_provider_data_dir(temp_mngr_ctx.profile_dir, "imbue-cloud-test")
    assert list((data_dir / "leases").iterdir()) == []
    assert not (data_dir / "hosts" / lease_result.host_id).exists()


def test_release_lease_on_failure_releases_once_and_propagates() -> None:
    """A failure inside the guard releases the lease exactly once and re-raises the original error."""
    provider, client = _make_release_guard_provider()
    host_id = HostId.generate()
    original_error = RuntimeError("rebuild blew up")

    with pytest.raises(RuntimeError) as exc_info:
        with provider._release_lease_on_failure(SecretStr("tok"), "lease-db-id", host_id, "slow-path rebuild"):
            raise original_error

    # The ORIGINAL exception must propagate untouched (the guard uses a
    # success flag + finally, not except, so it never swallows or wraps it).
    assert exc_info.value is original_error
    # Exactly one release, against the lease's host_db_id.
    assert client.release_calls == ["lease-db-id"]
    # Local host state is cleaned up so a retry starts from a clean slate.
    assert provider._cleanup_calls == [host_id]


def test_release_lease_on_failure_does_not_release_on_success() -> None:
    """A clean exit must NOT release the lease -- the host was successfully adopted/rebuilt."""
    provider, client = _make_release_guard_provider()
    host_id = HostId.generate()

    with provider._release_lease_on_failure(SecretStr("tok"), "lease-db-id", host_id, "fast-path setup"):
        pass

    assert client.release_calls == []
    assert provider._cleanup_calls == []


# rename_host -- the workspace-name refactor exposes host rename for imbue_cloud.
# The lease's host_db_id is the durable identity; only the friendly host_name
# changes (via the connector), so a rename never touches the VPS/container.


class _RecordingRenameClient:
    """Stub connector client that records rename_host calls."""

    def __init__(self) -> None:
        self.rename_calls: list[tuple[str, str]] = []

    def rename_host(self, access_token: SecretStr, host_db_id: str, host_name: str) -> None:
        self.rename_calls.append((host_db_id, host_name))


class _NoLeaseRenameProvider(_NoWorkspacesMixin, ImbueCloudProvider):
    """Provider stub whose lease lookup always misses, to exercise the not-found guard."""

    def _find_leased(self, host_id: HostId) -> LeasedHostInfo | None:
        return None


def test_rename_host_raises_when_lease_not_found() -> None:
    """rename_host raises HostNotFoundError when the host has no lease (before any connector call)."""
    client = _RecordingRenameClient()
    provider = _NoLeaseRenameProvider.model_construct(
        name=ProviderInstanceName("imbue-cloud-test"),
        client=client,
    )
    with pytest.raises(HostNotFoundError):
        provider.rename_host(HostId.generate(), HostName("new-name"))
    assert client.rename_calls == []


# Restart routing + re-bootstrap: a stopped leased container must (1) resolve
# via get_host to an OFFLINE host so ensure_host_started routes ``mngr start``
# through start_host, and (2) have start_host relaunch the container's sshd over
# the outer root SSH, not just ``docker start``. The container filesystem (the
# per-host authorized key and the served host key) survives a docker stop/start,
# so only sshd -- a process launched via ``docker exec``, never the entrypoint --
# must be relaunched. Without (1), start_host is never reached; without (2), the
# container comes back with no sshd. Either way a stopped leased host is left
# unrecoverable.


_RESTART_CONTAINER_ID = "container-xyz"


class _StubOuter(MutableModel):
    """Records the docker commands issued on the outer and returns canned results.

    Only ``execute_idempotent_command`` is exercised by the get_host probe and
    start_host (container-id lookup, ``docker inspect`` running-state probe,
    ``docker start``, and the ``docker exec`` sshd-relaunch). Following the
    sibling vps_docker provider tests, it implements just that method and is
    handed to the provider via ``cast(OuterHostInterface, ...)`` rather than
    subclassing the (large) ``OuterHostInterface``.
    """

    container_running: bool = True
    recorded_commands: list[str] = Field(default_factory=list)

    def execute_idempotent_command(
        self,
        command: str,
        user: str | None = None,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        timeout_seconds: float | None = None,
    ) -> CommandResult:
        self.recorded_commands.append(command)
        # The container-id lookup (``docker ps -aq --filter label=...``) resolves
        # to a concrete container so the caller proceeds.
        if command.startswith("docker ps "):
            return CommandResult(stdout=f"{_RESTART_CONTAINER_ID}\n", stderr="", success=True)
        # ``docker inspect --format '{{.State.Status}}'`` drives get_host's
        # online/offline decision (via ``is_running_container_state``), so the
        # canned output must be a container status string, not a boolean.
        if command.startswith("docker inspect"):
            status = RUNNING_CONTAINER_STATE if self.container_running else "exited"
            return CommandResult(stdout=f"{status}\n", stderr="", success=True)
        return CommandResult(stdout="", stderr="", success=True)


class _FakeImbueCloudProvider(_NoWorkspacesMixin, ImbueCloudProvider):
    """Drives the real get_host / start_host logic against a canned outer.

    Overrides only the boundaries that would otherwise do real I/O: the lease
    cache, the outer-SSH connection, the on-disk keypair location, the
    sshd-readiness wait (a real network round-trip to the container), and the
    final host construction (pyinfra wiring). Everything in between -- the
    container lookup, the ``docker inspect`` running-state probe, ``docker
    start`` and the sshd relaunch -- runs for real against ``_outer``. Mirrors
    the sibling vps_docker tests.
    """

    _lease: LeasedHostInfo | None = None
    _outer: _StubOuter | None = None
    _keypair_dir: Path = Path("/tmp/fake-imbue-cloud-keypair")
    _built: ImbueCloudHost | None = None
    _waited_for: list[str] = []

    def _list_leased_hosts_cached(self) -> list[LeasedHostInfo]:
        return [self._lease] if self._lease is not None else []

    @contextmanager
    def outer_host_for(self, host_id: HostId) -> Generator[OuterHostInterface | None, None, None]:
        yield cast(OuterHostInterface, self._outer)

    def _host_keypair_paths(self, host_id: HostId) -> tuple[Path, Path]:
        return self._keypair_dir / "ssh_key", self._keypair_dir / "ssh_key.pub"

    def _wait_for_container_sshd(self, leased: LeasedHostInfo) -> None:
        self._waited_for.append(leased.vps_address)

    def _build_host_object(
        self,
        lease: LeasedHostInfo,
        is_freshly_leased_by_this_process: bool,
    ) -> ImbueCloudHost:
        assert self._built is not None
        return self._built


def _make_lease(host_id: HostId) -> LeasedHostInfo:
    return LeasedHostInfo(
        host_db_id=LeaseDbId("lease-db-id"),
        vps_address="203.0.113.42",
        ssh_port=22,
        ssh_user="root",
        container_ssh_port=2222,
        agent_id=str(AgentId.generate()),
        host_id=str(host_id),
        host_name="leased-host",
        attributes={},
        leased_at="2025-01-01T00:00:00Z",
    )


def _make_provider(
    lease: LeasedHostInfo,
    outer: _StubOuter,
    keypair_dir: Path,
    built: ImbueCloudHost,
    mngr_ctx: MngrContext,
) -> _FakeImbueCloudProvider:
    return _FakeImbueCloudProvider.model_construct(
        name=ProviderInstanceName("imbue-cloud-test"),
        mngr_ctx=mngr_ctx,
        _lease=lease,
        _outer=outer,
        _keypair_dir=keypair_dir,
        _built=built,
        _waited_for=[],
    )


def _index_of(commands: list[str], substring: str) -> int:
    for index, command in enumerate(commands):
        if substring in command:
            return index
    raise AssertionError(f"no recorded command contains {substring!r}; recorded={commands}")


def test_get_container_loopback_ssh_port_returns_in_vm_publish_port_not_lease_connect_port() -> None:
    """The reverse-tunnel publish port must be the fixed in-VM port, not the box-forwarded connect port.

    The VPS-resident latchkey gateway reverse-tunnels into the container from the
    *outer host's* loopback, where the container's sshd is published on the fixed
    ``config.container_ssh_port`` -- not on the lease's ``container_ssh_port``,
    which for a slice is a distinct box-forwarded port a remote client uses.
    """
    config = ImbueCloudProviderConfig.model_construct(container_ssh_port=2222)
    provider = ImbueCloudProvider.model_construct(name=ProviderInstanceName("imbue-cloud-test"), config=config)
    # A slice's external/connect port differs from the in-VM publish port; the
    # provider must surface the publish port regardless.
    slice_connect_port = 22005
    assert slice_connect_port != config.container_ssh_port
    assert provider.get_container_loopback_ssh_port(HostId.generate()) == config.container_ssh_port


def test_get_host_returns_offline_host_when_container_stopped(tmp_path: Path, temp_mngr_ctx: MngrContext) -> None:
    """A stopped leased container must resolve to an OFFLINE host.

    This is the load-bearing routing fix: ``ensure_host_started`` only calls
    ``start_host`` when ``get_host`` returns a non-online host. The previous
    implementation returned an online ``Host`` unconditionally, so ``mngr
    start`` skipped ``start_host`` and SSHed straight into the dead container,
    leaving a stopped leased host unrecoverable.
    """
    host_id = HostId.generate()
    lease = _make_lease(host_id)
    # The private key must be on disk so get_host actually probes the outer
    # (a missing key short-circuits to "assume running").
    (tmp_path / "ssh_key").write_text("private-key")
    outer = _StubOuter(container_running=False)
    provider = _make_provider(lease, outer, tmp_path, ImbueCloudHost.model_construct(), temp_mngr_ctx)

    host = provider.get_host(host_id)

    # Not an online Host -> ensure_host_started routes through start_host.
    assert not isinstance(host, Host)
    assert isinstance(host, OfflineHost)
    # The decision was made by actually probing the container's running state.
    assert any(command.startswith("docker inspect") for command in outer.recorded_commands)


def test_get_host_returns_online_host_when_container_running(tmp_path: Path, temp_mngr_ctx: MngrContext) -> None:
    """A running leased container resolves to an online Host (so no needless restart)."""
    host_id = HostId.generate()
    lease = _make_lease(host_id)
    (tmp_path / "ssh_key").write_text("private-key")
    outer = _StubOuter(container_running=True)
    built = ImbueCloudHost.model_construct()
    provider = _make_provider(lease, outer, tmp_path, built, temp_mngr_ctx)

    host = provider.get_host(host_id)

    assert isinstance(host, Host)
    assert host is built


class _UnreachableOuter(_StubOuter):
    """Outer whose SSH transport cannot be opened (e.g. the served host key no longer matches its pin)."""

    def execute_idempotent_command(
        self,
        command: str,
        user: str | None = None,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        timeout_seconds: float | None = None,
    ) -> CommandResult:
        raise HostConnectionError(
            "Failed to connect to host: SSH host key error (Host key for 203.0.113.42 does not match.)"
        )


def test_get_host_reports_a_leased_host_whose_outer_is_unreachable_as_online(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """An unreachable outer proves nothing about the container, so the host resolves online.

    Raising here made every operation on such a host fail at resolution --
    including a destroy, whose release goes through the connector and never
    needed the outer.
    """
    host_id = HostId.generate()
    lease = _make_lease(host_id)
    (tmp_path / "ssh_key").write_text("private-key")
    built = ImbueCloudHost.model_construct()
    provider = _make_provider(lease, _UnreachableOuter(), tmp_path, built, temp_mngr_ctx)

    with allow_warnings(match=r"outer SSH unreachable for host .*reporting it as running"):
        host = provider.get_host(host_id)

    assert host is built


def test_start_host_rebootstraps_container_ssh(tmp_path: Path, temp_mngr_ctx: MngrContext) -> None:
    """start_host must ``docker start`` the container, relaunch its sshd, wait, then return the host.

    Regression test: a bare ``docker start`` is not enough because the
    in-container sshd is launched via ``docker exec`` (not the entrypoint), so a
    restarted leased container comes back with no sshd and the subsequent
    ``mngr start`` SSH fails, leaving the mind unrecoverable. The container
    filesystem (the per-host authorized key and the served host key) survives the
    stop/start, so neither an authorized-keys re-seed nor a host-key re-scan is
    needed -- only the sshd process must be relaunched.
    """
    host_id = HostId.generate()
    lease = _make_lease(host_id)
    outer = _StubOuter()
    built = ImbueCloudHost.model_construct()
    provider = _make_provider(lease, outer, tmp_path, built, temp_mngr_ctx)

    result = provider.start_host(host_id)

    commands = outer.recorded_commands
    start_index = _index_of(commands, f"docker start {_RESTART_CONTAINER_ID}")
    sshd_index = _index_of(commands, "/usr/sbin/sshd -D")

    # The container is started before its sshd is relaunched.
    assert start_index < sshd_index
    # We wait for sshd to come back, but do not re-seed authorized_keys -- it
    # persists in the container filesystem across a docker stop/start.
    assert provider._waited_for == [lease.vps_address]
    assert not any("authorized_keys" in command for command in commands)
    # The returned host is the rebuilt host object (start_host completed).
    assert result is built


# _list_leased_hosts_cached -- discovery-time error narrowing. A transport-level
# failure reaching the connector (flaky wifi / connector down) must surface as
# ProviderUnavailableError so recovery UIs can tell "the provider is unreachable,
# don't bother restarting" apart from auth/account problems, which keep their own
# types and fall through to the generic "can't reach your workspace" handling.


class _ListHostsClient:
    """Stub connector client whose ``list_hosts`` raises a preset exception."""

    def __init__(self, error: Exception) -> None:
        self._error = error

    def list_hosts(self, access_token: SecretStr) -> list[LeasedHostInfo]:
        raise self._error


class _DiscoveryProvider(_NoWorkspacesMixin, ImbueCloudProvider):
    """Provider stub with the account/token resolution short-circuited.

    Isolates ``_list_leased_hosts_cached`` so a test can drive only the
    connector call's failure mode without standing up sessions on disk.
    """

    def _require_account(self, override: str | None = None) -> ImbueCloudAccount:
        return ImbueCloudAccount("user@example.com")

    def _get_access_token(self, account: ImbueCloudAccount) -> SecretStr:
        return SecretStr("token")


def _make_discovery_provider(list_hosts_error: Exception) -> _DiscoveryProvider:
    return _DiscoveryProvider.model_construct(
        name=ProviderInstanceName("imbue-cloud-test"),
        client=_ListHostsClient(list_hosts_error),
        _leased_hosts_cache=None,
    )


def test_list_leased_hosts_maps_transport_failure_to_provider_unavailable() -> None:
    """A connection-level httpx2 failure becomes ProviderUnavailableError (the retry-not-restart signal)."""
    provider = _make_discovery_provider(httpx2.ConnectError("Connection refused"))

    with pytest.raises(ProviderUnavailableError) as exc_info:
        provider._list_leased_hosts_cached()

    # The provider name is attributed (so mngr's errors[] carries it) and the
    # curated help text does NOT tell a cloud user to start Docker.
    assert exc_info.value.provider_name == ProviderInstanceName("imbue-cloud-test")
    assert "docker" not in (exc_info.value.user_help_text or "").lower()


def test_list_leased_hosts_preserves_auth_error() -> None:
    """An auth failure keeps its own type -- it is NOT laundered into ProviderUnavailableError."""
    provider = _make_discovery_provider(ImbueCloudAuthError("Unauthenticated (401)"))

    with pytest.raises(ImbueCloudAuthError):
        provider._list_leased_hosts_cached()


class _RefreshingDiscoveryProvider(_NoWorkspacesMixin, ImbueCloudProvider):
    """Provider stub whose token resolution runs the real refresh path against the client's transport."""

    def _require_account(self, override: str | None = None) -> ImbueCloudAccount:
        return ImbueCloudAccount("user@example.com")


def test_discover_hosts_raises_the_session_expired_error_unwrapped_on_a_refused_refresh(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """The connector's refused refresh (``200 {"status": "ERROR"}``) reaches discovery's caller as the session-expired error.

    minds signs the account out on that class (by its type name across the
    observe boundary), so neither the refresh helper nor the listing may wrap
    it in ProviderUnavailableError or any other type.
    """
    request_paths: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        request_paths.append(request.url.path)
        return httpx2.Response(200, json={"status": "ERROR", "message": "refresh token revoked"})

    client = ImbueCloudConnectorClient(base_url=AnyUrl("https://example.com"), transport=httpx2.MockTransport(handler))
    store = ImbueCloudSessionStore(sessions_dir=tmp_path / "sessions")
    store.save(
        AuthSession(
            user_id=SuperTokensUserId("user-abc"),
            email=ImbueCloudAccount("user@example.com"),
            access_token=SecretStr("expired-access-token"),
            refresh_token=SecretStr("rt-1"),
            access_token_expires_at=datetime.now(timezone.utc) - timedelta(hours=1),
        )
    )
    provider = _RefreshingDiscoveryProvider.model_construct(
        name=ProviderInstanceName("imbue-cloud-test"),
        client=client,
        session_store=store,
        _leased_hosts_cache=None,
    )

    with pytest.raises(ImbueCloudSessionExpiredError) as exc_info:
        provider.discover_hosts(cg=temp_mngr_ctx.concurrency_group)

    assert type(exc_info.value) is ImbueCloudSessionExpiredError
    assert "Refresh rejected by connector" in str(exc_info.value)
    # The refusal came from the refresh itself; the listing was never attempted with a stale token.
    assert request_paths == ["/auth/session/refresh"]


def test_list_leased_hosts_maps_exhausted_transport_retries_to_provider_unavailable() -> None:
    """When the client's bounded transport retry is exhausted, the typed unreachable
    error surfaces exactly like a raw transport failure: as ProviderUnavailableError
    (the retry-not-restart signal)."""
    provider = _make_discovery_provider(ImbueCloudUnreachableError("could not reach the imbue_cloud connector"))

    with pytest.raises(ProviderUnavailableError) as exc_info:
        provider._list_leased_hosts_cached()

    assert exc_info.value.provider_name == ProviderInstanceName("imbue-cloud-test")
    assert "docker" not in (exc_info.value.user_help_text or "").lower()


def test_list_leased_hosts_preserves_connector_status_error() -> None:
    """A connector *status* error (a response arrived, e.g. a 5xx) keeps its own
    type -- only transport-unreachable failures become ProviderUnavailableError."""
    provider = _make_discovery_provider(ImbueCloudConnectorError("Connector error 500: boom"))

    with pytest.raises(ImbueCloudConnectorError) as exc_info:
        provider._list_leased_hosts_cached()
    assert not isinstance(exc_info.value, ImbueCloudUnreachableError)


class _ListWorkspacesClient:
    """Stub connector client whose ``list_workspaces`` raises a preset exception."""

    def __init__(self, error: Exception) -> None:
        self._error = error

    def list_workspaces(self, access_token: SecretStr) -> list[WorkspaceInfo]:
        raise self._error


class _WorkspacesDiscoveryProvider(ImbueCloudProvider):
    """Provider stub isolating ``_list_workspaces_cached``'s connector failure modes."""

    def _require_account(self, override: str | None = None) -> ImbueCloudAccount:
        return ImbueCloudAccount("user@example.com")

    def _get_access_token(self, account: ImbueCloudAccount) -> SecretStr:
        return SecretStr("token")


def _make_workspaces_discovery_provider(list_workspaces_error: Exception) -> _WorkspacesDiscoveryProvider:
    return _WorkspacesDiscoveryProvider.model_construct(
        name=ProviderInstanceName("imbue-cloud-test"),
        client=_ListWorkspacesClient(list_workspaces_error),
    )


def test_list_workspaces_cached_maps_transport_failure_to_provider_unavailable() -> None:
    provider = _make_workspaces_discovery_provider(httpx2.ReadTimeout("timed out"))

    with pytest.raises(ProviderUnavailableError) as exc_info:
        provider._list_workspaces_cached()
    assert exc_info.value.provider_name == ProviderInstanceName("imbue-cloud-test")


def test_list_workspaces_cached_maps_exhausted_transport_retries_to_provider_unavailable() -> None:
    provider = _make_workspaces_discovery_provider(
        ImbueCloudUnreachableError("could not reach the imbue_cloud connector")
    )

    with pytest.raises(ProviderUnavailableError) as exc_info:
        provider._list_workspaces_cached()
    assert exc_info.value.provider_name == ProviderInstanceName("imbue-cloud-test")


def test_list_workspaces_cached_preserves_auth_error() -> None:
    provider = _make_workspaces_discovery_provider(ImbueCloudAuthError("Unauthenticated (401)"))

    with pytest.raises(ImbueCloudAuthError):
        provider._list_workspaces_cached()


# this tests: IF 20 threads look a leased host up at once while the listing is unloaded
# (as the latchkey forward's per-agent route resolutions do after a provider reload)
# THEN: the connector is asked for the listing once, and every thread gets that answer
def test_concurrent_lookups_of_an_unloaded_listing_share_one_connector_fetch() -> None:
    lookup_count = 20
    workspace = make_workspace_info(WorkspaceStatus.RUNNING)
    request_count_lock = Lock()
    request_paths: list[str] = []
    is_first_request_in = Event()
    release_first_request = Event()

    def handler(request: httpx2.Request) -> httpx2.Response:
        with request_count_lock:
            request_paths.append(request.url.path)
        is_first_request_in.set()
        # Hold the answer back so every lookup arrives while the listing is still unloaded.
        release_first_request.wait(timeout=10.0)
        return httpx2.Response(200, json=[workspace.model_dump(mode="json")])

    provider = _WorkspacesDiscoveryProvider.model_construct(
        name=ProviderInstanceName("imbue-cloud-test"),
        client=ImbueCloudConnectorClient(
            base_url=AnyUrl("https://example.com"), transport=httpx2.MockTransport(handler)
        ),
    )
    found_leases: list[LeasedHostInfo | None] = []
    lookup_lock = Lock()
    started_lookup_indices: list[int] = []

    def look_up(index: int) -> None:
        with lookup_lock:
            started_lookup_indices.append(index)
        lease = provider._find_leased(HostId(workspace.host_id))
        with lookup_lock:
            found_leases.append(lease)

    threads = [Thread(target=look_up, args=(index,)) for index in range(lookup_count)]
    for thread in threads:
        thread.start()
    assert is_first_request_in.wait(timeout=10.0)
    wait_for(
        lambda: len(started_lookup_indices) == lookup_count,
        error_message="not every lookup started before the first fetch answered",
    )
    release_first_request.set()
    for thread in threads:
        thread.join(timeout=10.0)

    assert request_paths == ["/workspaces"]
    assert len(found_leases) == lookup_count
    assert all(lease is not None and lease.host_id == workspace.host_id for lease in found_leases)


# Longest a hanging host listing in these tests blocks before giving up on its release,
# so a discovery that waits for every host still finishes (and fails its assertions).
_HANGING_LISTING_MAX_SECONDS: Final[float] = 7.3


class _LeasedHostListingProvider(_NoWorkspacesMixin, ImbueCloudProvider):
    """Provider stub whose per-host outer listing reports each lease as a RUNNING host with no agents,
    isolating streaming discovery from the outer-SSH machinery. A host in
    ``_hanging_listing_release_by_host_id`` blocks its listing until that event is set."""

    _leases: list[LeasedHostInfo] = []
    _hanging_listing_release_by_host_id: dict[str, Event] = {}

    def _list_leased_hosts_cached(self) -> list[LeasedHostInfo]:
        return list(self._leases)

    def _host_keypair_paths(self, host_id: HostId) -> tuple[Path, Path]:
        return Path("/tmp/imbue-cloud-test-keys/ssh_key"), Path("/tmp/imbue-cloud-test-keys/ssh_key.pub")

    def _discover_one_leased_host(self, entry: LeasedHostInfo) -> tuple[DiscoveredHost, list[DiscoveredAgent]]:
        release = self._hanging_listing_release_by_host_id.get(entry.host_id)
        if release is not None:
            release.wait(timeout=_HANGING_LISTING_MAX_SECONDS)
        discovered_host = DiscoveredHost(
            host_id=HostId(entry.host_id),
            host_name=HostName(entry.host_name),
            provider_name=self.name,
            host_state=HostState.RUNNING,
        )
        return discovered_host, []


def test_discover_within_timeouts_attaches_lease_ssh_info(temp_mngr_ctx: MngrContext) -> None:
    """The streaming discovery result carries each discovered host's SSH endpoint (built from
    its lease, pointing at the container's inner sshd), so the poller can emit HOST_SSH_INFO."""
    host_id = HostId.generate()
    base_lease = _make_lease(host_id)
    lease = base_lease.model_copy_update(
        to_update(
            base_lease.field_ref().published_ports,
            [PublishedPortInfo(guest_port=59000, protocol=PublishedPortProtocol.UDP, host_port=22012)],
        ),
    )
    provider = _LeasedHostListingProvider.model_construct(
        name=ProviderInstanceName("imbue-cloud-test"),
        mngr_ctx=temp_mngr_ctx,
        _leases=[lease],
    )

    result = provider.discover_hosts_and_agents_within_timeouts(
        cg=temp_mngr_ctx.concurrency_group,
        host_discovery_timeout_seconds=30.0,
        agent_discovery_timeout_seconds=30.0,
    )

    assert len(result.host_ssh_infos) == 1
    emitted_host_id, ssh_info = result.host_ssh_infos[0]
    assert emitted_host_id == host_id
    # The endpoint targets the container's inner sshd (container_ssh_port), not the outer VPS port.
    assert ssh_info.host == lease.vps_address
    assert ssh_info.port == lease.container_ssh_port
    assert ssh_info.user == lease.ssh_user
    # The lease's published ports ride beside the SSH info, so the poller emits them with it.
    assert result.host_published_endpoints == (
        (
            host_id,
            (PublishedEndpoint(guest_port=59000, protocol=PortProtocol.UDP, host=lease.vps_address, host_port=22012),),
        ),
    )


def test_discover_within_timeouts_pins_container_host_key(temp_mngr_ctx: MngrContext) -> None:
    """Streaming discovery pins the advertised container endpoint's host key into the per-host
    known_hosts. Without this the desktop latchkey reverse tunnel opens a strict SSH connection
    to vps_address:container_ssh_port and rejects it as 'not found in known_hosts'."""
    host_id = HostId.generate()
    base_lease = _make_lease(host_id)
    lease = base_lease.model_copy_update(
        to_update(base_lease.field_ref().container_host_public_key, "ssh-ed25519 AAAAcontainerkey"),
    )
    provider = _LeasedHostListingProvider.model_construct(
        name=ProviderInstanceName("imbue-cloud-test"),
        mngr_ctx=temp_mngr_ctx,
        _leases=[lease],
    )

    provider.discover_hosts_and_agents_within_timeouts(
        cg=temp_mngr_ctx.concurrency_group,
        host_discovery_timeout_seconds=30.0,
        agent_discovery_timeout_seconds=30.0,
    )

    # The advertised container endpoint ([vps_address]:container_ssh_port) must have a matching
    # known_hosts entry carrying the connector-recorded container host key.
    contents = provider._host_known_hosts_path(host_id).read_text()
    container_entry_prefix = format_as_known_hosts_address(lease.vps_address, lease.container_ssh_port)
    assert any(line.startswith(f"{container_entry_prefix} ") for line in contents.splitlines())
    assert "AAAAcontainerkey" in contents


def test_discover_within_timeouts_reports_a_host_whose_listing_hangs_as_unknown(temp_mngr_ctx: MngrContext) -> None:
    """One leased host whose outer listing hangs is reported unknown, and the poll completes without it.

    A host too loaded to answer its outer SSH must not hold the whole account's poll open
    until the provider-level timeout, which would read as the provider failing.
    """
    answering_host_id = HostId.generate()
    hanging_host_id = HostId.generate()
    release_hanging_listing = Event()
    provider = _LeasedHostListingProvider.model_construct(
        name=ProviderInstanceName("imbue-cloud-test"),
        mngr_ctx=temp_mngr_ctx,
        _leases=[_make_lease(answering_host_id), _make_lease(hanging_host_id)],
        _hanging_listing_release_by_host_id={str(hanging_host_id): release_hanging_listing},
    )

    started_at = time.monotonic()
    try:
        result = provider.discover_hosts_and_agents_within_timeouts(
            cg=temp_mngr_ctx.concurrency_group,
            host_discovery_timeout_seconds=0.5,
            agent_discovery_timeout_seconds=0.5,
        )
        elapsed_seconds = time.monotonic() - started_at
    finally:
        release_hanging_listing.set()

    assert [host.host_id for host in result.hosts] == [answering_host_id]
    assert result.unknown_host_ids == (hanging_host_id,)
    assert [host_id for host_id, _ in result.host_ssh_infos] == [answering_host_id]
    assert elapsed_seconds < _HANGING_LISTING_MAX_SECONDS


class _CannedListingProvider(_NoWorkspacesMixin, ImbueCloudProvider):
    """Provider stub that feeds ``discover_hosts_and_agents`` a canned outer-listing ``raw`` dict,
    isolating the streaming ref-building loop from the real outer-SSH machinery."""

    _lease: LeasedHostInfo | None = None
    _raw: Mapping[str, Any] | None = None

    def _list_leased_hosts_cached(self) -> list[LeasedHostInfo]:
        return [self._lease] if self._lease is not None else []

    def _collect_listing_raw_via_outer(
        self, lease: LeasedHostInfo, known_container_id: str | None, unchanged_fingerprint: str | None
    ) -> tuple[dict[str, Any] | None, str | None, bool]:
        assert self._raw is not None
        return dict(self._raw), None, False


def test_discover_hosts_and_agents_carries_agent_labels_as_certified_data(temp_mngr_ctx: MngrContext) -> None:
    """Streaming discovery refs must carry each agent's ``data`` as ``certified_data`` so label
    filters (e.g. the minds forward's ``has(agent.labels.is_primary)``) see the labels. Without it
    the refs are label-less and every imbue_cloud agent is silently dropped by such a filter."""
    host_id = HostId.generate()
    lease = _make_lease(host_id)
    agent_id = str(AgentId.generate())
    agent_data = {
        "id": agent_id,
        "name": "primary-agent",
        "labels": {"is_primary": "true", "team": "minds"},
        "type": "codex",
    }
    raw = {
        "container_state": RUNNING_CONTAINER_STATE,
        "certified_data": {"image": "some-image"},
        "agents": [{"data": agent_data}],
    }
    provider = _CannedListingProvider.model_construct(
        name=ProviderInstanceName("imbue-cloud-test"),
        mngr_ctx=temp_mngr_ctx,
        _lease=lease,
        _raw=raw,
    )

    agents_by_host = provider.discover_hosts_and_agents(cg=temp_mngr_ctx.concurrency_group)

    all_agents = [agent for agents in agents_by_host.values() for agent in agents]
    assert len(all_agents) == 1
    discovered_agent = all_agents[0]
    assert discovered_agent.certified_data == agent_data
    # The label filter the minds forward applies reads through the ``labels`` property.
    assert discovered_agent.labels["is_primary"] == "true"


class _MultiHostDiscoveryProvider(_NoWorkspacesMixin, ImbueCloudProvider):
    """Provider stub with per-lease outer-listing behavior, isolating the parallel
    fan-out in ``discover_hosts_and_agents`` across several leased hosts at once.

    A host missing from ``_raw_by_host_id`` simulates an outer-SSH failure for
    that host (returns ``(None, ..., False)``, the same shape a real unreachable
    box produces). ``_delay_seconds`` simulates each host's outer-SSH round trip
    taking real wall time, so the per-host checks overlap when they run in
    parallel; ``_max_in_flight`` records the most checks ever in progress at
    once, which a sequential loop can never push above one.
    """

    _leases: list[LeasedHostInfo] = []
    _raw_by_host_id: dict[HostId, Mapping[str, Any]] = {}
    _delay_seconds: float = 0.0
    _in_flight_lock: Lock = PrivateAttr(default_factory=Lock)
    _in_flight_count: int = 0
    _max_in_flight: int = 0

    def _list_leased_hosts_cached(self) -> list[LeasedHostInfo]:
        return list(self._leases)

    @contextmanager
    def _tracking_in_flight(self) -> Generator[None, None, None]:
        with self._in_flight_lock:
            self._in_flight_count += 1
            self._max_in_flight = max(self._max_in_flight, self._in_flight_count)
        try:
            yield
        finally:
            with self._in_flight_lock:
                self._in_flight_count -= 1

    def _collect_listing_raw_via_outer(
        self, lease: LeasedHostInfo, known_container_id: str | None, unchanged_fingerprint: str | None
    ) -> tuple[dict[str, Any] | None, str | None, bool]:
        with self._tracking_in_flight():
            if self._delay_seconds:
                # An Event that nothing ever sets, waited on with a timeout, blocks the
                # calling thread for the timeout -- the codebase's idiom for a bounded
                # wait in a test (see mngr_caller_test.py) instead of a bare time.sleep.
                Event().wait(timeout=self._delay_seconds)
            raw = self._raw_by_host_id.get(HostId(lease.host_id))
        if raw is None:
            return None, "simulated outer SSH failure", False
        return dict(raw), None, False


def _running_raw() -> dict[str, Any]:
    return {
        "container_state": RUNNING_CONTAINER_STATE,
        "certified_data": {"image": "some-image"},
        "agents": [],
    }


# this tests: IF 6 hosts each take 0.4s to check
# THEN: several of those checks are in progress at the same moment, and the whole
# call finishes well before the 2.4s a one-after-another loop would need
def test_discover_hosts_and_agents_fans_out_across_hosts_in_parallel(temp_mngr_ctx: MngrContext) -> None:
    """N leased hosts are checked concurrently, not one after another.

    This is the property a sequential per-host loop was missing (MIND-230):
    wall time scaled with fleet size until, on a 13-workspace account, it broke
    every 30-second-budgeted caller of this discovery path. This test fails
    against the old sequential implementation and should keep failing if a
    future change accidentally reverts to it.

    Concurrency is asserted from the overlap the provider stub observes (a
    sequential loop never has two checks in flight) rather than from a tight
    wall-clock bound, which a loaded CI sandbox can miss by staggering the
    fan-out's thread starts.
    """
    host_count = 6
    per_host_delay_seconds = 0.4
    leases = [_make_lease(HostId.generate()) for _ in range(host_count)]
    provider = _MultiHostDiscoveryProvider.model_construct(
        name=ProviderInstanceName("imbue-cloud-test"),
        mngr_ctx=temp_mngr_ctx,
        _leases=leases,
        _raw_by_host_id={HostId(lease.host_id): _running_raw() for lease in leases},
        _delay_seconds=per_host_delay_seconds,
    )

    started_at = time.monotonic()
    agents_by_host = provider.discover_hosts_and_agents(cg=temp_mngr_ctx.concurrency_group)
    elapsed_seconds = time.monotonic() - started_at

    assert len(agents_by_host) == host_count
    assert provider._max_in_flight > 1, "the per-host checks never overlapped -- looks sequential, not parallel"
    # A sequential loop cannot finish before host_count * per_host_delay_seconds
    # (2.4s here) regardless of load, so this bound only ever fails a regression.
    assert elapsed_seconds < host_count * per_host_delay_seconds, (
        f"took {elapsed_seconds:.2f}s for {host_count} hosts at {per_host_delay_seconds}s each -- "
        "looks sequential, not parallel"
    )


# this tests: IF 4 hosts answer fine and 1 host fails, all checked at the same time
# THEN: the 4 good hosts still come back correct -- one host's failure doesn't spoil the others
def test_discover_hosts_and_agents_isolates_one_hosts_failure_under_concurrency(
    temp_mngr_ctx: MngrContext,
) -> None:
    """A host whose outer SSH fails falls back to its lease-only stub without
    affecting the other hosts' results, even when every host is resolved
    concurrently (not just when they run one at a time, as the old sequential
    loop's tests only ever exercised)."""
    ok_leases = [_make_lease(HostId.generate()) for _ in range(4)]
    failing_lease = _make_lease(HostId.generate())
    provider = _MultiHostDiscoveryProvider.model_construct(
        name=ProviderInstanceName("imbue-cloud-test"),
        mngr_ctx=temp_mngr_ctx,
        _leases=[*ok_leases, failing_lease],
        _raw_by_host_id={HostId(lease.host_id): _running_raw() for lease in ok_leases},
    )

    agents_by_host = provider.discover_hosts_and_agents(cg=temp_mngr_ctx.concurrency_group)

    assert len(agents_by_host) == 5
    failing_host_id = HostId(failing_lease.host_id)
    failing_host_ref = next(host_ref for host_ref in agents_by_host if host_ref.host_id == failing_host_id)
    assert failing_host_ref.host_state == HostState.UNKNOWN
    ok_host_refs = [host_ref for host_ref in agents_by_host if host_ref.host_id != failing_host_id]
    assert len(ok_host_refs) == 4
    assert all(host_ref.host_state == HostState.RUNNING for host_ref in ok_host_refs)


# this tests: IF 20 hosts are all checked at the same time
# THEN: every single one's result lands correctly in the shared cache -- none get dropped or overwritten
def test_discover_hosts_and_agents_caches_every_hosts_listing_under_concurrency(
    temp_mngr_ctx: MngrContext,
) -> None:
    """Every concurrently-discovered host's raw listing lands in the shared cache
    dict under its own host_id.

    A functional-correctness check, not a proof that ``_listing_raw_cache_lock`` specifically
    is load-bearing: CPython's GIL makes same-size dict writes to distinct keys
    effectively atomic already, so this test would likely still pass with the
    lock removed. The lock stays as cheap, correct defensive practice against
    dict-resize edge cases and any future change to where the GIL is released."""
    host_count = 20
    leases = [_make_lease(HostId.generate()) for _ in range(host_count)]
    raw_by_host_id = {HostId(lease.host_id): _running_raw() for lease in leases}
    provider = _MultiHostDiscoveryProvider.model_construct(
        name=ProviderInstanceName("imbue-cloud-test"),
        mngr_ctx=temp_mngr_ctx,
        _leases=leases,
        _raw_by_host_id=raw_by_host_id,
    )

    provider.discover_hosts_and_agents(cg=temp_mngr_ctx.concurrency_group)

    for lease in leases:
        host_id = HostId(lease.host_id)
        assert provider._listing_raw_cache[host_id] == raw_by_host_id[host_id]


class _HubCreatingDiscoveryProvider(_MultiHostDiscoveryProvider):
    """Records the gevent Hub each per-host read creates on its worker thread,
    standing in for the pyinfra command the real outer listing runs."""

    _hubs: list[Hub] = []

    def _collect_listing_raw_via_outer(
        self, lease: LeasedHostInfo, known_container_id: str | None, unchanged_fingerprint: str | None
    ) -> tuple[dict[str, Any] | None, str | None, bool]:
        with self._in_flight_lock:
            self._hubs.append(gevent.get_hub())
        return super()._collect_listing_raw_via_outer(lease, known_container_id, unchanged_fingerprint)


# this tests: IF each host's read touches gevent on its worker thread (as pyinfra does)
# THEN: every one of those per-thread hubs is destroyed by the time discovery returns
def test_discover_hosts_and_agents_destroys_each_worker_threads_gevent_hub(temp_mngr_ctx: MngrContext) -> None:
    """A hub left behind by a discovery worker pins a pipe pair and its object graph for the
    life of the process; a long-running ``mngr observe`` polls this every 30s, so it grows
    without bound."""
    leases = [_make_lease(HostId.generate()) for _ in range(3)]
    provider = _HubCreatingDiscoveryProvider.model_construct(
        name=ProviderInstanceName("imbue-cloud-test"),
        mngr_ctx=temp_mngr_ctx,
        _leases=leases,
        _raw_by_host_id={HostId(lease.host_id): _running_raw() for lease in leases},
        _hubs=[],
    )

    provider.discover_hosts_and_agents(cg=temp_mngr_ctx.concurrency_group)

    assert len(provider._hubs) == len(leases)
    assert all(hub.loop is None for hub in provider._hubs), "a discovery worker thread left its gevent Hub alive"


class _LogCapture:
    """Captures loguru messages and levels for test assertions."""

    def __init__(self) -> None:
        self.messages: list[str] = []
        self.levels: list[str] = []

    def sink(self, message: Any) -> None:
        record = message.record
        self.messages.append(record["message"])
        self.levels.append(record["level"].name)


@contextmanager
def _capture_logs() -> Generator[_LogCapture, None, None]:
    """Context manager that installs a loguru sink and yields a _LogCapture."""
    cap = _LogCapture()
    handler_id = logger.add(cap.sink, level="TRACE", format="{message}")
    try:
        yield cap
    finally:
        logger.remove(handler_id)


class _AuthFailureOuterProvider(_NoWorkspacesMixin, ImbueCloudProvider):
    """Provider stub whose outer-SSH connection always rejects.

    Unlike ``_MultiHostDiscoveryProvider``, this does NOT stub out
    ``_collect_listing_raw_via_outer`` -- it exercises the real method's
    ``except HostAuthenticationError`` branch, so the logging that branch does
    is real logging, not a simulated stand-in for it.
    """

    _lease: LeasedHostInfo | None = None

    def _list_leased_hosts_cached(self) -> list[LeasedHostInfo]:
        return [self._lease] if self._lease is not None else []

    def _build_outer_host_for_lease(self, leased: LeasedHostInfo) -> OuterHostInterface:
        raise HostAuthenticationError("simulated: this machine's key was rejected")


# this tests: IF a host's real (unstubbed) outer-SSH connection is rejected
# THEN: the failure is logged at WARNING, not discarded, and the reason is cached for later surfacing
def test_discover_hosts_and_agents_logs_a_real_outer_ssh_failure(temp_mngr_ctx: MngrContext) -> None:
    """Verifies the logging/surfacing claim made in PR review discussion end to
    end, through the real (unstubbed) failure path -- not through a test double
    that bypasses it, which is what every other failure-path test in this file
    does for speed and isolation."""
    host_id = HostId.generate()
    lease = _make_lease(host_id)
    provider = _AuthFailureOuterProvider.model_construct(
        name=ProviderInstanceName("imbue-cloud-test"),
        mngr_ctx=temp_mngr_ctx,
        host_dir=Path("/tmp/imbue-cloud-test-host-dir"),
        _lease=lease,
    )

    with _capture_logs() as logs:
        agents_by_host = provider.discover_hosts_and_agents(cg=temp_mngr_ctx.concurrency_group)

    warning_messages = [m for m, level in zip(logs.messages, logs.levels, strict=True) if level == "WARNING"]
    assert any("outer SSH authentication failed" in m for m in warning_messages), logs.messages

    host_ref = next(iter(agents_by_host))
    assert host_ref.host_state == HostState.UNAUTHENTICATED
    cached = provider._listing_raw_cache[host_id]
    assert cached["outer_ssh_is_auth_failure"] is True
    assert "simulated" in cached["outer_ssh_error"]


class _CrashingOuterProvider(_NoWorkspacesMixin, ImbueCloudProvider):
    """Provider stub whose outer-SSH connection raises something that
    ``_collect_listing_raw_via_outer`` does NOT catch -- a genuine bug, not an
    expected host-unreachable/auth-rejected condition."""

    _lease: LeasedHostInfo | None = None

    def _list_leased_hosts_cached(self) -> list[LeasedHostInfo]:
        return [self._lease] if self._lease is not None else []

    def _build_outer_host_for_lease(self, leased: LeasedHostInfo) -> OuterHostInterface:
        raise RuntimeError("simulated: a genuine bug, not an expected SSH failure")


# this tests: IF a host's check raises something that is not an expected SSH failure (a real bug)
# THEN: it is never caught and discarded -- it propagates out so nobody has to debug a phantom missing workspace
def test_discover_hosts_and_agents_does_not_swallow_an_unexpected_exception(temp_mngr_ctx: MngrContext) -> None:
    """Only HostAuthenticationError/MngrError are treated as expected host
    failures inside _collect_listing_raw_via_outer. Anything else must fail
    loud through the concurrent fan-out exactly as it did through the old
    sequential loop -- catching and discarding it here would turn a real bug
    into a workspace that silently vanishes from `mngr list`."""
    host_id = HostId.generate()
    lease = _make_lease(host_id)
    provider = _CrashingOuterProvider.model_construct(
        name=ProviderInstanceName("imbue-cloud-test"),
        mngr_ctx=temp_mngr_ctx,
        host_dir=Path("/tmp/imbue-cloud-test-host-dir"),
        _lease=lease,
    )

    with pytest.raises(RuntimeError, match="simulated: a genuine bug"):
        provider.discover_hosts_and_agents(cg=temp_mngr_ctx.concurrency_group)


def test_ensure_host_key_pinned_does_not_clobber_a_recorded_key(temp_mngr_ctx: MngrContext) -> None:
    """A slow-path rebuilt container key (authoritatively recorded) must survive a later
    add-if-absent ensure from the connector's stale initial key (the protection is per
    keytype, not per whole endpoint -- see the foreign-keytype test below)."""
    provider = ImbueCloudProvider.model_construct(
        name=ProviderInstanceName("imbue-cloud-test"), mngr_ctx=temp_mngr_ctx
    )
    host_id = HostId.generate()
    provider._record_host_key(host_id, "203.0.113.7", 2222, "ssh-ed25519 AAAArebuiltkey")
    known_hosts_path = provider._ensure_host_key_pinned(host_id, "203.0.113.7", 2222, "ssh-ed25519 AAAAinitialkey")
    contents = known_hosts_path.read_text()
    assert "AAAArebuiltkey" in contents
    assert "AAAAinitialkey" not in contents


def test_ensure_host_key_pinned_records_connector_key_on_a_fresh_host(temp_mngr_ctx: MngrContext) -> None:
    """On a machine with no prior known_hosts entry, the connector-provided key is pinned (no scan)."""
    provider = ImbueCloudProvider.model_construct(
        name=ProviderInstanceName("imbue-cloud-test"), mngr_ctx=temp_mngr_ctx
    )
    host_id = HostId.generate()
    known_hosts_path = provider._ensure_host_key_pinned(host_id, "203.0.113.8", 2222, "ssh-ed25519 AAAAconnectorkey")
    assert "AAAAconnectorkey" in known_hosts_path.read_text()


def test_ensure_host_key_pinned_is_a_noop_when_key_is_none(temp_mngr_ctx: MngrContext) -> None:
    """A None key (connector too old) leaves known_hosts empty -- never trust-on-first-use."""
    provider = ImbueCloudProvider.model_construct(
        name=ProviderInstanceName("imbue-cloud-test"), mngr_ctx=temp_mngr_ctx
    )
    host_id = HostId.generate()
    known_hosts_path = provider._ensure_host_key_pinned(host_id, "203.0.113.9", 2222, None)
    assert known_hosts_path.read_text() == ""


def test_ensure_host_key_pinned_pins_outer_key_when_only_container_entry_exists(temp_mngr_ctx: MngrContext) -> None:
    """The outer (:22, bare-host pattern) key must still be pinned when a container
    ([host]:2222) entry is already present -- the bare host is a substring of the
    bracketed container line, so a substring check would wrongly skip it."""
    provider = ImbueCloudProvider.model_construct(
        name=ProviderInstanceName("imbue-cloud-test"), mngr_ctx=temp_mngr_ctx
    )
    host_id = HostId.generate()
    provider._ensure_host_key_pinned(host_id, "203.0.113.10", 2222, "ssh-ed25519 AAAAcontainerkey")
    known_hosts_path = provider._ensure_host_key_pinned(host_id, "203.0.113.10", 22, "ssh-ed25519 AAAAouterkey")
    contents = known_hosts_path.read_text()
    assert "AAAAcontainerkey" in contents
    assert "AAAAouterkey" in contents


def test_ensure_host_key_pinned_pins_when_only_a_foreign_keytype_entry_exists(temp_mngr_ctx: MngrContext) -> None:
    """An entry of a different keytype for the same endpoint must not block the pin --
    otherwise the endpoint is starved of the one key strict checking actually needs."""
    provider = ImbueCloudProvider.model_construct(
        name=ProviderInstanceName("imbue-cloud-test"), mngr_ctx=temp_mngr_ctx
    )
    host_id = HostId.generate()
    provider._record_host_key(host_id, "203.0.113.11", 2222, "ssh-rsa AAAArsakey")
    known_hosts_path = provider._ensure_host_key_pinned(host_id, "203.0.113.11", 2222, "ssh-ed25519 AAAAed25519key")
    contents = known_hosts_path.read_text()
    assert "AAAArsakey" in contents
    assert "AAAAed25519key" in contents


class _FastPathGuardProvider(_NoWorkspacesMixin, ImbueCloudProvider):
    """Reaches the ``fast_mode=require`` start-arg guard without real account/lease I/O."""

    _did_reach_fast_path: bool = False
    _fast_path_published_ports: tuple[PublishedPortDeclaration, ...] = ()

    def _require_account(self, override: str | None = None) -> ImbueCloudAccount:
        return ImbueCloudAccount("tester@imbue.com")

    def _get_access_token(self, account: ImbueCloudAccount) -> SecretStr:
        return SecretStr("fake-token")

    def _create_host_fast_path(
        self,
        *,
        name: HostName,
        attributes: LeaseAttributes,
        token: SecretStr,
        region: str | None,
        published_ports: Sequence[PublishedPortDeclaration],
    ) -> Host:
        self._did_reach_fast_path = True
        self._fast_path_published_ports = tuple(published_ports)
        return cast(Host, OfflineHost.model_construct())


# Minimal build args that select the fast (adopt) path with a valid repo identity.
_FAST_PATH_BUILD_ARGS: tuple[str, ...] = (
    "repo_url=https://github.com/imbue-ai/default-workspace-template.git",
    "repo_branch_or_tag=minds-v0.3.2",
    "fast_mode=require",
)


def _make_fast_path_guard_provider(mngr_ctx: MngrContext) -> _FastPathGuardProvider:
    return _FastPathGuardProvider.model_construct(
        name=ProviderInstanceName("imbue-cloud-test"),
        mngr_ctx=mngr_ctx,
        _did_reach_fast_path=False,
    )


def test_fast_path_allows_start_args_the_baked_container_already_carries(temp_mngr_ctx: MngrContext) -> None:
    """fast_mode=require must accept the pool_host template's docker run flags.

    The pre-baked container is already created with these, so requesting them on
    the adopt path is consistent rather than a conflict -- this is what keeps the
    fast and slow paths accepting the same start args.
    """
    provider = _make_fast_path_guard_provider(temp_mngr_ctx)
    host = provider.create_host(
        HostName("mind-test"),
        start_args=["--restart=unless-stopped", "--workdir=/", "--security-opt=no-new-privileges"],
        build_args=list(_FAST_PATH_BUILD_ARGS),
    )
    assert provider._did_reach_fast_path
    assert isinstance(host, OfflineHost)


def test_create_host_carries_the_declared_ports_into_the_lease(temp_mngr_ctx: MngrContext) -> None:
    """The declared ports travel with the lease request (specs/published-ports): the
    connector only leases a host baked with exactly this set."""
    provider = _make_fast_path_guard_provider(temp_mngr_ctx)
    declarations = parse_published_port_declarations(["59000/udp", "59000/tcp"])
    provider.create_host(HostName("mind-test"), build_args=list(_FAST_PATH_BUILD_ARGS), published_ports=declarations)
    assert provider._fast_path_published_ports == declarations


def test_fast_path_rejects_start_args_the_baked_container_cannot_honor(temp_mngr_ctx: MngrContext) -> None:
    """A start arg outside the adoptable set still fails (the adopted container
    cannot apply it without a rebuild), and the error names only that arg."""
    provider = _make_fast_path_guard_provider(temp_mngr_ctx)
    with pytest.raises(MngrError) as exc_info:
        provider.create_host(
            HostName("mind-test"),
            start_args=["--restart=unless-stopped", "--privileged"],
            build_args=list(_FAST_PATH_BUILD_ARGS),
        )
    message = str(exc_info.value)
    assert "--privileged" in message
    assert "--restart=unless-stopped" not in message
    assert not provider._did_reach_fast_path


def test_fast_path_rejects_image_swap_and_names_only_the_image(temp_mngr_ctx: MngrContext) -> None:
    """An --image swap cannot be adopted, and with no offending start args the
    message names only the image (not an empty start-args list)."""
    provider = _make_fast_path_guard_provider(temp_mngr_ctx)
    with pytest.raises(MngrError) as exc_info:
        provider.create_host(
            HostName("mind-test"),
            image=ImageReference("ghcr.io/example/custom:latest"),
            start_args=["--restart=unless-stopped"],
            build_args=list(_FAST_PATH_BUILD_ARGS),
        )
    message = str(exc_info.value)
    assert "ghcr.io/example/custom:latest" in message
    assert "start args" not in message
    assert not provider._did_reach_fast_path


# Sticky agent labels (husk fix): discovery persists the identity (name +
# certified_data) of the agents seen in the last complete outer-listing pass
# (one that includes the services agent), and re-attaches that full set -- each
# marked ``"stale": true`` -- in the fallback paths (outer SSH unreachable, a
# successful pass with zero agents, a pass that lacks the services agent, or a
# stopped host).
# This keeps a transiently-unreachable workspace's labels (most importantly
# ``is_primary``), so it never collapses to a single label-less "husk" agent and
# vanishes from consumers that filter on labels. Persisting to disk lets the
# identity survive an app/forward relaunch into a flaky-network window.


_STICKY_PROVIDER_NAME = ProviderInstanceName("imbue-cloud-test")


class _SequencedListingProvider(_NoWorkspacesMixin, ImbueCloudProvider):
    """Drives ``discover_hosts_and_agents`` against a queue of canned outer-listing responses.

    Each ``discover_hosts_and_agents`` pass pops one ``(raw, error, is_auth)``
    tuple, so a test can script a successful pass followed by an unreachable one
    and assert on how identity is persisted and re-attached. Everything below the
    outer-SSH boundary (the persist/load-from-disk logic, the ref-building loop)
    runs for real against ``mngr_ctx.profile_dir``.
    """

    _lease: LeasedHostInfo | None = None
    _responses: list[tuple[dict[str, Any] | None, str | None, bool]] = []

    def _list_leased_hosts_cached(self) -> list[LeasedHostInfo]:
        return [self._lease] if self._lease is not None else []

    def _collect_listing_raw_via_outer(
        self, lease: LeasedHostInfo, known_container_id: str | None, unchanged_fingerprint: str | None
    ) -> tuple[dict[str, Any] | None, str | None, bool]:
        return self._responses.pop(0)


def _agent_data(name: str, labels: Mapping[str, str], agent_type: str) -> dict[str, Any]:
    return {"id": str(AgentId.generate()), "name": name, "labels": dict(labels), "type": agent_type}


def _services_agent_data() -> dict[str, Any]:
    """A pool host's services agent, which carries the workspace's ``is_primary`` label."""
    return _agent_data("system-services", {"is_primary": "true"}, "system-services")


def _persist_cache_without_services_agent(provider: ImbueCloudProvider, host_id: HostId, agent_name: str) -> None:
    """Seed the host's sticky-identity cache with a single non-services agent, as a partial listing once left it."""
    provider._persist_last_known_agents(
        host_id,
        [
            DiscoveredAgent(
                agent_id=AgentId.generate(),
                agent_name=AgentName(agent_name),
                host_id=host_id,
                provider_name=provider.name,
                certified_data={"labels": {}},
            )
        ],
    )


def _raw_with_agents(agent_datas: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "container_state": RUNNING_CONTAINER_STATE,
        "certified_data": {"image": "some-image"},
        "agents": [{"data": data} for data in agent_datas],
    }


def _make_sequenced_provider(
    lease: LeasedHostInfo,
    responses: list[tuple[dict[str, Any] | None, str | None, bool]],
    mngr_ctx: MngrContext,
) -> _SequencedListingProvider:
    return _SequencedListingProvider.model_construct(
        name=_STICKY_PROVIDER_NAME,
        mngr_ctx=mngr_ctx,
        _lease=lease,
        _responses=list(responses),
    )


def _only_entry(
    result: dict[DiscoveredHost, list[DiscoveredAgent]],
) -> tuple[DiscoveredHost, list[DiscoveredAgent]]:
    assert len(result) == 1
    host_ref, agents = next(iter(result.items()))
    return host_ref, agents


def test_unreachable_pass_reattaches_all_cached_agents_marked_stale(temp_mngr_ctx: MngrContext) -> None:
    """A successful pass persists every agent; a following unreachable pass re-attaches
    the FULL cached set (including system-services), each with its labels and a stale marker."""
    host_id = HostId.generate()
    lease = _make_lease(host_id)
    primary = _agent_data("primary-agent", {"is_primary": "true"}, "codex")
    services = _agent_data("system-services", {"is_system": "true"}, "system-services")
    provider = _make_sequenced_provider(
        lease,
        [
            (_raw_with_agents([primary, services]), None, False),
            (None, "outer SSH unreachable: connection timed out", False),
        ],
        temp_mngr_ctx,
    )

    _, live_agents = _only_entry(provider.discover_hosts_and_agents(cg=temp_mngr_ctx.concurrency_group))
    # Live refs carry the real data and are NOT marked stale.
    assert {str(agent.agent_name) for agent in live_agents} == {"primary-agent", "system-services"}
    assert all("stale" not in agent.certified_data for agent in live_agents)

    host_ref, cached_agents = _only_entry(provider.discover_hosts_and_agents(cg=temp_mngr_ctx.concurrency_group))
    # The host is truthfully UNKNOWN -- unreachable is non-evidence about the
    # container (cached data restores identity, not liveness).
    assert host_ref.host_state == HostState.UNKNOWN
    # The full agent set survives -- not a single bare lease stub.
    assert {str(agent.agent_name) for agent in cached_agents} == {"primary-agent", "system-services"}
    # Every re-attached agent is marked stale and keeps its labels.
    assert all(agent.certified_data.get("stale") is True for agent in cached_agents)
    primary_ref = next(agent for agent in cached_agents if str(agent.agent_name) == "primary-agent")
    assert primary_ref.labels["is_primary"] == "true"


def test_cached_identity_survives_a_fresh_provider_instance(temp_mngr_ctx: MngrContext) -> None:
    """The identity is persisted to disk, so a brand-new provider instance (the app/forward
    relaunch case) re-attaches it on an unreachable pass -- the production failure mode."""
    host_id = HostId.generate()
    lease = _make_lease(host_id)
    primary = _services_agent_data()

    first_provider = _make_sequenced_provider(lease, [(_raw_with_agents([primary]), None, False)], temp_mngr_ctx)
    first_provider.discover_hosts_and_agents(cg=temp_mngr_ctx.concurrency_group)

    # A fresh instance shares only the profile_dir + provider name, so it must read
    # the persisted cache from disk (no in-memory carry-over).
    second_provider = _make_sequenced_provider(lease, [(None, "outer SSH unreachable", False)], temp_mngr_ctx)
    host_ref, agents = _only_entry(second_provider.discover_hosts_and_agents(cg=temp_mngr_ctx.concurrency_group))

    assert [str(agent.agent_name) for agent in agents] == ["system-services"]
    assert agents[0].labels["is_primary"] == "true"
    assert agents[0].certified_data.get("stale") is True


def test_an_unchanged_listing_does_not_rewrite_the_persisted_identity(temp_mngr_ctx: MngrContext) -> None:
    """Listings repeat every few seconds between full polls, so the sticky-identity file is written
    (an atomic replace, hence a new inode) only when the listing's agents actually changed."""
    host_id = HostId.generate()
    lease = _make_lease(host_id)
    services = _services_agent_data()
    chat = _agent_data("chat", {}, "claude")
    provider = _make_sequenced_provider(
        lease,
        [
            (_raw_with_agents([services]), None, False),
            (_raw_with_agents([services]), None, False),
            (_raw_with_agents([services, chat]), None, False),
        ],
        temp_mngr_ctx,
    )
    identity_path = provider._last_known_agents_path(host_id)

    provider.discover_hosts_and_agents(cg=temp_mngr_ctx.concurrency_group)
    first_inode = identity_path.stat().st_ino
    provider.discover_hosts_and_agents(cg=temp_mngr_ctx.concurrency_group)
    unchanged_inode = identity_path.stat().st_ino
    provider.discover_hosts_and_agents(cg=temp_mngr_ctx.concurrency_group)
    changed_inode = identity_path.stat().st_ino

    assert unchanged_inode == first_inode
    assert changed_inode != first_inode
    assert set(json.loads(identity_path.read_text())) == {services["id"], chat["id"]}


def test_outer_auth_rejection_mints_unauthenticated_and_reattaches_cached_agents(temp_mngr_ctx: MngrContext) -> None:
    """An outer-SSH auth rejection mints UNAUTHENTICATED (not UNKNOWN: the
    container was never observed, and a restart routes through the same rejected
    key, so it is terminal rather than restart-worthy) and re-attaches cached
    identity just like the UNKNOWN fallback does."""
    host_id = HostId.generate()
    lease = _make_lease(host_id)
    primary = _services_agent_data()
    provider = _make_sequenced_provider(
        lease,
        [
            (_raw_with_agents([primary]), None, False),
            (None, "outer SSH authentication failed", True),
        ],
        temp_mngr_ctx,
    )

    provider.discover_hosts_and_agents(cg=temp_mngr_ctx.concurrency_group)
    host_ref, agents = _only_entry(provider.discover_hosts_and_agents(cg=temp_mngr_ctx.concurrency_group))

    assert host_ref.host_state == HostState.UNAUTHENTICATED
    assert [str(agent.agent_name) for agent in agents] == ["system-services"]
    assert agents[0].certified_data.get("stale") is True


def test_empty_agents_successful_pass_reattaches_cached_agents(temp_mngr_ctx: MngrContext) -> None:
    """A successful pass that lists zero agents (stopped container / empty data.json) re-attaches
    the cached identity rather than synthesizing a bare lease stub."""
    host_id = HostId.generate()
    lease = _make_lease(host_id)
    primary = _services_agent_data()
    provider = _make_sequenced_provider(
        lease,
        [
            (_raw_with_agents([primary]), None, False),
            (_raw_with_agents([]), None, False),
        ],
        temp_mngr_ctx,
    )

    provider.discover_hosts_and_agents(cg=temp_mngr_ctx.concurrency_group)
    _, agents = _only_entry(provider.discover_hosts_and_agents(cg=temp_mngr_ctx.concurrency_group))

    assert [str(agent.agent_name) for agent in agents] == ["system-services"]
    assert agents[0].certified_data.get("stale") is True


def test_a_listing_without_the_services_agent_reports_the_last_complete_agents(temp_mngr_ctx: MngrContext) -> None:
    """A listing that lacks the services agent is partial (e.g. cut off by a container stop), so it is
    answered with the last complete set, marked stale, and does not replace it in the cache."""
    host_id = HostId.generate()
    lease = _make_lease(host_id)
    services = _services_agent_data()
    worker = _agent_data("worker", {}, "claude")
    provider = _make_sequenced_provider(
        lease,
        [
            (_raw_with_agents([worker, services]), None, False),
            (_raw_with_agents([worker]), None, False),
            (None, "outer SSH unreachable", False),
        ],
        temp_mngr_ctx,
    )
    provider.discover_hosts_and_agents(cg=temp_mngr_ctx.concurrency_group)

    _, partial_agents = _only_entry(provider.discover_hosts_and_agents(cg=temp_mngr_ctx.concurrency_group))
    _, cached_agents = _only_entry(provider.discover_hosts_and_agents(cg=temp_mngr_ctx.concurrency_group))

    assert [str(agent.agent_name) for agent in partial_agents] == ["worker", "system-services"]
    assert all(agent.certified_data.get("stale") is True for agent in partial_agents)
    assert [str(agent.agent_name) for agent in cached_agents] == ["worker", "system-services"]


def test_a_partial_listing_is_kept_when_the_cached_agents_lack_the_services_agent_too(
    temp_mngr_ctx: MngrContext,
) -> None:
    """A cache that is itself partial is no substitute for the live listing: the live agents are reported as-is."""
    host_id = HostId.generate()
    lease = _make_lease(host_id)
    new_worker = _agent_data("new-worker", {}, "claude")
    provider = _make_sequenced_provider(lease, [(_raw_with_agents([new_worker]), None, False)], temp_mngr_ctx)
    _persist_cache_without_services_agent(provider, host_id, "old-worker")

    _, agents = _only_entry(provider.discover_hosts_and_agents(cg=temp_mngr_ctx.concurrency_group))

    assert [str(agent.agent_name) for agent in agents] == ["new-worker"]
    assert "stale" not in agents[0].certified_data


def test_agent_details_of_a_partial_listing_keep_the_cached_services_agent(temp_mngr_ctx: MngrContext) -> None:
    """``get_host_and_agent_details`` (what ``mngr list`` and ``mngr observe`` read) renders the cached
    services agent a partial listing lacks, alongside the agents that listing did report."""
    host_id = HostId.generate()
    lease = _make_lease(host_id)
    worker = _agent_data("worker", {}, "claude")
    provider = _make_sequenced_provider(
        lease,
        [
            (_raw_with_agents([worker, _services_agent_data()]), None, False),
            (_raw_with_agents([worker]), None, False),
        ],
        temp_mngr_ctx,
    )
    provider.discover_hosts_and_agents(cg=temp_mngr_ctx.concurrency_group)
    host_ref, agent_refs = _only_entry(provider.discover_hosts_and_agents(cg=temp_mngr_ctx.concurrency_group))

    _, agent_details_list = provider.get_host_and_agent_details(host_ref, agent_refs)

    assert [(str(details.name), details.labels.get("is_primary")) for details in agent_details_list] == [
        ("worker", None),
        ("system-services", "true"),
    ]


def _build_listed_idle_agent_details(
    temp_mngr_ctx: MngrContext, listing_fields: Mapping[str, str]
) -> AgentDetails | None:
    """The details of a listed agent between turns whose pane runs its process, its row extended by ``listing_fields``."""
    provider = _make_sequenced_provider(_make_lease(HostId.generate()), [], temp_mngr_ctx)
    agent_raw: dict[str, Any] = {
        "data": {"id": str(AgentId.generate()), "name": "worker", "type": "unknown-type", "command": "my-agent"},
        "tmux_info": "0|my-agent|100",
        "is_active": False,
        **listing_fields,
    }
    return provider._build_agent_details_from_raw(
        agent_raw=agent_raw,
        host_details=HostDetails(id=HostId.generate(), name="test-host", provider_name=_STICKY_PROVIDER_NAME),
        ssh_activity=None,
        ps_output="",
    )


def test_build_agent_details_from_raw_publishes_the_turn_end_of_a_listed_agent(temp_mngr_ctx: MngrContext) -> None:
    details = _build_listed_idle_agent_details(temp_mngr_ctx, {"raw_turn_end": FAILED_TURN_END_LINE})

    assert details is not None
    assert (details.state, details.turn_end) == (AgentLifecycleState.WAITING, FAILED_TURN_END)


def test_build_agent_details_from_raw_publishes_the_session_title_of_a_listed_agent(
    temp_mngr_ctx: MngrContext,
) -> None:
    details = _build_listed_idle_agent_details(temp_mngr_ctx, {"session_title": "Fix the login bug"})

    assert details is not None
    assert details.session_title == "Fix the login bug"


def test_build_agent_details_from_raw_reads_an_agent_listed_by_its_versioned_file_as_waiting_under_its_pid(
    temp_mngr_ctx: MngrContext,
) -> None:
    provider = _make_sequenced_provider(_make_lease(HostId.generate()), [], temp_mngr_ctx)
    agent_raw: dict[str, Any] = {
        "data": {
            "id": str(AgentId.generate()),
            "name": "worker",
            "type": VERSIONED_FILE_AGENT_TYPE,
            "command": "bash launch.sh",
        },
        "tmux_info": VERSIONED_FILE_AGENT_PANE_INFO,
        "is_active": False,
    }

    with versioned_file_agent_type_registered():
        details = provider._build_agent_details_from_raw(
            agent_raw=agent_raw,
            host_details=HostDetails(id=HostId.generate(), name="test-host", provider_name=_STICKY_PROVIDER_NAME),
            ssh_activity=None,
            ps_output=VERSIONED_FILE_AGENT_PS_OUTPUT,
        )

    assert details is not None
    assert (details.state, details.pid) == (AgentLifecycleState.WAITING, VERSIONED_FILE_AGENT_PID)


def test_first_discovery_with_no_cache_falls_back_to_bare_lease_stub(temp_mngr_ctx: MngrContext) -> None:
    """With no successful pass ever observed, an unreachable pass behaves exactly as today:
    a single lease stub named by the lease's agent_id, with no cached (stale) identity."""
    host_id = HostId.generate()
    lease = _make_lease(host_id)
    provider = _make_sequenced_provider(lease, [(None, "outer SSH unreachable", False)], temp_mngr_ctx)

    host_ref, agents = _only_entry(provider.discover_hosts_and_agents(cg=temp_mngr_ctx.concurrency_group))

    assert host_ref.host_state == HostState.UNKNOWN
    assert len(agents) == 1
    assert str(agents[0].agent_id) == lease.agent_id
    assert "stale" not in agents[0].certified_data


def test_leased_host_whose_container_is_missing_is_listed_as_failed_with_cached_agents(
    temp_mngr_ctx: MngrContext,
) -> None:
    """A leased VM with no container still holds its paid lease, so discovery must keep listing it.

    This is the state a destroy leaves behind when its data wipe ran but the lease
    release failed. Reporting it DESTROYED (as the missing container used to) made
    every consumer read the host as gone and the leaked lease vanished from view;
    FAILED keeps it listed, terminal, and destroyable, with its last-known agents
    re-attached so it keeps its labels.
    """
    host_id = HostId.generate()
    lease = _make_lease(host_id)
    primary = _services_agent_data()
    provider = _make_sequenced_provider(
        lease,
        [(_raw_with_agents([primary]), None, False), ({"container_missing": True}, None, False)],
        temp_mngr_ctx,
    )
    provider.discover_hosts_and_agents(cg=temp_mngr_ctx.concurrency_group)

    host_ref, agents = _only_entry(provider.discover_hosts_and_agents(cg=temp_mngr_ctx.concurrency_group))

    assert host_ref.host_state == HostState.FAILED
    assert [agent.labels.get("is_primary") for agent in agents] == ["true"]
    assert agents[0].certified_data.get("stale") is True


def test_reattached_identity_flows_through_to_agent_details(temp_mngr_ctx: MngrContext) -> None:
    """The full round trip: a successful pass persists identity, an unreachable pass re-attaches it,
    and ``get_host_and_agent_details`` shapes the re-attached refs into AgentDetails that still carry
    the workspace name and ``is_primary`` label -- the end-to-end path that keeps a transiently
    unreachable workspace in the sidebar instead of collapsing it to a husk."""
    host_id = HostId.generate()
    lease = _make_lease(host_id)
    primary = _services_agent_data()
    provider = _make_sequenced_provider(
        lease,
        [
            (_raw_with_agents([primary]), None, False),
            (None, "outer SSH unreachable: connection timed out", False),
        ],
        temp_mngr_ctx,
    )

    # First pass persists the agent's identity; the second (unreachable) pass re-attaches it.
    provider.discover_hosts_and_agents(cg=temp_mngr_ctx.concurrency_group)
    host_ref, agent_refs = _only_entry(provider.discover_hosts_and_agents(cg=temp_mngr_ctx.concurrency_group))
    assert host_ref.host_state == HostState.UNKNOWN

    # The rich-details path shapes the re-attached refs into AgentDetails without any change of its
    # own -- the cached name and labels flow straight through, and the host stays truthfully UNKNOWN.
    host_details, agent_details_list = provider.get_host_and_agent_details(host_ref, agent_refs)
    assert host_details.state == HostState.UNKNOWN
    assert host_details.failure_reason is not None
    assert len(agent_details_list) == 1
    agent_details = agent_details_list[0]
    assert str(agent_details.name) == "system-services"
    assert agent_details.labels["is_primary"] == "true"


# Sticky host_dir: a container is baked with one host_dir layout and keeps it
# for life, but the provider config is account-wide. Discovery resolves the real
# location as part of its one outer-SSH pass; recording it per host is what lets
# the later operations (`mngr exec`, `mngr start`, the minds SSH broker) address
# the same directory rather than the account-wide default.


def _raw_at_host_dir(host_dir: str) -> dict[str, Any]:
    raw = _raw_with_agents([_agent_data("primary-agent", {"is_primary": "true"}, "codex")])
    return {**raw, "host_dir": host_dir}


def test_discovery_records_the_host_dir_a_pre_declutter_host_actually_uses(temp_mngr_ctx: MngrContext) -> None:
    """The recorded location must survive into a fresh provider instance.

    Every `mngr exec` is its own process, so an in-memory answer would be lost
    before the host object that needs it is built -- which is exactly how a
    healthy old workspace ended up failing with "Agent not found on host".
    """
    host_id = HostId.generate()
    lease = _make_lease(host_id)

    discovering = _make_sequenced_provider(lease, [(_raw_at_host_dir("/mngr"), None, False)], temp_mngr_ctx)
    discovering.discover_hosts_and_agents(cg=temp_mngr_ctx.concurrency_group)

    later = _make_sequenced_provider(lease, [], temp_mngr_ctx)
    assert later.to_offline_host(host_id).host_dir == Path("/mngr")


def test_a_host_with_no_recorded_dir_defers_to_the_provider_default(temp_mngr_ctx: MngrContext) -> None:
    """A host this client has never discovered must not be guessed at."""
    host_id = HostId.generate()
    provider = _make_sequenced_provider(_make_lease(host_id), [], temp_mngr_ctx)

    assert provider.to_offline_host(host_id).host_dir_override is None


def test_an_unreadable_pass_does_not_overwrite_the_recorded_host_dir(temp_mngr_ctx: MngrContext) -> None:
    """Only a pass that found certified data proves where the host_dir is.

    A container whose inner data could not be read reports the configured
    default by construction, so trusting it would let one bad pass overwrite a
    good record with a guess -- and re-break every later exec and start.
    """
    host_id = HostId.generate()
    lease = _make_lease(host_id)
    unreadable = {
        "container_state": RUNNING_CONTAINER_STATE,
        "certified_data": {},
        "agents": [],
        "host_dir": "/home/user/.mngr",
    }
    provider = _make_sequenced_provider(
        lease, [(_raw_at_host_dir("/mngr"), None, False), (unreadable, None, False)], temp_mngr_ctx
    )

    provider.discover_hosts_and_agents(cg=temp_mngr_ctx.concurrency_group)
    provider.discover_hosts_and_agents(cg=temp_mngr_ctx.concurrency_group)

    assert provider.to_offline_host(host_id).host_dir == Path("/mngr")


@pytest.mark.parametrize(
    ("configured", "expected_fallback"),
    [("/home/user/.mngr", "/mngr"), ("/mngr", "/home/user/.mngr")],
)
def test_the_listing_probe_offers_the_other_layout_whichever_one_is_configured(
    configured: str, expected_fallback: str, temp_mngr_ctx: MngrContext
) -> None:
    """The candidate list must not assume the client is on the newer layout.

    ``ImbueCloudProviderConfig.host_dir`` still defaults to ``/mngr`` -- only a
    minds-authored account block names ``/home/user/.mngr``. A bare CLI therefore
    resolves the old layout, and offering it no candidates left it unable to read
    any host baked under the new one.
    """
    provider = _SequencedListingProvider.model_construct(
        name=_STICKY_PROVIDER_NAME,
        mngr_ctx=temp_mngr_ctx,
        host_dir=Path(configured),
        _lease=_make_lease(HostId.generate()),
        _responses=[],
    )

    assert provider._fallback_host_dirs() == (expected_fallback,)


def _reader_over(present: dict[str, bytes]) -> Callable[[str], bytes]:
    def read(path: str) -> bytes:
        if path not in present:
            raise FileNotFoundError(path)
        return present[path]

    return read


def test_leasing_reports_the_layout_the_pool_host_was_actually_baked_with() -> None:
    """The winning candidate's path is what tells the lease which layout it got.

    A fresh lease has no discovery pass behind it, so this is the only proof of
    the layout available before the host object is built. Losing it left a
    mismatched client addressing the configured directory, where the pre-baked
    agent's data.json reads as missing and the adopt fast path silently
    re-provisions an already-provisioned container.
    """
    raw, path = _read_first_existing_host_record(
        ("/home/user/.mngr/data.json", "/mngr/data.json"),
        _reader_over({"/mngr/data.json": b"{}"}),
        "203.0.113.7",
    )

    assert raw == b"{}"
    assert path == "/mngr/data.json"


def test_leasing_prefers_the_configured_layout_when_both_records_exist() -> None:
    """Candidates are ordered by the caller; the first hit wins, never a later one."""
    _raw, path = _read_first_existing_host_record(
        ("/home/user/.mngr/data.json", "/mngr/data.json"),
        _reader_over({"/home/user/.mngr/data.json": b"{}", "/mngr/data.json": b"{}"}),
        "203.0.113.7",
    )

    assert path == "/home/user/.mngr/data.json"


def test_a_read_failure_other_than_a_missing_file_is_not_read_as_the_other_layout() -> None:
    """Only FileNotFoundError means "not this layout".

    A permissions or transport error must surface, not silently demote the
    configured layout and hand back the wrong directory to record.
    """

    def read(path: str) -> bytes:
        raise PermissionError(path)

    with pytest.raises(PermissionError):
        _read_first_existing_host_record(("/home/user/.mngr/data.json", "/mngr/data.json"), read, "203.0.113.7")


def test_no_host_record_at_any_candidate_is_an_error() -> None:
    """Every candidate missing means the lease cannot proceed, not a default guess."""
    with pytest.raises(MngrError, match="no host record found"):
        _read_first_existing_host_record(
            ("/home/user/.mngr/data.json", "/mngr/data.json"), _reader_over({}), "203.0.113.7"
        )


def _connect_to_local_leased_container(
    tmp_path: Path,
    port: int,
    client_private_key_path: Path,
    pinned_host_key_path: Path,
    sshd_wait_timeout_seconds: float,
) -> paramiko.SSHClient:
    """Connect to a leased container at ``127.0.0.1:port`` whose known_hosts pins ``pinned_host_key_path``."""
    return _connect_to_leased_container(
        vps_address="127.0.0.1",
        container_ssh_port=port,
        private_key_path=client_private_key_path,
        known_hosts_path=build_test_known_hosts_file(pinned_host_key_path, port, tmp_path / "known_hosts"),
        connect_timeout_seconds=10.0,
        sshd_wait_timeout_seconds=sshd_wait_timeout_seconds,
    )


def _assert_authenticated_and_close(client: paramiko.SSHClient) -> None:
    with closing(client):
        transport = client.get_transport()
        assert transport is not None and transport.is_authenticated()


def test_connecting_to_a_leased_container_opens_one_connection_when_its_sshd_is_up(tmp_path: Path) -> None:
    """The lease has just reached this sshd, so no readiness handshake precedes the real connect."""
    client_private_key_path, host_key_path = make_client_and_host_ssh_keys(tmp_path)
    with in_process_paramiko_sshd(
        host_key_path, client_private_key_path, is_auth_held=False, dropped_connection_count=0
    ) as (port, server):
        client = _connect_to_local_leased_container(
            tmp_path, port, client_private_key_path, host_key_path, sshd_wait_timeout_seconds=10.0
        )
        _assert_authenticated_and_close(client)

        assert server.accepted_connection_count == 1


def test_connecting_to_a_leased_container_waits_for_its_sshd_and_retries_after_a_failed_connect(
    tmp_path: Path,
) -> None:
    client_private_key_path, host_key_path = make_client_and_host_ssh_keys(tmp_path)
    with in_process_paramiko_sshd(
        host_key_path, client_private_key_path, is_auth_held=False, dropped_connection_count=1
    ) as (port, server):
        client = _connect_to_local_leased_container(
            tmp_path, port, client_private_key_path, host_key_path, sshd_wait_timeout_seconds=10.0
        )
        _assert_authenticated_and_close(client)

        # The dropped first connect, the readiness handshake, then the retried connect.
        assert server.accepted_connection_count == 3


def test_connecting_to_a_leased_container_waits_for_its_sshd_after_a_failed_connect(tmp_path: Path) -> None:
    """A failed first connect falls back to waiting for the sshd, whose timeout is what surfaces."""
    client_private_key_path, host_key_path = make_client_and_host_ssh_keys(tmp_path)

    with pytest.raises(MngrError, match="SSH server not ready"):
        _connect_to_local_leased_container(
            tmp_path, find_free_port(), client_private_key_path, host_key_path, sshd_wait_timeout_seconds=0.3
        )


def test_connecting_to_a_leased_container_waits_for_its_sshd_after_a_connect_cut_off_in_the_handshake(
    tmp_path: Path,
) -> None:
    """paramiko reports an sshd that hangs up during key exchange as a bare EOFError, which is still a failed connect."""
    client_private_key_path, host_key_path = make_client_and_host_ssh_keys(tmp_path)

    with ssh_listener_that_hangs_up_after_its_banner() as port:
        with pytest.raises(MngrError, match="SSH server not ready"):
            _connect_to_local_leased_container(
                tmp_path, port, client_private_key_path, host_key_path, sshd_wait_timeout_seconds=0.3
            )


def test_connecting_to_a_leased_container_that_serves_an_unpinned_host_key_fails_without_retrying(
    tmp_path: Path,
) -> None:
    client_private_key_path, host_key_path = make_client_and_host_ssh_keys(tmp_path)
    (tmp_path / "other").mkdir()
    _other_client_key_path, other_host_key_path = make_client_and_host_ssh_keys(tmp_path / "other")
    with in_process_paramiko_sshd(
        host_key_path, client_private_key_path, is_auth_held=False, dropped_connection_count=0
    ) as (port, server):
        with pytest.raises(MngrError, match="SSH connect to leased container"):
            _connect_to_local_leased_container(
                tmp_path, port, client_private_key_path, other_host_key_path, sshd_wait_timeout_seconds=600.0
            )

        assert server.accepted_connection_count == 1


def test_connecting_to_a_leased_container_without_its_known_hosts_fails_without_waiting(tmp_path: Path) -> None:
    client_private_key_path, _host_key_path = make_client_and_host_ssh_keys(tmp_path)

    with pytest.raises(MngrError, match="failed to load known_hosts"):
        _connect_to_leased_container(
            vps_address="127.0.0.1",
            container_ssh_port=find_free_port(),
            private_key_path=client_private_key_path,
            known_hosts_path=tmp_path / "missing_known_hosts",
            connect_timeout_seconds=10.0,
            sshd_wait_timeout_seconds=600.0,
        )


def test_leased_info_from_workspace_projects_running_coordinates() -> None:
    workspace = make_workspace_info("running")

    leased = leased_info_from_workspace(workspace)

    assert str(leased.host_db_id) == "00000000-0000-0000-0000-0000000000aa"
    assert leased.vps_address == "10.0.0.9"
    assert leased.ssh_port == 22000
    assert leased.container_ssh_port == 22001
    assert leased.host_name == "my-workspace"
    assert leased.outer_host_public_key == "ssh-ed25519 AAAA outer"


def test_leased_info_from_workspace_rejects_missing_placement() -> None:
    workspace = make_workspace_info("running", with_placement=False)

    with pytest.raises(ImbueCloudConnectorError):
        leased_info_from_workspace(workspace)


def test_should_read_container_ca_trust_from_vm_only_for_a_slice() -> None:
    # Only a slice's container trusts a CA; an OVH host authorizes keys the normal way.
    assert should_read_container_ca_trust_from_vm(is_slice=True) is True
    assert should_read_container_ca_trust_from_vm(is_slice=False) is False


class _CannedWorkspaceClient(ImbueCloudConnectorClient):
    """Connector-client stub whose ``get_workspace`` returns a canned workspace (no HTTP)."""

    canned_workspace: WorkspaceInfo
    start_request_count: int = 0

    def get_workspace(self, access_token: SecretStr, host_db_id: str) -> WorkspaceInfo:
        return self.canned_workspace

    def start_workspace(self, access_token: SecretStr, host_db_id: str) -> WorkspaceStatus:
        self.start_request_count = self.start_request_count + 1
        return WorkspaceStatus.STARTING


def _advance_once(
    workspace: WorkspaceInfo, state: _WorkspaceStartPollState, token_calls: list[int] | None = None
) -> tuple[WorkspaceInfo | Exception | None, "_CannedWorkspaceClient"]:
    client = _CannedWorkspaceClient(base_url=AnyUrl("https://example.com"), canned_workspace=workspace)

    def token_provider() -> SecretStr:
        if token_calls is not None:
            token_calls.append(1)
        return SecretStr("tok")

    outcome = _advance_workspace_start(
        client,
        token_provider,
        "00000000-0000-0000-0000-0000000000aa",
        HostId("host-" + "a" * 32),
        state,
    )
    return outcome, client


def test_advance_workspace_start_distinguishes_terminal_statuses() -> None:
    # Running: success, the workspace itself comes back.
    running, _client = _advance_once(make_workspace_info("running"), _WorkspaceStartPollState())
    assert isinstance(running, WorkspaceInfo)

    # Stopped after our start request: the start failed server-side; the
    # recorded error surfaces.
    stopped, _client = _advance_once(
        make_workspace_info("stopped", with_placement=False, transition_error="no capacity"),
        _WorkspaceStartPollState(is_start_requested=True),
    )
    assert isinstance(stopped, WorkspaceStartFailedError)
    assert "no capacity" in str(stopped)

    # Crashed (operator abandon mid-start): terminal failure, not a 20-minute
    # poll-until-timeout; the message carries the reason and the recovery path.
    crashed, _client = _advance_once(
        make_workspace_info("crashed", with_placement=False, transition_error="box died"),
        _WorkspaceStartPollState(),
    )
    assert isinstance(crashed, WorkspaceStartFailedError)
    assert "box died" in str(crashed)
    assert "backup" in str(crashed)

    # An in-flight start keeps the poll going.
    starting, _client = _advance_once(
        make_workspace_info("starting", with_placement=False), _WorkspaceStartPollState(is_start_requested=True)
    )
    assert starting is None


def test_advance_workspace_start_requests_the_start_once_the_stop_lands() -> None:
    # Still stopping: wait it out (the connector refuses starts mid-stop);
    # no start request is issued yet.
    state = _WorkspaceStartPollState()
    outcome, client = _advance_once(make_workspace_info("stopping"), state)
    assert outcome is None
    assert client.start_request_count == 0
    assert state.is_start_requested is False

    # Stopped: the probe itself issues the start request, exactly once.
    outcome_after_stop, client_after_stop = _advance_once(make_workspace_info("stopped", with_placement=False), state)
    assert outcome_after_stop is None
    assert client_after_stop.start_request_count == 1
    assert state.is_start_requested is True


@pytest.mark.parametrize(
    ("held_kind", "expected_error", "expected_sentence"),
    [
        ("maintenance", ImbueCloudWorkspaceHeldError, WORKSPACE_HELD_MESSAGE),
        ("suspension", ImbueCloudWorkspaceHeldError, WORKSPACE_HELD_MESSAGE),
        ("retired", ImbueCloudWorkspaceRetiredError, WORKSPACE_RETIRED_MESSAGE),
    ],
)
@pytest.mark.parametrize("status", ["stopping", "stopped"])
def test_advance_workspace_start_refuses_a_held_stop_without_asking(
    held_kind: str, expected_error: type[ImbueCloudWorkspaceHeldError], expected_sentence: str, status: str
) -> None:
    # An operator hold is not the owner's to end: the poll refuses at once,
    # with the connector's own sentence (the retired verdict has its own),
    # instead of waiting out the stop or requesting a start the server would
    # refuse anyway.
    state = _WorkspaceStartPollState()
    outcome, client = _advance_once(make_workspace_info(status, with_placement=False, stop_kind=held_kind), state)
    assert isinstance(outcome, expected_error)
    assert str(outcome).startswith(expected_sentence)
    assert client.start_request_count == 0


def test_advance_workspace_start_treats_an_unknown_stop_kind_as_not_actionable() -> None:
    outcome, client = _advance_once(
        make_workspace_info("stopped", with_placement=False, stop_kind="quarantine"), _WorkspaceStartPollState()
    )
    assert isinstance(outcome, UnrecognizedWorkspaceStatusError)
    assert client.start_request_count == 0


@pytest.mark.parametrize("startable_kind", [None, "owner", "idle"])
def test_advance_workspace_start_requests_the_start_for_the_owners_own_stops(startable_kind: str | None) -> None:
    state = _WorkspaceStartPollState()
    outcome, client = _advance_once(
        make_workspace_info("stopped", with_placement=False, stop_kind=startable_kind), state
    )
    assert outcome is None
    assert client.start_request_count == 1


def test_advance_workspace_start_surfaces_an_old_connector_bounce_to_stopping() -> None:
    # Only an old connector lands a failed in-window restart back on
    # stopping; the recorded reason must surface within one poll cycle
    # instead of burning the rest of the window into a generic timeout.
    bounced, _client = _advance_once(
        make_workspace_info("stopping", transition_error="Error reading SSH protocol banner"),
        _WorkspaceStartPollState(is_start_requested=True),
    )
    assert isinstance(bounced, WorkspaceStartFailedError)
    assert "SSH protocol banner" in str(bounced)


def test_advance_workspace_start_fetches_a_token_every_probe() -> None:
    # The token is fetched per probe (refresh-near-expiry runs inside the
    # provider's token helper), so a poll outliving the token's remaining
    # validity keeps authenticating.
    state = _WorkspaceStartPollState()
    token_calls: list[int] = []
    _advance_once(make_workspace_info("starting", with_placement=False), state, token_calls)
    _advance_once(make_workspace_info("starting", with_placement=False), state, token_calls)
    assert len(token_calls) == 2


def test_advance_workspace_start_records_the_last_observed_status_and_error() -> None:
    # The poll state feeds the timeout message, so a start that never
    # converges names the real recorded reason instead of a bare timeout.
    state = _WorkspaceStartPollState()
    _advance_once(make_workspace_info("stopping", transition_error="box unreachable"), state)
    assert state.last_observed_status is WorkspaceStatus.STOPPING
    assert state.last_transition_error == "box unreachable"


def test_workspace_host_state_mapping_is_literal_for_every_status() -> None:
    # A stopping workspace is genuinely mid-stop (upload in flight; the
    # connector refuses starts until it lands on stopped), so it must not
    # render as an already-startable STOPPED.
    assert WORKSPACE_HOST_STATE_BY_STATUS[WorkspaceStatus.STOPPING] == HostState.STOPPING
    assert WORKSPACE_HOST_STATE_BY_STATUS[WorkspaceStatus.STOPPED] == HostState.STOPPED
    assert WORKSPACE_HOST_STATE_BY_STATUS[WorkspaceStatus.STARTING] == HostState.STARTING
    assert WORKSPACE_HOST_STATE_BY_STATUS[WorkspaceStatus.CRASHED] == HostState.CRASHED
    # Every non-running status must have a mapping (running never routes here).
    for status in WorkspaceStatus:
        if status != WorkspaceStatus.RUNNING:
            assert status in WORKSPACE_HOST_STATE_BY_STATUS


def test_start_refuses_a_workspace_whose_status_this_client_does_not_recognize() -> None:
    """A wire status coerced to UNKNOWN (a newer server) refuses the start with the update remedy.

    The refusal fires before any account/token resolution, so a bare provider
    suffices: driving a lifecycle transition from an unintelligible state
    would act blindly, and the accurate remedy is updating the app.
    """
    provider = ImbueCloudProvider.model_construct(name=ProviderInstanceName("imbue-cloud-test"))
    # "migrating" is not in this client's vocabulary; the WireEnum coerces it.
    workspace = make_workspace_info("migrating")
    assert workspace.status is WorkspaceStatus.UNKNOWN

    with pytest.raises(UnrecognizedWorkspaceStatusError, match="update the app"):
        provider._start_workspace_and_wait(HostId.generate(), workspace)


_VM_USER_KEY = "ssh-ed25519 AAAAVMUSER rotated-vm-host-key"
_CONTAINER_USER_KEY = "ssh-ed25519 AAAACONTUSER rotated-container-host-key"


class _PinMoveProvider(_NoWorkspacesMixin, ImbueCloudProvider):
    """Stub that roots the per-host state dir in a tmp path for pin-relocation tests."""

    _state_dir: Path = Path("/nonexistent-pin-move-state")

    def _host_state_dir(self, host_id: HostId) -> Path:
        return self._state_dir


def _make_pin_move_provider(tmp_path: Path, temp_mngr_ctx: MngrContext) -> _PinMoveProvider:
    return _PinMoveProvider.model_construct(
        name=ProviderInstanceName("imbue-cloud-test"),
        mngr_ctx=temp_mngr_ctx,
        _state_dir=tmp_path,
    )


def _adopt_at(provider: _PinMoveProvider, host_id: HostId, address: str, vm_port: int, container_port: int) -> Path:
    """Leave the per-host state as adoption does: user-origin pins at the endpoints, and the endpoints recorded."""
    known_hosts = provider._host_known_hosts_path(host_id)
    add_host_to_known_hosts(known_hosts, address, vm_port, _VM_USER_KEY, host_id=host_id, origin=HostKeyOrigin.USER)
    add_host_to_known_hosts(
        known_hosts, address, container_port, _CONTAINER_USER_KEY, host_id=host_id, origin=HostKeyOrigin.USER
    )
    record_bound_endpoints(
        provider._host_state_dir(host_id),
        BoundEndpoints(vps_address=address, ssh_port=vm_port, container_ssh_port=container_port),
    )
    return known_hosts


def _make_started_lease(host_id: HostId, address: str, vm_port: int, container_port: int) -> LeasedHostInfo:
    return LeasedHostInfo(
        host_db_id=LeaseDbId("lease-db-id"),
        vps_address=address,
        ssh_port=vm_port,
        ssh_user="root",
        container_ssh_port=container_port,
        agent_id=str(AgentId.generate()),
        host_id=str(host_id),
        host_name="moved-host",
        attributes={},
        leased_at="2025-01-01T00:00:00Z",
        outer_host_public_key="ssh-ed25519 AAAABAKEVM bake-vm-key",
        container_host_public_key="ssh-ed25519 AAAABAKEC bake-container-key",
    )


def test_adopted_host_pins_follow_a_relocation_ahead_of_the_connector_keys(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """After a restore moved the host (by anyone: this client, an admin, a rollback), the
    host's own pins land at the new endpoints before the connector-key fallback looks,
    so the bake-time keys adoption rotated away never enter the store."""
    host_id = HostId.generate()
    provider = _make_pin_move_provider(tmp_path, temp_mngr_ctx)
    known_hosts = _adopt_at(provider, host_id, "198.51.100.9", 22010, 22011)
    started = _make_started_lease(host_id, "203.0.113.99", 23010, 23011)

    provider._ensure_outer_host_key_known(started)
    provider._ensure_container_host_key_known(started)

    assert load_pins_by_endpoint(known_hosts, host_id) == {
        ("203.0.113.99", 23010): (_VM_USER_KEY, HostKeyOrigin.USER),
        ("203.0.113.99", 23011): (_CONTAINER_USER_KEY, HostKeyOrigin.USER),
    }
    assert "BAKE" not in known_hosts.read_text()
    assert load_bound_endpoints(tmp_path) == BoundEndpoints(
        vps_address="203.0.113.99", ssh_port=23010, container_ssh_port=23011
    )


def test_unadopted_host_falls_back_to_the_connector_recorded_keys(tmp_path: Path, temp_mngr_ctx: MngrContext) -> None:
    host_id = HostId.generate()
    provider = _make_pin_move_provider(tmp_path, temp_mngr_ctx)
    started = _make_started_lease(host_id, "203.0.113.99", 23010, 23011)

    provider._ensure_outer_host_key_known(started)
    provider._ensure_container_host_key_known(started)

    known_hosts = provider._host_known_hosts_path(host_id)
    assert load_pins_by_endpoint(known_hosts, host_id) == {
        ("203.0.113.99", 23010): ("ssh-ed25519 AAAABAKEVM bake-vm-key", HostKeyOrigin.BOOTSTRAP),
        ("203.0.113.99", 23011): ("ssh-ed25519 AAAABAKEC bake-container-key", HostKeyOrigin.BOOTSTRAP),
    }
    assert load_bound_endpoints(tmp_path) is None


def test_adopted_host_at_unchanged_endpoints_is_left_untouched(tmp_path: Path, temp_mngr_ctx: MngrContext) -> None:
    host_id = HostId.generate()
    provider = _make_pin_move_provider(tmp_path, temp_mngr_ctx)
    known_hosts = _adopt_at(provider, host_id, "203.0.113.99", 23010, 23011)
    started = _make_started_lease(host_id, "203.0.113.99", 23010, 23011)
    rendered_before = known_hosts.read_text()
    record_before = bound_endpoints_path(tmp_path).read_text()

    provider._ensure_outer_host_key_known(started)
    provider._ensure_container_host_key_known(started)

    assert known_hosts.read_text() == rendered_before
    assert bound_endpoints_path(tmp_path).read_text() == record_before


def test_persist_lease_meta_records_the_lease_endpoints(tmp_path: Path, temp_mngr_ctx: MngrContext) -> None:
    host_id = HostId.generate()
    provider = _make_pin_move_provider(tmp_path, temp_mngr_ctx)
    lease_result = LeaseResult(
        host_db_id=LeaseDbId("lease-db-id"),
        vps_address="203.0.113.99",
        ssh_port=23010,
        ssh_user="root",
        container_ssh_port=23011,
        agent_id=str(AgentId.generate()),
        host_id=str(host_id),
        host_name="fresh-host",
        published_ports=(PublishedPortInfo(guest_port=59000, protocol=PublishedPortProtocol.UDP, host_port=23012),),
    )

    provider._persist_lease_meta(host_id, lease_result)

    assert json.loads((tmp_path / "lease.json").read_text())["host_db_id"] == "lease-db-id"
    # The published endpoints are recorded beside the two sshd endpoints: a
    # restore re-picks all of them together.
    assert load_bound_endpoints(tmp_path) == BoundEndpoints(
        vps_address="203.0.113.99",
        ssh_port=23010,
        container_ssh_port=23011,
        published_endpoints=(
            PublishedEndpoint(guest_port=59000, protocol=PortProtocol.UDP, host="203.0.113.99", host_port=23012),
        ),
    )


class _CannedLifecycleProvider(ImbueCloudProvider):
    """Provider stub whose lifecycle listing reports canned non-running workspaces and no leases."""

    _workspaces: list[WorkspaceInfo] = []

    def _list_leased_hosts_cached(self) -> list[LeasedHostInfo]:
        return []

    def _list_workspaces_cached(self) -> list[WorkspaceInfo] | None:
        return list(self._workspaces)


def _stopped_workspace(host_id: HostId, memory_units: int | None = None, disk_gb: int | None = None) -> WorkspaceInfo:
    workspace = make_workspace_info("stopped", with_placement=False, memory_units=memory_units, disk_gb=disk_gb)
    return workspace.model_copy_update(
        to_update(workspace.field_ref().host_id, str(host_id)),
        to_update(workspace.field_ref().agent_id, str(AgentId.generate())),
    )


def _make_canned_lifecycle_provider(
    mngr_ctx: MngrContext, workspaces: list[WorkspaceInfo]
) -> _CannedLifecycleProvider:
    return _CannedLifecycleProvider.model_construct(
        name=ProviderInstanceName("imbue-cloud-test"),
        mngr_ctx=mngr_ctx,
        _workspaces=workspaces,
    )


def test_stopped_workspace_never_listed_here_is_discovered_as_a_labelled_services_agent(
    temp_mngr_ctx: MngrContext,
) -> None:
    """A stopped workspace this install has no cached agents for still surfaces its primary agent.

    The pool row's agent is the pre-baked ``system-services`` agent, so the
    stub carries that name and the ``is_primary`` label; a bare, label-less stub
    would be dropped by every consumer that recognizes a workspace by the label,
    making a stopped workspace vanish from the workspace list.
    """
    stopped_workspace = _stopped_workspace(HostId.generate())
    provider = _make_canned_lifecycle_provider(temp_mngr_ctx, [stopped_workspace])

    host_ref, agents = _only_entry(provider.discover_hosts_and_agents(cg=temp_mngr_ctx.concurrency_group))

    assert host_ref.host_state == HostState.STOPPED
    assert [str(agent.agent_id) for agent in agents] == [stopped_workspace.agent_id]
    assert str(agents[0].agent_name) == "system-services"
    assert agents[0].labels == {"is_primary": "true"}
    # A stub is a live statement about the row, not a replayed cache entry.
    assert "stale" not in agents[0].certified_data


def test_stopped_workspace_whose_cached_agents_lack_the_services_agent_still_surfaces_it(
    temp_mngr_ctx: MngrContext,
) -> None:
    """A stopped workspace is never re-listed, so a cache missing its services agent would hide that
    agent for good; the lifecycle row fills it in."""
    stopped_workspace = _stopped_workspace(HostId.generate())
    host_id = HostId(stopped_workspace.host_id)
    provider = _make_canned_lifecycle_provider(temp_mngr_ctx, [stopped_workspace])
    _persist_cache_without_services_agent(provider, host_id, "worker")

    host_ref, agents = _only_entry(provider.discover_hosts_and_agents(cg=temp_mngr_ctx.concurrency_group))

    assert host_ref.host_state == HostState.STOPPED
    assert [(str(agent.agent_name), agent.labels.get("is_primary")) for agent in agents] == [
        ("worker", None),
        ("system-services", "true"),
    ]
    assert str(agents[1].agent_id) == stopped_workspace.agent_id


def test_stopped_workspace_details_report_the_row_sizing_columns(temp_mngr_ctx: MngrContext) -> None:
    """A stopped workspace has no lease, yet its details carry the size the row records."""
    stopped_workspace = _stopped_workspace(HostId.generate(), memory_units=16, disk_gb=56)
    provider = _make_canned_lifecycle_provider(temp_mngr_ctx, [stopped_workspace])
    host_ref, agents = _only_entry(provider.discover_hosts_and_agents(cg=temp_mngr_ctx.concurrency_group))

    host_details, _agent_details = provider.get_host_and_agent_details(host_ref, agents)

    assert host_details.state == HostState.STOPPED
    assert host_details.resource is not None
    assert host_details.resource.memory_gb == 16.0
    assert host_details.resource.disk_gb == 56.0
    assert host_details.resource.cpu.count == 2


def test_get_host_resources_reads_the_row_sizing_columns_of_a_stopped_machine(temp_mngr_ctx: MngrContext) -> None:
    """A stopped machine has no lease, so its size must come from the full-lifecycle row."""
    stopped_machine = _stopped_workspace(HostId.generate(), memory_units=16, disk_gb=56)
    provider = _make_canned_lifecycle_provider(temp_mngr_ctx, [stopped_machine])

    resources = provider.get_host_resources(provider.to_offline_host(HostId(stopped_machine.host_id)))

    assert resources.memory_gb == 16.0
    assert resources.disk_gb == 56.0
    assert resources.cpu.count == 2


# destroy_host on a workspace with no lease entry: a stopped workspace holds its
# lease without appearing in the running-only lease listing.


class _LifecycleReleaseProvider(_CannedLifecycleProvider):
    """Canned-lifecycle provider stub that also answers the release path and records local cleanup."""

    _cleanup_calls: list[HostId] = []

    def _require_account(self, override: str | None = None) -> ImbueCloudAccount:
        return ImbueCloudAccount("user@example.com")

    def _get_access_token(self, account: ImbueCloudAccount) -> SecretStr:
        return SecretStr("token")

    def _cleanup_local_host_state(self, host_id: HostId) -> None:
        self._cleanup_calls.append(host_id)


def _make_lifecycle_release_provider(
    temp_mngr_ctx: MngrContext, workspaces: list[WorkspaceInfo]
) -> tuple[_LifecycleReleaseProvider, _RecordingReleaseClient]:
    client = _RecordingReleaseClient()
    provider = _LifecycleReleaseProvider.model_construct(
        name=ProviderInstanceName("imbue-cloud-test"),
        client=client,
        mngr_ctx=temp_mngr_ctx,
        _workspaces=workspaces,
        _cleanup_calls=[],
    )
    return provider, client


def test_destroy_host_releases_the_lease_of_a_stopped_workspace(temp_mngr_ctx: MngrContext) -> None:
    """The exact leaked-lease bug: a stopped workspace has no lease entry, and its destroy
    used to run local cleanup only, leaving the row leased and counted against the quota."""
    host_id = HostId.generate()
    workspace = make_workspace_info("stopped", with_placement=False)
    stopped_workspace = workspace.model_copy_update(to_update(workspace.field_ref().host_id, str(host_id)))
    provider, client = _make_lifecycle_release_provider(temp_mngr_ctx, [stopped_workspace])

    provider.destroy_host(host_id)

    assert client.release_calls == [str(stopped_workspace.host_db_id)]
    assert provider._cleanup_calls == [host_id]


def test_destroy_host_of_a_workspace_the_connector_does_not_know_runs_local_cleanup_only(
    temp_mngr_ctx: MngrContext,
) -> None:
    host_id = HostId.generate()
    provider, client = _make_lifecycle_release_provider(temp_mngr_ctx, [])

    provider.destroy_host(host_id)

    assert client.release_calls == []
    assert provider._cleanup_calls == [host_id]


# this tests: IF a host object is built from a lease (any create path, the slow path's rebuilt container included)
# THEN: the lease's agent id rides along as the pre-baked id, so the services agent is created at that id
def test_build_host_object_always_pins_the_lease_agent_id(temp_mngr_ctx: MngrContext) -> None:
    """The agent id the connector knows the lease by (record stub, share coordinate, the
    lease-record sweep's join) is the pool row's agent id. A slow-path rebuild
    that let mngr mint a fresh id left every one of those out of step (a
    record-less lease, a duplicate list entry), so the id must be pinned on
    every path -- the host decides adopt-vs-full-create from its on-disk state,
    never from this object."""
    provider = ImbueCloudProvider.model_construct(
        name=ProviderInstanceName("imbue-cloud-test"),
        mngr_ctx=temp_mngr_ctx,
        host_dir=Path("/tmp/imbue-cloud-test-host-dir"),
        config=ImbueCloudProviderConfig(account=ImbueCloudAccount("alice@example.com")),
    )
    host_id = HostId.generate()
    # An OVH-style lease (container port equal to the configured publish
    # port) so no slice adoption is attempted: the build stays local.
    lease = _make_lease(host_id).model_copy_update(
        to_update(_make_lease(host_id).field_ref().container_ssh_port, provider.config.container_ssh_port)
    )

    host = provider._build_host_object(lease, is_freshly_leased_by_this_process=False)

    assert host.pre_baked_agent_id == AgentId(lease.agent_id)
    assert host.id == host_id


# this tests: IF the fast path builds its host from the lease response
# THEN: the host carries that response's published endpoints, and a host built from a listing carries none
def test_build_host_object_gives_only_the_freshly_leased_host_its_lease_endpoints(
    temp_mngr_ctx: MngrContext,
) -> None:
    provider = ImbueCloudProvider.model_construct(
        name=ProviderInstanceName("imbue-cloud-test"),
        mngr_ctx=temp_mngr_ctx,
        host_dir=Path("/tmp/imbue-cloud-test-host-dir"),
        config=ImbueCloudProviderConfig(account=ImbueCloudAccount("alice@example.com")),
    )
    base_lease = _make_lease(HostId.generate())
    lease = base_lease.model_copy_update(
        to_update(base_lease.field_ref().container_ssh_port, provider.config.container_ssh_port),
        to_update(
            base_lease.field_ref().published_ports,
            (PublishedPortInfo(guest_port=59000, protocol=PublishedPortProtocol.UDP, host_port=22012),),
        ),
    )

    fresh_host = provider._build_host_object(lease, is_freshly_leased_by_this_process=True)
    listed_host = provider._build_host_object(lease, is_freshly_leased_by_this_process=False)

    assert fresh_host.lease_published_endpoints == (
        PublishedEndpoint(guest_port=59000, protocol=PortProtocol.UDP, host="203.0.113.42", host_port=22012),
    )
    assert listed_host.lease_published_endpoints is None


# discover_host_and_agents: the single-host read a pinned address (AGENT@HOST_ID.PROVIDER)
# uses instead of discovery. It must report what discovery would for that host while
# running the outer-SSH listing of that host alone.


class _PinnedReadProvider(ImbueCloudProvider):
    """Provider stub with canned leases and lifecycle rows, recording which hosts the outer listing was run for."""

    _leases: list[LeasedHostInfo] = []
    _workspaces: list[WorkspaceInfo] = []
    _responses_by_host_id: dict[HostId, tuple[dict[str, Any] | None, str | None, bool]] = {}
    _listed_host_ids: list[HostId] = []

    def _list_leased_hosts_cached(self) -> list[LeasedHostInfo]:
        return list(self._leases)

    def _list_workspaces_cached(self) -> list[WorkspaceInfo] | None:
        return list(self._workspaces)

    def _collect_listing_raw_via_outer(
        self, lease: LeasedHostInfo, known_container_id: str | None, unchanged_fingerprint: str | None
    ) -> tuple[dict[str, Any] | None, str | None, bool]:
        host_id = HostId(lease.host_id)
        self._listed_host_ids.append(host_id)
        return self._responses_by_host_id[host_id]


def _make_pinned_read_provider(
    mngr_ctx: MngrContext,
    leases: list[LeasedHostInfo],
    workspaces: list[WorkspaceInfo],
    responses_by_host_id: Mapping[HostId, tuple[dict[str, Any] | None, str | None, bool]],
) -> _PinnedReadProvider:
    return _PinnedReadProvider.model_construct(
        name=_STICKY_PROVIDER_NAME,
        mngr_ctx=mngr_ctx,
        _leases=leases,
        _workspaces=workspaces,
        _responses_by_host_id=dict(responses_by_host_id),
        _listed_host_ids=[],
    )


def test_pinned_read_of_a_running_lease_lists_that_host_alone(temp_mngr_ctx: MngrContext) -> None:
    leases = [_make_lease(HostId.generate()) for _ in range(3)]
    pinned_host_id = HostId(leases[1].host_id)
    primary = _agent_data("primary-agent", {"is_primary": "true"}, "codex")
    provider = _make_pinned_read_provider(
        temp_mngr_ctx,
        leases,
        [],
        {HostId(lease.host_id): (_raw_with_agents([primary]), None, False) for lease in leases},
    )

    host_ref, agents = provider.discover_host_and_agents(cg=temp_mngr_ctx.concurrency_group, host_id=pinned_host_id)

    assert provider._listed_host_ids == [pinned_host_id]
    assert (host_ref.host_id, host_ref.host_state) == (pinned_host_id, HostState.RUNNING)
    assert [str(agent.agent_id) for agent in agents] == [primary["id"]]


def test_pinned_read_of_a_stopped_workspace_returns_its_last_known_agents_without_ssh(
    temp_mngr_ctx: MngrContext,
) -> None:
    host_id = HostId.generate()
    lease = _make_lease(host_id)
    primary = _services_agent_data()
    running = _make_pinned_read_provider(
        temp_mngr_ctx, [lease], [], {host_id: (_raw_with_agents([primary]), None, False)}
    )
    running.discover_host_and_agents(cg=temp_mngr_ctx.concurrency_group, host_id=host_id)
    stopped = _make_pinned_read_provider(temp_mngr_ctx, [], [_stopped_workspace(host_id)], {})

    host_ref, agents = stopped.discover_host_and_agents(cg=temp_mngr_ctx.concurrency_group, host_id=host_id)

    assert stopped._listed_host_ids == []
    assert host_ref.host_state == HostState.STOPPED
    assert [str(agent.agent_id) for agent in agents] == [primary["id"]]


def test_streaming_discovery_reports_stopped_workspaces_alongside_leased_hosts(temp_mngr_ctx: MngrContext) -> None:
    """The per-host-bounded streaming poll lists each lease over SSH and takes stopped workspaces from the lifecycle listing."""
    running_host_id = HostId.generate()
    stopped_host_id = HostId.generate()
    stopped_workspace = _stopped_workspace(stopped_host_id)
    primary = _agent_data("primary-agent", {"is_primary": "true"}, "codex")
    provider = _make_pinned_read_provider(
        temp_mngr_ctx,
        [_make_lease(running_host_id)],
        [stopped_workspace],
        {running_host_id: (_raw_with_agents([primary]), None, False)},
    )

    result = provider.discover_hosts_and_agents_within_timeouts(
        cg=temp_mngr_ctx.concurrency_group,
        host_discovery_timeout_seconds=5.0,
        agent_discovery_timeout_seconds=5.0,
    )

    assert provider._listed_host_ids == [running_host_id]
    assert {(host.host_id, host.host_state) for host in result.hosts} == {
        (running_host_id, HostState.RUNNING),
        (stopped_host_id, HostState.STOPPED),
    }
    assert {str(agent.agent_id) for agent in result.agents} == {primary["id"], stopped_workspace.agent_id}
    assert result.unknown_host_ids == ()
    assert [host_id for host_id, _ in result.host_ssh_infos] == [running_host_id]


def test_pinned_read_of_a_host_the_account_does_not_have_is_not_found(temp_mngr_ctx: MngrContext) -> None:
    lease = _make_lease(HostId.generate())
    provider = _make_pinned_read_provider(
        temp_mngr_ctx, [lease], [], {HostId(lease.host_id): (_running_raw(), None, False)}
    )

    with pytest.raises(HostNotFoundError):
        provider.discover_host_and_agents(cg=temp_mngr_ctx.concurrency_group, host_id=HostId.generate())

    assert provider._listed_host_ids == []


def test_pinned_read_of_an_unreachable_host_falls_back_to_its_last_known_agents(temp_mngr_ctx: MngrContext) -> None:
    host_id = HostId.generate()
    lease = _make_lease(host_id)
    primary = _services_agent_data()
    reachable = _make_pinned_read_provider(
        temp_mngr_ctx, [lease], [], {host_id: (_raw_with_agents([primary]), None, False)}
    )
    reachable.discover_host_and_agents(cg=temp_mngr_ctx.concurrency_group, host_id=host_id)
    unreachable = _make_pinned_read_provider(
        temp_mngr_ctx, [lease], [], {host_id: (None, "outer SSH unreachable: connection timed out", False)}
    )

    host_ref, agents = unreachable.discover_host_and_agents(cg=temp_mngr_ctx.concurrency_group, host_id=host_id)

    assert host_ref.host_state == HostState.UNKNOWN
    assert [str(agent.agent_id) for agent in agents] == [primary["id"]]
    assert agents[0].certified_data.get("stale") is True


def test_pinned_read_records_the_host_dir_the_container_actually_uses(temp_mngr_ctx: MngrContext) -> None:
    host_id = HostId.generate()
    lease = _make_lease(host_id)
    provider = _make_pinned_read_provider(
        temp_mngr_ctx, [lease], [], {host_id: (_raw_at_host_dir("/mngr"), None, False)}
    )

    provider.discover_host_and_agents(cg=temp_mngr_ctx.concurrency_group, host_id=host_id)

    later = _make_sequenced_provider(lease, [], temp_mngr_ctx)
    assert later.to_offline_host(host_id).host_dir == Path("/mngr")


# Kept outer-SSH sessions for discovery listings, and the between-poll re-read


class _SessionStubOuter(_StubOuter):
    """A canned outer that records its disconnects and can be told to fail its next listing."""

    disconnect_count: int = 0
    listing_error: MngrError | None = None

    model_config = ConfigDict(arbitrary_types_allowed=True)

    def execute_idempotent_command(
        self,
        command: str,
        user: str | None = None,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        timeout_seconds: float | None = None,
    ) -> CommandResult:
        if self.listing_error is not None:
            raise self.listing_error
        return super().execute_idempotent_command(command, user, cwd, env, timeout_seconds)

    def disconnect(self) -> None:
        self.disconnect_count += 1


class _KeptSessionProvider(_NoWorkspacesMixin, ImbueCloudProvider):
    """Drives the real kept-session logic against canned outers, one new outer per build."""

    _leases: list[LeasedHostInfo] = []
    _built_outers: list[_SessionStubOuter] = []
    _next_listing_error: MngrError | None = None
    _next_build_error: MngrError | None = None

    def _list_leased_hosts_cached(self) -> list[LeasedHostInfo]:
        return list(self._leases)

    def _build_outer_host_for_lease(self, leased: LeasedHostInfo) -> OuterHostInterface:
        if self._next_build_error is not None:
            raise self._next_build_error
        outer = _SessionStubOuter(listing_error=self._next_listing_error)
        self._built_outers.append(outer)
        return cast(OuterHostInterface, outer)


def _make_kept_session_provider(mngr_ctx: MngrContext, leases: list[LeasedHostInfo]) -> _KeptSessionProvider:
    return _KeptSessionProvider.model_construct(
        name=ProviderInstanceName("imbue-cloud-test"),
        mngr_ctx=mngr_ctx,
        host_dir=Path("/tmp/imbue-cloud-test-host-dir"),
        _leases=leases,
        _built_outers=[],
    )


def test_listing_reuses_one_outer_session_across_listings_of_a_host(temp_mngr_ctx: MngrContext) -> None:
    """The second listing of a leased host runs on the outer the first one built, which is never
    disconnected between them: a listing is one exec, not a handshake."""
    lease = _make_lease(HostId.generate())
    provider = _make_kept_session_provider(temp_mngr_ctx, [lease])

    first_raw, _first_error, _ = provider._collect_listing_raw_via_outer(
        lease, known_container_id=None, unchanged_fingerprint=None
    )
    second_raw, _second_error, _ = provider._collect_listing_raw_via_outer(
        lease, known_container_id=None, unchanged_fingerprint=None
    )

    assert first_raw is not None and second_raw is not None
    assert len(provider._built_outers) == 1
    outer = provider._built_outers[0]
    assert len(outer.recorded_commands) == 2
    assert outer.disconnect_count == 0


def test_listing_keeps_one_session_per_leased_host(temp_mngr_ctx: MngrContext) -> None:
    first_lease = _make_lease(HostId.generate())
    second_lease = _make_lease(HostId.generate())
    provider = _make_kept_session_provider(temp_mngr_ctx, [first_lease, second_lease])

    provider._collect_listing_raw_via_outer(first_lease, known_container_id=None, unchanged_fingerprint=None)
    provider._collect_listing_raw_via_outer(second_lease, known_container_id=None, unchanged_fingerprint=None)
    provider._collect_listing_raw_via_outer(first_lease, known_container_id=None, unchanged_fingerprint=None)

    assert len(provider._built_outers) == 2
    assert [len(outer.recorded_commands) for outer in provider._built_outers] == [2, 1]


def test_listing_drops_the_session_whose_listing_failed(temp_mngr_ctx: MngrContext) -> None:
    """A failed listing disconnects the kept session; the next listing dials afresh rather than
    retrying a connection known to be bad."""
    lease = _make_lease(HostId.generate())
    provider = _make_kept_session_provider(temp_mngr_ctx, [lease])
    provider._next_listing_error = HostConnectionError("simulated: the box went away")

    with allow_warnings():
        raw, error, is_auth_failure = provider._collect_listing_raw_via_outer(
            lease, known_container_id=None, unchanged_fingerprint=None
        )

    assert raw is None
    assert error is not None and "the box went away" in error
    assert is_auth_failure is False
    failed_outer = provider._built_outers[0]
    assert failed_outer.disconnect_count == 1

    provider._next_listing_error = None
    recovered_raw, _, _ = provider._collect_listing_raw_via_outer(
        lease, known_container_id=None, unchanged_fingerprint=None
    )

    assert recovered_raw is not None
    assert len(provider._built_outers) == 2
    assert provider._built_outers[1] is not failed_outer


def test_listing_rebuilds_the_session_when_the_lease_endpoint_moved(temp_mngr_ctx: MngrContext) -> None:
    """A restore onto another box changes the lease's address; the session built for the old box
    is disconnected and a new one dials the new endpoint."""
    host_id = HostId.generate()
    lease = _make_lease(host_id)
    moved_lease = lease.model_copy_update(to_update(lease.field_ref().vps_address, "203.0.113.99"))
    provider = _make_kept_session_provider(temp_mngr_ctx, [lease])

    provider._collect_listing_raw_via_outer(lease, known_container_id=None, unchanged_fingerprint=None)
    provider._collect_listing_raw_via_outer(moved_lease, known_container_id=None, unchanged_fingerprint=None)

    assert len(provider._built_outers) == 2
    assert provider._built_outers[0].disconnect_count == 1
    assert provider._built_outers[1].disconnect_count == 0


def test_listing_disconnects_the_moved_session_even_when_its_replacement_cannot_be_built(
    temp_mngr_ctx: MngrContext,
) -> None:
    """Once the old box's session is unregistered nothing else can close it, so it is disconnected
    even when building the session for the new endpoint fails (the host's key file is gone)."""
    host_id = HostId.generate()
    lease = _make_lease(host_id)
    moved_lease = lease.model_copy_update(to_update(lease.field_ref().vps_address, "203.0.113.99"))
    provider = _make_kept_session_provider(temp_mngr_ctx, [lease])
    provider._collect_listing_raw_via_outer(lease, known_container_id=None, unchanged_fingerprint=None)
    provider._next_build_error = HostNotFoundError(provider.name, host_id)

    with pytest.raises(HostNotFoundError):
        with provider._outer_listing_session_for(moved_lease):
            pass

    assert provider._built_outers[0].disconnect_count == 1
    assert provider._outer_listing_session_by_host_id == {}


def _discover_bounded(provider: ImbueCloudProvider, mngr_ctx: MngrContext) -> None:
    provider.discover_hosts_and_agents_within_timeouts(
        cg=mngr_ctx.concurrency_group,
        host_discovery_timeout_seconds=30.0,
        agent_discovery_timeout_seconds=30.0,
    )


def _discover_unbounded(provider: ImbueCloudProvider, mngr_ctx: MngrContext) -> None:
    provider.discover_hosts_and_agents(cg=mngr_ctx.concurrency_group)


@pytest.mark.parametrize(
    "discover", [_discover_bounded, _discover_unbounded], ids=["bounded per-host poll", "unbounded listing"]
)
def test_a_discovery_drops_the_sessions_of_hosts_no_longer_leased(
    temp_mngr_ctx: MngrContext, discover: Callable[[ImbueCloudProvider, MngrContext], None]
) -> None:
    kept_lease = _make_lease(HostId.generate())
    released_lease = _make_lease(HostId.generate())
    provider = _make_kept_session_provider(temp_mngr_ctx, [kept_lease, released_lease])
    provider._collect_listing_raw_via_outer(kept_lease, known_container_id=None, unchanged_fingerprint=None)
    provider._collect_listing_raw_via_outer(released_lease, known_container_id=None, unchanged_fingerprint=None)
    released_outer = provider._built_outers[1]

    provider._leases = [kept_lease]
    discover(provider, temp_mngr_ctx)

    assert released_outer.disconnect_count == 1
    assert provider._built_outers[0].disconnect_count == 0
    # The kept host's poll listing ran on its kept session.
    assert len(provider._built_outers) == 2


def test_close_disconnects_every_kept_session(temp_mngr_ctx: MngrContext) -> None:
    leases = [_make_lease(HostId.generate()) for _ in range(2)]
    provider = _make_kept_session_provider(temp_mngr_ctx, leases)
    for lease in leases:
        provider._collect_listing_raw_via_outer(lease, known_container_id=None, unchanged_fingerprint=None)

    provider.close()

    assert [outer.disconnect_count for outer in provider._built_outers] == [1, 1]
    assert provider._outer_listing_session_by_host_id == {}


def test_on_connection_error_drops_the_hosts_kept_session(temp_mngr_ctx: MngrContext) -> None:
    lease = _make_lease(HostId.generate())
    provider = _make_kept_session_provider(temp_mngr_ctx, [lease])
    provider._collect_listing_raw_via_outer(lease, known_container_id=None, unchanged_fingerprint=None)

    provider.on_connection_error(HostId(lease.host_id))

    assert provider._built_outers[0].disconnect_count == 1
    assert provider._outer_listing_session_by_host_id == {}


class _RereadProvider(_NoWorkspacesMixin, ImbueCloudProvider):
    """Drives the real between-poll re-read against a canned outer listing and a seeded lease list."""

    _responses_by_host_id: dict[HostId, tuple[dict[str, Any] | None, str | None, bool]] = {}
    # Each listing's (host, known container id, unchanged fingerprint), in order.
    _listing_calls: list[tuple[HostId, str | None, str | None]] = []

    def _host_keypair_paths(self, host_id: HostId) -> tuple[Path, Path]:
        return Path("/tmp/imbue-cloud-test-keys/ssh_key"), Path("/tmp/imbue-cloud-test-keys/ssh_key.pub")

    def _collect_listing_raw_via_outer(
        self, lease: LeasedHostInfo, known_container_id: str | None, unchanged_fingerprint: str | None
    ) -> tuple[dict[str, Any] | None, str | None, bool]:
        self._listing_calls.append((HostId(lease.host_id), known_container_id, unchanged_fingerprint))
        return self._responses_by_host_id[HostId(lease.host_id)]


def _make_reread_provider(
    mngr_ctx: MngrContext,
    fetched_leases: list[LeasedHostInfo] | None,
    responses_by_host_id: Mapping[HostId, tuple[dict[str, Any] | None, str | None, bool]],
) -> _RereadProvider:
    provider = _RereadProvider.model_construct(
        name=ProviderInstanceName("imbue-cloud-test"),
        mngr_ctx=mngr_ctx,
        _responses_by_host_id=dict(responses_by_host_id),
        _listing_calls=[],
    )
    provider._leased_hosts_cache = fetched_leases
    return provider


def _running_listing_raw(agent_data_list: list[dict[str, Any]], listing_fingerprint: str) -> dict[str, Any]:
    return {
        "container_state": RUNNING_CONTAINER_STATE,
        "container_id": "cid-1",
        "listing_fingerprint": listing_fingerprint,
        "certified_data": {"image": "some-image"},
        "agents": [{"data": agent_data} for agent_data in agent_data_list],
    }


_UNCHANGED_LISTING_RAW: Final[dict[str, Any]] = {
    "container_state": RUNNING_CONTAINER_STATE,
    "container_id": "cid-1",
    "is_listing_unchanged": True,
}


def _running_host_ref(lease: LeasedHostInfo) -> DiscoveredHost:
    return DiscoveredHost(
        host_id=HostId(lease.host_id),
        host_name=HostName(lease.host_name),
        provider_name=ProviderInstanceName("imbue-cloud-test"),
        host_state=HostState.RUNNING,
    )


def test_reread_lists_a_fetched_lease_live_with_its_container_endpoint(temp_mngr_ctx: MngrContext) -> None:
    base_lease = _make_lease(HostId.generate())
    lease = base_lease.model_copy_update(
        to_update(
            base_lease.field_ref().published_ports,
            [PublishedPortInfo(guest_port=59000, protocol=PublishedPortProtocol.UDP, host_port=22012)],
        ),
    )
    services = _services_agent_data()
    chat = _agent_data("chat", {}, "claude")
    raw = {
        "container_state": RUNNING_CONTAINER_STATE,
        "certified_data": {"image": "some-image"},
        "agents": [{"data": services}, {"data": chat}],
    }
    provider = _make_reread_provider(temp_mngr_ctx, [lease], {HostId(lease.host_id): (raw, None, False)})

    read = provider.read_host_for_incremental_discovery(_running_host_ref(lease), 30.0)

    assert read.host.host_state == HostState.RUNNING
    assert [str(agent.agent_name) for agent in read.agents] == ["system-services", "chat"]
    assert read.agents[1].certified_data == chat
    assert read.ssh_info is not None
    assert (read.ssh_info.host, read.ssh_info.port) == (lease.vps_address, lease.container_ssh_port)
    assert read.published_endpoints == (
        PublishedEndpoint(guest_port=59000, protocol=PortProtocol.UDP, host=lease.vps_address, host_port=22012),
    )


@pytest.mark.parametrize("fetched_leases", [None, []], ids=["no list fetched", "host not in the fetched list"])
def test_reread_raises_host_not_found_instead_of_asking_the_connector(
    temp_mngr_ctx: MngrContext, fetched_leases: list[LeasedHostInfo] | None
) -> None:
    lease = _make_lease(HostId.generate())
    provider = _make_reread_provider(temp_mngr_ctx, fetched_leases, {})

    with pytest.raises(HostNotFoundError):
        provider.read_host_for_incremental_discovery(_running_host_ref(lease), 30.0)


@pytest.mark.parametrize(
    ("is_auth_failure", "expected_error"),
    [(False, HostConnectionError), (True, HostAuthenticationError)],
    ids=["unreachable", "rejected key"],
)
def test_reread_raises_instead_of_answering_from_cache_when_the_listing_fails(
    temp_mngr_ctx: MngrContext, is_auth_failure: bool, expected_error: type[MngrError]
) -> None:
    """The full poll answers a failed listing with the host's cached agents so the host stays listed;
    a re-read must not, or a cached answer would be emitted as a change."""
    lease = _make_lease(HostId.generate())
    provider = _make_reread_provider(
        temp_mngr_ctx, [lease], {HostId(lease.host_id): (None, "simulated outer failure", is_auth_failure)}
    )
    provider._persist_last_known_agents(
        HostId(lease.host_id),
        [
            DiscoveredAgent(
                agent_id=AgentId.generate(),
                agent_name=AgentName("system-services"),
                host_id=HostId(lease.host_id),
                provider_name=provider.name,
            )
        ],
    )

    with pytest.raises(expected_error, match="simulated outer failure"):
        provider.read_host_for_incremental_discovery(_running_host_ref(lease), 30.0)


def test_reread_hands_the_listing_the_remembered_container_and_fingerprint_and_repeats_an_unchanged_listing(
    temp_mngr_ctx: MngrContext,
) -> None:
    lease = _make_lease(HostId.generate())
    host_id = HostId(lease.host_id)
    full_raw = _running_listing_raw([_services_agent_data(), _agent_data("chat", {}, "claude")], "fp-1")
    provider = _make_reread_provider(temp_mngr_ctx, [lease], {host_id: (full_raw, None, False)})
    first = provider.read_host_for_incremental_discovery(_running_host_ref(lease), 30.0)
    provider._responses_by_host_id[host_id] = (dict(_UNCHANGED_LISTING_RAW), None, False)

    second = provider.read_host_for_incremental_discovery(_running_host_ref(lease), 30.0)

    assert provider._listing_calls == [(host_id, None, None), (host_id, "cid-1", "fp-1")]
    assert second == first
    assert [str(agent.agent_name) for agent in second.agents] == ["system-services", "chat"]
    assert second.host.host_state == HostState.RUNNING


def test_reread_reshapes_a_changed_listing_and_remembers_it_for_the_next_one(temp_mngr_ctx: MngrContext) -> None:
    lease = _make_lease(HostId.generate())
    host_id = HostId(lease.host_id)
    services = _services_agent_data()
    provider = _make_reread_provider(
        temp_mngr_ctx, [lease], {host_id: (_running_listing_raw([services], "fp-1"), None, False)}
    )
    provider.read_host_for_incremental_discovery(_running_host_ref(lease), 30.0)
    provider._responses_by_host_id[host_id] = (
        _running_listing_raw([services, _agent_data("review", {}, "claude")], "fp-2"),
        None,
        False,
    )

    changed = provider.read_host_for_incremental_discovery(_running_host_ref(lease), 30.0)
    provider._responses_by_host_id[host_id] = (dict(_UNCHANGED_LISTING_RAW), None, False)
    repeated = provider.read_host_for_incremental_discovery(_running_host_ref(lease), 30.0)

    assert [str(agent.agent_name) for agent in changed.agents] == ["system-services", "review"]
    assert repeated == changed
    assert [call[2] for call in provider._listing_calls] == [None, "fp-1", "fp-2"]


def test_full_poll_inspects_the_remembered_container_but_always_lists_in_full(temp_mngr_ctx: MngrContext) -> None:
    lease = _make_lease(HostId.generate())
    host_id = HostId(lease.host_id)
    full_raw = _running_listing_raw([_services_agent_data()], "fp-1")
    provider = _make_reread_provider(temp_mngr_ctx, [lease], {host_id: (full_raw, None, False)})

    provider._discover_one_leased_host(lease)
    provider._discover_one_leased_host(lease)

    assert provider._listing_calls == [(host_id, None, None), (host_id, "cid-1", None)]


def test_reread_rejects_an_unchanged_answer_when_no_listing_is_remembered(temp_mngr_ctx: MngrContext) -> None:
    lease = _make_lease(HostId.generate())
    provider = _make_reread_provider(
        temp_mngr_ctx, [lease], {HostId(lease.host_id): (dict(_UNCHANGED_LISTING_RAW), None, False)}
    )

    with pytest.raises(ImbueCloudError, match="no listing was remembered"):
        provider.read_host_for_incremental_discovery(_running_host_ref(lease), 30.0)


@pytest.mark.parametrize(
    "discover", [_discover_bounded, _discover_unbounded], ids=["bounded per-host poll", "unbounded listing"]
)
def test_a_discovery_forgets_the_remembered_listings_of_hosts_no_longer_leased(
    temp_mngr_ctx: MngrContext, discover: Callable[[ImbueCloudProvider, MngrContext], None]
) -> None:
    kept_lease = _make_lease(HostId.generate())
    released_lease = _make_lease(HostId.generate())
    provider = _make_kept_session_provider(temp_mngr_ctx, [kept_lease, released_lease])
    provider._discover_one_leased_host(kept_lease)
    provider._discover_one_leased_host(released_lease)
    assert set(provider._remembered_listing_by_host_id) == {HostId(kept_lease.host_id), HostId(released_lease.host_id)}

    provider._leases = [kept_lease]
    discover(provider, temp_mngr_ctx)

    assert set(provider._remembered_listing_by_host_id) == {HostId(kept_lease.host_id)}
