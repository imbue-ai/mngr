import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest
from pydantic import JsonValue
from pydantic import SecretStr

from imbue.mngr.primitives import HostId
from imbue.mngr_latchkey.core import BROWSER_STATE_FILENAME
from imbue.mngr_latchkey.core import CONFIG_FILENAME
from imbue.mngr_latchkey.core import CREDENTIALS_STORE_FILENAME
from imbue.mngr_latchkey.core import DAILY_COUNT_STAMP_FILENAME
from imbue.mngr_latchkey.core import PERMISSIONS_CONFIG_FILENAME
from imbue.mngr_latchkey.core import UPSTREAM_DATA_FORMAT_VERSION_FILENAME
from imbue.mngr_latchkey.encryption_key import ENCRYPTION_KEY_FILENAME
from imbue.mngr_latchkey.encryption_key import encryption_key_path
from imbue.mngr_latchkey.encryption_key import load_or_create_encryption_key
from imbue.mngr_latchkey.remote._mirror import clear_machine_credentials
from imbue.mngr_latchkey.remote._mirror import forget_machine_recorded_as_keeping_gateway
from imbue.mngr_latchkey.remote._mirror import forget_machine_recorded_as_newer
from imbue.mngr_latchkey.remote._mirror import is_machine_recorded_as_keeping_gateway
from imbue.mngr_latchkey.remote._mirror import is_machine_recorded_as_newer
from imbue.mngr_latchkey.remote._mirror import machine_credentials_path
from imbue.mngr_latchkey.remote._mirror import machine_store_dir
from imbue.mngr_latchkey.remote._mirror import materialize_machine_store
from imbue.mngr_latchkey.remote._mirror import record_machine_as_keeping_gateway
from imbue.mngr_latchkey.remote._mirror import record_machine_as_newer
from imbue.mngr_latchkey.remote._mirror import store_machine_encryption_key
from imbue.mngr_latchkey.remote._mirror import stored_machine_encryption_key
from imbue.mngr_latchkey.remote._mirror import write_machine_credentials
from imbue.mngr_latchkey.remote._mirror import write_machine_store_config
from imbue.mngr_latchkey.remote.credentials import has_machine_of_its_own
from imbue.mngr_latchkey.service_plugins import PLUGINS_DIR_NAME
from imbue.mngr_latchkey.service_plugins import plugins_dir
from imbue.mngr_latchkey.store import LatchkeyStoreError
from imbue.mngr_latchkey.store import permissions_path_for_host
from imbue.mngr_latchkey.store import plugin_data_dir


def _roots(tmp_path: Path) -> tuple[Path, Path]:
    """Return the desktop latchkey directory and its plugin data dir."""
    latchkey_directory = tmp_path / "latchkey"
    latchkey_directory.mkdir()
    return latchkey_directory, plugin_data_dir(latchkey_directory)


def test_machine_store_is_the_directory_holding_the_hosts_permissions_file(tmp_path: Path) -> None:
    """The machine store and the canonical permissions file must not be able to drift apart."""
    _, data_dir = _roots(tmp_path)
    host_id = HostId.generate()

    assert machine_store_dir(data_dir, host_id) == permissions_path_for_host(data_dir, host_id).parent


def test_materialize_shares_browser_state_key_and_count_stamp_by_relative_symlink(tmp_path: Path) -> None:
    latchkey_directory, data_dir = _roots(tmp_path)
    host_id = HostId.generate()

    store_dir = materialize_machine_store(latchkey_directory, data_dir, host_id)

    for filename in (BROWSER_STATE_FILENAME, ENCRYPTION_KEY_FILENAME, DAILY_COUNT_STAMP_FILENAME):
        link = store_dir / filename
        assert link.is_symlink()
        # Relative, so the tree survives being moved or copied wholesale.
        assert not os.path.isabs(os.readlink(link))
        assert link.resolve() == (latchkey_directory / filename).resolve()


def _desktop_config(latchkey_directory: Path, registered_services: dict[str, object]) -> None:
    (latchkey_directory / CONFIG_FILENAME).write_text(
        json.dumps(
            {
                "browser": {"executablePath": "/Applications/Chromium.app", "source": "system"},
                "settings": {"keyringServiceName": "minds-desktop"},
                "registeredServices": registered_services,
            }
        )
    )


