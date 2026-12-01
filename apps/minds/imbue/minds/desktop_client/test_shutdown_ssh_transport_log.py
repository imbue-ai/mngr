"""Integration test for the shutdown log of SSH transports still running."""

import threading
from pathlib import Path
from uuid import uuid4

import paramiko
import pytest

from imbue.minds.desktop_client.server import _log_ssh_transports_still_running
from imbue.mngr.hosts.outer_host import close_paramiko_client_releasing_its_proxy_command
from imbue.mngr.utils.testing import capture_loguru
from imbue.mngr.utils.testing import in_process_paramiko_sshd
from imbue.mngr.utils.testing import make_client_and_host_ssh_keys
from imbue.mngr.utils.testing import write_ssh_config_reaching_port_through_proxy_command


@pytest.mark.timeout(60)
def test_shutdown_log_counts_ssh_transports_running_through_a_proxy_command(tmp_path: Path) -> None:
    host_alias = f"ssh-host-{uuid4().hex}"
    client_private_key, host_private_key = make_client_and_host_ssh_keys(tmp_path)

    with in_process_paramiko_sshd(
        host_private_key, client_private_key, is_auth_held=False, dropped_connection_count=0
    ) as (port, _server):
        ssh_config_path = write_ssh_config_reaching_port_through_proxy_command(
            tmp_path, host_alias, port, client_private_key
        )
        proxy_command = paramiko.SSHConfig.from_path(str(ssh_config_path)).lookup(host_alias)["proxycommand"]
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        client.connect(
            host_alias,
            username="test-user",
            key_filename=str(client_private_key),
            sock=paramiko.ProxyCommand(proxy_command),
            allow_agent=False,
            look_for_keys=False,
        )
        try:
            transport = client.get_transport()
            assert transport is not None
            with capture_loguru(level="INFO") as log_output:
                _log_ssh_transports_still_running([threading.current_thread(), transport])
        finally:
            close_paramiko_client_releasing_its_proxy_command(client)

    assert (
        "Found 1 SSH transport thread(s) still running after shutdown, 1 of them through a ProxyCommand, "
        "1 of those still active"
    ) in log_output.getvalue()
