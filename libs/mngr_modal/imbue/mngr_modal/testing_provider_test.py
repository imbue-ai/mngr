"""Tests for mngr_modal using FakeModalInterface.

These tests exercise ModalProviderInstance business logic (host records,
volumes, tags, snapshots, discovery, lifecycle) without requiring real
Modal credentials or SSH connections.
"""

import contextlib
import hashlib
import json
import shlex
import subprocess
import sys
from collections.abc import Generator
from collections.abc import Mapping
from collections.abc import Sequence
from contextlib import AbstractContextManager
from datetime import datetime
from datetime import timezone
from io import StringIO
from pathlib import Path
from typing import Final
from uuid import uuid4

import pytest
from pydantic import ConfigDict
from pydantic import Field
from pydantic import PrivateAttr

from imbue.concurrency_group.concurrency_group import ConcurrencyExceptionGroup
from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.imbue_common.model_update import to_update
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.errors import ConfigStructureError
from imbue.mngr.errors import HostNameConflictError
from imbue.mngr.errors import HostNotFoundError
from imbue.mngr.errors import MngrError
from imbue.mngr.errors import ProviderEmptyError
from imbue.mngr.errors import SnapshotNotFoundError
from imbue.mngr.hosts.offline_host import OfflineHost
from imbue.mngr.interfaces.data_types import CertifiedHostData
from imbue.mngr.interfaces.data_types import FileType
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import HostName
from imbue.mngr.primitives import HostState
from imbue.mngr.primitives import ProviderBackendName
from imbue.mngr.primitives import ProviderInstanceName
from imbue.mngr.primitives import SnapshotId
from imbue.mngr.primitives import SnapshotName
from imbue.mngr.primitives import UserId
from imbue.mngr.primitives import VolumeId
from imbue.mngr.providers.listing_utils import build_listing_collection_script
from imbue.mngr.providers.listing_utils import parse_optional_float
from imbue.mngr.providers.listing_utils import parse_optional_int
from imbue.mngr.providers.ssh_host_setup import SSHD_START_OPTIONS
from imbue.mngr.providers.ssh_host_setup import build_check_and_install_packages_command
from imbue.mngr.providers.ssh_host_setup import build_configure_ssh_command
from imbue.mngr.utils.testing import SHARED_MODAL_ENV_NAME_VAR
from imbue.mngr.utils.testing import capture_loguru
from imbue.mngr.utils.testing import generate_test_environment_name
from imbue.mngr.utils.testing import read_shared_modal_env_name
from imbue.mngr_modal.backend import MODAL_NAME_MAX_LENGTH
from imbue.mngr_modal.backend import ModalAppContextHandle
from imbue.mngr_modal.backend import ModalProviderBackend
from imbue.mngr_modal.backend import STATE_VOLUME_SUFFIX
from imbue.mngr_modal.backend import _create_environment
from imbue.mngr_modal.backend import _enter_ephemeral_app_context_with_env_retry
from imbue.mngr_modal.backend import _exit_modal_app_context
from imbue.mngr_modal.backend import _lookup_persistent_app_with_env_retry
from imbue.mngr_modal.backend import app_registry_key
from imbue.mngr_modal.config import ModalProviderConfig
from imbue.mngr_modal.errors import ModalDeployedAppLimitMngrError
from imbue.mngr_modal.errors import ModalMngrError
from imbue.mngr_modal.errors import ModalSandboxDiedMngrError
from imbue.mngr_modal.errors import NoSnapshotsModalMngrError
from imbue.mngr_modal.instance import HOST_VOLUME_INFIX
from imbue.mngr_modal.instance import HostRecord
from imbue.mngr_modal.instance import MOUNTED_VOLUME_FS_VERSION
from imbue.mngr_modal.instance import ModalProviderApp
from imbue.mngr_modal.instance import ModalProviderInstance
from imbue.mngr_modal.instance import SandboxConfig
from imbue.mngr_modal.instance import TAG_HOST_ID
from imbue.mngr_modal.instance import TAG_HOST_NAME
from imbue.mngr_modal.instance import TAG_USER_PREFIX
from imbue.mngr_modal.instance import _RESTORE_TMP_STICKY_BIT_COMMAND
from imbue.mngr_modal.instance import _SANDBOX_CREATE_ATTEMPT_COUNT
from imbue.mngr_modal.instance import _build_image_from_dockerfile_contents
from imbue.mngr_modal.instance import _build_modal_secrets_from_env
from imbue.mngr_modal.instance import _build_modal_volumes
from imbue.mngr_modal.instance import _parse_volume_spec
from imbue.mngr_modal.instance import plan_dockerfile_layers
from imbue.mngr_modal.plugin import MODAL_BACKEND_NAME
from imbue.mngr_modal.plugin import register_provider_backend
from imbue.mngr_modal.routes.deployment import deploy_function
from imbue.mngr_modal.routes.deployment import ensure_function_deployed
from imbue.mngr_modal.routes.deployment import get_function_url
from imbue.mngr_modal.routes.deployment import get_route_script_path
from imbue.mngr_modal.routes.deployment import get_source_marker_function_name
from imbue.mngr_modal.testing import get_shared_modal_test_run_names
from imbue.mngr_modal.testing import make_host_record
from imbue.mngr_modal.testing import make_sandbox_with_tags
from imbue.mngr_modal.testing import make_snapshot
from imbue.mngr_modal.testing import make_testing_modal_interface
from imbue.mngr_modal.testing import make_testing_provider
from imbue.mngr_modal.testing import setup_host_with_sandbox
from imbue.mngr_modal.volume import ModalVolume
from imbue.mngr_modal.volume import _proxy_file_entry_type_to_volume_file_type
from imbue.modal_proxy.data_types import FileEntry
from imbue.modal_proxy.data_types import FileEntryType as ProxyFileEntryType
from imbue.modal_proxy.data_types import StreamType
from imbue.modal_proxy.errors import ModalProxyDeployedAppLimitError
from imbue.modal_proxy.errors import ModalProxyError
from imbue.modal_proxy.errors import ModalProxyInternalError
from imbue.modal_proxy.errors import ModalProxyInvalidError
from imbue.modal_proxy.errors import ModalProxyNotFoundError
from imbue.modal_proxy.errors import ModalProxyRateLimitError
from imbue.modal_proxy.errors import ModalProxySandboxGoneError
from imbue.modal_proxy.errors import ModalProxyServiceError
from imbue.modal_proxy.errors import ModalProxyTransientError
from imbue.modal_proxy.interface import AppInterface
from imbue.modal_proxy.interface import ExecOutput
from imbue.modal_proxy.interface import ExecProcess
from imbue.modal_proxy.interface import FunctionInterface
from imbue.modal_proxy.interface import ImageInterface
from imbue.modal_proxy.interface import SandboxInterface
from imbue.modal_proxy.interface import VolumeInterface
from imbue.modal_proxy.log_utils import ModalLoguruWriter
from imbue.modal_proxy.testing import FakeExecOutput
from imbue.modal_proxy.testing import FakeExecProcess
from imbue.modal_proxy.testing import FakeImage
from imbue.modal_proxy.testing import FakeModalInterface
from imbue.modal_proxy.testing import FakeSandbox
from imbue.modal_proxy.testing import FakeSandboxRefusedHostProvisioningError
from imbue.modal_proxy.testing import FakeVolume


class _TransientlyFailingVolumeStub(VolumeInterface):
    """Stub whose every operation fails with a caller-chosen transient proxy error."""

    error_class: type[ModalProxyTransientError] = Field(description="The transient failure every operation raises")

    def get_name(self) -> str | None:
        return None

    def get_created_at(self) -> datetime | None:
        return None

    def get_object_id(self) -> str:
        raise self.error_class("Modal failed this request")

    def listdir(self, path: str) -> list[FileEntry]:
        raise self.error_class("Modal failed this request")

    def read_file(self, path: str) -> bytes:
        raise self.error_class("Modal failed this request")

    def remove_file(self, path: str, *, recursive: bool = False) -> None:
        raise self.error_class("Modal failed this request")

    def write_files(self, file_contents_by_path: Mapping[str, bytes]) -> None:
        raise self.error_class("Modal failed this request")

    def reload(self) -> None:
        pass

    def commit(self) -> None:
        pass


# Host Record CRUD Tests


def test_write_and_read_host_record(testing_provider: ModalProviderInstance) -> None:
    host_id = HostId.generate()
    record = make_host_record(host_id=host_id, host_name="my-host")
    testing_provider._write_host_record(record)

    loaded = testing_provider._read_host_record(host_id)
    assert loaded is not None
    assert loaded.certified_host_data.host_name == "my-host"
    assert loaded.ssh_host == "127.0.0.1"


def test_read_host_record_not_found(testing_provider: ModalProviderInstance) -> None:
    result = testing_provider._read_host_record(HostId.generate())
    assert result is None


def test_read_host_record_uses_cache(testing_provider: ModalProviderInstance) -> None:
    host_id = HostId.generate()
    record = make_host_record(host_id=host_id)
    testing_provider._write_host_record(record)

    # First read populates cache
    loaded1 = testing_provider._read_host_record(host_id)
    assert loaded1 is not None

    # Second read uses cache (same object)
    loaded2 = testing_provider._read_host_record(host_id)
    assert loaded2 is loaded1


def test_read_host_record_bypass_cache(testing_provider: ModalProviderInstance) -> None:
    host_id = HostId.generate()
    record = make_host_record(host_id=host_id, host_name="v1")
    testing_provider._write_host_record(record)

    # Populate cache
    testing_provider._read_host_record(host_id)

    # Update record directly on volume (bypassing cache)
    record2 = make_host_record(host_id=host_id, host_name="v2")
    testing_provider._write_host_record(record2)

    # Read with cache=False should see the update
    loaded = testing_provider._read_host_record(host_id, use_cache=False)
    assert loaded is not None
    assert loaded.certified_host_data.host_name == "v2"


def test_delete_host_record(testing_provider: ModalProviderInstance) -> None:
    host_id = HostId.generate()
    record = make_host_record(host_id=host_id)
    testing_provider._write_host_record(record)

    testing_provider._delete_host_record(host_id)

    assert testing_provider._read_host_record(host_id, use_cache=False) is None


def test_list_all_host_records(testing_provider: ModalProviderInstance) -> None:
    cg = testing_provider.mngr_ctx.concurrency_group

    host1 = HostId.generate()
    host2 = HostId.generate()
    testing_provider._write_host_record(make_host_record(host_id=host1, host_name="h1"))
    testing_provider._write_host_record(make_host_record(host_id=host2, host_name="h2"))

    records = testing_provider._list_all_host_records(cg)
    assert len(records) == 2
    names = {r.certified_host_data.host_name for r in records}
    assert names == {"h1", "h2"}


def test_list_all_host_records_empty(testing_provider: ModalProviderInstance) -> None:
    cg = testing_provider.mngr_ctx.concurrency_group
    records = testing_provider._list_all_host_records(cg)
    assert records == []


def test_save_failed_host_record(testing_provider: ModalProviderInstance) -> None:
    host_id = HostId.generate()
    testing_provider._save_failed_host_record(
        host_id=host_id,
        host_name=HostName("failed-host"),
        tags={"env": "test"},
        failure_reason="Image build failed",
        build_log="Error: dependency not found",
    )

    record = testing_provider._read_host_record(host_id)
    assert record is not None
    assert record.certified_host_data.failure_reason == "Image build failed"
    assert record.certified_host_data.build_log == "Error: dependency not found"
    # Failed hosts have no SSH info
    assert record.ssh_host is None


# Agent Persistence Tests


def test_persist_and_list_agent_data(testing_provider: ModalProviderInstance) -> None:
    host_id = HostId.generate()
    agent_data = {
        "id": "agent-cccc3333dddd4444eeee5555ffff6666",
        "name": "test-agent",
        "type": "claude",
        "command": "claude",
    }
    testing_provider.persist_agent_data(host_id, agent_data)

    agents = testing_provider.list_persisted_agent_data_for_host(host_id)
    assert len(agents) == 1
    assert agents[0]["id"] == "agent-cccc3333dddd4444eeee5555ffff6666"
    assert agents[0]["name"] == "test-agent"


def test_persist_multiple_agents(testing_provider: ModalProviderInstance) -> None:
    host_id = HostId.generate()
    testing_provider.persist_agent_data(
        host_id, {"id": "a1", "name": "agent-aaaa1111bbbb2222cccc3333dddd4444", "type": "claude"}
    )
    testing_provider.persist_agent_data(
        host_id, {"id": "a2", "name": "agent-bbbb2222cccc3333dddd4444eeee5555", "type": "codex"}
    )

    agents = testing_provider.list_persisted_agent_data_for_host(host_id)
    assert len(agents) == 2


def test_remove_persisted_agent_data(testing_provider: ModalProviderInstance) -> None:
    host_id = HostId.generate()
    testing_provider.persist_agent_data(
        host_id, {"id": "agent-aaaa1111bbbb2222cccc3333dddd4444", "name": "a1", "type": "claude"}
    )
    testing_provider.persist_agent_data(
        host_id, {"id": "agent-bbbb2222cccc3333dddd4444eeee5555", "name": "a2", "type": "codex"}
    )

    testing_provider.remove_persisted_agent_data(host_id, AgentId("agent-aaaa1111bbbb2222cccc3333dddd4444"))

    agents = testing_provider.list_persisted_agent_data_for_host(host_id)
    assert len(agents) == 1
    assert agents[0]["id"] == "agent-bbbb2222cccc3333dddd4444eeee5555"


def test_remove_nonexistent_agent_data(testing_provider: ModalProviderInstance) -> None:
    host_id = HostId.generate()
    # Should not raise
    testing_provider.remove_persisted_agent_data(host_id, AgentId.generate())


def test_list_agents_for_nonexistent_host(testing_provider: ModalProviderInstance) -> None:
    agents = testing_provider.list_persisted_agent_data_for_host(HostId.generate())
    assert agents == []


def test_destroy_agents_on_host(testing_provider: ModalProviderInstance) -> None:
    host_id = HostId.generate()
    testing_provider.persist_agent_data(
        host_id, {"id": "agent-aaaa1111bbbb2222cccc3333dddd4444", "name": "a1", "type": "claude"}
    )
    testing_provider.persist_agent_data(
        host_id, {"id": "agent-bbbb2222cccc3333dddd4444eeee5555", "name": "a2", "type": "codex"}
    )

    testing_provider._destroy_agents_on_host(host_id)

    agents = testing_provider.list_persisted_agent_data_for_host(host_id)
    assert agents == []


def test_persist_agent_without_id_logs_warning(testing_provider: ModalProviderInstance) -> None:
    host_id = HostId.generate()
    # Should not raise, just log a warning
    testing_provider.persist_agent_data(host_id, {"name": "no-id-agent", "type": "claude"})
    agents = testing_provider.list_persisted_agent_data_for_host(host_id)
    assert agents == []


# Volume Operations Tests


def test_get_state_volume(testing_provider: ModalProviderInstance) -> None:
    vol = testing_provider.get_state_volume()
    assert vol is not None


def test_build_host_volume(testing_provider: ModalProviderInstance) -> None:
    host_id = HostId.generate()
    vol = testing_provider._build_host_volume(host_id)
    assert vol is not None


def test_get_volume_for_host_returns_volume(testing_provider: ModalProviderInstance) -> None:
    host_id = HostId.generate()
    # Create the host volume first
    testing_provider._build_host_volume(host_id)
    # Write something to it so listdir works
    vol = testing_provider._build_host_volume(host_id)
    vol.write_files({"marker.txt": b"exists"})

    host_volume = testing_provider.get_volume_for_host(host_id)
    assert host_volume is not None


def test_get_volume_for_host_returns_none_when_disabled(
    testing_provider_no_host_volume: ModalProviderInstance,
) -> None:
    host_id = HostId.generate()
    result = testing_provider_no_host_volume.get_volume_for_host(host_id)
    assert result is None


def test_get_volume_for_host_returns_none_when_not_found(
    testing_provider: ModalProviderInstance,
) -> None:
    host_id = HostId.generate()
    # Don't create the host volume -- volume_from_name with create_if_missing=False
    result = testing_provider.get_volume_for_host(host_id)
    assert result is None


class _ListingRateLimitedVolume(FakeVolume):
    """A volume that exists but whose file-listing API is rate limited.

    Mirrors Modal's per-workspace ``VolumeListFiles`` limit, which is shared
    across every concurrent client and so says nothing about whether this
    volume exists.
    """

    def listdir(self, path: str) -> list[FileEntry]:
        raise ModalProxyRateLimitError("VolumeListFiles rate limit exceeded. Please wait and retry.")


class _UnresolvableVolume(FakeVolume):
    """A volume whose id cannot be resolved because Modal is rate limiting."""

    def get_object_id(self) -> str:
        raise ModalProxyRateLimitError("VolumeGetOrCreate rate limit exceeded. Please wait and retry.")


class _CustomVolumeModalInterface(FakeModalInterface):
    """Fake Modal that hands out volumes of a caller-chosen FakeVolume subclass."""

    volume_class: type[FakeVolume] = Field(description="Subclass to build each volume as")

    def volume_from_name(
        self,
        name: str,
        *,
        create_if_missing: bool = True,
        environment_name: str,
        version: int | None = None,
    ) -> VolumeInterface:
        volume = super().volume_from_name(
            name,
            create_if_missing=create_if_missing,
            environment_name=environment_name,
            version=version,
        )
        assert isinstance(volume, FakeVolume)
        return self.volume_class(root_dir=volume.root_dir, volume_name=volume.get_name())


class _VersionRecordingModalInterface(FakeModalInterface):
    """Fake Modal that records the version every volume lookup asked for, in call order."""

    requested_versions: list[tuple[str, bool, int | None]] = Field(
        default_factory=list, description="(name, create_if_missing, version) of every volume_from_name call"
    )

    def volume_from_name(
        self,
        name: str,
        *,
        create_if_missing: bool = True,
        environment_name: str,
        version: int | None = None,
    ) -> VolumeInterface:
        self.requested_versions.append((name, create_if_missing, version))
        return super().volume_from_name(
            name, create_if_missing=create_if_missing, environment_name=environment_name, version=version
        )