def _store_config(store_dir: Path) -> dict[str, Any]:
    return json.loads((store_dir / CONFIG_FILENAME).read_text())


def test_materialize_gives_the_store_a_config_of_its_own_built_from_the_desktops(tmp_path: Path) -> None:
    """The store's config carries the desktop's settings but not the custom services on the desktop's own machine."""
    latchkey_directory, data_dir = _roots(tmp_path)
    _desktop_config(
        latchkey_directory,
        {
            "custom_https_local_test": {"baseApiUrl": "https://local.test/"},
            "my-gitlab": {"baseApiUrl": "https://gitlab.internal/"},
        },
    )

    store_dir = materialize_machine_store(latchkey_directory, data_dir, HostId.generate())

    config_path = store_dir / CONFIG_FILENAME
    assert config_path.is_file() and not config_path.is_symlink()
    config = _store_config(store_dir)
    assert config["browser"] == {"executablePath": "/Applications/Chromium.app", "source": "system"}
    assert config["settings"]["keyringServiceName"] == "minds-desktop"
    assert "notion" in config["settings"]["hideBuiltinServices"]
    registered = config["registeredServices"]
    assert "custom_https_local_test" not in registered
    assert registered["my-gitlab"] == {"baseApiUrl": "https://gitlab.internal/"}
    assert "claude-ai" in registered


def test_materialize_keeps_the_stores_own_custom_services_while_following_the_desktops_settings(
    tmp_path: Path,
) -> None:
    latchkey_directory, data_dir = _roots(tmp_path)
    host_id = HostId.generate()
    _desktop_config(latchkey_directory, {})
    store_dir = materialize_machine_store(latchkey_directory, data_dir, host_id)
    write_machine_store_config(
        latchkey_directory, store_dir, {"custom_https_example_com": {"baseApiUrl": "https://example.com/"}}
    )
    _desktop_config(latchkey_directory, {"custom_https_local_test": {"baseApiUrl": "https://local.test/"}})
    (latchkey_directory / CONFIG_FILENAME).write_text(
        (latchkey_directory / CONFIG_FILENAME).read_text().replace("Chromium", "Chrome")
    )

    materialize_machine_store(latchkey_directory, data_dir, host_id)

    config = _store_config(store_dir)
    assert config["browser"]["executablePath"] == "/Applications/Chrome.app"
    assert set(name for name in config["registeredServices"] if name.startswith("custom_")) == {
        "custom_https_example_com"
    }


def test_materialize_works_without_a_desktop_config_yet(tmp_path: Path) -> None:
    latchkey_directory, data_dir = _roots(tmp_path)

    store_dir = materialize_machine_store(latchkey_directory, data_dir, HostId.generate())

    assert "claude-ai" in _store_config(store_dir)["registeredServices"]


def test_materialize_replaces_a_config_link_from_an_earlier_build_keeping_what_it_resolved_to(tmp_path: Path) -> None:
    """A store that shared the desktop's config by link starts with the custom services that link named."""
    latchkey_directory, data_dir = _roots(tmp_path)
    host_id = HostId.generate()
    _desktop_config(latchkey_directory, {"custom_https_local_test": {"baseApiUrl": "https://local.test/"}})
    store_dir = machine_store_dir(data_dir, host_id)
    store_dir.mkdir(parents=True)
    (store_dir / CONFIG_FILENAME).symlink_to(os.path.relpath(latchkey_directory / CONFIG_FILENAME, store_dir))

    materialize_machine_store(latchkey_directory, data_dir, host_id)

    config_path = store_dir / CONFIG_FILENAME
    assert config_path.is_file() and not config_path.is_symlink()
    assert _store_config(store_dir)["registeredServices"]["custom_https_local_test"] == {
        "baseApiUrl": "https://local.test/"
    }
    assert json.loads((latchkey_directory / CONFIG_FILENAME).read_text())["registeredServices"] == {
        "custom_https_local_test": {"baseApiUrl": "https://local.test/"}
    }


