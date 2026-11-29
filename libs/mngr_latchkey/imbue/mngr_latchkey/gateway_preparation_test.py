import json
from pathlib import Path
from uuid import uuid4

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.mngr.utils.testing import capture_loguru
from imbue.mngr_latchkey.core import HIDDEN_BUILTIN_SERVICES
from imbue.mngr_latchkey.core import Latchkey
from imbue.mngr_latchkey.core import gateway_extensions_directory
from imbue.mngr_latchkey.gateway_preparation import migrate_hosts_without_a_machine
from imbue.mngr_latchkey.gateway_preparation import prepare_desktop_gateway_directory
from imbue.mngr_latchkey.remote._mirror import generate_machine_encryption_key
from imbue.mngr_latchkey.remote._mirror import store_machine_encryption_key
from imbue.mngr_latchkey.remote.credentials import record_operations_named_by_machine
from imbue.mngr_latchkey.service_plugins import INSTALLED_COMMIT_STAMP_FILENAME
from imbue.mngr_latchkey.service_plugins import KNOWN_SERVICE_PLUGINS
from imbue.mngr_latchkey.service_plugins import plugins_dir
from imbue.mngr_latchkey.store import default_permissions_path
from imbue.mngr_latchkey.store import hosts_dir
from imbue.mngr_latchkey.store import load_permissions
from imbue.mngr_latchkey.store import permissions_format_version_path
from imbue.mngr_latchkey.store import permissions_path_for_host
from imbue.mngr_latchkey.testing import MIGRATING_DEVICE_ID
from imbue.mngr_latchkey.testing import MIGRATION_CONTEXT
from imbue.mngr_latchkey.testing import host_with_a_policy_here
from imbue.mngr_latchkey.testing import permissions_left_as_they_are_log_line
from imbue.mngr_latchkey.testing import stamp_permissions_newer_than_this_build


def test_hosts_without_a_machine_are_looked_at_and_the_rest_left_to_their_machines(tmp_path: Path) -> None:
    """A host with a machine of its own is migrated when the machine is read, since the machine owns its policy."""
    latchkey = Latchkey(latchkey_directory=tmp_path / "latchkey")
    local_host_id = host_with_a_policy_here(latchkey, '{"rules": []}')
    stamp_permissions_newer_than_this_build(latchkey, local_host_id)
    remote_host_id = host_with_a_policy_here(latchkey, '{"rules": []}')
    stamp_permissions_newer_than_this_build(latchkey, remote_host_id)
    store_machine_encryption_key(latchkey.plugin_data_dir, remote_host_id, generate_machine_encryption_key())

    with capture_loguru() as log:
        migrate_hosts_without_a_machine(latchkey, MIGRATION_CONTEXT)

    assert permissions_left_as_they_are_log_line(local_host_id) in log.getvalue()
    assert permissions_left_as_they_are_log_line(remote_host_id) not in log.getvalue()


def test_a_policy_that_is_this_computers_own_is_looked_at_though_its_host_has_a_machine(tmp_path: Path) -> None:
    """Such a machine keeps another policy, so the file here is nowhere else to be migrated."""
    latchkey = Latchkey(latchkey_directory=tmp_path / "latchkey")
    host_id = host_with_a_policy_here(latchkey, '{"rules": []}')
    stamp_permissions_newer_than_this_build(latchkey, host_id)
    store_machine_encryption_key(latchkey.plugin_data_dir, host_id, generate_machine_encryption_key())
    record_operations_named_by_machine(latchkey.plugin_data_dir, host_id, frozenset({"snapshot", "policy.route"}))

    with capture_loguru() as log:
        migrate_hosts_without_a_machine(latchkey, MIGRATION_CONTEXT)

    assert permissions_left_as_they_are_log_line(host_id) in log.getvalue()


def test_a_local_hosts_grants_from_before_devices_are_attributed_to_the_device_given(tmp_path: Path) -> None:
    latchkey = Latchkey(latchkey_directory=tmp_path / "latchkey")
    legacy_name = "minds-file-server-read-/tmp/shared-3301"
    host_id = host_with_a_policy_here(
        latchkey,
        json.dumps(
            {
                "rules": [{"latchkey-self": [legacy_name]}],
                "schemas": {
                    legacy_name: {
                        "properties": {
                            "path": {
                                "type": "string",
                                "pattern": "^/minds-api-proxy/api/v1/files/tmp/shared-3301(/.*)?$",
                            }
                        }
                    }
                },
            }
        ),
    )

    migrate_hosts_without_a_machine(latchkey, MIGRATION_CONTEXT)

    assert load_permissions(permissions_path_for_host(latchkey.plugin_data_dir, host_id)).rules == (
        {"latchkey-self": [legacy_name, f"minds-file-server-read-{MIGRATING_DEVICE_ID}:/tmp/shared-3301"]},
    )


