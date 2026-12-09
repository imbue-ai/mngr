"""Unit tests for :mod:`imbue.mngr_latchkey.cli`.

Focused on the pure pieces: settings-precedence resolution, JSON output
shape from ``create-agent-env``, and the symlink side effect of
``link-permissions``. The end-to-end ``forward`` subcommand is too
heavy to drive from a unit test (it spawns ``mngr observe`` and the
shared gateway); we cover the underlying dispatch logic in
``discovery_stream_test.py`` instead.
"""

import contextlib
import hashlib
import json
import os
import signal
import socket
import subprocess
import sys
import threading
from collections.abc import Generator
from collections.abc import Iterator
from pathlib import Path
from typing import Final
from uuid import uuid4

import click
import pluggy
import pytest
from click.testing import CliRunner
from click.testing import Result
from loguru import logger
from pydantic import PrivateAttr

from imbue.concurrency_group.concurrency_group import ConcurrencyExceptionGroup
from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.mngr.config.data_types import MngrConfig
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.config.data_types import PluginConfig
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import OUTER_HOST_HOSTNAME_IN_CONTAINER
from imbue.mngr.primitives import PluginName
from imbue.mngr.providers.local.instance import get_or_create_local_host_id
from imbue.mngr.utils.testing import capture_loguru
from imbue.mngr_forward.ssh_tunnel import SSHTunnelManager
from imbue.mngr_latchkey.agent_setup import _extract_agent_id_from_anyof_entry
from imbue.mngr_latchkey.cli import ENV_DEVICE_ID
from imbue.mngr_latchkey.cli import ENV_LATCHKEY_BINARY
from imbue.mngr_latchkey.cli import ENV_LATCHKEY_DIRECTORY
from imbue.mngr_latchkey.cli import _DEFAULT_LATCHKEY_DIRECTORY
from imbue.mngr_latchkey.cli import _ForwardCliOptions
from imbue.mngr_latchkey.cli import _SetMachineGenerationCliOptions
from imbue.mngr_latchkey.cli import _bring_up_gateway
from imbue.mngr_latchkey.cli import _build_discovery_handler
from imbue.mngr_latchkey.cli import _ignore_sighup_until_handlers_installed
from imbue.mngr_latchkey.cli import _move_machine
from imbue.mngr_latchkey.cli import _push_host_permissions
from imbue.mngr_latchkey.cli import _register_agent_with_machine
from imbue.mngr_latchkey.cli import _resolve_device_identity
from imbue.mngr_latchkey.cli import _resolve_latchkey_settings
from imbue.mngr_latchkey.cli import _run_forward_with_error_reporting
from imbue.mngr_latchkey.cli import _run_sighup_bounce_watcher
from imbue.mngr_latchkey.cli import latchkey
from imbue.mngr_latchkey.config import LatchkeyPluginConfig
from imbue.mngr_latchkey.core import LATCHKEY_BINARY
from imbue.mngr_latchkey.core import LATCHKEY_MIN_VERSION
from imbue.mngr_latchkey.core import Latchkey
from imbue.mngr_latchkey.devices import DesktopDeviceIdentity
from imbue.mngr_latchkey.discovery_stream import DiscoveryStreamConsumer
from imbue.mngr_latchkey.doorway_source import DoorwayChannel
from imbue.mngr_latchkey.doorway_source import DoorwayRepository
from imbue.mngr_latchkey.doorway_source import DoorwaySource
from imbue.mngr_latchkey.remote._machine import DOORWAY_MACHINE_GENERATION
from imbue.mngr_latchkey.remote._machine import MACHINE_GENERATION
from imbue.mngr_latchkey.remote._machine_policy import project_policy_for_machine
from imbue.mngr_latchkey.remote._mirror import generate_machine_encryption_key
from imbue.mngr_latchkey.remote._mirror import machine_key_path
from imbue.mngr_latchkey.remote._mirror import record_machine_as_newer
from imbue.mngr_latchkey.remote._mirror import store_machine_encryption_key
from imbue.mngr_latchkey.remote.credentials import MachineCredentials
from imbue.mngr_latchkey.remote.credentials import operations_named_by_machine
from imbue.mngr_latchkey.remote.credentials import record_operations_named_by_machine
from imbue.mngr_latchkey.remote.doorway_package import load_doorway_machine_package
from imbue.mngr_latchkey.remote.mock_outer_host_test import DEFAULT_DEBIAN_ARCHITECTURE
from imbue.mngr_latchkey.remote.mock_outer_host_test import DOORWAY_TEST_PACKAGE_VERSION
from imbue.mngr_latchkey.remote.mock_outer_host_test import SLACK_GRANTED
from imbue.mngr_latchkey.remote.mock_outer_host_test import as_vps
from imbue.mngr_latchkey.remote.mock_outer_host_test import desktop_latchkey
from imbue.mngr_latchkey.remote.mock_outer_host_test import documents_sent
from imbue.mngr_latchkey.remote.mock_outer_host_test import doorway_test_package_filename
from imbue.mngr_latchkey.remote.mock_outer_host_test import fake_vps
from imbue.mngr_latchkey.remote.mock_outer_host_test import grant_host_permissions
from imbue.mngr_latchkey.remote.mock_outer_host_test import scripted_outer
from imbue.mngr_latchkey.remote.mock_outer_host_test import write_doorway_package_directory
from imbue.mngr_latchkey.service_plugins import plugins_dir
from imbue.mngr_latchkey.store import LatchkeyForwardOwner
from imbue.mngr_latchkey.store import acquire_forward_lock
from imbue.mngr_latchkey.store import default_permissions_path
from imbue.mngr_latchkey.store import forward_lock_path
from imbue.mngr_latchkey.store import forward_owner_path
from imbue.mngr_latchkey.store import load_forward_owner
from imbue.mngr_latchkey.store import machine_policy_record_path
from imbue.mngr_latchkey.store import permissions_path_for_host
from imbue.mngr_latchkey.store import plugin_data_dir
from imbue.mngr_latchkey.store import update_forward_owner_gateway_port
from imbue.mngr_latchkey.testing import MIGRATING_DEVICE_ID
from imbue.mngr_latchkey.testing import MIGRATION_CONTEXT
from imbue.mngr_latchkey.testing import host_with_a_policy_here
from imbue.mngr_latchkey.testing import permissions_left_as_they_are_log_line
from imbue.mngr_latchkey.testing import stamp_permissions_newer_than_this_build

# A version string the upstream ``Latchkey.initialize`` is happy with.
# Pinned to ``LATCHKEY_MIN_VERSION`` so the fake binary we drop on $PATH
# always satisfies the floor, even when the floor is bumped.
_FAKE_LATCHKEY_VERSION: Final[str] = LATCHKEY_MIN_VERSION

# Globally-unique deterministic host IDs (matches the convention in
# ``mngr_forward/testing.py`` so test output is stable). The 32-char
# hex constraint is enforced by ``HostId``.
_HOST_ID_ONE: Final[HostId] = HostId("host-" + "0" * 31 + "1")


# Fixtures


@pytest.fixture
def latchkey_root(tmp_path: Path) -> Path:
    """Per-test root for the plugin's data subtree."""
    root = tmp_path / "latchkey-data"
    root.mkdir()
    return root


