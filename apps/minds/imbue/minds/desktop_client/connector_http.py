"""Calling the connector over HTTP as one of the accounts signed in on this install.

Most of the desktop reaches the connector by running ``mngr imbue_cloud ...``.
The parts that send the request themselves take the account's access token
from the plugin's own session store, under the active mngr profile. A token
near its expiry is refreshed first, and only through the plugin's
``auth refresh``: SuperTokens revokes a session whose refresh token is used
twice, and the plugin serializes its refreshes under its own lock.
"""

from pathlib import Path

import httpx2
from pydantic import AnyUrl
from pydantic import ConfigDict
from pydantic import Field

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudCli
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudCliError
from imbue.minds.desktop_client.imbue_cloud_cli import is_session_rejected_cli_error
from imbue.minds.errors import MindError
from imbue.mngr_imbue_cloud.config import get_active_profile_dir
from imbue.mngr_imbue_cloud.config import get_sessions_dir
from imbue.mngr_imbue_cloud.connector.client import CLIENT_ID_HEADER
from imbue.mngr_imbue_cloud.connector.client import get_client_identifier
from imbue.mngr_imbue_cloud.connector.session_store import ImbueCloudSessionStore
from imbue.mngr_imbue_cloud.data_types import AuthSession
from imbue.mngr_imbue_cloud.errors import ImbueCloudError
from imbue.mngr_imbue_cloud.primitives import SuperTokensUserId


class ConnectorSessionUnavailableError(MindError):
    """An account's session token could not be read from the plugin's store, or could not be refreshed."""


class ConnectorSessionRejectedError(ConnectorSessionUnavailableError):
    """The connector refused to refresh an account's session: its sign-in is no longer accepted."""


class ConnectorHttpRoute(FrozenModel):
    """How the desktop reaches the connector over HTTP as one of its accounts: where it is, and where the tokens are."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    connector_url: AnyUrl = Field(description="Base URL of the remote_service_connector")
    mngr_host_dir: Path = Field(description="The mngr host dir whose active profile holds the sessions")
    imbue_cloud_cli: ImbueCloudCli | None = Field(
        default=None, description="Refreshes a near-expiry session token; None leaves the token as it is"
    )
    transport: httpx2.BaseTransport | None = Field(
        default=None, description="httpx2 transport override; tests inject an httpx2.MockTransport"
    )


def _plugin_session_store(mngr_host_dir: Path) -> ImbueCloudSessionStore:
    try:
        profile_dir = get_active_profile_dir(mngr_host_dir)
    except ImbueCloudError as e:
        raise ConnectorSessionUnavailableError(f"no mngr profile holds a session yet: {e}") from e
    return ImbueCloudSessionStore(sessions_dir=get_sessions_dir(profile_dir))


def load_connector_session_with_live_token(
    mngr_host_dir: Path,
    # Refreshes a near-expiry token; None leaves the token as it is.
    imbue_cloud_cli: ImbueCloudCli | None,
    user_id: str,
) -> AuthSession:
    """The account's session, refreshed first when its token is about to expire.

    Raises ConnectorSessionUnavailableError when there is no session, or its token could not be refreshed;
    the refusal of a refresh is its subclass ConnectorSessionRejectedError.
    """
    store = _plugin_session_store(mngr_host_dir)
    typed_user_id = SuperTokensUserId(user_id)
    session = store.load_by_user_id(typed_user_id)
    if session is None:
        raise ConnectorSessionUnavailableError(f"no session is signed in for account {user_id}")
    if imbue_cloud_cli is None or not store.is_access_token_near_expiry(session):
        return session
    try:
        imbue_cloud_cli.auth_refresh(str(session.email))
    except ImbueCloudCliError as e:
        if is_session_rejected_cli_error(e):
            raise ConnectorSessionRejectedError(
                f"Imbue Cloud refused to refresh the session for account {user_id}: {e}"
            ) from e
        raise ConnectorSessionUnavailableError(f"could not refresh the session for account {user_id}: {e}") from e
    refreshed = store.load_by_user_id(typed_user_id)
    if refreshed is None:
        raise ConnectorSessionUnavailableError(f"the session for account {user_id} went away while refreshing")
    return refreshed


def connector_request_headers(session: AuthSession) -> dict[str, str]:
    """What every request this desktop sends the connector for an account carries: its build and the account's token."""
    identifier = get_client_identifier()
    return {
        CLIENT_ID_HEADER: identifier,
        "User-Agent": identifier,
        "Authorization": f"Bearer {session.access_token.get_secret_value()}",
    }
