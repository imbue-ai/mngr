"""Ask a running Imbue Studio to stop the workspaces running on this computer.

``just minds-stop`` runs this before it quits the app. A quit by signal skips the
question the app asks at an interactive quit, so nothing else would stop them.
The routes are the ones that question's "Quit and stop workspaces" uses.

    uv run python apps/minds/scripts/stop_local_workspaces.py minds-dev-<name>

Exits non-zero when a workspace is still running afterwards.
"""

from typing import Final

import click
import httpx2

from imbue.minds.desktop_client.api_socket import is_socket_answering
from imbue.minds.desktop_client.api_socket import resolve_app_socket_path
from imbue.minds.utils.output import write_stdout_line

# Matches WORKSPACE_COMMAND_TIMEOUT_MS, the wait the app gives the same requests at an interactive quit.
_STOP_TIMEOUT_SECONDS: Final[float] = 150.0


@click.command()
@click.argument("root_name")
def main(root_name: str) -> None:
    socket_path = resolve_app_socket_path(root_name)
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
