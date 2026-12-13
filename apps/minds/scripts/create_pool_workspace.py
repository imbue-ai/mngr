"""Create an Imbue Cloud workspace through a running Imbue Studio, from a template checkout, with web access on.

``just minds-create-on-pool`` runs this. Like the create form under ``just minds-start-pool``, it sends the
checkout's path and current branch, which Studio resolves to the identity ``just pool-bake-from-worktree``
stamps into the hosts it bakes, so a host baked from the checkout in that region is adopted; with none,
Studio rebuilds a leased host instead. Web access is turned on as the form's "Enable sharing and web
access" switch does, which the API leaves off.

    uv run python apps/minds/scripts/create_pool_workspace.py minds-dev-<name> <checkout> <REGION> <name>

Exits non-zero when the create fails, or when web access is not on once it is done.
"""

from pathlib import Path
from typing import Final

import click
import httpx2
from pydantic import Field

from imbue.imbue_common.mutable_model import MutableModel
from imbue.minds.desktop_client.agent_creator import AgentCreateAttemptStatus
from imbue.minds.desktop_client.api_models import AccountSummary
from imbue.minds.desktop_client.api_models import AccountsResponse
from imbue.minds.desktop_client.api_models import CreateOperationStatusResponse
from imbue.minds.desktop_client.api_models import CreateWorkspaceRequest
from imbue.minds.desktop_client.api_models import MachineSharingResponse
from imbue.minds.desktop_client.api_models import OperationHandleResponse
from imbue.minds.desktop_client.api_socket import is_socket_answering
from imbue.minds.desktop_client.api_socket import resolve_app_socket_path
from imbue.minds.primitives import LaunchMode
from imbue.minds.utils.output import write_stdout_line
from imbue.mngr.utils.polling import poll_for_value
from imbue.mngr_imbue_cloud.errors import RepoIdentityError
from imbue.mngr_imbue_cloud.repo_identity import resolve_repo_current_branch

_REQUEST_TIMEOUT_SECONDS: Final[float] = 60.0
_POLL_INTERVAL_SECONDS: Final[float] = 5.0
# A create that adopts a baked host takes about 4 minutes; one that rebuilds a leased host can take 20 or more.
_CREATE_TIMEOUT_SECONDS: Final[float] = 45 * 60.0
# Studio turns web access on after it reports the create done, which takes seconds to a minute.
_WEB_ACCESS_TIMEOUT_SECONDS: Final[float] = 5 * 60.0


def _choose_account(accounts: tuple[AccountSummary, ...], account_email: str | None) -> AccountSummary:
    if account_email is not None:
        for account in accounts:
            if account.email == account_email:
                return account
        raise click.ClickException(
            f"{account_email} is not signed in to this Imbue Studio; signed in: "
            + (", ".join(account.email for account in accounts) or "nobody")
        )
    if len(accounts) == 1:
        return accounts[0]
    if not accounts:
        raise click.ClickException("Nobody is signed in to this Imbue Studio; sign in from its window first.")
    raise click.ClickException(
        "Several accounts are signed in; pass --account with one of: "
        + ", ".join(account.email for account in accounts)
    )


def _checked(response: httpx2.Response) -> httpx2.Response:
    if response.is_error:
        raise click.ClickException(
            f"{response.request.method} {response.request.url.path} answered {response.status_code}: {response.text}"
        )
    return response


class _CreateStatusPoller(MutableModel):
    """Reads a create's status, echoing each stage once, as a poll that answers only when the create has ended."""

    last_status_text: str = Field(default="", description="The stage caption most recently echoed")

    def read_finished_status(self, client: httpx2.Client, operation_id: str) -> CreateOperationStatusResponse | None:
        status = CreateOperationStatusResponse.model_validate(
            _checked(client.get(f"/workspaces/operations/create/{operation_id}")).json()
        )
        if status.status_text != self.last_status_text:
            self.last_status_text = status.status_text
            write_stdout_line(f"  {status.status_text}")
        # is_done is true only for a successful create, so a failed one ends the wait by its status.
        if status.is_done or status.status == AgentCreateAttemptStatus.FAILED:
            return status
        return None