def test_write_machine_store_config_reports_whether_anything_changed(tmp_path: Path) -> None:
    latchkey_directory, data_dir = _roots(tmp_path)
    store_dir = materialize_machine_store(latchkey_directory, data_dir, HostId.generate())
    entries: dict[str, JsonValue] = {"custom_https_example_com": {"baseApiUrl": "https://example.com/"}}

    assert write_machine_store_config(latchkey_directory, store_dir, entries) is True
    assert write_machine_store_config(latchkey_directory, store_dir, entries) is False
    assert write_machine_store_config(latchkey_directory, store_dir, {}) is True
    assert "custom_https_example_com" not in _store_config(store_dir)["registeredServices"]


def test_write_machine_store_config_refuses_a_desktop_config_that_is_not_an_object(tmp_path: Path) -> None:
    latchkey_directory, data_dir = _roots(tmp_path)
    store_dir = materialize_machine_store(latchkey_directory, data_dir, HostId.generate())
    (latchkey_directory / CONFIG_FILENAME).write_text("[]")

    with pytest.raises(LatchkeyStoreError, match="JSON object"):
        write_machine_store_config(latchkey_directory, store_dir, {})


def test_materialize_shares_the_daily_count_stamp_so_the_ping_is_per_user(tmp_path: Path) -> None:
    """A per-store stamp would fire latchkey's once-a-day usage ping once per remote host."""
    latchkey_directory, data_dir = _roots(tmp_path)
    store_dir = materialize_machine_store(latchkey_directory, data_dir, HostId.generate())

    # The desktop has never pinged, so the link dangles until upstream stamps
    # the first one -- through the link, as writing here does.
    (store_dir / DAILY_COUNT_STAMP_FILENAME).write_text("2024-05-06T07:08:09.000Z")

    assert (latchkey_directory / DAILY_COUNT_STAMP_FILENAME).read_text() == "2024-05-06T07:08:09.000Z"


def test_materialize_creates_the_desktop_key_so_the_link_never_dangles(tmp_path: Path) -> None:
    """A dangling key link would make the CLI mint a second key inside the machine store."""
    latchkey_directory, data_dir = _roots(tmp_path)
    host_id = HostId.generate()

    store_dir = materialize_machine_store(latchkey_directory, data_dir, host_id)

    assert encryption_key_path(latchkey_directory).is_file()
    assert (store_dir / ENCRYPTION_KEY_FILENAME).read_text() == encryption_key_path(latchkey_directory).read_text()


def test_materialize_links_upstream_permissions_name_at_the_canonical_file(tmp_path: Path) -> None:
    """A bare ``latchkey`` run against a machine store must enforce what the host's agents are held to."""
    latchkey_directory, data_dir = _roots(tmp_path)
    host_id = HostId.generate()

    store_dir = materialize_machine_store(latchkey_directory, data_dir, host_id)
    permissions_path_for_host(data_dir, host_id).write_text('{"rules": []}')

    assert (store_dir / PERMISSIONS_CONFIG_FILENAME).read_text() == '{"rules": []}'


def test_materialize_leaves_the_store_owner_only(tmp_path: Path) -> None:
    latchkey_directory, data_dir = _roots(tmp_path)

    store_dir = materialize_machine_store(latchkey_directory, data_dir, HostId.generate())

    assert stat.S_IMODE(store_dir.stat().st_mode) == 0o700


def test_materialize_is_idempotent_and_keeps_the_mirror(tmp_path: Path) -> None:
    latchkey_directory, data_dir = _roots(tmp_path)
    host_id = HostId.generate()
    store_dir = materialize_machine_store(latchkey_directory, data_dir, host_id)
    write_machine_credentials(store_dir, b"encrypted-4471", "2")

    materialize_machine_store(latchkey_directory, data_dir, host_id)

    assert machine_credentials_path(data_dir, host_id).read_bytes() == b"encrypted-4471"


def test_materialize_repoints_a_link_that_points_elsewhere(tmp_path: Path) -> None:
    latchkey_directory, data_dir = _roots(tmp_path)
    host_id = HostId.generate()
    store_dir = machine_store_dir(data_dir, host_id)
    store_dir.mkdir(parents=True)
    stray = tmp_path / "somewhere-else.enc"
    stray.write_text("a stray browser session")
    (store_dir / BROWSER_STATE_FILENAME).symlink_to(stray)

    materialize_machine_store(latchkey_directory, data_dir, host_id)

    assert (store_dir / BROWSER_STATE_FILENAME).resolve() == (latchkey_directory / BROWSER_STATE_FILENAME).resolve()


