"""Workspace AI keys: which account a workspace's key belongs to, and the credentials a key is pasted as.

The workspace's in-UI sign-in flow links to the desktop client's mint page
(``/settings/ai-keys?workspace=<workspace_id>``; the machine's host id is also
accepted while in-workspace deep links transition) when the user picks "Sign in
with Imbue". Records are keyed by workspace id, so the owning account is
resolved from the workspace-record store (association IS record existence).
With no associated account the page errors and points the user at the
workspace's settings page to associate one.

The page creates the key itself, on the connector, under the account resolved
here, and writes the env-var-style credential blob (``ANTHROPIC_BASE_URL`` +
``ANTHROPIC_API_KEY``) for pasting back into the workspace's sign-in flow. Key
listing/revocation stays a CLI concern
(``mngr imbue_cloud keys litellm list/delete``).
"""

from pydantic import Field

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.pure import pure
from imbue.minds.desktop_client.session_store import MultiAccountSessionStore
from imbue.minds.desktop_client.workspace_record_store import RECORD_STATE_ACTIVE
from imbue.minds.desktop_client.workspace_record_store import WorkspaceRecordStore


class ResolvedWorkspaceAccount(FrozenModel):
    """The owning account (and display name) resolved for a workspace coordinate."""

    user_id: str = Field(description="The owning account's user id")
    account_email: str = Field(description="The owning account's email")
    workspace_id: str = Field(description="The workspace's id (the record's key)")
    workspace_display_name: str = Field(description="The workspace's display name (falls back to its id)")


def resolve_workspace_account(
    workspace_coordinate: str,
    record_store: WorkspaceRecordStore | None,
    session_store: MultiAccountSessionStore | None,
) -> ResolvedWorkspaceAccount | None:
    """Resolve the account owning the workspace named by ``workspace_coordinate``.

    The coordinate is the workspace id; a machine's host id is also accepted
    (in-workspace deep links from templates that predate workspace ids) and
    resolves through the record's host column. Association IS record
    existence: a workspace belongs to the account whose replica holds its
    ACTIVE record. Returns None when no account is associated (or the record
    store is unavailable).
    """
    if record_store is None or session_store is None:
        return None
    for user_id, records in record_store.list_all_records().items():
        for record in records:
            is_match = workspace_coordinate in (record.agent_id, record.host_id)
            if is_match and record.state == RECORD_STATE_ACTIVE:
                account_email = session_store.get_account_email(user_id)
                if not account_email:
                    continue
                return ResolvedWorkspaceAccount(
                    user_id=user_id,
                    account_email=account_email,
                    workspace_id=record.agent_id,
                    workspace_display_name=record.display_name or record.agent_id,
                )
    return None


@pure
def build_credential_blob(api_key: str, base_url: str) -> str:
    """Render the env-var-style blob the workspace modal's textarea expects."""
    return f"ANTHROPIC_BASE_URL={base_url}\nANTHROPIC_API_KEY={api_key}\n"