@pytest.fixture
def fake_latchkey_binary(tmp_path: Path) -> Path:
    """Drop a ``latchkey`` shell script that satisfies the CLI's read-side calls.

    Implements ``--version``, ``ensure-browser``, and ``gateway
    create-jwt``: enough for ``initialize`` plus ``prepare_agent_latchkey``
    to succeed without touching a real ``latchkey`` binary. Mirrors the
    helper in ``core_test.py`` so these tests can run on machines where the
    real upstream CLI is unavailable.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    script_path = bin_dir / "latchkey"
    script_path.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        'if sys.argv[1] == "--version":\n'
        f"    print({_FAKE_LATCHKEY_VERSION!r})\n"
        "    sys.exit(0)\n"
        'if sys.argv[1] == "ensure-browser":\n'
        "    sys.exit(0)\n"
        'if sys.argv[1:3] == ["gateway", "create-jwt"]:\n'
        "    args = [a for a in sys.argv[3:] if not a.startswith('--')]\n"
        "    print(f'fake-jwt-for:{args[0]}' if args else 'fake-jwt')\n"
        "    sys.exit(0)\n"
        "sys.exit(99)\n"
    )
    script_path.chmod(0o755)
    return script_path


@pytest.fixture
def clean_latchkey_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Strip ``MNGR_LATCHKEY_*`` env vars so tests opt into them explicitly."""
    monkeypatch.delenv(ENV_LATCHKEY_DIRECTORY, raising=False)
    monkeypatch.delenv(ENV_LATCHKEY_BINARY, raising=False)
    yield


def _make_ctx(plugins: dict[PluginName, LatchkeyPluginConfig] | None = None) -> MngrContext:
    """Build a minimal :class:`MngrContext` for the precedence-resolver tests.

    ``_resolve_latchkey_settings`` only reads ``ctx.config.plugins``, so
    the ``pm`` / ``profile_dir`` fields can be any well-typed placeholders.
    """
    # MngrConfig.plugins is typed as ``dict[PluginName, PluginConfig]``;
    # widening the local dict here keeps the type checker happy without
    # forcing every caller to widen their fixtures.
    plugins_widened: dict[PluginName, PluginConfig] = dict(plugins) if plugins else {}
    config = MngrConfig(plugins=plugins_widened)
    placeholder_profile_dir = Path(f"/tmp/mngr-latchkey-cli-test-{uuid4().hex}")
    return MngrContext(
        config=config,
        pm=pluggy.PluginManager("mngr"),
        profile_dir=placeholder_profile_dir,
    )


# _resolve_latchkey_settings


def test_resolve_falls_back_to_built_in_defaults(clean_latchkey_env: None) -> None:
    del clean_latchkey_env
    ctx = _make_ctx()
    directory, binary = _resolve_latchkey_settings(ctx, cli_directory=None, cli_binary=None)
    assert directory == _DEFAULT_LATCHKEY_DIRECTORY.expanduser()
    assert binary == LATCHKEY_BINARY


def test_resolve_reads_settings_toml(clean_latchkey_env: None) -> None:
    del clean_latchkey_env
    ctx = _make_ctx(
        plugins={
            PluginName("latchkey"): LatchkeyPluginConfig(
                directory=Path("/from/settings"),
                latchkey_binary="/from/settings/bin",
            )
        }
    )
    directory, binary = _resolve_latchkey_settings(ctx, cli_directory=None, cli_binary=None)
    assert directory == Path("/from/settings")
    assert binary == "/from/settings/bin"


