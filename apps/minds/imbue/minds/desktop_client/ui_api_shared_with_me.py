"""/ui/api routes for what the backend does about the workspaces shared with the window's account.

The app's page reads the connector's listing, records the account's responses,
and keeps the account's own entries (verdicts, pasted links) itself, through
the connector pass-through (``frontend/src/platform/connector/sharedWithMe.ts``).
These routes are what a page cannot do there, each scoped to the window's
account (``?account=<user id>``), which must be signed in here:

- ``refresh`` reads the account's listing and entries again into the backend's
  own copy (``shared_with_me_store.py``), which the workspaces frame and the
  trust gate (``shared_with_me_gate.py``) read. The page calls it after every
  change it makes.
- ``handoff`` mints the redeem URL of the reverse device handoff
  (specs/shared-with-me/spec.md, 4.8): the window's frame has no session on the
  accounts origin, so it is navigated to that URL, which signs the window's
  account partition in and sends the frame on to the share. The code it
  carries is single-use and expires in a minute.
- ``link-check`` asks a pasted link's address whether it is a shared
  workspace: the share gateway answers its health route to a page of the
  accounts origin alone, so the backend asks in the window's place.
"""

import json
from collections.abc import Callable
from datetime import datetime
from datetime import timezone
from typing import Final
from urllib.parse import urlencode

import httpx2
from flask import Blueprint
from flask import Response
from flask import request
from loguru import logger
from pydantic import Field
from pydantic import ValidationError

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.pure import pure
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudCli
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudCliError
from imbue.minds.desktop_client.responses import make_json_error_response
from imbue.minds.desktop_client.responses import make_response
from imbue.minds.desktop_client.session_store import AccountSession
from imbue.minds.desktop_client.shared_with_me_store import SharedWithMeStore
from imbue.minds.desktop_client.shared_with_me_store import normalize_manual_link
from imbue.minds.desktop_client.sharing_handler import probe_share_origin
from imbue.minds.desktop_client.state import get_state
from imbue.minds.desktop_client.ui_account_scope import ACCOUNT_QUERY_PARAMETER
from imbue.minds.desktop_client.ui_auth import is_ui_request_authenticated

# The redeem page of the reverse device handoff, on the accounts origin (connector 4.8).
REDEEM_SESSION_PATH: Final[str] = "/accounts/session"
# The gateway's health route on every shared origin: how a pasted link is checked.
_SHARE_HEALTH_PATH: Final[str] = "/_health"
# The gateway answers a probe without a gateway session with a bare 204, and with 200 and detail otherwise.
_SHARE_HEALTH_ALIVE_STATUS_CODES: Final[frozenset[int]] = frozenset({200, 204})
# The endpoint-name prefix of every route here, which the trust gate
# (shared_with_me_gate.py) exempts: these routes act on shared rows by design.
SHARED_WITH_ME_ENDPOINT_PREFIX: Final[str] = "shared_with_me_"
_HTTPS_PREFIX: Final[str] = "https://"


class SharedLinkRequest(FrozenModel):
    """Body of the ``handoff`` and ``link-check`` routes: the share link the request is about."""

    link: str = Field(min_length=1, description="An https link of a shared workspace")


@pure
def redeem_session_url(accounts_origin: str, code: str, next_url: str) -> str:
    return f"{accounts_origin.rstrip('/')}{REDEEM_SESSION_PATH}?{urlencode({'code': code, 'next': next_url})}"


def _json(payload: object, status_code: int) -> Response:
    return make_response(content=json.dumps(payload), status_code=status_code, media_type="application/json")


class _AccountScope(FrozenModel):
    """What every route resolves first: the signed-in account the window is for."""

    account: AccountSession = Field(description="The window's account, signed in here")

    @property
    def user_id(self) -> str:
        return str(self.account.user_id)

    @property
    def account_email(self) -> str:
        return str(self.account.email)


def _account_scope() -> _AccountScope | Response:
    """The window's signed-in account, or the refusal to answer with."""
    if not is_ui_request_authenticated():
        return make_json_error_response("Not authenticated", 401)
    account_id = request.args.get(ACCOUNT_QUERY_PARAMETER, "")
    session_store = get_state().session_store
    account = session_store.get_session(account_id) if session_store is not None and account_id else None
    if account is None:
        return make_json_error_response(
            "The window's account is not signed in here", 409, code="account_not_signed_in"
        )
    return _AccountScope(account=account)