def test_materialize_refuses_to_replace_a_regular_file_with_a_shared_link(tmp_path: Path) -> None:
    """A real file where a shared link belongs holds state; deleting it silently would lose it."""
    latchkey_directory, data_dir = _roots(tmp_path)
    host_id = HostId.generate()
    store_dir = machine_store_dir(data_dir, host_id)
    store_dir.mkdir(parents=True)
    (store_dir / BROWSER_STATE_FILENAME).write_text("an independent browser session")

    with pytest.raises(LatchkeyStoreError, match=BROWSER_STATE_FILENAME):
        materialize_machine_store(latchkey_directory, data_dir, host_id)

    assert (store_dir / BROWSER_STATE_FILENAME).read_text() == "an independent browser session"


def test_write_machine_credentials_stamps_the_format_version_alongside_the_mirror(tmp_path: Path) -> None:
    latchkey_directory, data_dir = _roots(tmp_path)
    host_id = HostId.generate()
    store_dir = materialize_machine_store(latchkey_directory, data_dir, host_id)

    write_machine_credentials(store_dir, b"encrypted-8823", "3")

    assert (store_dir / CREDENTIALS_STORE_FILENAME).read_bytes() == b"encrypted-8823"
    # Without its own stamp the upstream CLI would "migrate" an already-current
    # mirror the first time it read it.
    assert (store_dir / UPSTREAM_DATA_FORMAT_VERSION_FILENAME).read_text() == "3"


def test_write_machine_credentials_replaces_a_previous_mirror(tmp_path: Path) -> None:
    latchkey_directory, data_dir = _roots(tmp_path)
    host_id = HostId.generate()
    store_dir = materialize_machine_store(latchkey_directory, data_dir, host_id)
    write_machine_credentials(store_dir, b"encrypted-8823", "3")

    write_machine_credentials(store_dir, b"encrypted-6612", "3")

    assert (store_dir / CREDENTIALS_STORE_FILENAME).read_bytes() == b"encrypted-6612"


def test_write_machine_credentials_writes_through_the_shared_links_untouched(tmp_path: Path) -> None:
    """Writing a mirror must never turn a shared link into an independent copy."""
    latchkey_directory, data_dir = _roots(tmp_path)
    host_id = HostId.generate()
    store_dir = materialize_machine_store(latchkey_directory, data_dir, host_id)

    write_machine_credentials(store_dir, b"encrypted-4093", "2")

    assert (store_dir / ENCRYPTION_KEY_FILENAME).is_symlink()
    assert (store_dir / BROWSER_STATE_FILENAME).is_symlink()


def test_clear_machine_credentials_removes_only_the_mirror(tmp_path: Path) -> None:
    latchkey_directory, data_dir = _roots(tmp_path)
    host_id = HostId.generate()
    store_dir = materialize_machine_store(latchkey_directory, data_dir, host_id)
    write_machine_credentials(store_dir, b"encrypted-4093", "2")

    clear_machine_credentials(store_dir)

    assert not machine_credentials_path(data_dir, host_id).exists()
    assert (store_dir / UPSTREAM_DATA_FORMAT_VERSION_FILENAME).is_file()
    assert (store_dir / ENCRYPTION_KEY_FILENAME).is_symlink()


def test_clear_machine_credentials_is_a_no_op_without_a_mirror(tmp_path: Path) -> None:
    latchkey_directory, data_dir = _roots(tmp_path)
    store_dir = materialize_machine_store(latchkey_directory, data_dir, HostId.generate())

    clear_machine_credentials(store_dir)

    assert not (store_dir / CREDENTIALS_STORE_FILENAME).exists()


def test_a_machine_store_resolves_the_desktop_key_as_its_own(tmp_path: Path) -> None:
    """The mirror is held under the desktop's key, which is what lets the browser session be shared."""
    latchkey_directory, data_dir = _roots(tmp_path)
    desktop_key = load_or_create_encryption_key(latchkey_directory)

    store_dir = materialize_machine_store(latchkey_directory, data_dir, HostId.generate())

    assert load_or_create_encryption_key(store_dir) == desktop_key