def test_resolve_env_overrides_settings(clean_latchkey_env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    del clean_latchkey_env
    monkeypatch.setenv(ENV_LATCHKEY_DIRECTORY, "/from/env")
    monkeypatch.setenv(ENV_LATCHKEY_BINARY, "/from/env/bin")
    ctx = _make_ctx(
        plugins={
            PluginName("latchkey"): LatchkeyPluginConfig(
                directory=Path("/from/settings"),
                latchkey_binary="/from/settings/bin",
            )
        }
    )
    directory, binary = _resolve_latchkey_settings(ctx, cli_directory=None, cli_binary=None)
    assert directory == Path("/from/env")
    assert binary == "/from/env/bin"


def test_resolve_cli_overrides_env_and_settings(clean_latchkey_env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    del clean_latchkey_env
    monkeypatch.setenv(ENV_LATCHKEY_DIRECTORY, "/from/env")
    monkeypatch.setenv(ENV_LATCHKEY_BINARY, "/from/env/bin")
    ctx = _make_ctx(
        plugins={
            PluginName("latchkey"): LatchkeyPluginConfig(
                directory=Path("/from/settings"),
                latchkey_binary="/from/settings/bin",
            )
        }
    )
    directory, binary = _resolve_latchkey_settings(
        ctx,
        cli_directory="/from/cli",
        cli_binary="/from/cli/bin",
    )
    assert directory == Path("/from/cli")
    assert binary == "/from/cli/bin"


def test_resolve_expands_user_in_settings(clean_latchkey_env: None) -> None:
    """Tilde paths from settings.toml are expanded before they're returned."""
    del clean_latchkey_env
    ctx = _make_ctx(plugins={PluginName("latchkey"): LatchkeyPluginConfig(directory=Path("~/lk-test"))})
    directory, _binary = _resolve_latchkey_settings(ctx, cli_directory=None, cli_binary=None)
    assert "~" not in str(directory)
    assert directory == Path("~/lk-test").expanduser()


# create-agent-env


def test_create_agent_env_emits_expected_json_shape(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    latchkey_root: Path,
    fake_latchkey_binary: Path,
    clean_latchkey_env: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """End-to-end happy path: ``create-agent-env`` prints the contracted JSON shape on stdout."""
    del clean_latchkey_env
    monkeypatch.setenv(ENV_LATCHKEY_DIRECTORY, str(latchkey_root))
    monkeypatch.setenv(ENV_LATCHKEY_BINARY, str(fake_latchkey_binary))
    monkeypatch.setenv("HOME", str(tmp_path))

    result = cli_runner.invoke(
        latchkey,
        ["create-agent-env"],
        obj=plugin_manager,
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert set(payload.keys()) == {"env", "opaque_permissions_path"}
    env = payload["env"]
    assert env["LATCHKEY_GATEWAY"] == "http://127.0.0.1:1989"
    assert "LATCHKEY_GATEWAY_SECONDARY" not in env
    assert env["LATCHKEY_DISABLE_COUNTING"] == "1"
    assert env["LATCHKEY_GATEWAY_PASSWORD"]
    assert env["LATCHKEY_GATEWAY_PERMISSIONS_OVERRIDE"].startswith("fake-jwt-for:")
    opaque = Path(payload["opaque_permissions_path"])
    assert opaque.is_file()
    assert opaque.parent == plugin_data_dir(latchkey_root) / "permissions"


def test_create_agent_env_vps_location_omits_permissions_override(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    latchkey_root: Path,
    fake_latchkey_binary: Path,
    clean_latchkey_env: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    del clean_latchkey_env
    monkeypatch.setenv(ENV_LATCHKEY_DIRECTORY, str(latchkey_root))
    monkeypatch.setenv(ENV_LATCHKEY_BINARY, str(fake_latchkey_binary))
    monkeypatch.setenv("HOME", str(tmp_path))

    result = cli_runner.invoke(
        latchkey,
        ["create-agent-env", "--gateway-location", "VPS"],
        obj=plugin_manager,
        catch_exceptions=False,
    )

    assert result.exit_code == 0, result.output
    env = json.loads(result.output)["env"]
    # A VPS workspace reaches its gateway on its outer host, not on its own loopback.
    assert env["LATCHKEY_GATEWAY"] == "http://host.docker.internal:1989"
    assert env["LATCHKEY_GATEWAY_PASSWORD"]
    assert "LATCHKEY_GATEWAY_PERMISSIONS_OVERRIDE" not in env


def test_create_agent_env_exits_nonzero_when_binary_missing(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    latchkey_root: Path,
    clean_latchkey_env: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A missing latchkey binary surfaces as a non-zero exit; no JSON on stdout."""
    del clean_latchkey_env
    nonexistent = tmp_path / f"missing-{uuid4().hex}"
    monkeypatch.setenv(ENV_LATCHKEY_DIRECTORY, str(latchkey_root))
    monkeypatch.setenv(ENV_LATCHKEY_BINARY, str(nonexistent))
    monkeypatch.setenv("HOME", str(tmp_path))

    result = cli_runner.invoke(
        latchkey,
        ["create-agent-env"],
        obj=plugin_manager,
        catch_exceptions=False,
    )
    assert result.exit_code != 0
    assert "latchkey initialization failed" in result.output
    # Nothing should land on stdout under failure -- the JSON contract
    # is only honoured on the happy path.
    assert "LATCHKEY_GATEWAY" not in result.output


# admin-jwt


def test_admin_jwt_prints_jwt_and_creates_admin_file(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    latchkey_root: Path,
    fake_latchkey_binary: Path,
    clean_latchkey_env: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """``admin-jwt`` materializes the wildcard admin permissions file and prints the JWT."""
    del clean_latchkey_env
    monkeypatch.setenv(ENV_LATCHKEY_DIRECTORY, str(latchkey_root))
    monkeypatch.setenv(ENV_LATCHKEY_BINARY, str(fake_latchkey_binary))
    monkeypatch.setenv("HOME", str(tmp_path))

    result = cli_runner.invoke(
        latchkey,
        ["admin-jwt"],
        obj=plugin_manager,
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output
    output = result.output.strip()
    assert output.startswith("fake-jwt-for:")
    # The path embedded in the (fake) JWT must be the admin permissions
    # path under ``plugin_data_dir``.
    pdd = plugin_data_dir(latchkey_root)
    admin_path = pdd / "latchkey_admin_permissions.json"
    assert admin_path.is_file()
    assert output == f"fake-jwt-for:{admin_path}"
    on_disk = json.loads(admin_path.read_text())
    assert on_disk == {"rules": [{"any": ["any"]}]}


# gateway-info


@contextlib.contextmanager
def _fake_running_supervisor() -> Generator[int, None, None]:
    """Yield the PID of a sleeping subprocess that passes the pre-lock forward check.

    That check reads two things, and the subprocess is built for both: its argv
    ends in ``mngr latchkey forward`` so it looks like one, and it starts here,
    moments before the record naming it is written, so it is old enough to be
    the process that wrote it. Terminated on context exit.
    """
    proc = subprocess.Popen(
        [sys.executable, "-c", "import signal; signal.pause()", "mngr", "latchkey", "forward"],
        start_new_session=True,
    )
    try:
        yield proc.pid
    finally:
        proc.kill()
        proc.wait(timeout=5.0)


def test_gateway_info_prints_url_and_password_when_supervisor_record_is_ready(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    latchkey_root: Path,
    fake_latchkey_binary: Path,
    clean_latchkey_env: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """With a live supervisor + complete record, the subcommand emits ``{url, password}``."""
    del clean_latchkey_env
    monkeypatch.setenv(ENV_LATCHKEY_DIRECTORY, str(latchkey_root))
    monkeypatch.setenv(ENV_LATCHKEY_BINARY, str(fake_latchkey_binary))
    monkeypatch.setenv("HOME", str(tmp_path))

    data_dir = plugin_data_dir(latchkey_root)
    lock = acquire_forward_lock(data_dir)
    assert lock is not None
    try:
        update_forward_owner_gateway_port(data_dir, 32867)
        result = cli_runner.invoke(
            latchkey,
            ["gateway-info"],
            obj=plugin_manager,
            catch_exceptions=False,
        )
    finally:
        lock.release()
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    expected_password = hashlib.sha256(b"fake-jwt-for:/__minds_gateway_password__/sentinel").hexdigest()
    assert payload == {
        "url": "http://127.0.0.1:32867",
        "password": expected_password,
    }


def test_gateway_info_exits_nonzero_when_no_supervisor_record(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    latchkey_root: Path,
    fake_latchkey_binary: Path,
    clean_latchkey_env: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """No on-disk supervisor record => loud non-zero exit, no JSON."""
    del clean_latchkey_env
    monkeypatch.setenv(ENV_LATCHKEY_DIRECTORY, str(latchkey_root))
    monkeypatch.setenv(ENV_LATCHKEY_BINARY, str(fake_latchkey_binary))
    monkeypatch.setenv("HOME", str(tmp_path))

    result = cli_runner.invoke(
        latchkey,
        ["gateway-info"],
        obj=plugin_manager,
        catch_exceptions=False,
    )
    assert result.exit_code != 0
    assert "no ``mngr latchkey forward`` supervisor is running" in result.output.lower()


def test_gateway_info_exits_nonzero_when_supervisor_record_is_stale(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    latchkey_root: Path,
    fake_latchkey_binary: Path,
    clean_latchkey_env: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Record exists but its PID does not own the directory => non-zero exit, same message as 'no record'.

    PID 1 is alive on every POSIX system and holds no forward lock, so it stands
    in for a record naming a process that outlived the forward that wrote it.
    That is the PID-reuse case the subcommand must handle rather than propagate
    as 'still warming up'.
    """
    del clean_latchkey_env
    monkeypatch.setenv(ENV_LATCHKEY_DIRECTORY, str(latchkey_root))
    monkeypatch.setenv(ENV_LATCHKEY_BINARY, str(fake_latchkey_binary))
    monkeypatch.setenv("HOME", str(tmp_path))
    data_dir = plugin_data_dir(latchkey_root)
    data_dir.mkdir(parents=True, exist_ok=True)
    forward_owner_path(data_dir).write_text(LatchkeyForwardOwner(pid=1, gateway_port=32867).model_dump_json())

    result = cli_runner.invoke(
        latchkey,
        ["gateway-info"],
        obj=plugin_manager,
        catch_exceptions=False,
    )
    assert result.exit_code != 0
    assert "no ``mngr latchkey forward`` supervisor is running" in result.output.lower()


def test_gateway_info_exits_nonzero_while_supervisor_still_warming_up(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    latchkey_root: Path,
    fake_latchkey_binary: Path,
    clean_latchkey_env: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Live supervisor but no port stamped yet => 'still warming up' message."""
    del clean_latchkey_env
    monkeypatch.setenv(ENV_LATCHKEY_DIRECTORY, str(latchkey_root))
    monkeypatch.setenv(ENV_LATCHKEY_BINARY, str(fake_latchkey_binary))
    monkeypatch.setenv("HOME", str(tmp_path))

    # Taking the lock records an owner with no port yet, which is exactly the
    # state a forward is in between claiming its directory and binding.
    lock = acquire_forward_lock(plugin_data_dir(latchkey_root))
    assert lock is not None
    try:
        result = cli_runner.invoke(
            latchkey,
            ["gateway-info"],
            obj=plugin_manager,
            catch_exceptions=False,
        )
    finally:
        lock.release()
    assert result.exit_code != 0
    assert "has not finished binding" in result.output


# link-permissions


def test_link_permissions_replaces_opaque_with_symlink_to_canonical(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    latchkey_root: Path,
    fake_latchkey_binary: Path,
    clean_latchkey_env: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """End-to-end: after ``link-permissions`` the opaque path is a symlink to the canonical host path."""
    del clean_latchkey_env
    monkeypatch.setenv(ENV_LATCHKEY_DIRECTORY, str(latchkey_root))
    monkeypatch.setenv(ENV_LATCHKEY_BINARY, str(fake_latchkey_binary))
    monkeypatch.setenv("HOME", str(tmp_path))

    # Step 1: create-agent-env to materialize the opaque handle.
    create_result = cli_runner.invoke(
        latchkey,
        ["create-agent-env"],
        obj=plugin_manager,
        catch_exceptions=False,
    )
    assert create_result.exit_code == 0, create_result.output
    opaque_path = Path(json.loads(create_result.output)["opaque_permissions_path"])

    # Step 2: link-permissions swings the symlink.
    link_result = cli_runner.invoke(
        latchkey,
        [
            "link-permissions",
            "--host-id",
            str(_HOST_ID_ONE),
            "--opaque-path",
            str(opaque_path),
        ],
        obj=plugin_manager,
        catch_exceptions=False,
    )
    assert link_result.exit_code == 0, link_result.output
    assert opaque_path.is_symlink()
    canonical = permissions_path_for_host(plugin_data_dir(latchkey_root), _HOST_ID_ONE)
    assert opaque_path.resolve() == canonical.resolve()
    assert canonical.is_file()


def test_link_permissions_rejects_invalid_host_id(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    latchkey_root: Path,
    fake_latchkey_binary: Path,
    clean_latchkey_env: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """An ``--host-id`` that doesn't conform to :class:`HostId` exits non-zero with a usage error."""
    del clean_latchkey_env
    monkeypatch.setenv(ENV_LATCHKEY_DIRECTORY, str(latchkey_root))
    monkeypatch.setenv(ENV_LATCHKEY_BINARY, str(fake_latchkey_binary))
    monkeypatch.setenv("HOME", str(tmp_path))

    bogus_path = tmp_path / "bogus.json"
    bogus_path.write_text("{}")

    result = cli_runner.invoke(
        latchkey,
        [
            "link-permissions",
            "--host-id",
            "not-a-host-id",
            "--opaque-path",
            str(bogus_path),
        ],
        obj=plugin_manager,
        catch_exceptions=False,
    )
    assert result.exit_code != 0


def test_link_permissions_rejects_missing_opaque_path(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    latchkey_root: Path,
    fake_latchkey_binary: Path,
    clean_latchkey_env: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    del clean_latchkey_env
    monkeypatch.setenv(ENV_LATCHKEY_DIRECTORY, str(latchkey_root))
    monkeypatch.setenv(ENV_LATCHKEY_BINARY, str(fake_latchkey_binary))
    monkeypatch.setenv("HOME", str(tmp_path))

    nonexistent = tmp_path / f"missing-{uuid4().hex}.json"
    result = cli_runner.invoke(
        latchkey,
        [
            "link-permissions",
            "--host-id",
            str(_HOST_ID_ONE),
            "--opaque-path",
            str(nonexistent),
        ],
        obj=plugin_manager,
        catch_exceptions=False,
    )
    assert result.exit_code != 0
    assert "does not exist" in result.output


# set-machine-generation


def _use_latchkey_directory(
    monkeypatch: pytest.MonkeyPatch, latchkey_root: Path, fake_latchkey_binary: Path, home: Path
) -> None:
    """Point a command at a latchkey directory, a latchkey binary and a home of the test's own."""
    monkeypatch.setenv(ENV_LATCHKEY_DIRECTORY, str(latchkey_root))
    monkeypatch.setenv(ENV_LATCHKEY_BINARY, str(fake_latchkey_binary))
    monkeypatch.setenv("HOME", str(home))


def _invoke_set_machine_generation(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    generation: str,
    *extra_args: str,
    host_id: str = str(_HOST_ID_ONE),
    agent_id: str | None = None,
    catch_exceptions: bool = True,
) -> Result:
    return cli_runner.invoke(
        latchkey,
        [
            "set-machine-generation",
            "--host-id",
            host_id,
            "--agent-id",
            agent_id if agent_id is not None else str(AgentId.generate()),
            "--generation",
            generation,
            *extra_args,
        ],
        obj=plugin_manager,
        catch_exceptions=catch_exceptions,
    )


def test_set_machine_generation_fails_cleanly_when_the_hosts_machine_cannot_be_found(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    latchkey_root: Path,
    fake_latchkey_binary: Path,
    clean_latchkey_env: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """No discovery event stream exists here, so the agent resolves to no provider and nothing is sent anywhere."""
    del clean_latchkey_env
    _use_latchkey_directory(monkeypatch, latchkey_root, fake_latchkey_binary, tmp_path)

    result = _invoke_set_machine_generation(cli_runner, plugin_manager, "1", catch_exceptions=False)

    assert result.exit_code != 0
    assert f"Failed to move the machine of host {_HOST_ID_ONE} to generation 1" in result.output
    assert "could not find which provider runs agent" in result.output


def test_set_machine_generation_fails_cleanly_when_the_doorways_package_cannot_be_read(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    latchkey_root: Path,
    fake_latchkey_binary: Path,
    clean_latchkey_env: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    del clean_latchkey_env
    _use_latchkey_directory(monkeypatch, latchkey_root, fake_latchkey_binary, tmp_path)
    (tmp_path / "no-package-here").mkdir()

    result = _invoke_set_machine_generation(
        cli_runner,
        plugin_manager,
        "2",
        "--doorway-package-directory",
        str(tmp_path / "no-package-here"),
        catch_exceptions=False,
    )

    assert result.exit_code != 0
    assert "Cannot read the doorway package's manifest" in result.output


@pytest.mark.parametrize(
    ("host_id", "agent_id", "option"),
    # ``None`` is a well-formed agent id, made when the test runs: one made here would be part of the case's id.
    [("not-a-host", None, "--host-id"), (str(_HOST_ID_ONE), "not-an-agent", "--agent-id")],
)
def test_set_machine_generation_names_the_option_whose_id_is_malformed(
    cli_runner: CliRunner, plugin_manager: pluggy.PluginManager, host_id: str, agent_id: str | None, option: str
) -> None:
    result = _invoke_set_machine_generation(cli_runner, plugin_manager, "1", host_id=host_id, agent_id=agent_id)

    assert result.exit_code == 2
    assert f"{option} is not a valid" in result.output


@pytest.mark.parametrize(
    ("option", "value"),
    [
        ("--doorway-repository", "staging"),
        ("--doorway-repository", "RELEASE"),
        ("--doorway-channel", "nightly"),
        ("--doorway-channel", ""),
    ],
)
@pytest.mark.parametrize("command", ["set-machine-generation", "forward"])
def test_the_doorways_repository_and_channel_are_each_one_of_the_words_the_installer_knows(
    cli_runner: CliRunner, plugin_manager: pluggy.PluginManager, command: str, option: str, value: str
) -> None:
    """Refused as the command line is read, before a directory is claimed or a machine is reached."""
    result = cli_runner.invoke(latchkey, [command, option, value], obj=plugin_manager)

    assert result.exit_code == 2
    assert f"Invalid value for '{option}'" in result.output


def test_forward_hands_what_its_options_say_of_the_doorway_to_the_handler_of_discovered_agents(
    tmp_path: Path, fake_latchkey_binary: Path, temp_mngr_ctx: MngrContext
) -> None:
    """The repository and the channel a machine is set up to follow are the ones the command line named."""
    manager = Latchkey(latchkey_directory=tmp_path / "latchkey", latchkey_binary=str(fake_latchkey_binary))
    package_directory = tmp_path / "dist-package"
    opts = _ForwardCliOptions(
        output_format="human",
        quiet=False,
        verbose=0,
        log_file=None,
        log_commands=None,
        plugin=(),
        disable_plugin=(),
        signed_listener_port=41878,
        doorway_package_directory=str(package_directory),
        doorway_repository="dev",
        doorway_channel="beta",
    )

    handler = _build_discovery_handler(
        temp_mngr_ctx,
        opts,
        manager,
        DesktopDeviceIdentity(device_id=MIGRATING_DEVICE_ID, hostname="laptop.local"),
        SSHTunnelManager(),
    )

    assert handler.doorway_source == DoorwaySource(repository=DoorwayRepository.DEV, channel=DoorwayChannel.BETA)
    assert handler.doorway_package_directory == package_directory
    assert handler.signed_listener_port == 41878


def _options_to_move_a_machine(
    host_id: HostId, generation: int, doorway_repository: str, doorway_channel: str
) -> _SetMachineGenerationCliOptions:
    """What ``set-machine-generation`` was given, for a machine that is to follow the source named."""
    return _SetMachineGenerationCliOptions(
        output_format="human",
        quiet=False,
        verbose=0,
        log_file=None,
        log_commands=None,
        plugin=(),
        disable_plugin=(),
        host_id=str(host_id),
        agent_id=str(AgentId.generate()),
        generation=generation,
        doorway_repository=doorway_repository,
        doorway_channel=doorway_channel,
    )


def test_set_machine_generation_installs_the_doorway_from_what_its_options_say(tmp_path: Path) -> None:
    """The repository and the channel a moved machine is set up to follow are the ones the command line named."""
    host_id = HostId.generate()
    outer, machine = scripted_outer(
        machine_generation=1, container_extra_hosts=(f"{OUTER_HOST_HOSTNAME_IN_CONTAINER}:host-gateway",)
    )

    _move_machine(
        outer,
        _options_to_move_a_machine(
            host_id, DOORWAY_MACHINE_GENERATION, doorway_repository="dev", doorway_channel="beta"
        ),
        host_id,
        desktop_latchkey(tmp_path, host_id=host_id),
        "desktop-gateway-password",
        DesktopDeviceIdentity(device_id=MIGRATING_DEVICE_ID, hostname="laptop.local"),
        # What a packaged app ships: the installer and no package, so the doorway comes from the repository.
        load_doorway_machine_package(
            write_doorway_package_directory(tmp_path / "doorway-package", package_architectures=())
        ),
    )

    assert machine.machine_generation == DOORWAY_MACHINE_GENERATION
    installs = [command for command in machine.recorded_commands() if command.startswith("_dw_repository=")]
    assert len(installs) == 1
    assert installs[0].startswith("_dw_repository=dev\n_dw_channel=beta\n_dw_local_package=''\n")


@pytest.mark.parametrize(
    ("doorway_repository", "is_package_given"),
    [pytest.param("release", False, id="release"), pytest.param("dev", True, id="dev")],
)
def test_set_machine_generation_gives_a_held_package_only_to_a_machine_that_follows_the_dev_repository(
    tmp_path: Path, doorway_repository: str, is_package_given: bool
) -> None:
    """A package the directory holds is a development build, which a machine of a release tier is not to run."""
    host_id = HostId.generate()
    outer, machine = scripted_outer(
        machine_generation=1, container_extra_hosts=(f"{OUTER_HOST_HOSTNAME_IN_CONTAINER}:host-gateway",)
    )
    held_package = load_doorway_machine_package(write_doorway_package_directory(tmp_path / "doorway-package"))

    with capture_loguru() as log:
        _move_machine(
            outer,
            _options_to_move_a_machine(
                host_id, DOORWAY_MACHINE_GENERATION, doorway_repository=doorway_repository, doorway_channel="stable"
            ),
            host_id,
            desktop_latchkey(tmp_path, host_id=host_id),
            "desktop-gateway-password",
            DesktopDeviceIdentity(device_id=MIGRATING_DEVICE_ID, hostname="laptop.local"),
            held_package,
        )

    assert machine.machine_generation == DOORWAY_MACHINE_GENERATION
    uploaded_path = f"/tmp/{doorway_test_package_filename(DEFAULT_DEBIAN_ARCHITECTURE)}"
    assert [entry.path for entry in machine.written if entry.path.endswith(".deb")] == (
        [uploaded_path] if is_package_given else []
    )
    installs = [command for command in machine.recorded_commands() if command.startswith("_dw_repository=")]
    assert len(installs) == 1
    named_package = f"'{uploaded_path}'" if is_package_given else "''"
    assert installs[0].startswith(
        f"_dw_repository={doorway_repository}\n_dw_channel=stable\n_dw_local_package={named_package}\n"
    )
    left_off_warning = (
        f"Left the doorway packages the directory holds ({DEFAULT_DEBIAN_ARCHITECTURE} {DOORWAY_TEST_PACKAGE_VERSION}) "
        "off the machine"
    )
    assert (left_off_warning in log.getvalue()) is not is_package_given


def test_set_machine_generation_says_nothing_of_a_held_package_on_a_move_back_to_the_gateways_package(
    tmp_path: Path,
) -> None:
    """A move back installs no doorway, so there is no machine the directory's packages were left off."""
    host_id = HostId.generate()
    outer, machine = scripted_outer(
        machine_generation=DOORWAY_MACHINE_GENERATION,
        container_extra_hosts=(f"{OUTER_HOST_HOSTNAME_IN_CONTAINER}:host-gateway",),
    )
    held_package = load_doorway_machine_package(write_doorway_package_directory(tmp_path / "doorway-package"))

    with capture_loguru() as log:
        _move_machine(
            outer,
            _options_to_move_a_machine(
                host_id, MACHINE_GENERATION, doorway_repository="release", doorway_channel="stable"
            ),
            host_id,
            desktop_latchkey(tmp_path, host_id=host_id),
            "desktop-gateway-password",
            DesktopDeviceIdentity(device_id=MIGRATING_DEVICE_ID, hostname="laptop.local"),
            held_package,
        )

    assert machine.machine_generation == MACHINE_GENERATION
    assert not any(command.startswith("_dw_repository=") for command in machine.recorded_commands())
    assert "Left the doorway packages" not in log.getvalue()


@pytest.mark.parametrize("generation", ["0", "3", "doorway"])
def test_set_machine_generation_takes_only_a_generation_this_build_drives(
    cli_runner: CliRunner, plugin_manager: pluggy.PluginManager, generation: str
) -> None:
    result = _invoke_set_machine_generation(cli_runner, plugin_manager, generation)

    assert result.exit_code == 2
    assert "--generation" in result.output


# forward


def test_forward_refuses_to_start_when_the_directory_is_already_owned(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    latchkey_root: Path,
    fake_latchkey_binary: Path,
    clean_latchkey_env: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A held ownership lock => clean ClickException naming the owner, and no record written.

    ``is_singleton=False`` gives the command's acquire its own connection to the
    lock database rather than the one held here, so holding it contends exactly
    as another ``mngr latchkey forward`` would.
    """
    del clean_latchkey_env
    monkeypatch.setenv(ENV_LATCHKEY_DIRECTORY, str(latchkey_root))
    monkeypatch.setenv(ENV_LATCHKEY_BINARY, str(fake_latchkey_binary))
    monkeypatch.setenv("HOME", str(tmp_path))

    data_dir = plugin_data_dir(latchkey_root)
    lock = acquire_forward_lock(data_dir)
    assert lock is not None
    try:
        result = cli_runner.invoke(
            latchkey,
            ["forward"],
            obj=plugin_manager,
            catch_exceptions=False,
        )
    finally:
        lock.release()
    assert result.exit_code != 0
    assert "already owns" in result.output.lower()
    assert str(os.getpid()) in result.output


def test_forward_reports_an_unclaimable_directory_as_a_clean_failure(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    latchkey_root: Path,
    fake_latchkey_binary: Path,
    clean_latchkey_env: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A lock that cannot be taken at all exits cleanly, not as an unhandled fault.

    ``catch_exceptions=False`` re-raises anything that is not a click
    control-flow exception, so a store error that reached the command boundary
    unconverted fails this test outright. That matters beyond tidiness: the
    forward's Sentry boundary exempts only ``ClickException``, so an unconverted
    error is also reported as a daemon crash. A directory standing where the
    lock file belongs is refused by the kernel whatever the caller's privileges
    are.
    """
    del clean_latchkey_env
    monkeypatch.setenv(ENV_LATCHKEY_DIRECTORY, str(latchkey_root))
    monkeypatch.setenv(ENV_LATCHKEY_BINARY, str(fake_latchkey_binary))
    monkeypatch.setenv("HOME", str(tmp_path))

    data_dir = plugin_data_dir(latchkey_root)
    forward_lock_path(data_dir).mkdir(parents=True)
    result = cli_runner.invoke(
        latchkey,
        ["forward"],
        obj=plugin_manager,
        catch_exceptions=False,
    )
    assert result.exit_code != 0
    assert "failed to claim this latchkey directory" in result.output.lower()


def test_forward_given_a_gateway_port_prepares_nothing_starts_no_gateway_and_records_the_port(
    tmp_path: Path, fake_latchkey_binary: Path, temp_mngr_ctx: MngrContext
) -> None:
    """A gateway the forward's caller runs is the caller's to prepare for: the forward only publishes its port."""
    manager = Latchkey(
        latchkey_directory=tmp_path / "latchkey",
        latchkey_binary=str(fake_latchkey_binary),
        external_gateway_port=41877,
    )
    manager.initialize()
    # A host the migration would look at, and say so: its policy is stamped newer than this build reads.
    host_id = host_with_a_policy_here(manager, '{"rules": []}')
    stamp_permissions_newer_than_this_build(manager, host_id)
    forward_lock = acquire_forward_lock(manager.plugin_data_dir)
    assert forward_lock is not None
    try:
        with capture_loguru() as log:
            _bring_up_gateway(
                temp_mngr_ctx, manager, DesktopDeviceIdentity(device_id=MIGRATING_DEVICE_ID, hostname="laptop.local")
            )
        owner = load_forward_owner(manager.plugin_data_dir)
    finally:
        forward_lock.release()

    assert owner is not None
    assert owner.gateway_port == 41877
    assert permissions_left_as_they_are_log_line(host_id) not in log.getvalue()
    assert not plugins_dir(manager.latchkey_directory).exists()
    assert not default_permissions_path(manager.plugin_data_dir).exists()


@pytest.mark.parametrize("port", ["0", "65536", "http"])
def test_forward_refuses_a_gateway_port_that_is_not_a_port(
    cli_runner: CliRunner, plugin_manager: pluggy.PluginManager, port: str
) -> None:
    result = cli_runner.invoke(latchkey, ["forward", "--gateway-port", port], obj=plugin_manager)

    assert result.exit_code == 2
    assert "--gateway-port" in result.output


@pytest.mark.parametrize("port", ["0", "65536", "http"])
def test_forward_refuses_a_signed_listener_port_that_is_not_a_port(
    cli_runner: CliRunner, plugin_manager: pluggy.PluginManager, port: str
) -> None:
    result = cli_runner.invoke(
        latchkey, ["forward", "--gateway-port", "41877", "--signed-listener-port", port], obj=plugin_manager
    )

    assert result.exit_code == 2
    assert "--signed-listener-port" in result.output


def test_forward_refuses_a_signed_listener_port_with_no_gateway_of_the_callers_to_have_one(
    cli_runner: CliRunner, plugin_manager: pluggy.PluginManager, tmp_path: Path
) -> None:
    """The signed listener is the doorway's that the caller runs as the gateway, so one is named with the other."""
    result = cli_runner.invoke(
        latchkey,
        ["forward", "--signed-listener-port", "41878", "--latchkey-directory", str(tmp_path / "latchkey")],
        obj=plugin_manager,
    )

    assert result.exit_code == 2
    assert "needs --gateway-port" in result.output
    # Refused before the directory is claimed or anything is started over it.
    assert not (tmp_path / "latchkey").exists()


def test_forward_refuses_one_port_for_the_gateway_and_its_signed_listener(
    cli_runner: CliRunner, plugin_manager: pluggy.PluginManager, tmp_path: Path
) -> None:
    result = cli_runner.invoke(
        latchkey,
        [
            "forward",
            "--gateway-port",
            "41877",
            "--signed-listener-port",
            "41877",
            "--latchkey-directory",
            str(tmp_path / "latchkey"),
        ],
        obj=plugin_manager,
    )

    assert result.exit_code == 2
    assert "cannot name one port" in result.output
    assert not (tmp_path / "latchkey").exists()


# register-agent


def _registered_agent_ids(latchkey_root: Path, host_id: HostId) -> set[str]:
    """The agent ids the host's canonical file admits to the Minds API proxy."""
    config = json.loads(permissions_path_for_host(plugin_data_dir(latchkey_root), host_id).read_text())
    any_of = config["schemas"]["minds-api-proxy-per-agent-unauthorized"]["properties"]["path"]["not"]["anyOf"]
    return {_extract_agent_id_from_anyof_entry(entry) for entry in any_of}


def test_register_agent_writes_the_local_file_for_a_host_with_no_machine_of_its_own(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    latchkey_root: Path,
    fake_latchkey_binary: Path,
    clean_latchkey_env: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A local host's gateway reads this computer's file, so the edit is the whole change."""
    del clean_latchkey_env
    monkeypatch.setenv(ENV_LATCHKEY_DIRECTORY, str(latchkey_root))
    monkeypatch.setenv(ENV_LATCHKEY_BINARY, str(fake_latchkey_binary))
    monkeypatch.setenv("HOME", str(tmp_path))
    agent_id = AgentId.generate()

    result = cli_runner.invoke(
        latchkey,
        ["register-agent", "--host-id", str(_HOST_ID_ONE), "--agent-id", str(agent_id)],
        obj=plugin_manager,
        catch_exceptions=False,
    )

    assert result.exit_code == 0, result.output
    assert _registered_agent_ids(latchkey_root, _HOST_ID_ONE) == {str(agent_id)}


def test_the_policy_register_agent_edited_after_reading_the_machine_is_the_one_the_machine_takes(
    tmp_path: Path,
) -> None:
    """The registration reads the machine before it edits, which is what its push is then made on."""
    host_id = HostId.generate()
    outer = fake_vps(tmp_path, machine_permissions='{"rules": [{"github-api": ["any"]}]}')
    desktop = desktop_latchkey(tmp_path, host_id=host_id)
    machine = MachineCredentials(host=outer, latchkey=desktop, host_id=host_id)
    machine.refresh(MIGRATION_CONTEXT)
    grant_host_permissions(desktop, host_id, SLACK_GRANTED)

    _push_host_permissions(desktop, machine)

    assert as_vps(outer).machine_permissions() == project_policy_for_machine(SLACK_GRANTED)


@pytest.mark.skipif(os.geteuid() == 0, reason="root is not held to file permissions")
def test_a_record_of_the_machines_policy_that_cannot_be_read_leaves_the_registration_local_and_says_so(
    tmp_path: Path,
) -> None:
    """The push is made on that record, so without it nothing is sent, and the exit is the command's own sentence."""
    host_id = HostId.generate()
    outer = fake_vps(tmp_path, machine_permissions='{"rules": [{"github-api": ["any"]}]}')
    desktop = desktop_latchkey(tmp_path, host_id=host_id)
    machine = MachineCredentials(host=outer, latchkey=desktop, host_id=host_id)
    machine.refresh(MIGRATION_CONTEXT)
    command_count_after_the_read = len(as_vps(outer).recorded)
    grant_host_permissions(desktop, host_id, SLACK_GRANTED)
    machine_policy_record_path(plugin_data_dir(desktop.latchkey_directory), host_id).chmod(0)

    with pytest.raises(click.ClickException, match="Registered locally, but what this computer keeps on record"):
        _push_host_permissions(desktop, machine)

    assert len(as_vps(outer).recorded) == command_count_after_the_read


def test_register_agent_fails_loudly_when_the_host_has_a_machine_it_cannot_reach(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    latchkey_root: Path,
    fake_latchkey_binary: Path,
    clean_latchkey_env: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A host with a machine of its own must be handed the file; when it cannot be, the exit says so.

    The machine's gateway enforces its own copy, so a registration that stops at
    this computer's file has not admitted the agent there. The local edit still
    stands -- the next read of the machine carries it over -- and the message
    says as much.
    """
    del clean_latchkey_env
    monkeypatch.setenv(ENV_LATCHKEY_DIRECTORY, str(latchkey_root))
    monkeypatch.setenv(ENV_LATCHKEY_BINARY, str(fake_latchkey_binary))
    monkeypatch.setenv("HOME", str(tmp_path))
    # A recorded machine key is what marks a host as having a machine of its
    # own; no discovery event stream exists here, so its agent resolves to nothing.
    store_machine_encryption_key(plugin_data_dir(latchkey_root), _HOST_ID_ONE, generate_machine_encryption_key())
    agent_id = AgentId.generate()

    result = cli_runner.invoke(
        latchkey,
        ["register-agent", "--host-id", str(_HOST_ID_ONE), "--agent-id", str(agent_id)],
        obj=plugin_manager,
        catch_exceptions=False,
    )

    assert result.exit_code != 0
    assert "Registered locally" in result.output
    assert _registered_agent_ids(latchkey_root, _HOST_ID_ONE) == {str(agent_id)}


def test_register_agent_writes_the_local_file_alone_for_a_host_whose_machine_keeps_its_own_policy(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    latchkey_root: Path,
    fake_latchkey_binary: Path,
    clean_latchkey_env: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The file here is this computer's own, so the machine, which could not be reached here, is not asked."""
    del clean_latchkey_env
    monkeypatch.setenv(ENV_LATCHKEY_DIRECTORY, str(latchkey_root))
    monkeypatch.setenv(ENV_LATCHKEY_BINARY, str(fake_latchkey_binary))
    monkeypatch.setenv("HOME", str(tmp_path))
    data_dir = plugin_data_dir(latchkey_root)
    store_machine_encryption_key(data_dir, _HOST_ID_ONE, generate_machine_encryption_key())
    record_operations_named_by_machine(data_dir, _HOST_ID_ONE, frozenset({"snapshot", "policy.route"}))
    agent_id = AgentId.generate()

    result = cli_runner.invoke(
        latchkey,
        ["register-agent", "--host-id", str(_HOST_ID_ONE), "--agent-id", str(agent_id)],
        obj=plugin_manager,
        catch_exceptions=False,
    )

    assert result.exit_code == 0, result.output
    assert _registered_agent_ids(latchkey_root, _HOST_ID_ONE) == {str(agent_id)}


def test_register_agent_pushes_nothing_to_a_machine_its_read_finds_keeping_its_own_policy(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """Nothing here said so before the read, which is what records it: the registration here is the whole change."""
    host_id = HostId.generate()
    agent_id = AgentId.generate()
    outer = fake_vps(tmp_path, machine_permissions='{"rules": [{"github-api": ["any"]}]}')
    as_vps(outer).name_operations(["snapshot", "policy.route"])
    desktop = desktop_latchkey(tmp_path, host_id=host_id)
    machine = MachineCredentials(host=outer, latchkey=desktop, host_id=host_id)
    data_dir = plugin_data_dir(desktop.latchkey_directory)
    named_before_the_read = operations_named_by_machine(data_dir, host_id)

    _register_agent_with_machine(temp_mngr_ctx, desktop, machine, agent_id)

    assert named_before_the_read == frozenset()
    assert _registered_agent_ids(desktop.latchkey_directory, host_id) == {str(agent_id)}
    assert len(documents_sent(as_vps(outer).recorded_commands(), "read-state")) == 1
    assert documents_sent(as_vps(outer).recorded_commands(), "apply-state") == []
    assert as_vps(outer).machine_permissions() == '{"rules": [{"github-api": ["any"]}]}'


def test_register_agent_hands_the_copy_it_registered_on_back_to_a_machine_that_takes_whole_policies(
    tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    host_id = HostId.generate()
    agent_id = AgentId.generate()
    outer = fake_vps(tmp_path, machine_permissions=None)
    desktop = desktop_latchkey(tmp_path, host_id=host_id)
    machine = MachineCredentials(host=outer, latchkey=desktop, host_id=host_id)

    _register_agent_with_machine(temp_mngr_ctx, desktop, machine, agent_id)

    assert _registered_agent_ids(desktop.latchkey_directory, host_id) == {str(agent_id)}
    assert len(documents_sent(as_vps(outer).recorded_commands(), "read-state")) == 1
    (apply_document,) = documents_sent(as_vps(outer).recorded_commands(), "apply-state")
    assert "permissions_json" in apply_document
    assert as_vps(outer).machine_permissions() == project_policy_for_machine(
        permissions_path_for_host(plugin_data_dir(desktop.latchkey_directory), host_id).read_text()
    )


def test_register_agent_registers_locally_and_says_so_when_the_hosts_machine_is_recorded_as_newer(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    latchkey_root: Path,
    fake_latchkey_binary: Path,
    clean_latchkey_env: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A machine this build leaves alone is not handed the registration, and the exit names the remedy.

    The host has no recorded key: without the record that its machine is
    newer, it would be taken for a host with no machine of its own and the
    command would report success.
    """
    del clean_latchkey_env
    monkeypatch.setenv(ENV_LATCHKEY_DIRECTORY, str(latchkey_root))
    monkeypatch.setenv(ENV_LATCHKEY_BINARY, str(fake_latchkey_binary))
    monkeypatch.setenv("HOME", str(tmp_path))
    record_machine_as_newer(plugin_data_dir(latchkey_root), _HOST_ID_ONE)
    agent_id = AgentId.generate()

    result = cli_runner.invoke(
        latchkey,
        ["register-agent", "--host-id", str(_HOST_ID_ONE), "--agent-id", str(agent_id)],
        obj=plugin_manager,
        catch_exceptions=False,
    )

    assert result.exit_code != 0
    assert "Registered locally, but the machine of host" in result.output
    assert "Update mngr" in result.output
    assert _registered_agent_ids(latchkey_root, _HOST_ID_ONE) == {str(agent_id)}


@pytest.mark.skipif(os.geteuid() == 0, reason="root is not held to file permissions")
def test_register_agent_registers_locally_when_it_cannot_tell_whether_the_host_has_a_machine(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    latchkey_root: Path,
    fake_latchkey_binary: Path,
    clean_latchkey_env: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A machine key record that cannot be read leaves the registration standing here, and the exit says so."""
    del clean_latchkey_env
    monkeypatch.setenv(ENV_LATCHKEY_DIRECTORY, str(latchkey_root))
    monkeypatch.setenv(ENV_LATCHKEY_BINARY, str(fake_latchkey_binary))
    monkeypatch.setenv("HOME", str(tmp_path))
    store_machine_encryption_key(plugin_data_dir(latchkey_root), _HOST_ID_ONE, generate_machine_encryption_key())
    machine_key_path(plugin_data_dir(latchkey_root), _HOST_ID_ONE).chmod(0)
    agent_id = AgentId.generate()

    result = cli_runner.invoke(
        latchkey,
        ["register-agent", "--host-id", str(_HOST_ID_ONE), "--agent-id", str(agent_id)],
        obj=plugin_manager,
        catch_exceptions=False,
    )

    assert result.exit_code != 0
    assert "Registered locally, but could not tell whether host" in result.output
    assert _registered_agent_ids(latchkey_root, _HOST_ID_ONE) == {str(agent_id)}


# Group wiring


def test_group_exposes_documented_subcommands() -> None:
    """The ``mngr latchkey`` group exposes the documented subcommands."""
    assert set(latchkey.commands.keys()) == {
        "create-agent-env",
        "link-permissions",
        "register-agent",
        "set-machine-generation",
        "forward",
        "admin-jwt",
        "gateway-info",
    }


def test_help_text_lists_subcommands(cli_runner: CliRunner) -> None:
    result = cli_runner.invoke(latchkey, ["--help"], catch_exceptions=False)
    assert result.exit_code == 0
    for subcommand in (
        "create-agent-env",
        "link-permissions",
        "register-agent",
        "forward",
        "admin-jwt",
        "gateway-info",
    ):
        assert subcommand in result.output


def _raise_value_error() -> None:
    raise ValueError("kaboom")


def _raise_click_exception() -> None:
    raise click.ClickException("expected user-facing failure")


def _return_normally() -> None:
    return None


def test_run_forward_with_error_reporting_logs_unexpected_error_and_reraises() -> None:
    # An unexpected exception must be logged through loguru (so it reaches Sentry via our handler,
    # which attaches the daemon's logs) and then re-raised so the CLI still exits non-zero.
    captured: list[tuple[str, str]] = []
    sink_id = logger.add(lambda m: captured.append((m.record["level"].name, m.record["message"])), level=0)
    try:
        with pytest.raises(ValueError, match="kaboom"):
            _run_forward_with_error_reporting(_raise_value_error)
    finally:
        logger.remove(sink_id)
    assert any(level == "ERROR" and "unhandled error" in message for level, message in captured)


def test_run_forward_with_error_reporting_does_not_log_click_exceptions() -> None:
    # ``click`` control-flow exceptions are expected user-facing exits, not faults; they must be
    # re-raised for click to render but must not be turned into Sentry error events.
    captured: list[str] = []
    sink_id = logger.add(lambda m: captured.append(m.record["message"]), level=0)
    try:
        with pytest.raises(click.ClickException):
            _run_forward_with_error_reporting(_raise_click_exception)
    finally:
        logger.remove(sink_id)
    assert not any("unhandled error" in message for message in captured)


def test_run_forward_with_error_reporting_does_not_log_on_clean_return() -> None:
    captured: list[str] = []
    sink_id = logger.add(lambda m: captured.append(m.record["message"]), level=0)
    try:
        _run_forward_with_error_reporting(_return_normally)
    finally:
        logger.remove(sink_id)
    assert not any("unhandled error" in message for message in captured)


# SIGHUP bounce watcher


class _FlakyBounceConsumer(DiscoveryStreamConsumer):
    """``DiscoveryStreamConsumer`` whose ``bounce_observe`` fails once, then succeeds.

    The first bounce raises a ``ConcurrencyExceptionGroup`` -- the exact type
    the watcher's old ``(OSError, RuntimeError)`` guard let through, killing the
    thread. Subsequent bounces succeed, so the test can prove the watcher
    survived the first failure by observing that it still services a later one.
    """

    _bounce_lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)
    _bounce_count: int = PrivateAttr(default=0)
    _first_bounce_attempted: threading.Event = PrivateAttr(default_factory=threading.Event)
    _second_bounce_done: threading.Event = PrivateAttr(default_factory=threading.Event)

    def bounce_observe(self) -> None:
        with self._bounce_lock:
            self._bounce_count += 1
            count = self._bounce_count
        if count == 1:
            self._first_bounce_attempted.set()
            raise ConcurrencyExceptionGroup("observe child failing", [RuntimeError("simulated observe failure")])
        self._second_bounce_done.set()

    @property
    def first_bounce_attempted(self) -> threading.Event:
        return self._first_bounce_attempted

    @property
    def second_bounce_done(self) -> threading.Event:
        return self._second_bounce_done


def test_sighup_bounce_watcher_survives_unexpected_bounce_error() -> None:
    """An unexpected error from one bounce must not tear down the long-lived watcher.

    Regression guard: a wedged observe child can make ``bounce_observe`` raise a
    ``ConcurrencyExceptionGroup``. If that escaped the watcher loop the thread
    would die and every later SIGHUP provider refresh would silently no-op for
    the supervisor's whole life. The watcher must log and keep serving bounces.
    """
    consumer = _FlakyBounceConsumer(concurrency_group=ConcurrencyGroup(name=f"test-{uuid4().hex}"))
    shutdown_event = threading.Event()
    bounce_event = threading.Event()
    reload_count = 0

    def _record_reload() -> None:
        nonlocal reload_count
        reload_count += 1

    watcher = threading.Thread(
        target=_run_sighup_bounce_watcher,
        args=(bounce_event, shutdown_event, consumer, _record_reload),
        name="test-sighup-bounce-watcher",
        daemon=True,
    )
    watcher.start()
    try:
        # First bounce raises inside the watcher; wait until it has been
        # attempted so the second request can't race ahead of the failure.
        bounce_event.set()
        assert consumer.first_bounce_attempted.wait(timeout=5.0)
        # The second bounce only runs if the watcher outlived the first error.
        bounce_event.set()
        assert consumer.second_bounce_done.wait(timeout=5.0)
    finally:
        shutdown_event.set()
        bounce_event.set()
        watcher.join(timeout=5.0)
    assert not watcher.is_alive()
    # A SIGHUP means "the provider set changed", so each one refreshes this
    # process's own provider view too -- not just the observe child's.
    assert reload_count == 2


def test_startup_sighup_guard_sets_ignore_disposition() -> None:
    """The startup guard must leave SIGHUP ignored, not at its fatal default.

    The forward record advertises the pid to embedders (which may SIGHUP it via
    ``LatchkeyForwardSupervisor.bounce``) before the real bounce handler is
    installed; the guard closes that window by ignoring the signal.
    """
    original_handler = signal.getsignal(signal.SIGHUP)
    try:
        _ignore_sighup_until_handlers_installed()
        assert signal.getsignal(signal.SIGHUP) is signal.SIG_IGN
    finally:
        signal.signal(signal.SIGHUP, original_handler)


def test_the_forward_device_identity_prefers_the_flag_then_the_env_then_the_local_host_id(
    temp_mngr_ctx: MngrContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A standalone forward announces itself under the mngr local host id, which early desktop-app installs adopted too."""
    monkeypatch.delenv(ENV_DEVICE_ID, raising=False)

    from_host_id = _resolve_device_identity(temp_mngr_ctx, None)

    assert from_host_id.device_id == str(get_or_create_local_host_id(temp_mngr_ctx.config.default_host_dir))
    assert from_host_id.hostname == socket.gethostname()
    monkeypatch.setenv(ENV_DEVICE_ID, "desktop-from-env")
    assert _resolve_device_identity(temp_mngr_ctx, None).device_id == "desktop-from-env"
    assert _resolve_device_identity(temp_mngr_ctx, "desktop-from-flag").device_id == "desktop-from-flag"
    with pytest.raises(click.ClickException, match="Invalid device id"):
        _resolve_device_identity(temp_mngr_ctx, "../not-a-file-name")