def _unconfigured_response() -> Response:
    return make_json_error_response("Imbue Cloud is not configured on this app", 503)


def _link_of_request() -> str | None:
    """The link the request's body names, or None when it names none."""
    try:
        return SharedLinkRequest.model_validate(request.get_json(silent=True, force=True) or {}).link
    except ValidationError:
        return None


def _handle_refresh() -> Response:
    """Read the account's entries and listing again, so the frame and the gate see what the page just changed."""
    scope = _account_scope()
    if isinstance(scope, Response):
        return scope
    store: SharedWithMeStore | None = get_state().shared_with_me_store
    if store is None or get_state().imbue_cloud_cli is None:
        return _unconfigured_response()
    store.sync_documents(scope.user_id, scope.account_email)
    if not store.refresh(scope.user_id, scope.account_email, datetime.now(timezone.utc)):
        return make_json_error_response("Could not fetch what is shared with you; the last listing is kept", 502)
    cache = store.read_cache(scope.user_id)
    return _json(
        {"account_id": scope.user_id, "fetched_at": cache.fetched_at.isoformat() if cache is not None else None},
        200,
    )


def _handle_handoff() -> Response:
    """Answer the redeem URL that signs the window's partition in on its way to the link (None when none was minted)."""
    scope = _account_scope()
    if isinstance(scope, Response):
        return scope
    link = _link_of_request()
    if link is None or not link.lower().startswith(_HTTPS_PREFIX):
        return make_json_error_response("link must be an https link", 400)
    return _json({"redeem_url": _redeem_url_or_none(get_state().imbue_cloud_cli, scope.account, link)}, 200)


def _redeem_url_or_none(cli: ImbueCloudCli | None, account: AccountSession, link: str) -> str | None:
    """The reverse handoff's redeem URL for the link; None when the code could not be minted (the shell may still try)."""
    client_env_config = get_state().client_env_config
    if cli is None or client_env_config is None:
        logger.debug("Opening {} without a partition sign-in: this app has no connector transport or env config", link)
        return None
    try:
        minted = cli.mint_browser_session_code(account=str(account.email))
    except ImbueCloudCliError as exc:
        logger.warning("Could not mint a browser session code for {}: {}", account.email, exc)
        return None
    return redeem_session_url(client_env_config.accounts_origin_url(), minted.code, link)


def _probe_share_health(http_client: httpx2.Client, link: str) -> bool:
    """Whether the origin answers the share gateway's health route (so the link is a shared workspace's)."""
    return probe_share_origin(http_client, f"{link.rstrip('/')}{_SHARE_HEALTH_PATH}", _SHARE_HEALTH_ALIVE_STATUS_CODES)


def _handle_link_check() -> Response:
    """Say whether a pasted link's address is a shared workspace that answers now."""
    scope = _account_scope()
    if isinstance(scope, Response):
        return scope
    raw_link = _link_of_request()
    link = normalize_manual_link(raw_link) if raw_link is not None else None
    if link is None:
        return make_json_error_response("Paste the https link of a shared workspace", 400, code="not_a_link")
    http_client = get_state().http_client
    if http_client is None:
        return make_json_error_response("This app cannot check pasted links", 503)
    return _json({"is_share": _probe_share_health(http_client, link)}, 200)


def register_shared_with_me_routes(blueprint: Blueprint) -> None:
    """Register this area's /ui/api routes on the shared /ui blueprint, each endpoint named under the gate's exemption prefix."""
    rules: list[tuple[str, str, Callable[..., Response]]] = [
        ("/api/shared-with-me/refresh", "refresh", _handle_refresh),
        ("/api/shared-with-me/handoff", "handoff", _handle_handoff),
        ("/api/shared-with-me/link-check", "link_check", _handle_link_check),
    ]
    for rule, name, view_func in rules:
        blueprint.add_url_rule(
            rule, endpoint=f"{SHARED_WITH_ME_ENDPOINT_PREFIX}{name}", view_func=view_func, methods=["POST"]
        )