def test_the_migration_keeps_going_when_one_hosts_policy_cannot_be_migrated(tmp_path: Path) -> None:
    """One host's bad stamp must not keep the caller, which serves every other host, from starting its gateway."""
    latchkey = Latchkey(latchkey_directory=tmp_path / "latchkey")
    broken_host_id = host_with_a_policy_here(latchkey, '{"rules": []}')
    permissions_format_version_path(latchkey.plugin_data_dir, broken_host_id).write_text("banana\n")
    newer_host_id = host_with_a_policy_here(latchkey, '{"rules": []}')
    stamp_permissions_newer_than_this_build(latchkey, newer_host_id)

    with capture_loguru() as log:
        migrate_hosts_without_a_machine(latchkey, MIGRATION_CONTEXT)

    assert f"Failed to migrate the permissions of host {broken_host_id}" in log.getvalue()
    assert permissions_left_as_they_are_log_line(newer_host_id) in log.getvalue()


def test_a_hosts_directory_that_is_not_a_hosts_is_skipped(tmp_path: Path) -> None:
    latchkey = Latchkey(latchkey_directory=tmp_path / "latchkey")
    host_id = host_with_a_policy_here(latchkey, '{"rules": []}')
    stamp_permissions_newer_than_this_build(latchkey, host_id)
    stray_dir = hosts_dir(latchkey.plugin_data_dir) / "not-a-host-id"
    stray_dir.mkdir()
    (stray_dir / permissions_path_for_host(latchkey.plugin_data_dir, host_id).name).write_text('{"rules": []}')

    with capture_loguru() as log:
        migrate_hosts_without_a_machine(latchkey, MIGRATION_CONTEXT)

    assert f"Skipping the data at {stray_dir}" in log.getvalue()
    assert permissions_left_as_they_are_log_line(host_id) in log.getvalue()


def _mark_every_pinned_plugin_installed(latchkey_directory: Path) -> None:
    """Stamp each pinned plugin as installed at its pinned commit, so that installing them downloads nothing."""
    for plugin in KNOWN_SERVICE_PLUGINS:
        plugin_directory = plugins_dir(latchkey_directory) / plugin.name
        plugin_directory.mkdir(parents=True)
        (plugin_directory / INSTALLED_COMMIT_STAMP_FILENAME).write_text(plugin.commit + "\n")


def test_prepare_desktop_gateway_directory_does_what_a_gateway_needs_done_before_it_starts(tmp_path: Path) -> None:
    """What an embedder that runs the gateway itself calls: the migration, the plugins and the files a gateway reads."""
    # A latchkey that is not there: starting ``ensure-browser`` fails, which is logged and keeps nothing from going on.
    latchkey = Latchkey(latchkey_directory=tmp_path / "latchkey", latchkey_binary="/nonexistent/latchkey")
    host_id = host_with_a_policy_here(latchkey, '{"rules": []}')
    stamp_permissions_newer_than_this_build(latchkey, host_id)
    _mark_every_pinned_plugin_installed(latchkey.latchkey_directory)

    with ConcurrencyGroup(name=f"test-{uuid4().hex}") as concurrency_group, capture_loguru(level="DEBUG") as log:
        prepare_desktop_gateway_directory(latchkey, MIGRATION_CONTEXT, concurrency_group)

    assert permissions_left_as_they_are_log_line(host_id) in log.getvalue()
    # Each pinned plugin was looked at and found installed, which only the install step says.
    for plugin in KNOWN_SERVICE_PLUGINS:
        assert f"Latchkey plugin {plugin.name} is installed at {plugin.commit}" in log.getvalue()
    assert "starts without the latchkey plugins" not in log.getvalue()
    assert json.loads(default_permissions_path(latchkey.plugin_data_dir).read_text()) == {"rules": []}
    extensions_directory = gateway_extensions_directory(latchkey.latchkey_directory)
    assert (extensions_directory / "services.json").is_file()
    assert (extensions_directory / "workspace_permissions.json").is_file()
    config = json.loads((latchkey.latchkey_directory / "config.json").read_text())
    assert config["settings"]["hideBuiltinServices"] == list(HIDDEN_BUILTIN_SERVICES)
