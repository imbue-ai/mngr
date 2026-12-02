"""Ask a running Imbue Studio to stop the workspaces running on this computer.

``just minds-stop`` runs this before it quits the app. A quit by signal skips the
question the app asks at an interactive quit, so nothing else would stop them.
The routes are the ones that question's "Quit and stop workspaces" uses.

    uv run python apps/minds/scripts/stop_local_workspaces.py minds-dev-<name>

Exits non-zero when a workspace is still running afterwards.
"""

from pathlib import Path
from typing import Final

import click
import httpx2

from imbue.minds.bootstrap import MindsPathRole
from imbue.minds.bootstrap import minds_dir_for_role
from imbue.minds.desktop_client.api_socket import canonical_api_socket_path
from imbue.minds.desktop_client.api_socket import is_socket_answering
from imbue.minds.desktop_client.app_record import app_record_path
from imbue.minds.desktop_client.app_record import read_app_record
from imbue.minds.utils.output import write_stdout_line

# Matches WORKSPACE_COMMAND_TIMEOUT_MS, the wait the app gives the same requests at an interactive quit.
_STOP_TIMEOUT_SECONDS: Final[float] = 150.0


def _api_socket_path(root_name: str) -> Path:
    state_dir = minds_dir_for_role(MindsPathRole.STATE, root_name)
    record_path = app_record_path(state_dir)
    if record_path.exists():
        return read_app_record(record_path).socket_path
    return canonical_api_socket_path(state_dir)


@click.command()
@click.argument("root_name")
def main(root_name: str) -> None:
    socket_path = _api_socket_path(root_name)
    if not is_socket_answering(socket_path):
        write_stdout_line(
            f"No Imbue Studio is answering at {socket_path}, so there is nothing to ask to stop workspaces."
        )
        return
    with httpx2.Client(
        transport=httpx2.HTTPTransport(uds=str(socket_path)),
        base_url="http://localhost/api/v1/desktop",
        timeout=_STOP_TIMEOUT_SECONDS,
    ) as client:
        running = client.get("/running-workspaces").raise_for_status().json()["running"]
        if not running:
            write_stdout_line("No workspaces are running on this computer.")
            return
        write_stdout_line("Stopping workspaces: " + ", ".join(workspace["name"] for workspace in running))
        stop_response = client.post("/stop-hosts", params=[("agent_id", workspace["id"]) for workspace in running])
        still_running = stop_response.raise_for_status().json()["still_running"]
        if still_running:
            raise click.ClickException("Still running: " + ", ".join(workspace["name"] for workspace in still_running))
        client.post("/state-container/stop").raise_for_status()


if __name__ == "__main__":
    main()
