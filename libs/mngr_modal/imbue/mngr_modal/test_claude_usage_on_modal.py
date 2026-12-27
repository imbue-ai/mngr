"""Acceptance test: mngr_claude_usage's provisioner works on a Modal (remote) host.

Verifies the host-portability claim made by ``_provision_statusline_shim`` --
that all file I/O goes through ``OnlineHostInterface`` methods (``write_file``,
``read_text_file``) and therefore works the same way on a remote Modal host as
it does on a local filesystem.

This test lives in mngr_modal because the Modal fixtures (``real_modal_provider``)
are here; the import from mngr_claude_usage works because both packages are
workspace members and their source is on the test path. Marked
``@pytest.mark.acceptance`` so it only runs when explicitly requested (and the
fixture handles Modal env cleanup).
"""

import json

import pytest

from imbue.mngr.api.testing import created_host
from imbue.mngr.primitives import HostName
from imbue.mngr_claude.claude_config import get_managed_settings_path
from imbue.mngr_claude_usage.plugin import _provision_statusline_shim
from imbue.mngr_claude_usage.plugin import _stable_shim_path
from imbue.mngr_modal.instance import ModalProviderInstance


# Flaky while MIND-717 is open: Modal sometimes stalls the host-record write on every attempt
# its retry budget allows.
@pytest.mark.flaky
@pytest.mark.modal
@pytest.mark.acceptance
@pytest.mark.timeout(300)
def test_provision_statusline_shim_on_modal_host(real_modal_provider: ModalProviderInstance) -> None:
    """Provision the usage statusline shim onto a real Modal sandbox host and read each artifact back through the host."""
    with created_host(real_modal_provider, HostName("usage-test")) as host:
        state_dir = host.host_dir / "agents" / "agent-modal-test"
        settings_path = get_managed_settings_path(state_dir)
        host.write_file(settings_path, json.dumps({"model": "haiku"}).encode())
        user_command = "/usr/local/bin/my-statusline.sh"

        _provision_statusline_shim(
            host, state_dir, settings_path, {"type": "command", "command": user_command, "padding": 2}
        )

        shim_path = _stable_shim_path(host.host_dir)
        assert host.read_text_file(shim_path).startswith("#!/bin/bash")
        assert host.read_text_file(host.host_dir / "commands" / "claude_usage_writer.sh").startswith("#!/bin/bash")
        assert host.read_text_file(state_dir / "commands" / "user_statusline_cmd") == user_command
        assert json.loads(host.read_text_file(settings_path)) == {
            "model": "haiku",
            "statusLine": {"type": "command", "command": str(shim_path), "padding": 2},
        }

        _provision_statusline_shim(host, state_dir, settings_path, None)

        assert host.read_text_file(state_dir / "commands" / "user_statusline_cmd") == ""
        assert json.loads(host.read_text_file(settings_path)) == {
            "model": "haiku",
            "statusLine": {"type": "command", "command": str(shim_path)},
        }