def _read_shared_domain(client: httpx2.Client, agent_id: str) -> str | None:
    sharing = MachineSharingResponse.model_validate(_checked(client.get(f"/workspace-sharing/{agent_id}")).json())
    return sharing.workspace_domain if sharing.enabled else None


def _wait_for_create(client: httpx2.Client, operation_id: str) -> str:
    """Wait for the create to end; return the workspace's agent id."""
    poller = _CreateStatusPoller()
    status, _, elapsed = poll_for_value(
        lambda: poller.read_finished_status(client, operation_id), _CREATE_TIMEOUT_SECONDS, _POLL_INTERVAL_SECONDS
    )
    if status is None:
        raise click.ClickException(
            f"The create was not done after {elapsed:.0f}s; follow it in Imbue Studio (operation {operation_id})."
        )
    if status.status == AgentCreateAttemptStatus.FAILED or status.agent_id is None:
        raise click.ClickException(
            f"The create failed: {status.error}. Studio keeps the attempt until it is discarded, from its "
            f"home page or with POST /api/v1/workspaces/create-attempts/{operation_id}/discard."
        )
    return status.agent_id


def _wait_for_web_access(client: httpx2.Client, agent_id: str, socket_path: Path) -> str:
    """Wait for Studio to turn the new workspace's web access on; return the domain it is shared at."""
    workspace_domain, _, elapsed = poll_for_value(
        lambda: _read_shared_domain(client, agent_id), _WEB_ACCESS_TIMEOUT_SECONDS, _POLL_INTERVAL_SECONDS
    )
    if workspace_domain is None:
        raise click.ClickException(
            f"The workspace was created, but web access was not on after {elapsed:.0f}s; Studio's notifications "
            "say why. Turn it on from the workspace's share panel, or with: "
            f"curl -X PUT --unix-socket '{socket_path}' http://localhost/api/v1/workspace-sharing/{agent_id}"
        )
    return workspace_domain


@click.command()
@click.argument("root_name")
@click.argument("template_dir", type=click.Path(exists=True, file_okay=False, resolve_path=True, path_type=Path))
@click.argument("region")
@click.argument("host_name")
@click.option("--account", "account_email", default=None, help="Email of the signed-in account to create under.")
def main(root_name: str, template_dir: Path, region: str, host_name: str, account_email: str | None) -> None:
    socket_path = resolve_app_socket_path(root_name)
    if not is_socket_answering(socket_path):
        raise click.ClickException(
            f"No Imbue Studio is answering at {socket_path}; start one for this env with `just minds-start-pool`."
        )
    try:
        branch = resolve_repo_current_branch(template_dir)
    except RepoIdentityError as e:
        raise click.ClickException(str(e)) from e
    with httpx2.Client(
        transport=httpx2.HTTPTransport(uds=str(socket_path)),
        base_url="http://localhost/api/v1",
        timeout=_REQUEST_TIMEOUT_SECONDS,
    ) as client:
        accounts = AccountsResponse.model_validate(_checked(client.get("/accounts")).json()).accounts
        account = _choose_account(accounts, account_email)
        request = CreateWorkspaceRequest(
            git_url=str(template_dir),
            branch=branch,
            host_name=host_name,
            launch_mode=LaunchMode.IMBUE_CLOUD,
            account_id=account.account_id,
            region=region,
            enable_web_access=True,
        )
        write_stdout_line(f"Creating {host_name} from {template_dir} at {branch} in {region}, as {account.email}")
        handle = OperationHandleResponse.model_validate(
            _checked(client.post("/workspaces", json=request.model_dump(mode="json", exclude_none=True))).json()
        )
        agent_id = _wait_for_create(client, handle.operation_id)
        write_stdout_line(f"Created {host_name} ({agent_id}); waiting for web access")
        workspace_domain = _wait_for_web_access(client, agent_id, socket_path)
        write_stdout_line(f"Web access is on: shared at {workspace_domain}")


if __name__ == "__main__":
    main()