def test_materialize_shares_the_desktops_plugins_and_creates_them_so_the_link_never_dangles(tmp_path: Path) -> None:
    """Every machine has the same plugins, and a credential of a plugin's type is only readable beside them."""
    latchkey_directory, data_dir = _roots(tmp_path)
    host_id = HostId.generate()

    store_dir = materialize_machine_store(latchkey_directory, data_dir, host_id)

    link = store_dir / PLUGINS_DIR_NAME
    assert link.is_symlink()
    assert not os.path.isabs(os.readlink(link))
    assert link.resolve() == plugins_dir(latchkey_directory).resolve()
    assert plugins_dir(latchkey_directory).is_dir()
    assert stat.S_IMODE(plugins_dir(latchkey_directory).stat().st_mode) == stat.S_IRWXU
    (plugins_dir(latchkey_directory) / "spotify").mkdir()
    assert (link / "spotify").is_dir()


def test_a_machine_recorded_as_newer_stays_so_until_the_record_is_dropped(tmp_path: Path) -> None:
    """The record is the one file in a directory made for it; recording and dropping are both repeatable."""
    data_dir = plugin_data_dir(tmp_path)
    host_id = HostId.generate()
    other_host_id = HostId.generate()

    is_recorded_before = is_machine_recorded_as_newer(data_dir, host_id)
    record_machine_as_newer(data_dir, host_id)
    record_machine_as_newer(data_dir, host_id)
    entries_while_recorded = sorted(path.name for path in machine_store_dir(data_dir, host_id).iterdir())
    is_recorded = is_machine_recorded_as_newer(data_dir, host_id)
    is_other_host_recorded = is_machine_recorded_as_newer(data_dir, other_host_id)
    forget_machine_recorded_as_newer(data_dir, host_id)
    forget_machine_recorded_as_newer(data_dir, host_id)

    assert not is_recorded_before
    assert is_recorded
    assert entries_while_recorded == ["machine_newer"]
    assert not is_other_host_recorded
    assert not is_machine_recorded_as_newer(data_dir, host_id)


def test_a_machine_recorded_as_keeping_its_gateway_stays_so_until_the_record_is_dropped(tmp_path: Path) -> None:
    """The record is one marker beside the newer-machine one, kept apart from it; recording and dropping repeat."""
    data_dir = plugin_data_dir(tmp_path)
    host_id = HostId.generate()
    other_host_id = HostId.generate()

    is_recorded_before = is_machine_recorded_as_keeping_gateway(data_dir, host_id)
    record_machine_as_keeping_gateway(data_dir, host_id)
    record_machine_as_keeping_gateway(data_dir, host_id)
    entries_while_recorded = sorted(path.name for path in machine_store_dir(data_dir, host_id).iterdir())
    is_recorded = is_machine_recorded_as_keeping_gateway(data_dir, host_id)
    is_other_host_recorded = is_machine_recorded_as_keeping_gateway(data_dir, other_host_id)
    is_recorded_as_newer = is_machine_recorded_as_newer(data_dir, host_id)
    forget_machine_recorded_as_keeping_gateway(data_dir, host_id)
    forget_machine_recorded_as_keeping_gateway(data_dir, host_id)

    assert not is_recorded_before
    assert is_recorded
    assert entries_while_recorded == ["machine_keeps_gateway"]
    assert not is_other_host_recorded
    assert not is_recorded_as_newer
    assert not is_machine_recorded_as_keeping_gateway(data_dir, host_id)


def test_a_host_whose_machine_is_recorded_as_newer_has_a_machine_of_its_own(tmp_path: Path) -> None:
    """Whether or not this computer ever provisioned it: its credentials and policy are never this computer's."""
    data_dir = plugin_data_dir(tmp_path)
    never_provisioned_host_id = HostId.generate()
    provisioned_host_id = HostId.generate()
    local_host_id = HostId.generate()
    store_machine_encryption_key(data_dir, provisioned_host_id, SecretStr("machine-key-3391"))

    record_machine_as_newer(data_dir, never_provisioned_host_id)
    record_machine_as_newer(data_dir, provisioned_host_id)

    assert has_machine_of_its_own(data_dir, never_provisioned_host_id)
    assert stored_machine_encryption_key(data_dir, never_provisioned_host_id) is None
    assert has_machine_of_its_own(data_dir, provisioned_host_id)
    assert not has_machine_of_its_own(data_dir, local_host_id)
