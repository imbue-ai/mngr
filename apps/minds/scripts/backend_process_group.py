"""Print the process group of the Imbue Studio backend a launch started, as the env's ``app.json`` names it.

``just minds-stop`` waits on this group: Electron runs the backend as the leader of a group of its own, which the
recipe's walk of its own process group does not reach.

    uv run python apps/minds/scripts/backend_process_group.py minds-dev-<name> <pid of the launching process>

Prints nothing when the record names no backend that the launching process started.
"""

import click
import psutil

from imbue.minds.bootstrap import MindsPathRole
from imbue.minds.bootstrap import minds_dir_for_role
from imbue.minds.desktop_client.app_record import app_record_path
from imbue.minds.desktop_client.app_record import find_launched_backend_process_group
from imbue.minds.utils.output import write_stdout_line


@click.command()
@click.argument("root_name")
@click.argument("launcher_pid", type=int)
def main(root_name: str, launcher_pid: int) -> None:
    record_path = app_record_path(minds_dir_for_role(MindsPathRole.STATE, root_name))
    launched_at = psutil.Process(launcher_pid).create_time()
    process_group_id = find_launched_backend_process_group(record_path, launched_at)
    if process_group_id is not None:
        write_stdout_line(str(process_group_id))


if __name__ == "__main__":
    main()