def _make_provider_with_volume_class(
    mngr_ctx: MngrContext,
    tmp_path: Path,
    cg: ConcurrencyGroup,
    volume_class: type[FakeVolume],
) -> ModalProviderInstance:
    """Build a fake-backed provider whose host volumes are of ``volume_class``."""
    root = tmp_path / "modal_testing"
    root.mkdir(parents=True, exist_ok=True)
    modal_interface = _CustomVolumeModalInterface(root_dir=root, concurrency_group=cg, volume_class=volume_class)
    return make_testing_provider(mngr_ctx, modal_interface)


def test_get_volume_for_host_reports_an_unresolvable_volume_as_a_mngr_error(
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
    cg: ConcurrencyGroup,
) -> None:
    """A rate limit on the existence probe must surface as ModalMngrError, not a raw proxy error.

    Callers guard this method with ``except (MngrError, OSError)`` to degrade to
    "no volume available", so a proxy error leaking through the boundary would
    crash them instead.
    """
    provider = _make_provider_with_volume_class(temp_mngr_ctx, tmp_path, cg, _UnresolvableVolume)
    host_id = HostId.generate()
    provider._build_host_volume(host_id)

    with pytest.raises(ModalMngrError):
        provider.get_volume_for_host(host_id)


def test_get_volume_for_host_resolves_while_file_listing_is_rate_limited(
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
    cg: ConcurrencyGroup,
) -> None:
    """A volume that exists must resolve even when Modal is rate-limiting file listing.

    Existence is a question about the volume object, not about its contents, so
    it must be answered by resolving the volume's id rather than by listing its
    files.
    """
    provider = _make_provider_with_volume_class(temp_mngr_ctx, tmp_path, cg, _ListingRateLimitedVolume)
    host_id = HostId.generate()
    provider._build_host_volume(host_id)

    host_volume = provider.get_volume_for_host(host_id)

    assert host_volume is not None


def test_delete_host_volume(
    testing_provider: ModalProviderInstance,
    testing_modal: FakeModalInterface,
) -> None:
    host_id = HostId.generate()
    testing_provider._build_host_volume(host_id)
    testing_provider._delete_host_volume(host_id)
    # Should not raise even if already deleted
    testing_provider._delete_host_volume(host_id)


# Host Name Uniqueness Tests


def test_check_host_name_unique_no_conflicts(testing_provider: ModalProviderInstance) -> None:
    testing_provider._write_host_record(make_host_record(host_name="other-host"))
    # Should not raise
    testing_provider._check_host_name_is_unique(HostName("new-host"))


def test_check_host_name_unique_with_stopped_host(testing_provider: ModalProviderInstance) -> None:
    host_id = HostId.generate()
    snapshots = [
        make_snapshot("snap-1", "s1"),
    ]
    testing_provider._write_host_record(make_host_record(host_id=host_id, host_name="taken-name", snapshots=snapshots))
    with pytest.raises(HostNameConflictError):
        testing_provider._check_host_name_is_unique(HostName("taken-name"))


def test_check_host_name_unique_destroyed_host_ok(testing_provider: ModalProviderInstance) -> None:
    # A destroyed host (no snapshots, not running, not failed) should not block reuse
    testing_provider._write_host_record(make_host_record(host_name="reusable-name", snapshots=[]))
    # Should not raise
    testing_provider._check_host_name_is_unique(HostName("reusable-name"))


# Sandbox Cache Tests


def test_sandbox_cache_by_id(
    testing_provider: ModalProviderInstance,
    testing_modal: FakeModalInterface,
) -> None:
    host_id = HostId.generate()
    name = HostName("cached")
    sandbox = make_sandbox_with_tags(testing_modal, host_id, "cached")

    testing_provider._cache_sandbox(host_id, name, sandbox)

    found = testing_provider._find_sandbox_by_host_id(host_id)
    assert found is not None
    assert found.get_object_id() == sandbox.get_object_id()


def test_sandbox_cache_by_name(
    testing_provider: ModalProviderInstance,
    testing_modal: FakeModalInterface,
) -> None:
    host_id = HostId.generate()
    name = HostName("by-name")
    sandbox = make_sandbox_with_tags(testing_modal, host_id, "by-name")

    testing_provider._cache_sandbox(host_id, name, sandbox)

    found = testing_provider._find_sandbox_by_name(name)
    assert found is not None
    assert found.get_object_id() == sandbox.get_object_id()


def test_uncache_sandbox(
    testing_provider: ModalProviderInstance,
    testing_modal: FakeModalInterface,
) -> None:
    host_id = HostId.generate()
    name = HostName("to-uncache")
    sandbox = make_sandbox_with_tags(testing_modal, host_id, "to-uncache")

    testing_provider._cache_sandbox(host_id, name, sandbox)
    testing_provider._uncache_sandbox(host_id, name)

    # Should fall through to Modal API lookup
    # The sandbox has tags, so it should still be found
    found = testing_provider._find_sandbox_by_host_id(host_id)
    assert found is not None


def test_reset_caches(
    testing_provider: ModalProviderInstance,
    testing_modal: FakeModalInterface,
) -> None:
    host_id = HostId.generate()
    sandbox = make_sandbox_with_tags(testing_modal, host_id, "reset-me")
    testing_provider._cache_sandbox(host_id, HostName("reset-me"), sandbox)

    testing_provider.reset_caches()
    # After reset, cache is empty (but API lookup still works)
    assert host_id not in testing_provider._sandbox_cache_by_id


# Sandbox Listing Tests


def test_list_sandboxes(
    testing_provider: ModalProviderInstance,
    testing_modal: FakeModalInterface,
) -> None:
    host_id1 = HostId.generate()
    host_id2 = HostId.generate()
    make_sandbox_with_tags(testing_modal, host_id1, "h1")
    make_sandbox_with_tags(testing_modal, host_id2, "h2")

    # Also create a sandbox WITHOUT mngr tags (should be excluded)
    image = testing_modal.image_debian_slim()
    app = list(testing_modal._apps.values())[0]
    testing_modal.sandbox_create(image=image, app=app, timeout=300, cpu=1.0, memory=1024)

    sandboxes = testing_provider._list_sandboxes()
    assert len(sandboxes) == 2


def test_find_sandbox_by_host_id_api_fallback(
    testing_provider: ModalProviderInstance,
    testing_modal: FakeModalInterface,
) -> None:
    host_id = HostId.generate()
    make_sandbox_with_tags(testing_modal, host_id, "api-lookup")

    # Don't cache -- should fall back to API
    found = testing_provider._find_sandbox_by_host_id(host_id)
    assert found is not None


def test_find_sandbox_by_name_api_fallback(
    testing_provider: ModalProviderInstance,
    testing_modal: FakeModalInterface,
) -> None:
    host_id = HostId.generate()
    make_sandbox_with_tags(testing_modal, host_id, "api-name-lookup")

    found = testing_provider._find_sandbox_by_name(HostName("api-name-lookup"))
    assert found is not None


def test_find_sandbox_returns_none_when_not_found(
    testing_provider: ModalProviderInstance,
) -> None:
    assert testing_provider._find_sandbox_by_host_id(HostId.generate()) is None
    assert testing_provider._find_sandbox_by_name(HostName("nonexistent")) is None


# Image Building Tests


def test_get_modal_image_definition_default(testing_provider: ModalProviderInstance) -> None:
    image = testing_provider._get_modal_image_definition()
    assert image.get_object_id() is not None


def test_get_modal_image_definition_from_registry(testing_provider: ModalProviderInstance) -> None:
    image = testing_provider._get_modal_image_definition(base_image="python:3.11-slim")
    assert "python" in image.get_object_id()


def test_get_modal_image_definition_from_dockerfile(
    testing_provider: ModalProviderInstance,
    tmp_path: Path,
) -> None:
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("FROM debian:bookworm-slim\nRUN echo hello\n")
    image = testing_provider._get_modal_image_definition(dockerfile=dockerfile)
    assert image.get_object_id() is not None


def test_get_modal_image_definition_with_secrets(
    testing_provider: ModalProviderInstance,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_SECRET", "secret_value")
    image = testing_provider._get_modal_image_definition(secrets=["TEST_SECRET"])
    assert image.get_object_id() is not None


# Discovery Tests


def test_discover_hosts_with_running_sandbox(
    testing_provider: ModalProviderInstance,
    testing_modal: FakeModalInterface,
) -> None:
    host_id = HostId.generate()
    snapshots = [make_snapshot("snap-run", "s1")]
    record = make_host_record(host_id=host_id, host_name="running-host", snapshots=snapshots)
    testing_provider._write_host_record(record)
    make_sandbox_with_tags(testing_modal, host_id, "running-host")

    cg = testing_provider.mngr_ctx.concurrency_group
    # No client key for this sandbox exists on this machine, so the running
    # sandbox cannot be opened; the host record has snapshots, so it is still
    # surfaced from the record as a stopped host
    discovered = testing_provider.discover_hosts(cg)
    discovered_ids = {d.host_id for d in discovered}
    assert host_id in discovered_ids


def test_discover_hosts_stopped_with_snapshots(
    testing_provider: ModalProviderInstance,
) -> None:
    host_id = HostId.generate()
    snapshots = [
        make_snapshot("snap-1", "s1"),
    ]
    record = make_host_record(host_id=host_id, host_name="stopped-host", snapshots=snapshots)
    testing_provider._write_host_record(record)

    cg = testing_provider.mngr_ctx.concurrency_group
    discovered = testing_provider.discover_hosts(cg)
    assert len(discovered) == 1
    assert discovered[0].host_name == HostName("stopped-host")


def test_discover_hosts_failed_host(
    testing_provider: ModalProviderInstance,
) -> None:
    host_id = HostId.generate()
    record = make_host_record(
        host_id=host_id,
        host_name="failed-host",
        failure_reason="Build failed",
        ssh_host=None,
        ssh_port=None,
        ssh_host_public_key=None,
    )
    testing_provider._write_host_record(record)

    cg = testing_provider.mngr_ctx.concurrency_group
    discovered = testing_provider.discover_hosts(cg)
    assert len(discovered) == 1
    assert discovered[0].host_name == HostName("failed-host")


def test_discover_hosts_destroyed_excluded_by_default(
    testing_provider: ModalProviderInstance,
) -> None:
    host_id = HostId.generate()
    record = make_host_record(host_id=host_id, host_name="destroyed-host", snapshots=[])
    testing_provider._write_host_record(record)

    cg = testing_provider.mngr_ctx.concurrency_group
    discovered = testing_provider.discover_hosts(cg)
    assert len(discovered) == 0


def test_discover_hosts_destroyed_included_when_requested(
    testing_provider: ModalProviderInstance,
) -> None:
    host_id = HostId.generate()
    record = make_host_record(host_id=host_id, host_name="destroyed-host", snapshots=[])
    testing_provider._write_host_record(record)

    cg = testing_provider.mngr_ctx.concurrency_group
    discovered = testing_provider.discover_hosts(cg, include_destroyed=True)
    assert len(discovered) == 1


def test_discover_hosts_and_agents(
    testing_provider: ModalProviderInstance,
) -> None:
    host_id = HostId.generate()
    snapshots = [
        make_snapshot("snap-1", "s1"),
    ]
    record = make_host_record(host_id=host_id, host_name="with-agents", snapshots=snapshots)
    testing_provider._write_host_record(record)

    # Add agent data with proper AgentId format
    agent_id = str(AgentId.generate())
    testing_provider.persist_agent_data(
        host_id,
        {
            "id": agent_id,
            "name": "test-agent",
            "type": "claude",
            "command": "claude",
        },
    )

    cg = testing_provider.mngr_ctx.concurrency_group
    result = testing_provider.discover_hosts_and_agents(cg)
    assert len(result) == 1
    host_ref = list(result.keys())[0]
    assert host_ref.host_name == HostName("with-agents")
    agents = result[host_ref]
    assert len(agents) == 1
    assert agents[0].agent_name == "test-agent"


def test_discover_hosts_and_agents_excludes_destroyed(
    testing_provider: ModalProviderInstance,
) -> None:
    host_id = HostId.generate()
    record = make_host_record(host_id=host_id, host_name="destroyed", snapshots=[])
    testing_provider._write_host_record(record)

    cg = testing_provider.mngr_ctx.concurrency_group
    result = testing_provider.discover_hosts_and_agents(cg)
    assert len(result) == 0


# get_host and to_offline_host Tests


def test_get_host_by_id_offline(testing_provider: ModalProviderInstance) -> None:
    host_id = HostId.generate()
    snapshots = [
        make_snapshot("snap-1", "s1"),
    ]
    record = make_host_record(host_id=host_id, host_name="offline-host", snapshots=snapshots)
    testing_provider._write_host_record(record)

    host = testing_provider.get_host(host_id)
    assert host.id == host_id
    assert host.get_name() == "offline-host"


def test_get_host_by_name_offline(testing_provider: ModalProviderInstance) -> None:
    host_id = HostId.generate()
    snapshots = [
        make_snapshot("snap-1", "s1"),
    ]
    record = make_host_record(host_id=host_id, host_name="by-name-host", snapshots=snapshots)
    testing_provider._write_host_record(record)

    host = testing_provider.get_host(HostName("by-name-host"))
    assert host.id == host_id


def test_get_host_not_found(testing_provider: ModalProviderInstance) -> None:
    with pytest.raises(HostNotFoundError):
        testing_provider.get_host(HostId.generate())


def test_get_host_by_name_not_found(testing_provider: ModalProviderInstance) -> None:
    with pytest.raises(HostNotFoundError):
        testing_provider.get_host(HostName("nonexistent"))


def test_to_offline_host(testing_provider: ModalProviderInstance) -> None:
    host_id = HostId.generate()
    record = make_host_record(host_id=host_id, host_name="offline")
    testing_provider._write_host_record(record)

    offline = testing_provider.to_offline_host(host_id)
    assert offline.id == host_id


def test_to_offline_host_not_found(testing_provider: ModalProviderInstance) -> None:
    with pytest.raises(HostNotFoundError):
        testing_provider.to_offline_host(HostId.generate())


# Host Resources Tests


def test_get_host_resources_with_config(testing_provider: ModalProviderInstance) -> None:
    host_id = HostId.generate()
    config = SandboxConfig(cpu=4.0, memory=8.0)
    record = make_host_record(host_id=host_id, config=config)
    testing_provider._write_host_record(record)

    offline = testing_provider.to_offline_host(host_id)
    resources = testing_provider.get_host_resources(offline)
    assert resources.cpu.count == 4
    assert resources.memory_gb == 8.0


def test_get_host_resources_no_config(testing_provider: ModalProviderInstance) -> None:
    host_id = HostId.generate()
    record = make_host_record(
        host_id=host_id,
        config=None,
        ssh_host=None,
        ssh_port=None,
        ssh_host_public_key=None,
    )
    testing_provider._write_host_record(record)

    offline = testing_provider.to_offline_host(host_id)
    resources = testing_provider.get_host_resources(offline)
    assert resources.cpu.count == 1
    assert resources.memory_gb == 1.0


# Snapshot Tests


def test_list_snapshots(testing_provider: ModalProviderInstance) -> None:
    host_id = HostId.generate()
    snapshots = [
        make_snapshot("snap-1", "s1"),
        make_snapshot("snap-2", "s2"),
    ]
    record = make_host_record(host_id=host_id, snapshots=snapshots)
    testing_provider._write_host_record(record)

    snap_list = testing_provider.list_snapshots(host_id)
    assert len(snap_list) == 2
    names = {s.name for s in snap_list}
    assert names == {SnapshotName("s1"), SnapshotName("s2")}


def test_list_snapshots_empty(testing_provider: ModalProviderInstance) -> None:
    host_id = HostId.generate()
    record = make_host_record(host_id=host_id, snapshots=[])
    testing_provider._write_host_record(record)

    snap_list = testing_provider.list_snapshots(host_id)
    assert snap_list == []


def test_list_snapshots_no_record(testing_provider: ModalProviderInstance) -> None:
    snap_list = testing_provider.list_snapshots(HostId.generate())
    assert snap_list == []


def test_record_snapshot(
    testing_provider: ModalProviderInstance,
    testing_modal: FakeModalInterface,
) -> None:
    """Test the low-level _record_snapshot method which creates a filesystem snapshot
    and records it in the host record. This avoids the SSH requirement of create_snapshot
    since _record_snapshot calls get_host which needs SSH for the certified data update.
    We test the snapshot filesystem + host record logic directly.
    """
    host_id = HostId.generate()
    record = make_host_record(host_id=host_id, host_name="snap-host")
    testing_provider._write_host_record(record)

    sandbox = make_sandbox_with_tags(testing_modal, host_id, "snap-host")

    # Directly call sandbox.snapshot_filesystem to verify the testing sandbox supports it
    snap_image = sandbox.snapshot_filesystem()
    assert snap_image.get_object_id().startswith("snap-")

    # Verify the sandbox snapshot creates unique IDs
    snap_image2 = sandbox.snapshot_filesystem()
    assert snap_image2.get_object_id() != snap_image.get_object_id()


def test_create_snapshot_no_sandbox_raises(testing_provider: ModalProviderInstance) -> None:
    host_id = HostId.generate()
    record = make_host_record(host_id=host_id)
    testing_provider._write_host_record(record)

    with pytest.raises(HostNotFoundError):
        testing_provider.create_snapshot(host_id)


# Stop Host Tests


def test_stop_host_with_sandbox(
    testing_provider: ModalProviderInstance,
    testing_modal: FakeModalInterface,
) -> None:
    host_id = HostId.generate()
    record = make_host_record(host_id=host_id, host_name="to-stop")
    testing_provider._write_host_record(record)

    sandbox = make_sandbox_with_tags(testing_modal, host_id, "to-stop")
    testing_provider._cache_sandbox(host_id, HostName("to-stop"), sandbox)

    # Use create_snapshot=False since snapshots require SSH (get_host -> set_certified_data)
    testing_provider.stop_host(host_id, create_snapshot=False)

    # Sandbox should be terminated
    with pytest.raises(ModalProxyError, match="terminated"):
        sandbox.exec("echo", "should fail")

    # Host record should have stop_reason
    updated = testing_provider._read_host_record(host_id, use_cache=False)
    assert updated is not None
    assert updated.certified_host_data.stop_reason == "STOPPED"


def test_stop_host_no_sandbox(testing_provider: ModalProviderInstance) -> None:
    host_id = HostId.generate()
    record = make_host_record(host_id=host_id, host_name="already-stopped")
    testing_provider._write_host_record(record)

    # Should not raise even though no sandbox exists
    testing_provider.stop_host(host_id, create_snapshot=False)


# Destroy Host Tests


def test_destroy_host(
    testing_provider: ModalProviderInstance,
    testing_modal: FakeModalInterface,
) -> None:
    host_id = HostId.generate()
    snapshots = [
        make_snapshot("snap-1", "s1"),
    ]
    record = make_host_record(host_id=host_id, host_name="to-destroy", snapshots=snapshots)
    testing_provider._write_host_record(record)

    # Add agent data
    testing_provider.persist_agent_data(host_id, {"id": str(AgentId.generate()), "name": "agent", "type": "claude"})

    sandbox = make_sandbox_with_tags(testing_modal, host_id, "to-destroy")
    testing_provider._cache_sandbox(host_id, HostName("to-destroy"), sandbox)

    testing_provider.destroy_host(host_id)

    # Sandbox terminated
    with pytest.raises(ModalProxyError, match="terminated"):
        sandbox.exec("echo", "should fail")

    # Snapshots preserved (for gc_snapshots to age-gate), but host marked DESTROYED
    updated = testing_provider._read_host_record(host_id, use_cache=False)
    assert updated is not None
    assert len(updated.certified_host_data.snapshots) == 1
    assert updated.certified_host_data.stop_reason == HostState.DESTROYED.value

    # Agents removed
    agents = testing_provider.list_persisted_agent_data_for_host(host_id)
    assert agents == []


# Delete Host Tests


def test_delete_host(testing_provider: ModalProviderInstance) -> None:
    host_id = HostId.generate()
    record = make_host_record(host_id=host_id, host_name="to-delete")
    testing_provider._write_host_record(record)
    testing_provider.persist_agent_data(host_id, {"id": str(AgentId.generate()), "name": "agent", "type": "claude"})

    offline = testing_provider.to_offline_host(host_id)
    testing_provider.delete_host(offline)

    assert testing_provider._read_host_record(host_id, use_cache=False) is None


# On Connection Error Tests


def test_on_connection_error_clears_caches(
    testing_provider: ModalProviderInstance,
    testing_modal: FakeModalInterface,
) -> None:
    host_id = HostId.generate()
    record = make_host_record(host_id=host_id, host_name="conn-err")
    testing_provider._write_host_record(record)

    sandbox = make_sandbox_with_tags(testing_modal, host_id, "conn-err")
    testing_provider._cache_sandbox(host_id, HostName("conn-err"), sandbox)
    testing_provider._host_record_cache_by_id[host_id] = record

    testing_provider.on_connection_error(host_id)

    assert host_id not in testing_provider._sandbox_cache_by_id
    assert host_id not in testing_provider._host_record_cache_by_id
    assert host_id not in testing_provider._host_by_id_cache


# Modal Name Derivation Tests


def test_derive_modal_names_environment_name_derived_from_prefix(
    temp_mngr_ctx: MngrContext,
) -> None:
    """Verify that the Modal environment name is prefix + user_id.

    Necessary for the validity of the prefix check in make_modal_provider_real
    (conftest.py): we validate the prefix against TEST_ENV_PATTERN as a proxy
    for the Modal environment name. That proxy is only valid if
    ``environment_name == f"{prefix}{user_id}"`` remains the formula in
    ``_derive_modal_names``. If this test breaks, the prefix check no longer
    guarantees correct environment naming.
    """
    config = ModalProviderConfig(
        app_name="env-name-test",
        host_dir=temp_mngr_ctx.config.default_host_dir,
    )
    environment_name, _, _ = ModalProviderBackend._derive_modal_names(
        ProviderInstanceName("test"),
        config,
        temp_mngr_ctx,
    )
    expected = f"{temp_mngr_ctx.config.prefix}{temp_mngr_ctx.get_profile_user_id()}"
    if len(expected) > MODAL_NAME_MAX_LENGTH:
        expected = expected[:MODAL_NAME_MAX_LENGTH]
    assert environment_name == expected


def test_derive_modal_names_truncates_long_app_name(
    temp_mngr_ctx: MngrContext,
) -> None:
    config = ModalProviderConfig(
        app_name="a" * 100,
        host_dir=temp_mngr_ctx.config.default_host_dir,
    )
    _, app_name, _ = ModalProviderBackend._derive_modal_names(
        ProviderInstanceName("test"),
        config,
        temp_mngr_ctx,
    )
    # App name must leave room for the state-volume suffix.
    assert len(app_name) <= MODAL_NAME_MAX_LENGTH


# Shared Modal env tests (MNGR_TEST_SHARED_MODAL_ENV_NAME)


def test_read_shared_modal_env_name_returns_none_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(SHARED_MODAL_ENV_NAME_VAR, raising=False)
    assert read_shared_modal_env_name() is None


def test_read_shared_modal_env_name_returns_none_when_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    """Empty env var (e.g. `FOO=`) is treated as unset so callers fall back cleanly."""
    monkeypatch.setenv(SHARED_MODAL_ENV_NAME_VAR, "")
    assert read_shared_modal_env_name() is None


def test_read_shared_modal_env_name_splits_into_timestamp_name_and_suffix(monkeypatch: pytest.MonkeyPatch) -> None:
    """Returns the bare timestamp portion (no trailing dash) and the user_id suffix;
    callers join with ``-`` to reproduce the full shared env name.
    """
    full_name = "mngr_test-2026-05-20-12-00-00-shared-abc123def456"
    monkeypatch.setenv(SHARED_MODAL_ENV_NAME_VAR, full_name)
    result = read_shared_modal_env_name()
    assert result == ("mngr_test-2026-05-20-12-00-00", "shared-abc123def456")
    timestamp_name, suffix = result
    assert f"{timestamp_name}-{suffix}" == full_name


def test_read_shared_modal_env_name_raises_on_malformed_value(monkeypatch: pytest.MonkeyPatch) -> None:
    """A non-timestamp value must fail loudly -- the justfile generates conforming names."""
    monkeypatch.setenv(SHARED_MODAL_ENV_NAME_VAR, "not-a-test-env-name")
    with pytest.raises(ConfigStructureError, match="MNGR_TEST_SHARED_MODAL_ENV_NAME"):
        read_shared_modal_env_name()


@pytest.mark.parametrize(
    "value",
    [
        # Timestamp matches but no dash separator -- the pattern requires a
        # literal dash before the suffix.
        "mngr_test-2026-05-20-12-00-00suffix",
        # Bare timestamp with no suffix -- the docstring requires a non-empty suffix.
        "mngr_test-2026-05-20-12-00-00",
        # Trailing dash but empty suffix -- still violates the non-empty suffix rule.
        "mngr_test-2026-05-20-12-00-00-",
    ],
)
def test_read_shared_modal_env_name_raises_when_dash_or_suffix_missing(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    """The dash separator and a non-empty suffix are both required by the contract."""
    monkeypatch.setenv(SHARED_MODAL_ENV_NAME_VAR, value)
    with pytest.raises(ConfigStructureError, match="MNGR_TEST_SHARED_MODAL_ENV_NAME"):
        read_shared_modal_env_name()


def test_derive_modal_names_reproduces_shared_env_via_prefix_and_user_id(
    temp_mngr_ctx: MngrContext,
) -> None:
    """Feeding the shared-env split through MngrConfig.prefix + ModalProviderConfig.user_id
    reconstructs the original shared env name. Callers join the bare timestamp
    name with ``-`` to build MngrConfig.prefix, then ``_derive_modal_names``
    concatenates prefix + user_id with no extra separator.
    """
    full_name = "mngr_test-2026-05-20-12-00-00-shared-abc123def456"
    timestamp_name = "mngr_test-2026-05-20-12-00-00"
    user_id_suffix = "shared-abc123def456"

    shared_config = temp_mngr_ctx.config.model_copy_update(
        to_update(temp_mngr_ctx.config.field_ref().prefix, f"{timestamp_name}-")
    )
    shared_ctx = temp_mngr_ctx.model_copy_update(to_update(temp_mngr_ctx.field_ref().config, shared_config))
    modal_config = ModalProviderConfig(
        app_name="shared-env-test",
        host_dir=shared_ctx.config.default_host_dir,
        user_id=UserId(user_id_suffix),
    )

    environment_name, _, _ = ModalProviderBackend._derive_modal_names(
        ProviderInstanceName("test"),
        modal_config,
        shared_ctx,
    )
    assert environment_name == full_name


def test_shared_modal_test_run_names_are_absent_outside_a_shared_env_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without a shared env there is no run-wide app, so there is nothing to name."""
    monkeypatch.delenv(SHARED_MODAL_ENV_NAME_VAR, raising=False)
    assert get_shared_modal_test_run_names() is None


def test_shared_modal_test_run_names_match_the_app_and_env_the_runs_creates_land_in(
    monkeypatch: pytest.MonkeyPatch,
    temp_mngr_ctx: MngrContext,
) -> None:
    """A run's setup step must address the very app and environment its creates will.

    Nothing fails loudly if these drift apart: the snapshot endpoint gets
    published into an app nobody uses, every create deploys it again, and the
    run goes green with the concurrency the setup step exists to remove.
    """
    timestamp_name = "mngr_test-2026-05-20-12-00-00"
    user_id_suffix = "shared-abc123def456"
    monkeypatch.setenv(SHARED_MODAL_ENV_NAME_VAR, f"{timestamp_name}-{user_id_suffix}")

    names = get_shared_modal_test_run_names()

    assert names is not None
    assert names.environment_name == f"{timestamp_name}-{user_id_suffix}"
    # The provider that a `mngr create <name>@.modal` subprocess in that run builds.
    shared_config = temp_mngr_ctx.config.model_copy_update(
        to_update(temp_mngr_ctx.config.field_ref().prefix, f"{timestamp_name}-")
    )
    shared_ctx = temp_mngr_ctx.model_copy_update(to_update(temp_mngr_ctx.field_ref().config, shared_config))
    created_environment_name, created_app_name, _ = ModalProviderBackend._derive_modal_names(
        ProviderInstanceName(str(MODAL_BACKEND_NAME)),
        ModalProviderConfig(host_dir=shared_ctx.config.default_host_dir, user_id=UserId(user_id_suffix)),
        shared_ctx,
    )
    assert (names.app_name, names.environment_name) == (created_app_name, created_environment_name)


def test_construct_modal_provider_accepts_injected_modal_interface(
    temp_mngr_ctx: MngrContext,
    testing_modal: FakeModalInterface,
) -> None:
    """``ModalProviderBackend._construct_modal_provider`` builds a working
    ``ModalProviderInstance`` against an injected ``FakeModalInterface``.
    Locks in that the factory has no implementation-specific branches: any
    code path that bypasses ``modal_interface.enable_output_capture(...)``
    (e.g. by calling a Modal-SDK-specific function directly) would crash
    the fake here.
    """
    config = ModalProviderConfig(
        app_name="di-injected",
        host_dir=temp_mngr_ctx.config.default_host_dir,
        is_persistent=False,
        is_snapshotted_after_create=False,
    )
    apps_before = len(testing_modal._apps)
    instance = ModalProviderBackend._construct_modal_provider(
        ProviderInstanceName("test"),
        config,
        temp_mngr_ctx,
        testing_modal,
    )
    assert isinstance(instance, ModalProviderInstance)
    assert instance.app_name == "di-injected"
    # Behavioral check: the factory created a new app on the *injected* fake
    # (proving the dependency actually flowed through, rather than the factory
    # silently constructing its own DirectModalInterface and ignoring us).
    assert len(testing_modal._apps) > apps_before
    # Look up the state volume through the public interface to confirm it
    # was created on the same fake (would raise NotFoundError if absent).
    testing_modal.volume_from_name(
        f"di-injected{STATE_VOLUME_SUFFIX}",
        create_if_missing=False,
        environment_name=instance.environment_name,
    )


class _NoAutoCreateModalInterface(FakeModalInterface):
    """``FakeModalInterface`` variant that does not auto-create the Modal env
    on either ``app_lookup`` or ``app.run`` (the testing default is to silently
    create the env for convenience, which would mask the
    "env doesn't exist yet" code path we want to exercise here).

    Mirrors ``DirectModalInterface``: persistent ``app_lookup`` raises
    ``ModalProxyNotFoundError`` when the env is missing, and
    ``volume_from_name`` raises the same when the env is missing.
    """

    def app_lookup(
        self,
        name: str,
        *,
        create_if_missing: bool = True,
        environment_name: str,
    ) -> AppInterface:
        if environment_name not in self._environments:
            raise ModalProxyNotFoundError(f"Environment not found: {environment_name}")
        return super().app_lookup(name, create_if_missing=create_if_missing, environment_name=environment_name)

    def volume_from_name(
        self,
        name: str,
        *,
        create_if_missing: bool = True,
        environment_name: str,
        version: int | None = None,
    ) -> VolumeInterface:
        if environment_name not in self._environments:
            raise ModalProxyNotFoundError(f"Environment not found: {environment_name}")
        return super().volume_from_name(
            name,
            create_if_missing=create_if_missing,
            environment_name=environment_name,
            version=version,
        )


def test_construct_modal_provider_disables_itself_when_env_missing_and_not_creating(
    modal_mngr_ctx: MngrContext, tmp_path: Path, cg: ConcurrencyGroup
) -> None:
    """When the Modal env doesn't exist and we're not in the create-host path,
    ``_construct_modal_provider`` must raise ``ProviderEmptyError`` so the
    modal provider is filtered out of read flows (mngr list / gc / ...)
    instead of being silently bootstrapped behind the user's back.

    Uses ``modal_mngr_ctx`` so the derived env name matches the
    ``mngr_test-`` prefix required by ``_create_environment``'s pytest guard;
    that guard would otherwise mask the bug-under-test by raising before we
    could observe whether env creation was attempted.
    """
    modal = _NoAutoCreateModalInterface(root_dir=tmp_path / "modal_testing", concurrency_group=cg)
    config = ModalProviderConfig(
        app_name="no-env-test",
        host_dir=modal_mngr_ctx.config.default_host_dir,
        # Persistent path goes through app_lookup, which is what _NoAutoCreateModalInterface gates on.
        is_persistent=True,
        is_snapshotted_after_create=False,
    )

    with pytest.raises(ProviderEmptyError, match="Modal environment"):
        ModalProviderBackend._construct_modal_provider(
            ProviderInstanceName("test"),
            config,
            modal_mngr_ctx,
            modal,
            is_environment_creation_allowed=False,
        )

    # Verify the read-flow path did NOT create the Modal env behind our back.
    assert modal._environments == set()


def test_construct_modal_provider_bootstraps_env_when_for_host_creation(
    modal_mngr_ctx: MngrContext, tmp_path: Path, cg: ConcurrencyGroup
) -> None:
    """The create-host path is the one place that *is* allowed to bootstrap a
    missing Modal environment. ``is_environment_creation_allowed=True`` opts
    in: the backend calls ``_create_environment`` and construction succeeds.
    """
    modal = _NoAutoCreateModalInterface(root_dir=tmp_path / "modal_testing", concurrency_group=cg)
    config = ModalProviderConfig(
        app_name="create-host-test",
        host_dir=modal_mngr_ctx.config.default_host_dir,
        # Persistent path exercises the env-create retry in _lookup_persistent_app_with_env_retry.
        is_persistent=True,
        is_snapshotted_after_create=False,
    )

    instance = ModalProviderBackend._construct_modal_provider(
        ProviderInstanceName("test"),
        config,
        modal_mngr_ctx,
        modal,
        is_environment_creation_allowed=True,
    )

    assert isinstance(instance, ModalProviderInstance)
    # The create-host path is allowed to create the env on the fly.
    assert instance.environment_name in modal._environments


def test_production_import_does_not_load_modal_proxy_testing() -> None:
    """Importing ``mngr_modal.backend`` must not pull
    ``imbue.modal_proxy.testing`` into ``sys.modules``.

    The wheel build excludes ``**/testing.py`` -- a production-side import
    of it would crash packaged consumers with ``ModuleNotFoundError``.
    Runs in a fresh subprocess so prior tests' imports don't pollute
    state. If this fails, find the top-level
    ``from imbue.modal_proxy.testing import ...`` somewhere in the
    transitive import graph of ``mngr_modal.backend``.
    """
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            "import imbue.mngr_modal.backend as _; "
            "import sys, json; "
            "print(json.dumps('imbue.modal_proxy.testing' in sys.modules))",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    loaded = json.loads(completed.stdout.strip())
    assert loaded is False, (
        "imbue.mngr_modal.backend pulled imbue.modal_proxy.testing into the "
        "production import graph. modal_proxy/testing.py is excluded from the "
        "modal_proxy wheel, so this would crash any packaged consumer at "
        "module load. Find and remove the top-level "
        "`from imbue.modal_proxy.testing import ...`."
    )


# Backend App Registry Tests


def test_app_registry_caches_apps(
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
    cg: ConcurrencyGroup,
) -> None:
    modal_interface = make_testing_modal_interface(tmp_path, cg)

    app1, handle1 = ModalProviderBackend._get_or_create_app("registry-test", "env1", False, modal_interface)
    app2, handle2 = ModalProviderBackend._get_or_create_app("registry-test", "env1", False, modal_interface)
    assert app1.get_app_id() == app2.get_app_id()

    ModalProviderBackend.close_app("registry-test")


def test_app_registry_persistent_mode(
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
    cg: ConcurrencyGroup,
) -> None:
    modal_interface = make_testing_modal_interface(tmp_path, cg)

    app, handle = ModalProviderBackend._get_or_create_app("persistent-test", "env1", True, modal_interface)
    assert app.get_app_id().startswith("ap-")
    # Persistent apps don't use run context
    assert handle.run_context is None

    ModalProviderBackend.close_app("persistent-test")


def test_close_app_removes_from_registry(
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
    cg: ConcurrencyGroup,
) -> None:
    modal_interface = make_testing_modal_interface(tmp_path, cg)

    ModalProviderBackend._get_or_create_app("close-test", "env1", False, modal_interface)
    assert "close-test" in ModalProviderBackend._app_registry

    ModalProviderBackend.close_app("close-test")
    assert "close-test" not in ModalProviderBackend._app_registry


def test_get_volume_for_app(
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
    cg: ConcurrencyGroup,
) -> None:
    modal_interface = make_testing_modal_interface(tmp_path, cg)

    ModalProviderBackend._get_or_create_app("vol-test", "env1", False, modal_interface)
    volume = ModalProviderBackend.get_volume_for_app("vol-test", modal_interface)
    assert volume is not None

    ModalProviderBackend.close_app("vol-test")


def test_get_volume_for_app_not_registered(
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
    cg: ConcurrencyGroup,
) -> None:
    modal_interface = make_testing_modal_interface(tmp_path, cg)

    with pytest.raises(MngrError, match="not found in registry"):
        ModalProviderBackend.get_volume_for_app("nonexistent", modal_interface)


# Start Host Tests


def test_start_host_no_snapshots_raises(testing_provider: ModalProviderInstance) -> None:
    host_id = HostId.generate()
    record = make_host_record(host_id=host_id, host_name="no-snaps", snapshots=[])
    testing_provider._write_host_record(record)

    with pytest.raises(NoSnapshotsModalMngrError):
        testing_provider.start_host(host_id)


def test_start_host_failed_host_raises(testing_provider: ModalProviderInstance) -> None:
    host_id = HostId.generate()
    record = make_host_record(
        host_id=host_id,
        host_name="failed",
        failure_reason="Build failed",
        ssh_host=None,
        ssh_port=None,
        ssh_host_public_key=None,
    )
    testing_provider._write_host_record(record)

    with pytest.raises(MngrError, match="failed during creation"):
        testing_provider.start_host(host_id)


def test_start_host_not_found_raises(testing_provider: ModalProviderInstance) -> None:
    with pytest.raises(HostNotFoundError):
        testing_provider.start_host(HostId.generate())


# Create Host Error Path Tests


class _SshSetupFailingSandbox(FakeSandbox):
    """A sandbox that answers every command without executing it, records each one, and fails the SSH
    configuration step so create_host stops right after it."""

    commands: list[str] = Field(default_factory=list, description="Every command, space-joined, in order")

    def exec(
        self,
        *args: str,
        stdout: StreamType = StreamType.PIPE,
        stderr: StreamType = StreamType.PIPE,
    ) -> ExecProcess:
        command_text = " ".join(args)
        self.commands.append(command_text)
        if "/etc/ssh" in command_text:
            return FakeExecProcess(completed_output="sh: /etc/ssh: read-only file system", completed_exit_code=1)
        return FakeExecProcess()


class _SshSetupFailingFakeModalInterface(FakeModalInterface):
    sandboxes_built: list[_SshSetupFailingSandbox] = Field(default_factory=list, description="In build order")

    def _build_sandbox(self, sandbox_id: str) -> FakeSandbox:
        sandbox = _SshSetupFailingSandbox(sandbox_id=sandbox_id)
        self.sandboxes_built.append(sandbox)
        return sandbox


def test_create_host_surfaces_a_failed_ssh_setup_as_a_mngr_error(
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
    cg: ConcurrencyGroup,
) -> None:
    """The sandbox comes up but its SSH configuration command fails; create_host reports that step."""
    fake_modal = _SshSetupFailingFakeModalInterface(root_dir=tmp_path / "modal_testing", concurrency_group=cg)
    provider = make_testing_provider(temp_mngr_ctx, fake_modal)
    try:
        with pytest.raises(ConcurrencyExceptionGroup) as excinfo:
            provider.create_host(HostName("ssh-setup-fails"))
    finally:
        fake_modal.cleanup()

    assert excinfo.group_contains(MngrError, match="configure SSH in sandbox")


def test_create_host_restores_the_sticky_bit_on_tmp_before_sshd_starts(
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
    cg: ConcurrencyGroup,
) -> None:
    """Modal image builds and filesystem snapshots drop /tmp's sticky bit, so every boot restores it."""
    fake_modal = _SshSetupFailingFakeModalInterface(root_dir=tmp_path / "modal_testing", concurrency_group=cg)
    provider = make_testing_provider(temp_mngr_ctx, fake_modal)
    try:
        with pytest.raises(ConcurrencyExceptionGroup):
            provider.create_host(HostName("sticky-tmp"))
    finally:
        fake_modal.cleanup()

    (ssh_setup_command,) = [
        command for sandbox in fake_modal.sandboxes_built for command in sandbox.commands if "/etc/ssh" in command
    ]
    assert _RESTORE_TMP_STICKY_BIT_COMMAND in ssh_setup_command
    assert not any("sshd -D" in command for sandbox in fake_modal.sandboxes_built for command in sandbox.commands)


def test_create_host_names_the_sandbox_tunnel_and_host_record_waits(
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
    cg: ConcurrencyGroup,
) -> None:
    """Each Modal call a create can stall on announces itself before it blocks.

    A create that overruns is killed where it stands, so a blocking call that
    announces nothing is indistinguishable from the step before it.
    """
    fake_modal = _SshSetupFailingFakeModalInterface(root_dir=tmp_path / "modal_testing", concurrency_group=cg)
    provider = make_testing_provider(temp_mngr_ctx, fake_modal)
    try:
        with capture_loguru("DEBUG") as log_output, pytest.raises(ConcurrencyExceptionGroup):
            provider.create_host(HostName("stage-logging"))
    finally:
        fake_modal.cleanup()

    logged = log_output.getvalue()
    assert "Waiting for the new Modal sandbox to run a command" in logged
    assert "Waiting for the Modal sandbox's SSH tunnel" in logged
    assert "Writing the host record to the state volume" in logged


def test_read_host_record_names_the_state_volume_read(
    testing_provider: ModalProviderInstance,
) -> None:
    """Reading a host record announces itself, like the write beside it.

    The read runs after `create_host` returns, from the initial snapshot
    `on_agent_created` takes, so a create killed inside it has already returned
    as far as its own logging is concerned.
    """
    record = make_host_record()
    testing_provider._write_host_record(record)

    with capture_loguru("DEBUG") as log_output:
        testing_provider._read_host_record(HostId(record.certified_host_data.host_id), use_cache=False)

    assert "Reading the host record from the state volume" in log_output.getvalue()


@pytest.mark.parametrize(
    ("argv", "is_prefixable"),
    [
        pytest.param(("sh", "-c", build_check_and_install_packages_command("/opt/mngr-host-dir")), True, id="install"),
        pytest.param(
            (
                "sh",
                "-c",
                build_configure_ssh_command("root", "ssh-ed25519 AAAAclient", "PRIVATE", "ssh-ed25519 AAAAhost"),
            ),
            True,
            id="configure-ssh",
        ),
        pytest.param(("/usr/sbin/sshd", "-D", *shlex.split(SSHD_START_OPTIONS)), False, id="start-sshd"),
    ],
)
def test_fake_sandbox_refuses_to_run_host_provisioning_on_the_test_machine(
    testing_modal: FakeModalInterface,
    tmp_path: Path,
    argv: tuple[str, ...],
    is_prefixable: bool,
) -> None:
    """Every production bring-up command is refused before anything runs.

    The fake executes argv on the machine running the tests; as root, these
    commands would replace its sshd host key, overwrite root's authorized_keys
    and apt-install packages. A marker file prepended to the shell commands
    proves nothing of the command ran, not just that an error came back.
    """
    marker = tmp_path / f"ran-{uuid4().hex}"
    if is_prefixable:
        argv = (argv[0], argv[1], f"touch '{marker}' && {argv[2]}")
    image = testing_modal.image_debian_slim()
    app = testing_modal.app_create("provisioning-refusal")
    sandbox = testing_modal.sandbox_create(image=image, app=app, timeout=300, cpu=1.0, memory=1024)

    try:
        with pytest.raises(FakeSandboxRefusedHostProvisioningError, match="refuses to run host provisioning"):
            sandbox.exec(*argv)
    finally:
        testing_modal.cleanup()

    assert not marker.exists()


def test_create_host_through_the_plain_fake_never_provisions_the_test_machine(
    testing_provider: ModalProviderInstance,
    temp_mngr_ctx: MngrContext,
) -> None:
    """Driving the real create_host through the unmodified fake stops at the first bring-up command.

    Bring-up would otherwise replace the provider's host dir with a symlink to
    the sandbox volume mount and go on to re-key the machine's sshd.
    """
    host_dir = temp_mngr_ctx.config.default_host_dir

    with pytest.raises(ConcurrencyExceptionGroup) as excinfo:
        testing_provider.create_host(HostName("never-provisions"))

    assert excinfo.group_contains(FakeSandboxRefusedHostProvisioningError)
    assert host_dir.is_dir()
    assert not host_dir.is_symlink()


class _ImageRejectingFakeModalInterface(FakeModalInterface):
    """A FakeModalInterface that rejects sandbox creation the way real Modal does
    for a non-existent ``--snapshot`` image id.

    Modal validates the snapshot/image lazily -- ``image_from_id`` succeeds and
    the bad id is only rejected when the sandbox is actually created -- so this
    override raises ``ModalProxyInvalidError`` from ``sandbox_create``.
    """

    def sandbox_create(self, *args: object, **kwargs: object) -> SandboxInterface:
        raise ModalProxyInvalidError("'snap-123abc' is not a valid Image ID.")


def test_create_host_wraps_invalid_argument_error_as_clean_mngr_error(
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
    cg: ConcurrencyGroup,
) -> None:
    """An invalid Modal argument (e.g. a non-existent --snapshot image id) is
    surfaced as a clean MngrError, not a raw ModalProxyInvalidError.

    ``create_host`` must translate the ModalProxyInvalidError into a user-facing
    MngrError (which the CLI renders as a single-line message) rather than
    letting it escape as a raw Python traceback.
    """
    root = tmp_path / "modal_testing"
    root.mkdir(parents=True, exist_ok=True)
    rejecting_modal = _ImageRejectingFakeModalInterface(root_dir=root, concurrency_group=cg)
    provider = make_testing_provider(temp_mngr_ctx, rejecting_modal)
    try:
        with pytest.raises(MngrError) as exc_info:
            provider.create_host(HostName("bad-snapshot"), snapshot=SnapshotName("snap-123abc"))
        # The original modal error message is preserved for the user.
        assert "snap-123abc" in str(exc_info.value)
    finally:
        rejecting_modal.cleanup()


# The shape of a build failure that streamed nothing.
_UNSTREAMED_BUILD_MARKER = "intentional-fail-2f9c1a"
_UNSTREAMED_BUILD_FAILURE_MESSAGE = (
    "Image build for im-2f9c1a failed.\nView the build logs:\n  modal image logs im-2f9c1a"
)
_UNSTREAMED_BUILD_LOG = (
    f'=> Step 1: RUN echo "{_UNSTREAMED_BUILD_MARKER}" && exit 1\n{_UNSTREAMED_BUILD_MARKER}\n'
    "Terminating task due to error: container exit status: 1\n"
)


class _UnstreamedBuildFailureFakeModalInterface(FakeModalInterface):
    """A FakeModalInterface whose image build fails without having streamed a line.

    Modal's live log stream is best-effort: when its build-failure result is
    ready before it opens the stream, the build fails with nothing captured, and
    the output is only available by asking Modal for it. Images from this fake
    behave that way -- ``build`` raises, the capture buffer stays empty, and the
    output is reachable only through ``fetch_build_logs``.
    """

    def image_from_registry(self, name: str) -> ImageInterface:
        return FakeImage(
            image_id=f"img-reg-{name}",
            build_failure_message=_UNSTREAMED_BUILD_FAILURE_MESSAGE,
            build_logs=_UNSTREAMED_BUILD_LOG,
        )


def test_create_host_surfaces_build_log_that_modal_never_streamed(
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
    cg: ConcurrencyGroup,
) -> None:
    """A failed image build shows the failing step's output even when nothing was streamed.

    Without this, the user gets Modal's bare "Image build for <id> failed" and no
    sign of which Dockerfile line broke -- which is the whole reason they ran the
    build. The output must reach both the raised error and the failed host record
    that ``mngr list`` reads.
    """
    root = tmp_path / "modal_testing"
    root.mkdir(parents=True, exist_ok=True)
    failing_modal = _UnstreamedBuildFailureFakeModalInterface(root_dir=root, concurrency_group=cg)
    provider = make_testing_provider(temp_mngr_ctx, failing_modal)
    try:
        with pytest.raises(MngrError) as exc_info:
            provider.create_host(HostName("build-fails"))

        # Nothing streamed, so the capture buffer cannot be where this came from.
        assert provider.get_captured_output() == ""
        assert _UNSTREAMED_BUILD_MARKER in str(exc_info.value), str(exc_info.value)

        build_log = provider.get_host(HostName("build-fails")).get_build_log()
        assert build_log is not None and _UNSTREAMED_BUILD_MARKER in build_log, build_log
    finally:
        failing_modal.cleanup()


_STREAMED_BUILD_LOG = "=> Step 1: RUN a-command-the-user-already-watched\nits output\n"


class _StreamedBuildFailureFakeModalInterface(_UnstreamedBuildFailureFakeModalInterface):
    """The same failing build, except Modal did stream it, so the capture holds it."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    capture_buffer: StringIO = Field(default_factory=StringIO, description="Shared Modal output capture")

    def enable_output_capture(
        self, is_logging_to_loguru: bool = True
    ) -> AbstractContextManager[tuple[StringIO, ModalLoguruWriter | None]]:
        return contextlib.nullcontext((self.capture_buffer, None))

    def image_from_registry(self, name: str) -> ImageInterface:
        return FakeImage(
            image_id=f"img-reg-{name}",
            build_failure_message=_UNSTREAMED_BUILD_FAILURE_MESSAGE,
            build_logs=_UNSTREAMED_BUILD_LOG,
            streamed_build_logs=_STREAMED_BUILD_LOG,
            streaming_capture_buffer=self.capture_buffer,
        )


def test_create_host_does_not_refetch_a_build_log_that_was_already_streamed(
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
    cg: ConcurrencyGroup,
) -> None:
    """A build the user already watched scroll past is not fetched back from Modal.

    Streamed build output is already on the user's terminal, so re-fetching it
    would only print the whole build a second time under the error.
    """
    root = tmp_path / "modal_testing"
    root.mkdir(parents=True, exist_ok=True)
    failing_modal = _StreamedBuildFailureFakeModalInterface(root_dir=root, concurrency_group=cg)
    provider = make_testing_provider(temp_mngr_ctx, failing_modal)
    try:
        with pytest.raises(MngrError) as exc_info:
            provider.create_host(HostName("build-fails"))

        assert _STREAMED_BUILD_LOG in str(exc_info.value), str(exc_info.value)
        # The fetched-only copy would be a duplicate of what was already shown.
        assert _UNSTREAMED_BUILD_MARKER not in str(exc_info.value), str(exc_info.value)
    finally:
        failing_modal.cleanup()


class _UnfetchableBuildLogFakeImage(FakeImage):
    """An image whose build fails and whose logs Modal then refuses to hand over."""

    def fetch_build_logs(self) -> str:
        raise ModalProxyNotFoundError("Image not found")


class _UnfetchableBuildLogFakeModalInterface(_UnstreamedBuildFailureFakeModalInterface):
    """Nothing streamed, and fetching the logs afterwards fails too."""

    def image_from_registry(self, name: str) -> ImageInterface:
        return _UnfetchableBuildLogFakeImage(
            image_id=f"img-reg-{name}",
            build_failure_message=_UNSTREAMED_BUILD_FAILURE_MESSAGE,
        )


def test_create_host_reports_the_build_failure_even_if_its_logs_cannot_be_fetched(
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
    cg: ConcurrencyGroup,
) -> None:
    """Failing to explain the build failure must not replace it with a different error.

    Fetching the logs is a diagnostic. If Modal will not hand them over, the
    user still needs the build failure itself, and the failed host record still
    has to be written.
    """
    root = tmp_path / "modal_testing"
    root.mkdir(parents=True, exist_ok=True)
    failing_modal = _UnfetchableBuildLogFakeModalInterface(root_dir=root, concurrency_group=cg)
    provider = make_testing_provider(temp_mngr_ctx, failing_modal)
    try:
        with pytest.raises(MngrError) as exc_info:
            provider.create_host(HostName("build-fails"))

        assert "im-2f9c1a" in str(exc_info.value), str(exc_info.value)
        assert "Image not found" not in str(exc_info.value), str(exc_info.value)
        assert provider.get_host(HostName("build-fails")).get_build_log() == ""
    finally:
        failing_modal.cleanup()


# Properties and Config Tests


def test_provider_properties(testing_provider: ModalProviderInstance) -> None:
    assert testing_provider.supports_snapshots is True
    assert testing_provider.supports_shutdown_hosts is False
    assert testing_provider.supports_volumes is True
    assert testing_provider.supports_mutable_tags is True


def test_list_running_host_ids(
    testing_provider: ModalProviderInstance,
    testing_modal: FakeModalInterface,
) -> None:
    cg = testing_provider.mngr_ctx.concurrency_group
    host_id1 = HostId.generate()
    host_id2 = HostId.generate()
    make_sandbox_with_tags(testing_modal, host_id1, "r1")
    make_sandbox_with_tags(testing_modal, host_id2, "r2")

    running_ids = testing_provider._list_running_host_ids(cg)
    assert host_id1 in running_ids
    assert host_id2 in running_ids


def test_list_running_host_ids_empty(
    testing_provider: ModalProviderInstance,
) -> None:
    cg = testing_provider.mngr_ctx.concurrency_group
    running_ids = testing_provider._list_running_host_ids(cg)
    assert running_ids == set()


# Certified Host Data Update Tests


def test_on_certified_host_data_updated(testing_provider: ModalProviderInstance) -> None:
    host_id = HostId.generate()
    record = make_host_record(host_id=host_id, host_name="update-test")
    testing_provider._write_host_record(record)

    new_data = record.certified_host_data.model_copy_update(
        to_update(record.certified_host_data.field_ref().host_name, "updated-name"),
    )
    testing_provider._on_certified_host_data_updated(host_id, new_data)

    updated = testing_provider._read_host_record(host_id, use_cache=False)
    assert updated is not None
    assert updated.certified_host_data.host_name == "updated-name"


def test_on_certified_host_data_updated_not_found(testing_provider: ModalProviderInstance) -> None:
    now = datetime.now(timezone.utc)
    host_id = HostId.generate()
    data = CertifiedHostData(
        host_id=str(host_id),
        host_name="x",
        created_at=now,
        updated_at=now,
    )
    with pytest.raises(MngrError, match="not found"):
        testing_provider._on_certified_host_data_updated(host_id, data)


# Offline Host from Host Record Tests


def test_create_host_from_host_record(testing_provider: ModalProviderInstance) -> None:
    host_id = HostId.generate()
    snapshots = [
        make_snapshot("snap-1", "s1"),
    ]
    record = make_host_record(host_id=host_id, host_name="offline-test", snapshots=snapshots)
    testing_provider._write_host_record(record)

    offline = testing_provider._create_host_from_host_record(record)
    assert offline.id == host_id
    assert offline.get_name() == "offline-test"


# Host Volume Name Derivation Tests


def test_host_volume_name_derivation(testing_provider: ModalProviderInstance) -> None:
    host_id = HostId.generate()
    name = testing_provider._get_host_volume_name(host_id)
    assert HOST_VOLUME_INFIX in name
    assert len(name) <= 64


# ModalVolume Wrapper Tests


def test_modal_volume_wrapper(testing_provider: ModalProviderInstance) -> None:
    vol = testing_provider.get_state_volume()

    # Write
    vol.write_files({"/test/data.txt": b"hello"})

    # Read
    data = vol.read_file("/test/data.txt")
    assert data == b"hello"

    # List
    entries = vol.listdir("/test")
    assert len(entries) == 1

    # Remove
    vol.remove_file("/test/data.txt")

    # Remove directory
    vol.write_files({"/rmdir/file.txt": b"x"})
    vol.remove_directory("/rmdir")


@pytest.mark.parametrize(
    "error_class",
    [ModalProxyRateLimitError, ModalProxyInternalError, ModalProxyServiceError],
)
def test_modal_volume_translates_every_transient_proxy_error_to_mngr_error(
    error_class: type[ModalProxyTransientError],
) -> None:
    """Callers guard volume reads with ``except (MngrError, OSError)``.

    A transient proxy error that skips the translation is not a MngrError, so it
    escapes those guards and crashes the caller instead of degrading.
    """
    vol = ModalVolume.model_construct(modal_volume=_TransientlyFailingVolumeStub(error_class=error_class))
    with pytest.raises(ModalMngrError, match="Modal failed this request"):
        vol.listdir("/any")


# Tag Operations Tests


def test_get_host_tags_from_sandbox(
    testing_provider: ModalProviderInstance,
    testing_modal: FakeModalInterface,
) -> None:
    host_id = HostId.generate()
    record = make_host_record(
        host_id=host_id,
        host_name="tagged-host",
        user_tags={"env": "prod"},
    )
    testing_provider._write_host_record(record)
    sandbox = make_sandbox_with_tags(
        testing_modal,
        host_id,
        "tagged-host",
        user_tags={"env": "prod", "team": "infra"},
    )
    testing_provider._cache_sandbox(host_id, HostName("tagged-host"), sandbox)

    tags = testing_provider.get_host_tags(host_id)
    assert tags == {"env": "prod", "team": "infra"}


def test_get_host_tags_from_host_record(
    testing_provider: ModalProviderInstance,
) -> None:
    """When no sandbox is running, tags are read from the host record."""
    host_id = HostId.generate()
    record = make_host_record(
        host_id=host_id,
        host_name="offline-tagged",
        user_tags={"version": "1.0"},
    )
    testing_provider._write_host_record(record)

    tags = testing_provider.get_host_tags(host_id)
    assert tags == {"version": "1.0"}


def test_get_host_tags_not_found_raises(
    testing_provider: ModalProviderInstance,
) -> None:
    with pytest.raises(HostNotFoundError):
        testing_provider.get_host_tags(HostId.generate())


def test_set_host_tags_offline(
    testing_provider: ModalProviderInstance,
) -> None:
    """set_host_tags on an offline host updates the volume record."""
    host_id = HostId.generate()
    record = make_host_record(
        host_id=host_id,
        host_name="set-tags-host",
        user_tags={"old": "value"},
    )
    testing_provider._write_host_record(record)

    testing_provider.set_host_tags(host_id, {"new": "tag", "another": "one"})

    # Volume record should be updated
    updated = testing_provider._read_host_record(host_id, use_cache=False)
    assert updated is not None
    assert updated.certified_host_data.user_tags == {"new": "tag", "another": "one"}


def test_set_host_tags_sandbox_tags_updated(
    testing_provider: ModalProviderInstance,
    testing_modal: FakeModalInterface,
) -> None:
    """set_host_tags updates both sandbox tags and the volume record."""
    host_id, _, sandbox = setup_host_with_sandbox(
        testing_provider, testing_modal, "set-tags-sb", user_tags={"old": "value"}
    )

    testing_provider.set_host_tags(host_id, {"new": "tag", "another": "one"})

    # Sandbox tags should have user tags replaced
    sandbox_tags = sandbox.get_tags()
    assert sandbox_tags.get(TAG_USER_PREFIX + "new") == "tag"
    assert sandbox_tags.get(TAG_USER_PREFIX + "another") == "one"
    assert TAG_USER_PREFIX + "old" not in sandbox_tags
    assert sandbox_tags[TAG_HOST_ID] == str(host_id)
    assert sandbox_tags[TAG_HOST_NAME] == "set-tags-sb"

    # Volume record should also be updated
    updated = testing_provider._read_host_record(host_id, use_cache=False)
    assert updated is not None
    assert updated.certified_host_data.user_tags == {"new": "tag", "another": "one"}


def test_add_tags_to_host_offline(
    testing_provider: ModalProviderInstance,
) -> None:
    """add_tags_to_host on an offline host merges tags in the volume record."""
    host_id = HostId.generate()
    record = make_host_record(
        host_id=host_id,
        host_name="add-tags-host",
        user_tags={"existing": "value"},
    )
    testing_provider._write_host_record(record)

    testing_provider.add_tags_to_host(host_id, {"added": "new"})

    updated = testing_provider._read_host_record(host_id, use_cache=False)
    assert updated is not None
    assert updated.certified_host_data.user_tags == {"existing": "value", "added": "new"}


def test_add_tags_to_host_sandbox_tags_updated(
    testing_provider: ModalProviderInstance,
    testing_modal: FakeModalInterface,
) -> None:
    """add_tags_to_host updates sandbox tags and volume record when sandbox is running."""
    host_id, _, sandbox = setup_host_with_sandbox(
        testing_provider, testing_modal, "add-tags-sb", user_tags={"existing": "value"}
    )

    testing_provider.add_tags_to_host(host_id, {"added": "new"})

    sandbox_tags = sandbox.get_tags()
    assert sandbox_tags.get(TAG_USER_PREFIX + "existing") == "value"
    assert sandbox_tags.get(TAG_USER_PREFIX + "added") == "new"

    updated = testing_provider._read_host_record(host_id, use_cache=False)
    assert updated is not None
    assert updated.certified_host_data.user_tags == {"existing": "value", "added": "new"}


def test_remove_tags_from_host_offline(
    testing_provider: ModalProviderInstance,
) -> None:
    """remove_tags_from_host on an offline host removes tags from the volume record."""
    host_id = HostId.generate()
    record = make_host_record(
        host_id=host_id,
        host_name="remove-tags-host",
        user_tags={"keep": "yes", "remove": "me"},
    )
    testing_provider._write_host_record(record)

    testing_provider.remove_tags_from_host(host_id, ["remove"])

    updated = testing_provider._read_host_record(host_id, use_cache=False)
    assert updated is not None
    assert updated.certified_host_data.user_tags == {"keep": "yes"}


def test_remove_tags_from_host_sandbox_tags_updated(
    testing_provider: ModalProviderInstance,
    testing_modal: FakeModalInterface,
) -> None:
    """remove_tags_from_host updates sandbox tags and volume record."""
    host_id, _, sandbox = setup_host_with_sandbox(
        testing_provider, testing_modal, "remove-tags-sb", user_tags={"keep": "yes", "remove": "me"}
    )

    testing_provider.remove_tags_from_host(host_id, ["remove"])

    sandbox_tags = sandbox.get_tags()
    assert TAG_USER_PREFIX + "remove" not in sandbox_tags
    assert sandbox_tags.get(TAG_USER_PREFIX + "keep") == "yes"

    updated = testing_provider._read_host_record(host_id, use_cache=False)
    assert updated is not None
    assert updated.certified_host_data.user_tags == {"keep": "yes"}


def test_rename_host_with_sandbox(
    testing_provider: ModalProviderInstance,
    testing_modal: FakeModalInterface,
) -> None:
    """rename_host updates sandbox tags and volume record."""
    host_id, _, sandbox = setup_host_with_sandbox(testing_provider, testing_modal, "old-name")

    testing_provider.rename_host(host_id, HostName("new-name"))

    # Sandbox tag should be updated
    sandbox_tags = sandbox.get_tags()
    assert sandbox_tags[TAG_HOST_NAME] == "new-name"

    # Volume record should be updated
    updated = testing_provider._read_host_record(host_id, use_cache=False)
    assert updated is not None
    assert updated.certified_host_data.host_name == "new-name"


def test_rename_host_without_sandbox(
    testing_provider: ModalProviderInstance,
) -> None:
    """Renaming an offline host (no sandbox) should update the host record."""
    host_id = HostId.generate()
    record = make_host_record(host_id=host_id, host_name="offline-old")
    testing_provider._write_host_record(record)

    testing_provider.rename_host(host_id, HostName("offline-new"))

    updated = testing_provider._read_host_record(host_id, use_cache=False)
    assert updated is not None
    assert updated.certified_host_data.host_name == "offline-new"


# Delete Snapshot Tests


def test_delete_snapshot_removes_from_record(
    testing_provider: ModalProviderInstance,
) -> None:
    host_id = HostId.generate()
    snap_id = "im-snap-abc123"
    snapshots = [
        make_snapshot(snap_id, "s1"),
        make_snapshot("im-snap-def456", "s2"),
    ]
    record = make_host_record(host_id=host_id, host_name="snap-del-host", snapshots=snapshots)
    testing_provider._write_host_record(record)

    testing_provider.delete_snapshot(host_id, SnapshotId(snap_id))

    updated = testing_provider._read_host_record(host_id, use_cache=False)
    assert updated is not None
    assert len(updated.certified_host_data.snapshots) == 1
    assert updated.certified_host_data.snapshots[0].id == "im-snap-def456"


def test_delete_snapshot_not_found_raises(
    testing_provider: ModalProviderInstance,
) -> None:
    host_id = HostId.generate()
    snapshots = [
        make_snapshot("existing-snap", "s1"),
    ]
    record = make_host_record(host_id=host_id, host_name="snap-host", snapshots=snapshots)
    testing_provider._write_host_record(record)

    with pytest.raises(SnapshotNotFoundError):
        testing_provider.delete_snapshot(host_id, SnapshotId("nonexistent-snap"))


def test_delete_snapshot_host_not_found_raises(
    testing_provider: ModalProviderInstance,
) -> None:
    with pytest.raises(HostNotFoundError):
        testing_provider.delete_snapshot(HostId.generate(), SnapshotId("some-snap"))


# get_host Edge Cases Tests


def test_get_host_by_id_uses_cache(
    testing_provider: ModalProviderInstance,
) -> None:
    """Once a host is fetched, subsequent get_host calls return the cached object."""
    host_id = HostId.generate()
    record = make_host_record(host_id=host_id, host_name="cache-test")
    testing_provider._write_host_record(record)

    host1 = testing_provider.get_host(host_id)
    host2 = testing_provider.get_host(host_id)
    assert host1 is host2


def test_get_host_by_name_searches_host_records(
    testing_provider: ModalProviderInstance,
) -> None:
    """get_host by name should search through host records when no sandbox matches."""
    host_id = HostId.generate()
    record = make_host_record(host_id=host_id, host_name="name-search")
    testing_provider._write_host_record(record)

    host = testing_provider.get_host(HostName("name-search"))
    assert host.id == host_id
    assert host.get_name() == "name-search"


def test_get_host_by_name_not_in_records_raises(
    testing_provider: ModalProviderInstance,
) -> None:
    """get_host by name raises HostNotFoundError if not found in records or sandboxes."""
    host_id = HostId.generate()
    record = make_host_record(host_id=host_id, host_name="other-host")
    testing_provider._write_host_record(record)

    with pytest.raises(HostNotFoundError):
        testing_provider.get_host(HostName("not-this-one"))


# Discover Hosts with Multiple States Tests


def test_discover_hosts_mixed_states(
    testing_provider: ModalProviderInstance,
    testing_modal: FakeModalInterface,
) -> None:
    """Discover hosts with a mix of stopped, failed, and destroyed hosts."""
    cg = testing_provider.mngr_ctx.concurrency_group

    # Stopped host (has snapshots, no sandbox)
    stopped_id = HostId.generate()
    stopped_snaps = [
        make_snapshot("snap-stopped", "s1"),
    ]
    testing_provider._write_host_record(
        make_host_record(host_id=stopped_id, host_name="stopped", snapshots=stopped_snaps)
    )

    # Failed host (has failure_reason, no sandbox, no snapshots)
    failed_id = HostId.generate()
    testing_provider._write_host_record(
        make_host_record(
            host_id=failed_id,
            host_name="failed",
            failure_reason="Build broke",
            ssh_host=None,
            ssh_port=None,
            ssh_host_public_key=None,
        )
    )

    # Destroyed host (no snapshots, no failure, no sandbox)
    destroyed_id = HostId.generate()
    testing_provider._write_host_record(make_host_record(host_id=destroyed_id, host_name="destroyed", snapshots=[]))

    # Without include_destroyed, only stopped + failed should appear
    discovered = testing_provider.discover_hosts(cg, include_destroyed=False)
    discovered_names = {d.host_name for d in discovered}
    assert HostName("stopped") in discovered_names
    assert HostName("failed") in discovered_names
    assert HostName("destroyed") not in discovered_names

    # With include_destroyed, all three should appear
    discovered_all = testing_provider.discover_hosts(cg, include_destroyed=True)
    discovered_all_names = {d.host_name for d in discovered_all}
    assert HostName("stopped") in discovered_all_names
    assert HostName("failed") in discovered_all_names
    assert HostName("destroyed") in discovered_all_names


def test_discover_hosts_and_agents_mixed_states(
    testing_provider: ModalProviderInstance,
) -> None:
    """discover_hosts_and_agents includes stopped/failed hosts with their agents."""
    cg = testing_provider.mngr_ctx.concurrency_group

    # Stopped host with agent
    stopped_id = HostId.generate()
    stopped_snaps = [
        make_snapshot("snap-1", "s1"),
    ]
    testing_provider._write_host_record(
        make_host_record(host_id=stopped_id, host_name="stopped-agents", snapshots=stopped_snaps)
    )
    agent_id = str(AgentId.generate())
    testing_provider.persist_agent_data(
        stopped_id,
        {
            "id": agent_id,
            "name": "agent-one",
            "type": "claude",
            "command": "claude",
        },
    )

    # Failed host (no agents)
    failed_id = HostId.generate()
    testing_provider._write_host_record(
        make_host_record(
            host_id=failed_id,
            host_name="failed-no-agents",
            failure_reason="Build error",
            ssh_host=None,
            ssh_port=None,
            ssh_host_public_key=None,
        )
    )

    # Destroyed host (should be excluded by default)
    destroyed_id = HostId.generate()
    testing_provider._write_host_record(
        make_host_record(host_id=destroyed_id, host_name="destroyed-no-agents", snapshots=[])
    )

    result = testing_provider.discover_hosts_and_agents(cg)
    result_names = {h.host_name for h in result}
    assert HostName("stopped-agents") in result_names
    assert HostName("failed-no-agents") in result_names
    assert HostName("destroyed-no-agents") not in result_names

    # Verify the stopped host has its agent
    for host_ref, agents in result.items():
        if host_ref.host_name == HostName("stopped-agents"):
            assert len(agents) == 1
            assert agents[0].agent_name == "agent-one"


# ModalProviderApp Tests


def test_modal_provider_app_get_captured_output(
    testing_modal: FakeModalInterface,
) -> None:
    app = testing_modal.app_lookup("output-test", create_if_missing=True, environment_name="test")
    volume = testing_modal.volume_from_name("output-vol", create_if_missing=True, environment_name="test")
    captured = ["some build log output"]

    modal_app = ModalProviderApp(
        app_name="output-test",
        environment_name="test",
        app=app,
        volume=volume,
        modal_interface=testing_modal,
        close_callback=lambda: None,
        get_output_callback=lambda: captured[0],
    )

    assert modal_app.get_captured_output() == "some build log output"


def test_modal_provider_app_close(
    testing_modal: FakeModalInterface,
) -> None:
    app = testing_modal.app_lookup("close-test", create_if_missing=True, environment_name="test")
    volume = testing_modal.volume_from_name("close-vol", create_if_missing=True, environment_name="test")
    close_called = [False]

    def on_close() -> None:
        close_called[0] = True

    modal_app = ModalProviderApp(
        app_name="close-test",
        environment_name="test",
        app=app,
        volume=volume,
        modal_interface=testing_modal,
        close_callback=on_close,
        get_output_callback=lambda: "",
    )

    modal_app.close()
    assert close_called[0] is True


def test_provider_instance_get_captured_output(
    testing_provider: ModalProviderInstance,
) -> None:
    """get_captured_output on the instance delegates to the modal_app."""
    output = testing_provider.get_captured_output()
    assert output == ""


def test_provider_instance_close(
    testing_provider: ModalProviderInstance,
) -> None:
    """close on the instance delegates to the modal_app."""
    # Should not raise
    testing_provider.close()


# Volume Wrapper Edge Cases Tests


def test_proxy_file_entry_type_file_maps_to_volume_file() -> None:
    result = _proxy_file_entry_type_to_volume_file_type(ProxyFileEntryType.FILE)
    assert result == FileType.FILE


def test_proxy_file_entry_type_directory_maps_to_volume_directory() -> None:
    result = _proxy_file_entry_type_to_volume_file_type(ProxyFileEntryType.DIRECTORY)
    assert result == FileType.DIRECTORY


# Parsing Helper Tests


@pytest.mark.parametrize(
    ("value", "expected"),
    [("42", 42), ("  123  ", 123), ("0", 0), ("", None), ("   ", None), ("not_a_number", None), ("12.5", None)],
)
def testparse_optional_int(value: str, expected: int | None) -> None:
    assert parse_optional_int(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [("3.14", 3.14), ("  42.0  ", 42.0), ("0", 0.0), ("100", 100.0), ("", None), ("   ", None), ("abc", None)],
)
def testparse_optional_float(value: str, expected: float | None) -> None:
    assert parse_optional_float(value) == expected


# Parse Build Args (testing_provider specific) Tests


def test_parse_build_args_dockerfile_flag(
    testing_provider: ModalProviderInstance,
) -> None:
    config = testing_provider._parse_build_args(["--file=/path/to/Dockerfile"])
    assert config.dockerfile == "/path/to/Dockerfile"


def test_parse_build_args_volume_spec(
    testing_provider: ModalProviderInstance,
) -> None:
    config = testing_provider._parse_build_args(["--volume=mydata:/mnt/data"])
    assert config.volumes == (("mydata", "/mnt/data"),)


def test_parse_build_args_docker_build_arg_spec(
    testing_provider: ModalProviderInstance,
) -> None:
    config = testing_provider._parse_build_args(["--docker-build-arg=KEY=value", "--docker-build-arg=OTHER=stuff"])
    assert config.docker_build_args == ("KEY=value", "OTHER=stuff")


def test_parse_build_args_offline_flag(
    testing_provider: ModalProviderInstance,
) -> None:
    config = testing_provider._parse_build_args(["offline"])
    assert config.offline is True
    assert config.effective_cidr_allowlist == []


def test_parse_build_args_all_options(
    testing_provider: ModalProviderInstance,
) -> None:
    config = testing_provider._parse_build_args(
        [
            "--gpu=a100",
            "--cpu=4",
            "--memory=16",
            "--image=python:3.11",
            "--timeout=600",
            "--region=us-east",
            "--secret=MY_SECRET",
            "--cidr-allowlist=10.0.0.0/8",
            "--volume=data:/data",
            "--docker-build-arg=VER=1.0",
        ]
    )
    assert config.gpu == "a100"
    assert config.cpu == 4.0
    assert config.memory == 16.0
    assert config.image == "python:3.11"
    assert config.timeout == 600
    assert config.region == "us-east"
    assert config.secrets == ("MY_SECRET",)
    assert config.cidr_allowlist == ("10.0.0.0/8",)
    assert config.volumes == (("data", "/data"),)
    assert config.docker_build_args == ("VER=1.0",)


def test_parse_build_args_unknown_arg_raises(
    testing_provider: ModalProviderInstance,
) -> None:
    with pytest.raises(MngrError, match="Unknown build arguments"):
        testing_provider._parse_build_args(["--unknown-arg=value"])


# Backend Module-Level Function Tests


def test_create_environment(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    modal = make_testing_modal_interface(tmp_path, cg)
    name = f"{generate_test_environment_name()}-happy-path"
    _create_environment(name, modal)
    assert name in modal._environments


def test_create_environment_rejects_bad_mngr_prefix(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    modal = make_testing_modal_interface(tmp_path, cg)
    with pytest.raises(MngrError, match="Refusing to create"):
        _create_environment("mngr_bad-name", modal)


def test_create_environment_allows_mngr_test_prefix(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    modal = make_testing_modal_interface(tmp_path, cg)
    name = f"{generate_test_environment_name()}-good-name"
    _create_environment(name, modal)
    assert name in modal._environments


def test_create_environment_rejects_non_test_prefix_during_pytest(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    """Second-line guard: under pytest, reject env names that don't match the
    mngr_test-YYYY-MM-DD-HH-MM-SS pattern. Protects against in-process mngr
    spawns that forget MNGR_PREFIX (the earlier guard only catches `mngr_`
    underscore; this one also catches dash-prefixed default names like
    `mngr-<uuid>` and any ad-hoc custom name)."""
    modal = make_testing_modal_interface(tmp_path, cg)
    # PYTEST_CURRENT_TEST is set by pytest itself; no monkeypatch needed.
    with pytest.raises(MngrError, match="during pytest"):
        _create_environment("mngr-abc123", modal)
    with pytest.raises(MngrError, match="during pytest"):
        _create_environment("custom-env", modal)
    # Even a mngr_test- prefix without the timestamp shape fails.
    with pytest.raises(MngrError, match="during pytest"):
        _create_environment("mngr_test-not-a-timestamp", modal)


def test_lookup_persistent_app_with_env_retry_when_env_already_exists(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    modal = make_testing_modal_interface(tmp_path, cg)
    modal.environment_create("env1")
    app = _lookup_persistent_app_with_env_retry("my-app", "env1", modal, is_environment_creation_allowed=False)
    assert app.get_name() == "my-app"


def test_lookup_persistent_app_with_env_retry_raises_when_env_missing_and_creation_not_allowed(
    tmp_path: Path, cg: ConcurrencyGroup
) -> None:
    """When the Modal env doesn't exist and we don't authorize creating it, the
    helper must surface the underlying ``ModalProxyNotFoundError`` rather than
    silently bootstrapping a new Modal environment."""
    # Use the NoAutoCreate variant so app_lookup mirrors real-Modal behavior
    # (raise NotFound when env is missing) instead of the testing default
    # (auto-create env for convenience), which would mask the gate-under-test.
    modal = _NoAutoCreateModalInterface(root_dir=tmp_path / "modal_testing", concurrency_group=cg)
    with pytest.raises(ModalProxyNotFoundError):
        _lookup_persistent_app_with_env_retry("my-app", "missing-env", modal, is_environment_creation_allowed=False)
    # Confirm the helper did NOT call _create_environment as a fallback.
    assert "missing-env" not in modal._environments


def test_enter_ephemeral_app_context_with_env_retry(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    modal = make_testing_modal_interface(tmp_path, cg)
    modal.environment_create("env1")
    app = modal.app_create("eph-app")
    gen = _enter_ephemeral_app_context_with_env_retry(app, "env1", modal, is_environment_creation_allowed=False)
    assert gen is not None


def test_exit_modal_app_context_with_ephemeral(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    modal = make_testing_modal_interface(tmp_path, cg)
    modal.environment_create("env1")
    app = modal.app_create("exit-test")
    gen = app.run(environment_name="env1")
    next(gen)

    output_buffer = StringIO()
    output_buffer.write("some modal output")

    handle = ModalAppContextHandle(
        run_context=gen,
        app_name="exit-test",
        environment_name="env1",
        output_capture_context=contextlib.nullcontext((output_buffer, None)),
        output_buffer=output_buffer,
        loguru_writer=None,
        volume_name="exit-test-state",
    )
    _exit_modal_app_context(handle)


def test_exit_modal_app_context_persistent(tmp_path: Path) -> None:
    output_buffer = StringIO()
    handle = ModalAppContextHandle(
        run_context=None,
        app_name="persistent-exit",
        environment_name="env1",
        output_capture_context=contextlib.nullcontext((output_buffer, None)),
        output_buffer=output_buffer,
        loguru_writer=None,
        volume_name="persistent-exit-state",
    )
    _exit_modal_app_context(handle)


def test_reset_app_registry(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    modal = make_testing_modal_interface(tmp_path, cg)
    ModalProviderBackend._get_or_create_app("reset-a", "env1", False, modal)
    ModalProviderBackend._get_or_create_app("reset-b", "env1", False, modal)
    assert len(ModalProviderBackend._app_registry) >= 2

    ModalProviderBackend.reset_app_registry()
    assert "reset-a" not in ModalProviderBackend._app_registry
    assert "reset-b" not in ModalProviderBackend._app_registry


def test_backend_get_description() -> None:
    assert "Modal" in ModalProviderBackend.get_description()


def test_backend_get_build_args_help() -> None:
    help_text = ModalProviderBackend.get_build_args_help()
    assert "--file" in help_text
    assert "--gpu" in help_text
    assert "--cpu" in help_text


def test_backend_get_start_args_help() -> None:
    help_text = ModalProviderBackend.get_start_args_help()
    assert "No start arguments" in help_text


# Deploy Function Tests


def test_deploy_function(
    testing_provider: ModalProviderInstance,
) -> None:
    url = deploy_function(
        "snapshot_and_shutdown",
        testing_provider.app_name,
        testing_provider.environment_name,
        testing_provider._modal_interface,
    )
    assert "snapshot_and_shutdown" in url


class _TransientNotFoundModalInterface(FakeModalInterface):
    """FakeModalInterface whose function lookups transiently answer not-found.

    Simulates Modal's post-deploy read inconsistency: the first
    ``not_found_remaining`` lookups raise ModalProxyNotFoundError, after which
    lookups behave normally.
    """

    not_found_remaining: int = Field(default=0, description="Number of lookups left that answer not-found")

    def function_from_name(
        self,
        name: str,
        *,
        app_name: str,
        environment_name: str | None = None,
    ) -> FunctionInterface:
        if self.not_found_remaining > 0:
            self.not_found_remaining = self.not_found_remaining - 1
            raise ModalProxyNotFoundError(f"Function not found: {name} in app {app_name}")
        return super().function_from_name(name=name, app_name=app_name, environment_name=environment_name)


def test_deploy_function_retries_transient_post_deploy_not_found(
    tmp_path: Path,
    cg: ConcurrencyGroup,
) -> None:
    interface = _TransientNotFoundModalInterface(
        root_dir=tmp_path / "modal_transient", concurrency_group=cg, not_found_remaining=1
    )
    url = deploy_function("snapshot_and_shutdown", f"test-app-{uuid4().hex}", f"test-env-{uuid4().hex}", interface)

    assert "snapshot_and_shutdown" in url
    assert interface.not_found_remaining == 0


class _DeployedAppLimitModalInterface(FakeModalInterface):
    """FakeModalInterface whose deploys are refused for want of a deployed-app slot."""

    deploy_attempts: int = Field(default=0, description="How many deploys were attempted")

    def deploy(
        self,
        script_path: Path,
        *,
        app_name: str,
        environment_name: str | None = None,
        extra_env: Mapping[str, str] = {},
    ) -> str:
        self.deploy_attempts = self.deploy_attempts + 1
        raise ModalProxyDeployedAppLimitError(
            f"Failed to deploy {script_path} (modal-workspace deployed-app limit reached): "
            "Deployment failed: reached limit of 1000 deployed apps"
        )


def test_deploy_function_names_the_deployed_app_limit_rather_than_a_generic_failure(
    tmp_path: Path,
    cg: ConcurrencyGroup,
) -> None:
    """A full modal-workspace is an account-level condition, not this deploy being wrong.

    Every Modal test that deploys fails at once when it happens, so the error has
    to name the cap in one line rather than arrive as an undifferentiated MngrError.
    """
    interface = _DeployedAppLimitModalInterface(root_dir=tmp_path / "modal_full", concurrency_group=cg)

    with pytest.raises(ModalDeployedAppLimitMngrError) as exc_info:
        deploy_function("snapshot_and_shutdown", f"test-app-{uuid4().hex}", f"test-env-{uuid4().hex}", interface)

    assert "deployed-app limit" in str(exc_info.value)
    assert exc_info.value.user_help_text is not None


def test_ensure_function_deployed_does_not_retry_a_full_deployed_app_cap(
    tmp_path: Path,
    cg: ConcurrencyGroup,
) -> None:
    """Its deploy retry is for failures that clear on their own, and a full cap never does.

    The budget is kept short so that a regression -- this refusal becoming
    retryable -- shows up as extra attempts rather than as a slow test.
    """
    interface = _DeployedAppLimitModalInterface(root_dir=tmp_path / "modal_full_retry", concurrency_group=cg)

    with pytest.raises(ModalDeployedAppLimitMngrError):
        ensure_function_deployed(
            "snapshot_and_shutdown",
            f"test-app-{uuid4().hex}",
            f"test-env-{uuid4().hex}",
            interface,
            retry_budget_seconds=5.0,
            max_backoff_seconds=0.1,
        )

    assert interface.deploy_attempts == 1


def test_get_function_url_without_deploy_fails_fast_on_not_found(
    tmp_path: Path,
    cg: ConcurrencyGroup,
) -> None:
    interface = _TransientNotFoundModalInterface(
        root_dir=tmp_path / "modal_transient", concurrency_group=cg, not_found_remaining=5
    )
    with pytest.raises(ModalProxyNotFoundError):
        get_function_url("snapshot_and_shutdown", f"test-app-{uuid4().hex}", f"test-env-{uuid4().hex}", interface)

    # Exactly one lookup happened: the bare (non-post-deploy) path never retries.
    assert interface.not_found_remaining == 4


# Volume Listing and Deletion Tests


def test_list_volumes(
    testing_provider: ModalProviderInstance,
) -> None:
    host_id1 = HostId.generate()
    host_id2 = HostId.generate()
    testing_provider._build_host_volume(host_id1)
    testing_provider._build_host_volume(host_id2)

    volumes = testing_provider.list_volumes()
    assert len(volumes) >= 2


def test_list_volumes_reports_when_each_volume_was_created(
    testing_provider: ModalProviderInstance,
) -> None:
    """gc spares a volume too young to trust its host listing, which it can
    only judge from the volume's creation time."""
    before_creation = datetime.now(timezone.utc)
    host_id = HostId.generate()
    testing_provider._build_host_volume(host_id)
    after_creation = datetime.now(timezone.utc)

    volume_name = testing_provider._get_host_volume_name(host_id)
    [listed] = [volume for volume in testing_provider.list_volumes() if volume.name == volume_name]

    assert listed.created_at is not None
    assert before_creation <= listed.created_at <= after_creation


def test_delete_volume(
    testing_provider: ModalProviderInstance,
) -> None:
    host_id = HostId.generate()
    testing_provider._build_host_volume(host_id)

    vol_name = testing_provider._get_host_volume_name(host_id)
    volumes = testing_provider.list_volumes()
    matching = [v for v in volumes if v.name == vol_name]
    assert len(matching) == 1

    testing_provider.delete_volume(matching[0].volume_id)

    volumes_after = testing_provider.list_volumes()
    matching_after = [v for v in volumes_after if v.name == vol_name]
    assert len(matching_after) == 0


def test_delete_volume_not_found_raises(
    testing_provider: ModalProviderInstance,
) -> None:
    with pytest.raises(MngrError, match="not found"):
        testing_provider.delete_volume(VolumeId.generate())


# get_connector Tests


def test_get_connector_not_found_raises(
    testing_provider: ModalProviderInstance,
) -> None:
    with pytest.raises(HostNotFoundError):
        testing_provider.get_connector(HostId.generate())


def test_get_connector_failed_host_raises(
    testing_provider: ModalProviderInstance,
) -> None:
    host_id = HostId.generate()
    record = make_host_record(
        host_id=host_id,
        host_name="failed-conn",
        failure_reason="Build failed",
        ssh_host=None,
        ssh_port=None,
        ssh_host_public_key=None,
    )
    testing_provider._write_host_record(record)

    with pytest.raises(MngrError, match="no SSH info"):
        testing_provider.get_connector(host_id)


# _build_modal_volumes Tests


def test_build_modal_volumes(
    testing_provider: ModalProviderInstance,
) -> None:
    volume_specs = (("my-vol", "/mnt/data"), ("other-vol", "/mnt/other"))
    volumes = _build_modal_volumes(
        volume_specs,
        testing_provider.environment_name,
        testing_provider._modal_interface,
    )
    assert "/mnt/data" in volumes
    assert "/mnt/other" in volumes


def test_build_modal_volumes_creates_a_missing_volume_at_v2_and_opens_an_existing_one_without_a_version(
    tmp_path: Path, cg: ConcurrencyGroup
) -> None:
    root = tmp_path / "modal_testing"
    root.mkdir()
    modal_interface = _VersionRecordingModalInterface(root_dir=root, concurrency_group=cg)
    modal_interface.volume_from_name("old-vol", create_if_missing=True, environment_name="env")
    modal_interface.requested_versions.clear()

    _build_modal_volumes((("old-vol", "/mnt/old"), ("new-vol", "/mnt/new")), "env", modal_interface)

    assert modal_interface.requested_versions == [
        ("old-vol", False, None),
        ("new-vol", False, None),
        ("new-vol", True, MOUNTED_VOLUME_FS_VERSION),
    ]


# _build_modal_secrets_from_env Tests


def test_build_modal_secrets_from_env_empty(testing_modal: FakeModalInterface) -> None:
    result = _build_modal_secrets_from_env([], testing_modal)
    assert result == []


def test_build_modal_secrets_from_env_missing_var(testing_modal: FakeModalInterface) -> None:
    with pytest.raises(MngrError, match="not set"):
        _build_modal_secrets_from_env(["DEFINITELY_NOT_SET_VAR_12345"], testing_modal)


# _build_image_from_dockerfile_contents Tests


def test_build_image_from_dockerfile_contents(
    testing_provider: ModalProviderInstance,
) -> None:
    dockerfile_contents = "FROM debian:bookworm-slim\nRUN echo hello\nRUN echo world\n"
    image = _build_image_from_dockerfile_contents(
        dockerfile_contents,
        modal_interface=testing_provider._modal_interface,
        is_each_layer_cached=True,
    )
    assert isinstance(image, FakeImage)
    assert image.applied_command_batches == (("RUN echo hello\n",), ("RUN echo world\n",))


def test_build_image_from_dockerfile_batches_each_layer_up_to_a_filesystem_instruction(
    testing_provider: ModalProviderInstance,
) -> None:
    """Instructions that touch no files ride along with the next RUN, COPY or ADD."""
    dockerfile_contents = (
        "FROM debian:bookworm-slim\n"
        'ENV PATH="/opt/bin:$PATH"\n'
        "WORKDIR /code\n"
        "RUN echo first\n"
        "RUN echo second\n"
        "LABEL stage=sources\n"
        "COPY . /code/\n"
        "ADD payload.tar.gz /opt/\n"
        'CMD ["sleep", "1"]\n'
    )
    image = _build_image_from_dockerfile_contents(
        dockerfile_contents,
        modal_interface=testing_provider._modal_interface,
        is_each_layer_cached=True,
    )
    assert isinstance(image, FakeImage)
    assert image.applied_command_batches == (
        ('ENV PATH="/opt/bin:$PATH"\n', "WORKDIR /code\n", "RUN echo first\n"),
        ("RUN echo second\n",),
        ("LABEL stage=sources\n", "COPY . /code/\n"),
        ("ADD payload.tar.gz /opt/\n",),
        ('CMD ["sleep", "1"]\n',),
    )


def test_build_image_from_dockerfile_keeps_a_build_arg_in_scope_for_later_layers(
    testing_provider: ModalProviderInstance,
) -> None:
    """Modal builds each batch as its own stage, which drops an ARG unless it is redeclared."""
    dockerfile_contents = (
        "FROM debian:bookworm-slim\n"
        'ARG NODE_VERSION="24.15.0"\n'
        "RUN echo $NODE_VERSION\n"
        "RUN echo again $NODE_VERSION\n"
        "ENV NODE_VERSION=${NODE_VERSION}\n"
    )
    image = _build_image_from_dockerfile_contents(
        dockerfile_contents,
        modal_interface=testing_provider._modal_interface,
        is_each_layer_cached=True,
    )
    assert isinstance(image, FakeImage)
    assert image.applied_command_batches == (
        ('ARG NODE_VERSION="24.15.0"\n', "RUN echo $NODE_VERSION\n"),
        ('ARG NODE_VERSION="24.15.0"\n', "RUN echo again $NODE_VERSION\n"),
        ('ARG NODE_VERSION="24.15.0"\n', "ENV NODE_VERSION=${NODE_VERSION}\n"),
    )


def test_build_image_from_dockerfile_gives_every_layer_the_build_args(
    testing_provider: ModalProviderInstance,
) -> None:
    """Any batch can be the one declaring an ARG, so each is built with the same values."""
    dockerfile_contents = 'FROM debian:bookworm-slim\nARG V="1.0"\nRUN echo $V\nRUN echo again\n'
    image = _build_image_from_dockerfile_contents(
        dockerfile_contents,
        modal_interface=testing_provider._modal_interface,
        is_each_layer_cached=True,
        build_args={"V": "2.0"},
    )
    assert isinstance(image, FakeImage)
    assert image.applied_build_args == ({"V": "2.0"}, {"V": "2.0"})


def test_get_modal_image_definition_builds_with_the_requested_docker_build_args(
    testing_provider: ModalProviderInstance,
    tmp_path: Path,
) -> None:
    """A docker-build-arg reaches the build as a build arg, leaving the Dockerfile text alone."""
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text('FROM debian:bookworm-slim\nARG V="1.0"\nRUN echo $V\n')
    image = testing_provider._get_modal_image_definition(dockerfile=dockerfile, docker_build_args=("V=2.0",))
    assert isinstance(image, FakeImage)
    assert image.applied_build_args == ({"V": "2.0"},)
    assert image.applied_command_batches == (('ARG V="1.0"\n', "RUN echo $V\n"),)


def test_build_image_from_dockerfile_resolves_a_build_arg_the_from_line_interpolates(
    testing_provider: ModalProviderInstance,
) -> None:
    """A build arg that selects the base image is consumed by the parser, not by any batch."""
    dockerfile_contents = 'ARG BASE="debian:bookworm-slim"\nFROM ${BASE}\n'
    image = _build_image_from_dockerfile_contents(
        dockerfile_contents,
        modal_interface=testing_provider._modal_interface,
        build_args={"BASE": "ubuntu:24.04"},
    )
    assert image.get_object_id().startswith("img-reg-ubuntu-24.04")


def test_build_image_from_dockerfile_keeps_the_from_line_default_without_a_build_arg(
    testing_provider: ModalProviderInstance,
) -> None:
    dockerfile_contents = 'ARG BASE="debian:bookworm-slim"\nFROM ${BASE}\n'
    image = _build_image_from_dockerfile_contents(
        dockerfile_contents,
        modal_interface=testing_provider._modal_interface,
    )
    assert image.get_object_id().startswith("img-reg-debian-bookworm-slim")


def test_build_image_from_dockerfile_spends_no_layer_on_a_trailing_build_arg(
    testing_provider: ModalProviderInstance,
) -> None:
    dockerfile_contents = "FROM debian:bookworm-slim\nRUN echo hello\nARG UNUSED=1\n"
    image = _build_image_from_dockerfile_contents(
        dockerfile_contents,
        modal_interface=testing_provider._modal_interface,
        is_each_layer_cached=True,
    )
    assert isinstance(image, FakeImage)
    assert image.applied_command_batches == (("RUN echo hello\n",),)


def test_build_image_from_dockerfile_no_layer_caching(
    testing_provider: ModalProviderInstance,
) -> None:
    dockerfile_contents = "FROM debian:bookworm-slim\nARG V=1\nRUN echo hello\n"
    image = _build_image_from_dockerfile_contents(
        dockerfile_contents,
        modal_interface=testing_provider._modal_interface,
        is_each_layer_cached=False,
    )
    assert isinstance(image, FakeImage)
    assert image.applied_command_batches == (("ARG V=1\n", "RUN echo hello\n"),)


# plan_dockerfile_layers Tests


def test_plan_dockerfile_layers_names_the_layers_the_dockerfile_image_builder_builds(
    testing_provider: ModalProviderInstance,
) -> None:
    dockerfile_contents = (
        "FROM debian:bookworm-slim\n"
        "# a comment\n"
        "ARG TOOL_VERSION=1\n"
        "RUN install-tool $TOOL_VERSION\n"
        "WORKDIR /code\n"
        "COPY . /code/\n"
        'CMD ["sleep", "1"]\n'
    )
    image = _build_image_from_dockerfile_contents(
        dockerfile_contents,
        modal_interface=testing_provider._modal_interface,
        is_each_layer_cached=True,
    )

    plan = plan_dockerfile_layers(dockerfile_contents)

    assert isinstance(image, FakeImage)
    assert plan.base_image == "debian:bookworm-slim"
    assert plan.instruction_batches == image.applied_command_batches
    assert plan.instruction_batches == (
        ("ARG TOOL_VERSION=1\n", "RUN install-tool $TOOL_VERSION\n"),
        ("ARG TOOL_VERSION=1\n", "WORKDIR /code\n", "COPY . /code/\n"),
        ("ARG TOOL_VERSION=1\n", 'CMD ["sleep", "1"]\n'),
    )


def test_plan_dockerfile_layers_raises_without_a_from_instruction() -> None:
    with pytest.raises(MngrError, match="must have a FROM instruction"):
        plan_dockerfile_layers("RUN echo hello\n")


# SandboxConfig Tests


def test_sandbox_config_effective_cidr_allowlist_default() -> None:
    config = SandboxConfig()
    assert config.effective_cidr_allowlist is None


def test_sandbox_config_effective_cidr_allowlist_offline() -> None:
    config = SandboxConfig(offline=True)
    assert config.effective_cidr_allowlist == []


def test_sandbox_config_effective_cidr_allowlist_explicit() -> None:
    config = SandboxConfig(cidr_allowlist=("10.0.0.0/8", "192.168.0.0/16"))
    assert config.effective_cidr_allowlist == ["10.0.0.0/8", "192.168.0.0/16"]


# _parse_volume_spec Tests


def test_parse_volume_spec_valid() -> None:
    name, path = _parse_volume_spec("my-vol:/mnt/data")
    assert name == "my-vol"
    assert path == "/mnt/data"


def test_parse_volume_spec_invalid() -> None:
    with pytest.raises(MngrError, match="Invalid volume spec"):
        _parse_volume_spec("no-colon-here")


def test_parse_volume_spec_empty_parts() -> None:
    with pytest.raises(MngrError, match="Invalid volume spec"):
        _parse_volume_spec(":/mnt/data")


# Agent Listing Edge Cases


def test_list_persisted_agent_data_skips_invalid_json(
    testing_provider: ModalProviderInstance,
) -> None:
    host_id = HostId.generate()
    volume = testing_provider.get_state_volume()
    host_dir = f"/hosts/{host_id}"
    volume.write_files(
        {
            f"{host_dir}/agent-aaaa1111bbbb2222cccc3333dddd4444.json": b"not valid json{{{",
        }
    )

    agents = testing_provider.list_persisted_agent_data_for_host(host_id)
    assert agents == []


# discover_hosts with Running Sandbox Tests


def test_discover_hosts_running_sandbox_without_host_record(
    testing_provider: ModalProviderInstance,
    testing_modal: FakeModalInterface,
) -> None:
    """A running sandbox without a host record (eventual consistency) shows up in discovery.
    The sandbox has tags, but no host record on the volume yet. It should NOT appear
    since _create_host_from_sandbox will fail without SSH."""
    host_id = HostId.generate()
    make_sandbox_with_tags(testing_modal, host_id, "orphan-sandbox")

    cg = testing_provider.mngr_ctx.concurrency_group
    discovered = testing_provider.discover_hosts(cg)
    # The sandbox exists but has no host record, and _create_host_from_sandbox
    # will return None (no SSH info on volume). So it won't appear.
    host_ids = {d.host_id for d in discovered}
    assert host_id not in host_ids


def test_get_or_create_app_caches_volume(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    modal = make_testing_modal_interface(tmp_path, cg)
    ModalProviderBackend._get_or_create_app("vol-cache-test", "env1", False, modal)

    # Get volume twice -- should return the same object
    vol1 = ModalProviderBackend.get_volume_for_app("vol-cache-test", modal)
    vol2 = ModalProviderBackend.get_volume_for_app("vol-cache-test", modal)
    assert vol1 is vol2

    ModalProviderBackend.close_app("vol-cache-test")


def test_close_nonexistent_app() -> None:
    # Should not raise
    ModalProviderBackend.close_app("this-app-does-not-exist")


# Backend get_name / get_config_class Tests


def test_backend_get_name() -> None:
    assert ModalProviderBackend.get_name() == ProviderBackendName("modal")


def test_backend_get_config_class() -> None:
    assert ModalProviderBackend.get_config_class() is ModalProviderConfig


# get_host_resources with host record Tests


def test_get_host_resources_fractional_cpu(testing_provider: ModalProviderInstance) -> None:
    host_id = HostId.generate()
    config = SandboxConfig(cpu=0.25, memory=0.5)
    record = make_host_record(host_id=host_id, config=config)
    testing_provider._write_host_record(record)

    offline = testing_provider.to_offline_host(host_id)
    resources = testing_provider.get_host_resources(offline)
    # Fractional CPU should be rounded up to 1
    assert resources.cpu.count == 1
    assert resources.memory_gb == 0.5


# Backend register_provider_backend Hook Test


def test_register_provider_backend_hook() -> None:
    registration = register_provider_backend()
    assert registration.name == ModalProviderBackend.get_name()
    assert registration.config_class is ModalProviderConfig
    assert registration.load() is ModalProviderBackend


# HostRecord Model Test


def test_host_record_roundtrip() -> None:
    host_id = HostId.generate()
    now = datetime.now(timezone.utc)
    certified_data = CertifiedHostData(
        host_id=str(host_id),
        host_name="roundtrip-test",
        created_at=now,
        updated_at=now,
    )
    record = HostRecord(
        certified_host_data=certified_data,
        ssh_host="10.0.0.1",
        ssh_port=2222,
        ssh_host_public_key="ssh-ed25519 AAAA",
        config=SandboxConfig(cpu=2.0, memory=4.0, gpu="a100"),
    )

    json_str = record.model_dump_json(indent=2)
    loaded = HostRecord.model_validate_json(json_str)

    assert loaded.ssh_host == "10.0.0.1"
    assert loaded.ssh_port == 2222
    assert loaded.config is not None
    assert loaded.config.gpu == "a100"


# ModalProviderApp Integration Test


def test_modal_provider_app_full_lifecycle(
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
    cg: ConcurrencyGroup,
) -> None:
    modal = make_testing_modal_interface(tmp_path, cg)
    provider = make_testing_provider(temp_mngr_ctx, modal)

    # Write a host record
    host_id = HostId.generate()
    record = make_host_record(host_id=host_id, host_name="lifecycle-test")
    provider._write_host_record(record)

    # Read it back
    loaded = provider._read_host_record(host_id)
    assert loaded is not None

    # Add agent data
    agent_id = str(AgentId.generate())
    provider.persist_agent_data(
        host_id,
        {
            "id": agent_id,
            "name": "lc-agent",
            "type": "claude",
            "command": "claude",
        },
    )

    # Discover
    cg = provider.mngr_ctx.concurrency_group
    discovered = provider.discover_hosts(cg, include_destroyed=True)
    assert len(discovered) == 1

    # Clean up
    provider.destroy_host(host_id)
    modal.cleanup()


# Snapshot with Pre-populated Host Cache Tests


def test_create_snapshot_with_cached_offline_host(
    testing_provider: ModalProviderInstance,
    testing_modal: FakeModalInterface,
) -> None:
    """Test create_snapshot by pre-populating the host cache with an OfflineHost.
    This avoids the SSH connection attempt in _record_snapshot -> get_host.
    """
    host_id = HostId.generate()
    record = make_host_record(host_id=host_id, host_name="snap-offline")
    testing_provider._write_host_record(record)

    sandbox = make_sandbox_with_tags(testing_modal, host_id, "snap-offline")
    testing_provider._cache_sandbox(host_id, HostName("snap-offline"), sandbox)

    # Pre-populate host cache so get_host returns OfflineHost instead of trying SSH
    offline = testing_provider._create_host_from_host_record(record)
    testing_provider._host_by_id_cache[host_id] = offline

    snap_id = testing_provider.create_snapshot(host_id, SnapshotName("my-snap"))
    assert str(snap_id).startswith("snap-")

    # Verify the snapshot was recorded in the host record
    updated = testing_provider._read_host_record(host_id, use_cache=False)
    assert updated is not None
    assert len(updated.certified_host_data.snapshots) == 1
    assert updated.certified_host_data.snapshots[0].name == "my-snap"


def test_create_snapshot_auto_name_with_cached_host(
    testing_provider: ModalProviderInstance,
    testing_modal: FakeModalInterface,
) -> None:
    """create_snapshot without a name generates a timestamp-based name."""
    host_id = HostId.generate()
    record = make_host_record(host_id=host_id, host_name="auto-snap")
    testing_provider._write_host_record(record)

    sandbox = make_sandbox_with_tags(testing_modal, host_id, "auto-snap")
    testing_provider._cache_sandbox(host_id, HostName("auto-snap"), sandbox)

    offline = testing_provider._create_host_from_host_record(record)
    testing_provider._host_by_id_cache[host_id] = offline

    snap_id = testing_provider.create_snapshot(host_id)
    assert str(snap_id).startswith("snap-")

    updated = testing_provider._read_host_record(host_id, use_cache=False)
    assert updated is not None
    assert len(updated.certified_host_data.snapshots) == 1
    assert updated.certified_host_data.snapshots[0].name.startswith("snapshot-")


def test_stop_host_with_snapshot_using_cached_host(
    testing_provider: ModalProviderInstance,
    testing_modal: FakeModalInterface,
) -> None:
    """stop_host with create_snapshot=True should create a snapshot before terminating."""
    host_id = HostId.generate()
    record = make_host_record(host_id=host_id, host_name="stop-snap")
    testing_provider._write_host_record(record)

    sandbox = make_sandbox_with_tags(testing_modal, host_id, "stop-snap")
    testing_provider._cache_sandbox(host_id, HostName("stop-snap"), sandbox)

    offline = testing_provider._create_host_from_host_record(record)
    testing_provider._host_by_id_cache[host_id] = offline

    testing_provider.stop_host(host_id, create_snapshot=True)

    with pytest.raises(ModalProxyError, match="terminated"):
        sandbox.exec("echo", "should fail")

    updated = testing_provider._read_host_record(host_id, use_cache=False)
    assert updated is not None
    # Should have a "stop" snapshot
    assert len(updated.certified_host_data.snapshots) == 1
    assert updated.certified_host_data.snapshots[0].name == "stop"
    assert updated.certified_host_data.stop_reason == "STOPPED"


# discover_hosts Detailed Coverage Tests


def test_discover_hosts_handles_sandbox_without_valid_tags(
    testing_provider: ModalProviderInstance,
    testing_modal: FakeModalInterface,
) -> None:
    """Sandboxes without valid mngr tags should be skipped during discovery."""
    image = testing_modal.image_debian_slim()
    app = list(testing_modal._apps.values())[0]
    sandbox = testing_modal.sandbox_create(image=image, app=app, timeout=300, cpu=1.0, memory=1024)
    # Set invalid tags (missing TAG_HOST_ID)
    sandbox.set_tags({"random_key": "random_value"})

    cg = testing_provider.mngr_ctx.concurrency_group
    discovered = testing_provider.discover_hosts(cg)
    # Should not crash, and should not include this sandbox
    assert len(discovered) == 0


def test_get_modal_image_definition_from_dockerfile_with_context(
    testing_provider: ModalProviderInstance,
    tmp_path: Path,
) -> None:
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("FROM debian:bookworm-slim\nRUN echo hello\n")
    context_dir = tmp_path / "context"
    context_dir.mkdir()
    image = testing_provider._get_modal_image_definition(
        dockerfile=dockerfile,
        context_dir=context_dir,
    )
    assert image.get_object_id() is not None


# get_host_resources with Missing Record Tests


def test_get_host_resources_missing_record(
    testing_provider: ModalProviderInstance,
) -> None:
    """get_host_resources returns defaults when no host record exists on volume."""

    host_id = HostId.generate()
    now = datetime.now(timezone.utc)
    # Create an OfflineHost directly without a host record on the volume
    certified = CertifiedHostData(
        host_id=str(host_id),
        host_name="no-record",
        created_at=now,
        updated_at=now,
    )
    offline = OfflineHost(
        id=host_id,
        certified_host_data=certified,
        provider_instance=testing_provider,
        mngr_ctx=testing_provider.mngr_ctx,
        on_updated_host_data=lambda _hid, _data: None,
    )

    resources = testing_provider.get_host_resources(offline)
    assert resources.cpu.count == 1
    assert resources.memory_gb == 1.0
    assert resources.cpu.frequency_ghz is None


# discover_hosts with Empty Result Test


def test_discover_hosts_empty_volume_and_no_sandboxes(
    testing_provider: ModalProviderInstance,
) -> None:
    cg = testing_provider.mngr_ctx.concurrency_group
    discovered = testing_provider.discover_hosts(cg)
    assert discovered == []


# HostRecord with failed host -- ensure we handle the None config case


# _build_listing_collection_script Tests


def test_build_listing_script_uses_host_dir() -> None:
    script = build_listing_collection_script("/custom/host/dir", "test-prefix-")
    assert "/custom/host/dir" in script
    assert "test-prefix-" in script


# Dead-on-arrival sandbox tests


# 128 + SIGKILL: what Modal reports for every command queued against a sandbox
# whose container died, and for the sandbox's own exit code.
_MODAL_SIGKILL_EXIT_CODE: Final[int] = 137


class _SigkilledExecProcess(ExecProcess):
    """The process handle Modal hands back for a command queued against a dead sandbox."""

    def get_stdout(self) -> ExecOutput:
        return FakeExecOutput(output_text="")

    def wait(self) -> int:
        return _MODAL_SIGKILL_EXIT_CODE


class _DeadOnArrivalSandbox(FakeSandbox):
    """A sandbox Modal killed before its container ran anything.

    Unlike a terminated ``FakeSandbox``, exec still hands back a process: real Modal
    accepts the command and only then reports it SIGKILLed, with no output at all.
    """

    def exec(
        self,
        *args: str,
        stdout: StreamType = StreamType.PIPE,
        stderr: StreamType = StreamType.PIPE,
    ) -> ExecProcess:
        return _SigkilledExecProcess()

    def poll(self) -> int | None:
        return _MODAL_SIGKILL_EXIT_CODE


class _RefusedOnArrivalSandbox(FakeSandbox):
    """A sandbox Modal ended and then stopped answering for, before mngr reached it.

    Once Modal's control plane has dropped the task there is nothing left to queue a
    command against, so the exec call is refused rather than answered with an exit
    code. The message is Modal's own, verbatim.
    """

    def exec(
        self,
        *args: str,
        stdout: StreamType = StreamType.PIPE,
        stderr: StreamType = StreamType.PIPE,
    ) -> ExecProcess:
        raise ModalProxySandboxGoneError(
            f"Modal Sandbox with container ID ta-{self.sandbox_id} not found. "
            "This means this Sandbox has already shut down. (Error code: 36KN0A1X)"
        )

    def poll(self) -> int | None:
        return _MODAL_SIGKILL_EXIT_CODE


# Unique marker so an assertion on this output cannot pass on some other command's stdout.
_COMMAND_FAILURE_OUTPUT: Final[str] = "bring-up-output-38471"


class _FailedExecProcess(ExecProcess):
    """A command that ran and exited non-zero, with output to show for it."""

    def get_stdout(self) -> ExecOutput:
        return FakeExecOutput(output_text=_COMMAND_FAILURE_OUTPUT)

    def wait(self) -> int:
        return 3


class _CommandFailingSandbox(FakeSandbox):
    """A live sandbox whose command genuinely failed: non-zero exit, output, still running."""

    def exec(
        self,
        *args: str,
        stdout: StreamType = StreamType.PIPE,
        stderr: StreamType = StreamType.PIPE,
    ) -> ExecProcess:
        return _FailedExecProcess()

    def poll(self) -> int | None:
        return None


class _DeadOnArrivalFakeModalInterface(FakeModalInterface):
    """A Modal whose first ``dead_on_arrival_count`` sandboxes die before running anything."""

    dead_on_arrival_count: int = Field(description="How many of the first sandboxes to hand back dead")
    dead_sandbox_type: type[FakeSandbox] = Field(description="Which way those sandboxes present as dead")

    _dead_sandboxes: list[FakeSandbox] = PrivateAttr(default_factory=list)

    def sandbox_create(
        self,
        *,
        image: ImageInterface,
        app: AppInterface,
        timeout: int,
        cpu: float,
        memory: int,
        unencrypted_ports: Sequence[int] = (),
        gpu: str | None = None,
        region: str | None = None,
        cidr_allowlist: Sequence[str] | None = None,
        volumes: Mapping[str, VolumeInterface] | None = None,
        experimental_options: Mapping[str, bool] | None = None,
    ) -> SandboxInterface:
        if len(self._dead_sandboxes) < self.dead_on_arrival_count:
            dead_sandbox = self.dead_sandbox_type(sandbox_id=f"sb-dead-{uuid4().hex}")
            self._dead_sandboxes.append(dead_sandbox)
            return dead_sandbox
        return super().sandbox_create(
            image=image,
            app=app,
            timeout=timeout,
            cpu=cpu,
            memory=memory,
            unencrypted_ports=unencrypted_ports,
            gpu=gpu,
            region=region,
            cidr_allowlist=cidr_allowlist,
            volumes=volumes,
            experimental_options=experimental_options,
        )


@contextlib.contextmanager
def _provider_whose_first_sandboxes_die(
    mngr_ctx: MngrContext,
    tmp_path: Path,
    cg: ConcurrencyGroup,
    dead_on_arrival_count: int,
    dead_sandbox_type: type[FakeSandbox],
) -> Generator[tuple[ModalProviderInstance, _DeadOnArrivalFakeModalInterface], None, None]:
    root = tmp_path / f"modal_testing_{uuid4().hex}"
    root.mkdir(parents=True, exist_ok=True)
    modal_interface = _DeadOnArrivalFakeModalInterface(
        root_dir=root,
        concurrency_group=cg,
        dead_on_arrival_count=dead_on_arrival_count,
        dead_sandbox_type=dead_sandbox_type,
    )
    try:
        yield make_testing_provider(mngr_ctx, modal_interface), modal_interface
    finally:
        modal_interface.cleanup()


# Creating a host must replace a sandbox Modal lost on the way up however Modal's
# answer for it presents.
_DEAD_ON_ARRIVAL_SANDBOX_TYPES: Final[tuple[type[FakeSandbox], ...]] = (
    _DeadOnArrivalSandbox,
    _RefusedOnArrivalSandbox,
)


def _request_running_sandbox(provider: ModalProviderInstance) -> SandboxInterface:
    return provider._create_running_sandbox(
        image=provider._modal_interface.image_debian_slim(),
        app=provider._get_modal_app(),
        config=SandboxConfig(),
        volumes={},
    )


@pytest.mark.parametrize("dead_sandbox_type", _DEAD_ON_ARRIVAL_SANDBOX_TYPES)
def test_create_running_sandbox_replaces_a_sandbox_that_died_before_running_a_command(
    temp_mngr_ctx: MngrContext, tmp_path: Path, cg: ConcurrencyGroup, dead_sandbox_type: type[FakeSandbox]
) -> None:
    """A sandbox Modal killed on the way up is discarded and replaced, not handed to bring-up."""
    with _provider_whose_first_sandboxes_die(
        temp_mngr_ctx, tmp_path, cg, dead_on_arrival_count=1, dead_sandbox_type=dead_sandbox_type
    ) as (
        provider,
        modal_interface,
    ):
        sandbox = _request_running_sandbox(provider)

        assert sandbox.poll() is None
        (dead_sandbox,) = modal_interface._dead_sandboxes
        assert sandbox.get_object_id() != dead_sandbox.get_object_id()
        assert dead_sandbox._is_terminated, "the discarded sandbox must be terminated so it does not linger"


@pytest.mark.parametrize("dead_sandbox_type", _DEAD_ON_ARRIVAL_SANDBOX_TYPES)
def test_create_running_sandbox_raises_a_dead_sandbox_error_when_every_attempt_dies(
    temp_mngr_ctx: MngrContext, tmp_path: Path, cg: ConcurrencyGroup, dead_sandbox_type: type[FakeSandbox]
) -> None:
    """When no sandbox ever runs a command, the error names that -- not some bring-up step."""
    with _provider_whose_first_sandboxes_die(
        temp_mngr_ctx, tmp_path, cg, dead_on_arrival_count=100, dead_sandbox_type=dead_sandbox_type
    ) as (
        provider,
        modal_interface,
    ):
        with pytest.raises(ModalSandboxDiedMngrError) as exc_info:
            _request_running_sandbox(provider)

        assert "died before it ran a single command" in str(exc_info.value)
        assert len(modal_interface._dead_sandboxes) == _SANDBOX_CREATE_ATTEMPT_COUNT


def test_check_and_install_packages_blames_the_dead_sandbox_rather_than_the_packages(
    testing_provider: ModalProviderInstance,
) -> None:
    """A SIGKILL from a dead sandbox says nothing about apt, so it must not be reported as an install failure."""
    dead_sandbox = _DeadOnArrivalSandbox(sandbox_id=f"sb-dead-{uuid4().hex}")

    with pytest.raises(ModalSandboxDiedMngrError) as exc_info:
        testing_provider._check_and_install_packages(dead_sandbox)

    assert dead_sandbox.get_object_id() in str(exc_info.value)
    assert str(_MODAL_SIGKILL_EXIT_CODE) in str(exc_info.value)
    assert "install required packages" in str(exc_info.value)


def test_bring_up_command_blames_the_dead_sandbox_when_modal_refuses_the_command(
    testing_provider: ModalProviderInstance,
) -> None:
    """A command Modal refuses to run never ran, so the refusal must not be reported as the command failing."""
    gone_sandbox = _RefusedOnArrivalSandbox(sandbox_id=f"sb-gone-{uuid4().hex}")

    with pytest.raises(ModalSandboxDiedMngrError) as exc_info:
        testing_provider._run_bring_up_command(gone_sandbox, "does-not-matter", "do the thing")

    assert gone_sandbox.get_object_id() in str(exc_info.value)
    assert "do the thing" in str(exc_info.value)


def test_bring_up_command_still_blames_the_command_when_the_sandbox_is_alive(
    testing_provider: ModalProviderInstance,
) -> None:
    """A live sandbox failing a command is a command failure, and keeps its own message and output."""
    sandbox = _CommandFailingSandbox(sandbox_id=f"sb-alive-{uuid4().hex}")

    with pytest.raises(MngrError) as exc_info:
        testing_provider._run_bring_up_command(sandbox, "does-not-matter", "do the thing")

    assert not isinstance(exc_info.value, ModalSandboxDiedMngrError)
    assert "Failed to do the thing (exit code 3)" in str(exc_info.value)
    assert _COMMAND_FAILURE_OUTPUT in str(exc_info.value)


# Ensure Function Deployed Tests


def test_ensure_function_deployed_does_not_redeploy_an_app_already_carrying_this_source(
    tmp_path: Path,
    cg: ConcurrencyGroup,
) -> None:
    """An app already carrying this source must not be deployed to again."""
    interface = FakeModalInterface(root_dir=tmp_path / "modal_deployed", concurrency_group=cg)
    app_name = f"test-app-{uuid4().hex}"
    environment_name = f"test-env-{uuid4().hex}"
    interface.register_deployed_function(get_source_marker_function_name("snapshot_and_shutdown"), app_name=app_name)
    interface.register_deployed_function(
        "snapshot_and_shutdown", app_name=app_name, url="https://testing.modal.run/snapshot_and_shutdown"
    )

    url = ensure_function_deployed("snapshot_and_shutdown", app_name, environment_name, interface)

    assert url == "https://testing.modal.run/snapshot_and_shutdown"
    assert interface.get_deployments() == ()


def test_ensure_function_deployed_deploys_into_an_app_that_has_no_deployment(
    tmp_path: Path,
    cg: ConcurrencyGroup,
) -> None:
    interface = FakeModalInterface(root_dir=tmp_path / "modal_empty", concurrency_group=cg)
    app_name = f"test-app-{uuid4().hex}"
    environment_name = f"test-env-{uuid4().hex}"

    url = ensure_function_deployed("snapshot_and_shutdown", app_name, environment_name, interface)

    assert "snapshot_and_shutdown" in url
    deployments = interface.get_deployments()
    assert len(deployments) == 1
    assert deployments[0].extra_env["MNGR_MODAL_SOURCE_MARKER_NAME"] == get_source_marker_function_name(
        "snapshot_and_shutdown"
    )


def test_ensure_function_deployed_redeploys_when_the_app_carries_other_source(
    tmp_path: Path,
    cg: ConcurrencyGroup,
) -> None:
    """A marker for different source means the deployed endpoint is stale, so redeploy."""
    interface = FakeModalInterface(root_dir=tmp_path / "modal_stale", concurrency_group=cg)
    app_name = f"test-app-{uuid4().hex}"
    environment_name = f"test-env-{uuid4().hex}"
    interface.register_deployed_function("deployed_source_0123456789abcdef", app_name=app_name)
    interface.register_deployed_function(
        "snapshot_and_shutdown", app_name=app_name, url="https://testing.modal.run/stale"
    )

    url = ensure_function_deployed("snapshot_and_shutdown", app_name, environment_name, interface)

    assert url != "https://testing.modal.run/stale"
    assert len(interface.get_deployments()) == 1


def test_ensure_function_deployed_deploys_when_the_endpoint_does_not_resolve(
    tmp_path: Path,
    cg: ConcurrencyGroup,
) -> None:
    """The gate fails closed: a marker without a resolvable endpoint still deploys."""
    interface = FakeModalInterface(root_dir=tmp_path / "modal_marker_only", concurrency_group=cg)
    app_name = f"test-app-{uuid4().hex}"
    environment_name = f"test-env-{uuid4().hex}"
    interface.register_deployed_function(get_source_marker_function_name("snapshot_and_shutdown"), app_name=app_name)

    url = ensure_function_deployed("snapshot_and_shutdown", app_name, environment_name, interface)

    assert "snapshot_and_shutdown" in url
    assert len(interface.get_deployments()) == 1


def test_source_marker_function_name_tracks_the_deployed_script(tmp_path: Path) -> None:
    """The marker names the script's bytes, so any edit to the script changes it."""
    name = get_source_marker_function_name("snapshot_and_shutdown")
    digest = hashlib.sha256(get_route_script_path("snapshot_and_shutdown").read_bytes()).hexdigest()

    assert name == f"deployed_source_{digest[:16]}"
    assert name.isidentifier()


class _UnreadableModalInterface(FakeModalInterface):
    """FakeModalInterface whose marker lookups fail outright."""

    def is_function_deployed(
        self,
        name: str,
        *,
        app_name: str,
        environment_name: str | None = None,
    ) -> bool:
        raise ModalProxyInternalError("please contact support@modal.com (Error code: TESTCODE)")


def test_ensure_function_deployed_deploys_when_the_marker_cannot_be_read(
    tmp_path: Path,
    cg: ConcurrencyGroup,
) -> None:
    """An unreadable answer must cost no more than no answer: deploy, do not fail the caller."""
    interface = _UnreadableModalInterface(root_dir=tmp_path / "modal_unreadable", concurrency_group=cg)
    app_name = f"test-app-{uuid4().hex}"
    environment_name = f"test-env-{uuid4().hex}"
    interface.register_deployed_function(get_source_marker_function_name("snapshot_and_shutdown"), app_name=app_name)

    url = ensure_function_deployed("snapshot_and_shutdown", app_name, environment_name, interface)

    assert "snapshot_and_shutdown" in url
    assert len(interface.get_deployments()) == 1


def test_app_registry_separates_same_named_apps_opened_with_different_credentials(
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
    cg: ConcurrencyGroup,
) -> None:
    """The registry keys by (app name, credential identity), so two instances that share an
    ``app_name`` but carry different Modal tokens never reuse one another's app context."""
    modal_interface = make_testing_modal_interface(tmp_path, cg)

    app_a, _ = ModalProviderBackend._get_or_create_app(
        "shared-name", "env1", False, modal_interface, credential_identity="ak-a"
    )
    app_b, _ = ModalProviderBackend._get_or_create_app(
        "shared-name", "env1", False, modal_interface, credential_identity="ak-b"
    )
    app_a_again, _ = ModalProviderBackend._get_or_create_app(
        "shared-name", "env1", False, modal_interface, credential_identity="ak-a"
    )

    assert app_a.get_app_id() != app_b.get_app_id()
    assert app_a_again.get_app_id() == app_a.get_app_id()
    ModalProviderBackend.close_app(app_registry_key("shared-name", "ak-a"))
    ModalProviderBackend.close_app(app_registry_key("shared-name", "ak-b"))
    assert app_registry_key("shared-name", "ak-a") not in ModalProviderBackend._app_registry
    assert app_registry_key("shared-name", "ak-b") not in ModalProviderBackend._app_registry
