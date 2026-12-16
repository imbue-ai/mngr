"""`mngr imbue_cloud auth ...` subcommands."""

import base64
import getpass
import hashlib
import html
import http.server
import secrets
import signal
import sys
import threading
import urllib.parse
import webbrowser
from collections.abc import Generator
from collections.abc import Mapping
from contextlib import contextmanager
from enum import auto
from pathlib import Path
from typing import Any
from typing import Final

import click
from loguru import logger

from imbue.imbue_common.enums import UpperCaseStrEnum
from imbue.imbue_common.pure import pure
from imbue.mngr.cli.output_helpers import write_stderr_line
from imbue.mngr_imbue_cloud.cli._common import emit_json
from imbue.mngr_imbue_cloud.cli._common import fail_with_json
from imbue.mngr_imbue_cloud.cli._common import handle_imbue_cloud_errors
from imbue.mngr_imbue_cloud.cli._common import make_connector_client
from imbue.mngr_imbue_cloud.cli._common import make_session_store
from imbue.mngr_imbue_cloud.cli._common import parse_account
from imbue.mngr_imbue_cloud.cli._common import resolve_account_or_active
from imbue.mngr_imbue_cloud.cli._common import resolve_accounts_url
from imbue.mngr_imbue_cloud.connector.auth_helper import force_refresh
from imbue.mngr_imbue_cloud.connector.auth_helper import get_active_token
from imbue.mngr_imbue_cloud.connector.auth_helper import refresh_session_identity
from imbue.mngr_imbue_cloud.connector.client import CONNECTOR_TOO_OLD_REMEDY
from imbue.mngr_imbue_cloud.connector.client import ImbueCloudConnectorClient
from imbue.mngr_imbue_cloud.connector.session_store import ImbueCloudSessionStore
from imbue.mngr_imbue_cloud.connector.session_store import make_session_from_tokens
from imbue.mngr_imbue_cloud.connector.session_store import require_session
from imbue.mngr_imbue_cloud.data_types import AuthSession
from imbue.mngr_imbue_cloud.errors import ImbueCloudAuthError
from imbue.mngr_imbue_cloud.errors import ImbueCloudConnectorError
from imbue.mngr_imbue_cloud.errors import ImbueCloudEmailNotVerifiedError
from imbue.mngr_imbue_cloud.errors import ImbueCloudError
from imbue.mngr_imbue_cloud.primitives import ImbueCloudAccount
from imbue.mngr_imbue_cloud.primitives import SuperTokensUserId
from imbue.mngr_imbue_cloud.wire_types import AuthRawResponse
from imbue.mngr_imbue_cloud.wire_types import BrowserSessionCode

# The browser leg can legitimately take minutes, and the account is created
# partway through it. Embedders that can wait longer pass --listen-timeout.
_DEFAULT_LOGIN_LISTEN_TIMEOUT_SECONDS: Final[float] = 600.0
_LOGIN_CALLBACK_PATH = "/callback"

# The connector's listener lease lasts about 30 seconds; renewing this often
# survives a missed renewal or two.
_LISTENER_LEASE_RENEW_INTERVAL_SECONDS: Final[float] = 10.0

# How long the callback page holds its response for the code exchange to
# finish, so the browser reports the real outcome. Past it the page tells the
# user to return to the app, which shows the result.
_LOGIN_OUTCOME_WAIT_SECONDS: Final[float] = 30.0


@click.group(name="auth")
def auth() -> None:
    """Sign in/out of Imbue Cloud and manage SuperTokens sessions."""


def _make_email_not_verified_error(email: str | None) -> ImbueCloudEmailNotVerifiedError:
    link_clause = f"the link we sent to {email}" if email else "the link in the verification email"
    return ImbueCloudEmailNotVerifiedError(
        f"This account's email is not verified yet. Click {link_clause}, then sign in again.",
        email=email,
    )


def _revoke_minted_session_best_effort(client: ImbueCloudConnectorClient, session: AuthSession) -> None:
    """Revoke a session the connector just minted and this machine is not keeping.

    The session's own token is presented, never one resolved from the store:
    the store holds either nothing for this account or an older session that
    must stay signed in.
    """
    try:
        client.auth_revoke_current_session(session.access_token)
    except ImbueCloudAuthError as exc:
        logger.debug("Could not revoke the unsaved session for {}: {}", session.email, exc)


def _is_minted_session_email_verified(
    client: ImbueCloudConnectorClient,
    response: AuthRawResponse,
    session: AuthSession,
    *,
    is_verified_by_handoff: bool,
) -> bool:
    """Whether the account a freshly minted session belongs to has a verified email.

    A check that cannot be made leaves the answer unknown, so the session is
    revoked and the check's own error propagates.
    """
    if response.needs_email_verification:
        # Only an old connector still reports this (new ones pin it False).
        return False
    if is_verified_by_handoff:
        return True
    try:
        return client.auth_is_email_verified(session.access_token, str(session.email))
    except ImbueCloudError:
        _revoke_minted_session_best_effort(client, session)
        raise


def _session_from_auth_response(
    response: AuthRawResponse,
    expected_account: ImbueCloudAccount | None,
) -> AuthSession:
    """Build the session a successful AuthRawResponse minted, failing the command on any other response.

    When ``expected_account`` is None (the first-time browser-login case), the
    email returned by the auth backend is accepted as-is. When it is set
    (signin / signup with explicit ``--account``), we validate that the
    backend returned the same account and fail otherwise.
    """
    if response.status != "OK":
        fail_with_json(
            response.message or response.status,
            error_class="AuthFailed",
            status=response.status,
            needs_email_verification=response.needs_email_verification,
        )
    user = response.user or {}
    tokens = response.tokens or {}
    user_id_raw = user.get("user_id")
    email_raw = user.get("email")
    access_token = tokens.get("access_token")
    refresh_token = tokens.get("refresh_token")
    if not isinstance(user_id_raw, str) or not isinstance(email_raw, str) or not isinstance(access_token, str):
        fail_with_json("Auth response missing required fields", error_class="AuthFailed")

    account_from_response = ImbueCloudAccount(email_raw)
    if expected_account is not None and account_from_response != expected_account:
        fail_with_json(
            f"Auth backend returned account {account_from_response} but client requested {expected_account}",
            error_class="AuthMismatch",
        )

    display_name_raw = user.get("display_name")
    display_name = display_name_raw if isinstance(display_name_raw, str) else None
    profile_picture_url_raw = user.get("profile_picture_url")
    profile_picture_url = profile_picture_url_raw if isinstance(profile_picture_url_raw, str) else None
    return make_session_from_tokens(
        user_id=SuperTokensUserId(user_id_raw),
        email=account_from_response,
        display_name=display_name,
        access_token=access_token,
        refresh_token=refresh_token if isinstance(refresh_token, str) else None,
        profile_picture_url=profile_picture_url,
    )


def _persist_auth_response(
    response: AuthRawResponse,
    expected_account: ImbueCloudAccount | None,
    store: ImbueCloudSessionStore,
    client: ImbueCloudConnectorClient,
    *,
    # True only for the browser hand-off, where the hosted page and the code
    # exchange already refuse an unverified account; otherwise the connector's
    # is-verified route is asked with the fresh access token.
    is_verified_by_handoff: bool,
) -> dict[str, Any]:
    """Convert a successful AuthRawResponse into a saved session and emit-json payload.

    This is the one place a session is saved, and it saves none for an account
    whose email is unverified: the minted session is revoked best-effort and
    ``ImbueCloudEmailNotVerifiedError`` is raised.
    """
    session = _session_from_auth_response(response, expected_account)
    if not _is_minted_session_email_verified(client, response, session, is_verified_by_handoff=is_verified_by_handoff):
        _revoke_minted_session_best_effort(client, session)
        raise _make_email_not_verified_error(str(session.email))
    store.save(session)
    # Make the most-recently-touched account the active one. This is what
    # users expect when they swap between accounts: ``auth signin --account
    # bob`` then ``mngr create`` should default to bob without an extra
    # ``auth use`` step. Power users who prefer pinning still have
    # ``auth use --account <other>`` to override.
    store.set_active_account(session.email)
    return {
        "user_id": str(session.user_id),
        "email": str(session.email),
        "display_name": session.display_name,
        "profile_picture_url": session.profile_picture_url,
    }


@auth.command(name="signin")
@click.option("--account", required=True, help="Account email")
@click.option("--password", default=None, help="Password (prompts if omitted)")
@click.option("--connector-url", default=None, help="Override connector URL")
@handle_imbue_cloud_errors
def signin(account: str, password: str | None, connector_url: str | None) -> None:
    """Sign in with email + password and persist the session.

    The headless path (tests, SSH sessions, scripts). Interactive users
    normally use ``auth login``, which drives the hosted browser page.

    An account whose email is not verified is not signed in: the command
    saves nothing and fails with ``ImbueCloudEmailNotVerifiedError``.
    """
    parsed_account = parse_account(account)
    if password is None:
        password = getpass.getpass(prompt=f"Password for {parsed_account}: ")
    if not password:
        fail_with_json("Password cannot be empty", error_class="UsageError")
    client = make_connector_client(connector_url)
    store = make_session_store()
    response = client.auth_signin(str(parsed_account), password)
    payload = _persist_auth_response(response, parsed_account, store, client, is_verified_by_handoff=False)
    emit_json(payload)


_MAX_PASSWORD_CONFIRM_ATTEMPTS = 3


def _prompt_password_with_confirmation(parsed_account: ImbueCloudAccount) -> str:
    """Read a password from the TTY twice, verify they match.

    Allows up to ``_MAX_PASSWORD_CONFIRM_ATTEMPTS`` retries on mismatch
    so a typo doesn't ship to the connector. ``--password`` on the CLI
    bypasses this entirely (CI / scripted use cases).
    """
    for attempt in range(_MAX_PASSWORD_CONFIRM_ATTEMPTS):
        first = getpass.getpass(prompt=f"Password for new account {parsed_account}: ")
        if not first:
            fail_with_json("Password cannot be empty", error_class="UsageError")
        confirm = getpass.getpass(prompt="Confirm password: ")
        if first == confirm:
            return first
        remaining = _MAX_PASSWORD_CONFIRM_ATTEMPTS - attempt - 1
        if remaining == 0:
            fail_with_json(
                "Passwords did not match after several attempts",
                error_class="UsageError",
            )
        click.echo(
            f"Passwords did not match. {remaining} attempt(s) remaining.",
            err=True,
        )
    # Unreachable -- the loop either returns or fails out -- but keeps the
    # type checker happy about the return type.
    raise AssertionError("unreachable")


@auth.command(name="signup")
@click.option("--account", required=True, help="Account email")
@click.option(
    "--password",
    default=None,
    help="Password. When omitted, the command prompts twice on the TTY and verifies the two entries match.",
)
@click.option("--connector-url", default=None, help="Override connector URL")
@handle_imbue_cloud_errors
def signup(account: str, password: str | None, connector_url: str | None) -> None:
    """Create an account with email + password.

    The headless path for tests on dev/CI tiers only: production and staging
    refuse account creation through this API (status ``SIGNUP_DISABLED``) --
    create the account with ``auth login`` instead, which drives the hosted
    browser page.

    The emitted ``is_signed_in`` says whether a session was saved. It is false
    for the usual new account, whose email is not verified yet: the account
    exists and the verification email is on its way, but signing in waits for
    the emailed link.
    """
    parsed_account = parse_account(account)
    if password is None:
        password = _prompt_password_with_confirmation(parsed_account)
    elif not password:
        fail_with_json("Password cannot be empty", error_class="UsageError")
    client = make_connector_client(connector_url)
    store = make_session_store()
    response = client.auth_signup(str(parsed_account), password)
    try:
        payload = _persist_auth_response(response, parsed_account, store, client, is_verified_by_handoff=False)
    except ImbueCloudEmailNotVerifiedError:
        unsaved_session = _session_from_auth_response(response, parsed_account)
        emit_json(
            {
                "user_id": str(unsaved_session.user_id),
                "email": str(unsaved_session.email),
                "is_signed_in": False,
                "message": (
                    f"Account created. Click the link in the verification email sent to {parsed_account}, "
                    f"then run `mngr imbue_cloud auth signin --account {parsed_account}`."
                ),
            }
        )
        return
    emit_json({**payload, "is_signed_in": True})


@auth.command(name="signout")
@click.option("--account", default=None, help="Account email (defaults to the active account)")
@click.option(
    "--all-devices",
    is_flag=True,
    default=False,
    help="Revoke EVERY session for this account (other devices and the browser), not just this machine's.",
)
@click.option("--connector-url", default=None, help="Override connector URL")
@handle_imbue_cloud_errors
def signout(account: str | None, all_devices: bool, connector_url: str | None) -> None:
    """Revoke this machine's SuperTokens session and remove the local tokens.

    Only the local device's session is revoked by default -- the account's
    browser session and other devices stay signed in (use ``--all-devices``
    to revoke everything).

    The local tokens are removed even when the connector cannot be reached;
    the emitted ``server_session_revoked`` field reports whether the
    server-side revocation actually happened. ``--all-devices`` instead fails
    outright when the revocation does not land (killing every other session
    is its whole point), keeping the local session so a retry can still
    revoke.
    """
    store = make_session_store()
    parsed_account = resolve_account_or_active(store, account)
    session = store.load_by_account(parsed_account)
    if session is None:
        emit_json({"removed": False, "reason": "no session"})
        return
    client = make_connector_client(connector_url)
    server_revoked = _revoke_server_sessions(store, client, parsed_account, session, all_devices=all_devices)
    store.delete_by_account(parsed_account)
    if not server_revoked:
        write_stderr_line(
            "Warning: the connector could not be reached to revoke the server-side session; "
            "only the local tokens were removed."
        )
    emit_json(
        {
            "removed": True,
            "user_id": str(session.user_id),
            "email": str(session.email),
            "server_session_revoked": server_revoked,
        }
    )


def _revoke_server_sessions(
    store: ImbueCloudSessionStore,
    client: ImbueCloudConnectorClient,
    account: ImbueCloudAccount,
    session: AuthSession,
    *,
    all_devices: bool,
) -> bool:
    """Revoke the account's server-side session(s) with a fresh access token.

    The stored access token may have expired since the last authenticated
    call; the revoke endpoints answer 401 to an expired token and the client
    treats 401 as "already revoked", which would silently skip the revocation
    (worst for ``--all-devices``, whose whole point is killing every other
    session). Refreshing first makes the revoke real; when the refresh itself
    fails the session is already dead server-side, so falling back to the
    stored token keeps the 401-as-already-revoked treatment truthful.

    Returns whether the server-side revocation happened. The client already
    treats a 401 revoke answer as success (the session was dead), so an
    ``ImbueCloudAuthError`` here means the revocation did NOT land: the
    connector was unreachable or answered a server error. The refresh reports
    those two outcomes as ``ImbueCloudConnectorError``, and the stored token is
    used for the revoke attempt in that case too. For
    ``--all-devices`` that failure propagates -- reporting "all sessions
    revoked" when none were is dangerous (e.g. after a device compromise) --
    while the default single-device sign-out returns ``False`` so the caller
    can still drop the local tokens (signing out must work offline) and
    report the failure.
    """
    try:
        access_token = get_active_token(store, client, account)
    except (ImbueCloudAuthError, ImbueCloudConnectorError):
        access_token = session.access_token
    try:
        if all_devices:
            client.auth_revoke_session(access_token)
        else:
            client.auth_revoke_current_session(access_token)
    except ImbueCloudAuthError:
        if all_devices:
            raise
        return False
    return True


@auth.command(name="list")
@handle_imbue_cloud_errors
def list_accounts() -> None:
    """Emit one JSON object per signed-in account.

    Each entry contains ``user_id``, ``email``, ``display_name``,
    ``profile_picture_url``, and ``is_active`` (whether this account is the one ``auth use`` /
    ``auth signin`` last marked active). Used by minds to source account
    identity (account chips, the workspace<->account dropdown, the
    bootstrap reconciliation) without keeping its own on-disk copy.

    Accounts whose session file is missing or unreadable are skipped
    silently -- callers should treat the output as the authoritative
    list of "currently signed in".
    """
    store = make_session_store()
    active = store.get_active_account()
    accounts: list[dict[str, Any]] = []
    for email in store.list_accounts():
        session = store.load_by_account(email)
        if session is None:
            continue
        accounts.append(
            {
                "user_id": str(session.user_id),
                "email": str(session.email),
                "display_name": session.display_name,
                "profile_picture_url": session.profile_picture_url,
                "is_active": active == email,
            }
        )
    emit_json(accounts)


@auth.command(name="status")
@click.option(
    "--account",
    default=None,
    help="Account email (defaults to the active account; pass to query a different signed-in account).",
)
@handle_imbue_cloud_errors
def status(account: str | None) -> None:
    """Print whether a session is on disk for an account.

    With no ``--account``, returns status for the active account (set via
    ``auth use``, or by the most recent signin). When no account can be
    resolved, lists known signed-in accounts so the user can pick one.
    """
    store = make_session_store()
    parsed_account = resolve_account_or_active(store, account)
    session = store.load_by_account(parsed_account)
    active = store.get_active_account()
    if session is None:
        emit_json({"signed_in": False, "email": str(parsed_account), "is_active": active == parsed_account})
        return
    near_expiry = store.is_access_token_near_expiry(session)
    emit_json(
        {
            "signed_in": True,
            "user_id": str(session.user_id),
            "email": str(session.email),
            "display_name": session.display_name,
            "profile_picture_url": session.profile_picture_url,
            "access_token_expires_at": session.access_token_expires_at,
            "near_expiry": near_expiry,
            "has_refresh_token": session.refresh_token is not None,
            "is_active": active == session.email,
        }
    )


@auth.command(name="use")
@click.option(
    "--account",
    required=True,
    help=(
        "Account email to mark as active. Must already be signed in (run `mngr "
        "imbue_cloud auth signin --account <email>` first)."
    ),
)
@handle_imbue_cloud_errors
def use(account: str) -> None:
    """Pin ``account`` as the active imbue_cloud account.

    The default ``[providers.imbue_cloud]`` provider instance and any
    ``mngr imbue_cloud ...`` sub-command that omits ``--account`` resolve
    to this account. Persists across mngr invocations until explicitly
    changed (or the account signs out).
    """
    parsed_account = parse_account(account)
    store = make_session_store()
    store.set_active_account(parsed_account)
    emit_json({"active_account": str(parsed_account)})


@auth.command(name="refresh")
@click.option("--account", default=None, help="Account email (defaults to the active account)")
@click.option("--connector-url", default=None, help="Override connector URL")
@handle_imbue_cloud_errors
def refresh(account: str | None, connector_url: str | None) -> None:
    """Force a token refresh now.

    Unconditionally calls the connector's refresh endpoint and rotates the
    persisted access + refresh tokens. Useful for verifying refresh works
    before tokens are near expiry. Authed CLI subcommands rotate
    transparently when the cached token is near expiry, so manual
    invocations of this command are normally unnecessary.
    """
    store = make_session_store()
    parsed_account = resolve_account_or_active(store, account)
    client = make_connector_client(connector_url)
    previous = store.load_by_account(parsed_account)
    refreshed_session = force_refresh(store, client, parsed_account)
    emit_json(
        {
            "user_id": str(refreshed_session.user_id),
            "email": str(refreshed_session.email),
            "access_token_expires_at": refreshed_session.access_token_expires_at,
            "previous_access_token_expires_at": (previous.access_token_expires_at if previous is not None else None),
            "refreshed": True,
        }
    )


@auth.command(name="refresh-identity")
@click.option("--account", default=None, help="Account email (defaults to the active account)")
@click.option("--connector-url", default=None, help="Override connector URL")
@handle_imbue_cloud_errors
def refresh_identity(account: str | None, connector_url: str | None) -> None:
    """Bring the saved session's display name and profile picture up to date.

    Reads the account's identity record from the connector and saves the
    session again only when the name or the picture differs, which
    ``is_changed`` reports. The tokens, the email and the active account are
    left as they are.
    """
    store = make_session_store()
    parsed_account = resolve_account_or_active(store, account)
    client = make_connector_client(connector_url)
    refreshed = refresh_session_identity(store, client, parsed_account)
    emit_json(
        {
            "user_id": str(refreshed.session.user_id),
            "email": str(refreshed.session.email),
            "display_name": refreshed.session.display_name,
            "profile_picture_url": refreshed.session.profile_picture_url,
            "is_changed": refreshed.is_changed,
        }
    )


# Browser-based login (the hosted accounts surface + loopback handoff)


class _LoginPageOutcome(UpperCaseStrEnum):
    """What the loopback callback page tells the browser about the sign-in."""

    SIGNED_IN = auto()
    EMAIL_NOT_VERIFIED = auto()
    FAILED = auto()
    PENDING = auto()


class _CallbackCaptureBox:
    """Thread-safe handoff between the loopback callback handler and the login command.

    The handler records the callback's query params, then waits for the
    command to publish how the sign-in ended, so the page it serves reports
    the real outcome instead of claiming success before the code exchange.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._params: dict[str, str] | None = None
        self._outcome: _LoginPageOutcome | None = None
        self._callback_received = threading.Event()
        self._outcome_published = threading.Event()

    def set(self, params: dict[str, str]) -> None:
        with self._lock:
            self._params = dict(params)
        self._callback_received.set()

    def get(self) -> dict[str, str] | None:
        with self._lock:
            return None if self._params is None else dict(self._params)

    def wait_for_callback(self, timeout_seconds: float) -> dict[str, str] | None:
        self._callback_received.wait(timeout_seconds)
        return self.get()

    def publish_outcome(self, outcome: _LoginPageOutcome) -> None:
        """Record how the sign-in ended; only the first published outcome counts."""
        with self._lock:
            if self._outcome is None:
                self._outcome = outcome
        self._outcome_published.set()

    def wait_for_outcome(self, timeout_seconds: float) -> _LoginPageOutcome:
        self._outcome_published.wait(timeout_seconds)
        with self._lock:
            return self._outcome or _LoginPageOutcome.PENDING


# Inline styles for the login result page: it is served from a localhost
# listener with no other assets, so everything must be self-contained.
_LOGIN_RESULT_PAGE_STYLE = (
    "html,body{height:100%;margin:0}"
    "body{display:flex;align-items:center;justify-content:center;text-align:center;"
    'font-family:system-ui,-apple-system,"Segoe UI",sans-serif;'
    "background:#faf8f2;color:#492222}"
    "main{padding:2rem;max-width:26rem}"
    "h1{font-size:1.6rem;font-weight:600;margin:0 0 0.6rem}"
    "h1.verify{font-size:2.6rem;line-height:1.1;margin:1.5rem 0 1rem}"
    "p{margin:0;font-size:1rem;line-height:1.25}"
    ".message{margin:1.75rem 0 1.25rem}"
    ".verify-detail{margin:0 0 0.5rem}"
    ".verify-detail+.verify-detail{margin-bottom:1.5rem}"
    "a{color:inherit}"
    "@media (prefers-color-scheme:dark){body{background:#492222;color:#e9ecd9}}"
)

# The Imbue Studio wordmark, inlined because the page ships no assets: the
# drawing apps/minds ships as studio-wordmark.svg, with its outline filling with
# currentColor so the mark follows the page's text color in both themes.
_STUDIO_WORDMARK_SVG = (
    '<svg width="150" height="43" viewBox="0 0 1920 550.534" fill="none" xmlns="http://www.w3.org/2000/svg">'
    '<path d="M255.954 298.088C255.335 322.256 312.965 343.325 340.231 391.041C345.188 399.716 349.526 399.096 351.385 389.182C361.92 348.283 386.087 311.102 387.327 276.4C387.946 257.19 376.172 243.557 363.159 229.304C360.68 225.586 356.343 227.445 354.484 231.163C332.795 268.344 257.813 255.95 255.954 298.088ZM1518.86 459.825C1505.85 513.737 1456.9 552.158 1403.6 548.44C1365.18 545.961 1323.05 518.695 1312.51 464.163C1307.55 441.854 1299.5 441.854 1290.2 462.304C1259.84 534.807 1169.36 547.82 1134.04 548.44C1042.95 547.82 966.109 513.737 943.181 454.248C938.223 439.995 933.885 439.995 927.689 453.628C917.154 478.416 906 490.19 884.311 506.921C814.287 561.453 653.79 571.368 597.399 498.865C541.627 425.743 568.893 276.4 577.569 236.74C579.428 225.586 570.133 221.868 560.837 228.065C544.106 240.458 523.656 262.767 523.037 290.033C521.797 327.214 548.444 368.732 546.585 426.982C544.726 487.091 534.191 547.82 434.422 547.82C381.749 547.82 364.398 496.386 358.821 467.881C356.962 456.727 350.146 457.346 345.808 467.881C327.218 516.216 239.223 547.82 158.045 547.82C96.6962 547.82 -1.83311 529.849 0.0259303 475.937C1.88497 423.264 113.428 431.32 114.667 391.041C115.906 355.099 58.8956 285.695 60.7547 227.445C63.2334 167.336 116.526 123.958 198.944 123.958C253.476 123.958 300.571 146.886 332.175 169.195C335.273 171.674 338.372 170.434 340.231 167.336C358.821 138.211 424.507 155.562 453.013 64.4687C473.462 -3.07653 498.869 0.0218799 513.122 0.0218799C527.994 0.0218799 550.303 6.21869 554.641 57.0325C558.359 102.889 580.047 145.647 646.973 142.549C666.183 141.309 705.843 140.689 713.279 209.474C720.715 272.062 715.138 369.971 745.502 373.69C774.008 376.788 777.726 326.594 784.542 292.511C790.739 257.19 788.26 149.365 840.933 145.027C913.436 138.83 932.646 200.799 938.223 270.823C940.082 283.216 948.758 283.836 951.856 273.301C977.263 187.785 1029.94 154.322 1147.68 141.929C1247.44 131.394 1180.52 0.641561 1280.91 0.641561C1374.48 0.641561 1329.24 209.474 1326.76 265.245C1326.14 281.357 1334.82 281.357 1338.54 268.963C1349.07 233.642 1380.06 198.32 1401.74 179.11C1414.76 167.955 1420.33 154.322 1402.98 138.211C1385.63 123.958 1368.28 97.3118 1378.2 62.6097C1393.07 16.1336 1476.73 -16.0898 1514.53 19.8517C1550.47 54.5538 1524.44 104.748 1494.7 130.775C1463.71 158.041 1487.26 172.913 1501.51 189.644C1518.24 209.474 1526.3 223.107 1531.26 266.485C1532.5 278.878 1536.84 280.118 1541.17 268.344C1572.78 183.447 1652.72 131.394 1741.95 131.394C1858.45 131.394 1924.14 203.897 1919.8 316.059C1914.84 459.206 1828.09 547.82 1706.01 547.82C1632.27 547.82 1559.76 509.4 1540.55 459.825C1533.12 440.615 1525.68 436.897 1518.86 459.825ZM1134.66 294.99C1109.87 294.99 1093.14 316.059 1092.52 335.889C1091.9 353.86 1103.68 377.408 1126.61 377.408C1149.53 377.408 1168.12 357.578 1169.36 331.551C1169.98 312.961 1160.07 294.99 1134.66 294.99ZM1732.03 294.99C1707.25 294.99 1690.52 316.059 1689.9 335.889C1689.28 353.86 1701.05 377.408 1723.98 377.408C1746.91 377.408 1765.5 357.578 1766.74 331.551C1767.36 312.961 1757.44 294.99 1732.03 294.99Z" fill="currentColor"/>'
    "</svg>"
)


_TERMINAL_PAGE_BODY_BY_OUTCOME: Final[dict[_LoginPageOutcome, str]] = {
    _LoginPageOutcome.SIGNED_IN: "<h1>You are signed in</h1><p>You can close this tab and return to your terminal.</p>",
    _LoginPageOutcome.FAILED: "<h1>Sign-in did not finish</h1><p>Return to your terminal for details.</p>",
    _LoginPageOutcome.PENDING: "<h1>Almost done</h1><p>Return to your terminal to finish signing in.</p>",
}

_APP_PAGE_MESSAGE_BY_OUTCOME: Final[dict[_LoginPageOutcome, str]] = {
    _LoginPageOutcome.SIGNED_IN: "You're in! Feel free to close this tab.",
    _LoginPageOutcome.FAILED: "Sign-in didn't finish. Go back to the app and click Try again.",
    _LoginPageOutcome.PENDING: "Almost done. Go back to the app to finish signing in.",
}


def _verification_reminder_html(unverified_email: str | None, manage_url: str) -> str:
    """The page body for a sign-in refused because the account's email is unverified.

    Clicking the emailed link is the only way to sign in, so the heading is
    deliberately oversized.

    The resend link goes to the hosted account page because this page's
    listener closes once the sign-in settles, so it cannot serve a send itself.
    """
    address_html = (
        f"You must verify your address: {html.escape(unverified_email)}"
        if unverified_email
        else "You must verify your email address"
    )
    manage_href = html.escape(manage_url, quote=True)
    return (
        '<h1 class="verify">Click the email verification link</h1>'
        f'<p class="verify-detail">{address_html}</p>'
        '<p class="verify-detail">Check your spam folder</p>'
        f'<p class="verify-detail"><a href="{manage_href}" target="_blank" rel="noopener">Send the email again</a></p>'
    )


def _login_result_page(
    success_redirect_url: str | None,
    outcome: _LoginPageOutcome,
    callback_email: str | None,
    manage_url: str,
) -> bytes:
    """Build the HTML the callback listener serves to the browser for a sign-in outcome.

    With a redirect URL, the page offers a link to it -- the minds desktop
    app passes its imbue-studio:// deeplink so a click hands focus back to the app;
    since that flow is minds-driven (nothing else passes the option today),
    the page carries the Imbue Studio wordmark. Deliberately a link rather than an
    automatic navigation: the click is a user gesture, so browsers show
    their open-external-app prompt at a moment the user chose instead of
    unprompted on page load.

    A sign-in refused for an unverified email shows the verification reminder
    in place of its outcome's message. ``callback_email`` is the address the
    callback named, if any; only the reminder shows it.
    """
    is_reminder = outcome == _LoginPageOutcome.EMAIL_NOT_VERIFIED
    if success_redirect_url is None:
        if is_reminder:
            body_html = _verification_reminder_html(callback_email, manage_url) + (
                "<p>Then sign in again from your terminal.</p>"
            )
        else:
            body_html = _TERMINAL_PAGE_BODY_BY_OUTCOME[outcome]
    else:
        href = html.escape(success_redirect_url, quote=True)
        if is_reminder:
            outcome_html = _verification_reminder_html(callback_email, manage_url)
        else:
            outcome_html = f'<p class="message">{html.escape(_APP_PAGE_MESSAGE_BY_OUTCOME[outcome])}</p>'
        body_html = _STUDIO_WORDMARK_SVG + outcome_html + f'<p><a href="{href}">Open app</a></p>'
    page = (
        "<!DOCTYPE html><html><head><title>Imbue Cloud sign-in</title>"
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<style>{_LOGIN_RESULT_PAGE_STYLE}</style></head>"
        f"<body><main>{body_html}</main></body></html>"
    )
    return page.encode("utf-8")


@pure
def _active_workspace_count_from_callback(params: Mapping[str, str]) -> int | None:
    """How many active workspaces the callback said the account has, or None when it did not say.

    The connector appends ``workspaces`` to the loopback redirect; one that
    predates the parameter, or could not read the count, sends none. A value
    that is not a non-negative integer also reads as not said.
    """
    raw_count = params.get("workspaces")
    if raw_count is None or not (raw_count.isascii() and raw_count.isdigit()):
        return None
    return int(raw_count)


def _make_callback_handler_class(
    box: _CallbackCaptureBox,
    success_redirect_url: str | None,
    outcome_wait_seconds: float,
    manage_url: str,
) -> type[http.server.BaseHTTPRequestHandler]:
    """Build a handler class closed over a specific capture box.

    Closing over the box lets the handler push state without us touching the
    HTTPServer instance's attributes (which would trip the no-getattr ratchet).
    """

    class _LoginCallbackHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            # Silence the default access log; we don't need it.
            return

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            params = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
            # Only the real /callback hit with query params is the callback. Browsers
            # routinely fire secondary GETs (favicon.ico, prefetches, service-worker pings)
            # at the same listener; those must not overwrite the captured params.
            if parsed.path == _LOGIN_CALLBACK_PATH and params:
                box.set(params)
                outcome = box.wait_for_outcome(outcome_wait_seconds)
            else:
                outcome = box.wait_for_outcome(0.0)
            body = _login_result_page(success_redirect_url, outcome, params.get("email") or None, manage_url)
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return _LoginCallbackHandler


def make_pkce_verifier() -> str:
    return secrets.token_urlsafe(48)


def compute_pkce_challenge(code_verifier: str) -> str:
    """The S256 PKCE challenge: base64url(sha256(verifier)) without padding."""
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _ensure_connector_supports_browser_login(client: ImbueCloudConnectorClient) -> None:
    """Fail fast with an actionable error when the connector predates the hosted accounts pages.

    Without this probe, a login against a stale connector opens a 404 page in
    the browser and the CLI hangs until the listen timeout -- the failure has
    to be reported before anything opens.
    """
    if client.supports_browser_login():
        return
    fail_with_json(
        f"The connector at {client.base_url} is too old for browser sign-in "
        f"(it does not serve the hosted accounts pages). {CONNECTOR_TOO_OLD_REMEDY}",
        error_class="AuthFailed",
        status="CONNECTOR_TOO_OLD",
    )


def _bind_callback_listener(
    callback_port: int | None, handler_class: type[http.server.BaseHTTPRequestHandler]
) -> http.server.HTTPServer:
    """Bind the localhost login-callback listener, failing with the structured JSON body.

    Binds directly (port 0 = kernel-assigned) rather than probing for a free
    port with a separate socket and rebinding, which leaves a TOCTOU window
    (the pattern cli/conftest.py warns about). A bind failure (an occupied
    ``--callback-port``, a privileged port) is an OSError, and a
    ``--callback-port`` outside 0-65535 (click's ``type=int`` accepts any
    integer) is an OverflowError from ``socket.bind`` -- neither is an
    ImbueCloudError, so both would otherwise escape
    ``handle_imbue_cloud_errors`` as a raw traceback instead of the JSON
    error body embedders parse.
    """
    try:
        return http.server.HTTPServer(("127.0.0.1", callback_port or 0), handler_class)
    except (OSError, OverflowError) as exc:
        fail_with_json(
            f"Could not bind the login callback listener on 127.0.0.1:{callback_port or 0}: {exc}",
            error_class="LoginFailed",
        )


def _write_login_url_file(url_file: str, login_url: str) -> None:
    """Write the sign-in URL for the embedder, failing with the structured JSON body.

    ``click.Path(dir_okay=False)`` does not validate writability or parent
    existence, so a bad ``--url-file`` surfaces here as an OSError -- which
    must become the JSON error body, not a raw traceback.
    """
    try:
        Path(url_file).write_text(login_url + "\n")
    except OSError as exc:
        fail_with_json(f"Could not write the sign-in URL to {url_file}: {exc}", error_class="LoginFailed")


@contextmanager
def _serve_login_callback(
    server: http.server.HTTPServer, capture_box: _CallbackCaptureBox
) -> Generator[None, None, None]:
    """Serve the loopback callback listener for the duration of the block.

    However the block ends, a callback page still waiting for the outcome is
    released before the listener shuts down: with the verification reminder
    when the block refused an unverified email, otherwise with a failure (a
    success is published inside the block).
    """
    server_thread = threading.Thread(target=server.serve_forever, daemon=True, name="imbue-cloud-login-cb")
    server_thread.start()
    try:
        yield
    except ImbueCloudEmailNotVerifiedError:
        capture_box.publish_outcome(_LoginPageOutcome.EMAIL_NOT_VERIFIED)
        raise
    finally:
        capture_box.publish_outcome(_LoginPageOutcome.FAILED)
        server.shutdown()
        server.server_close()


def _renew_listener_lease_best_effort(client: ImbueCloudConnectorClient, code_challenge: str) -> None:
    try:
        client.renew_device_login_attempt(code_challenge)
    except ImbueCloudAuthError as exc:
        logger.debug("Could not renew the sign-in listener lease: {}", exc)


def _release_listener_lease_best_effort(client: ImbueCloudConnectorClient, code_challenge: str) -> None:
    try:
        client.release_device_login_attempt(code_challenge)
    except ImbueCloudAuthError as exc:
        logger.debug("Could not release the sign-in listener lease: {}", exc)


def _renew_listener_lease_until_stopped(
    client: ImbueCloudConnectorClient, code_challenge: str, stop_event: threading.Event
) -> None:
    while not stop_event.wait(_LISTENER_LEASE_RENEW_INTERVAL_SECONDS):
        _renew_listener_lease_best_effort(client, code_challenge)


@contextmanager
def _exit_cleanly_on_sigterm() -> Generator[None, None, None]:
    """Turn SIGTERM into a normal exit for the block, so its cleanup runs.

    Only the main thread can install a signal handler; elsewhere (an embedder
    running the command on a worker thread) the default handling stays.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous_handler = signal.signal(signal.SIGTERM, lambda signum, frame: sys.exit(128 + signum))
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous_handler)


@contextmanager
def _hold_listener_lease(client: ImbueCloudConnectorClient, code_challenge: str) -> Generator[None, None, None]:
    """Keep the connector's lease on this sign-in's listener alive for the block, then release it.

    Before handing the browser to the loopback port, the connector checks
    this lease: once it has lapsed or been released, the browser gets a
    "reopen the app" page instead of a connection error. The first renewal
    happens before the block starts, so the lease exists before the browser
    opens. Lease calls are best effort; a failure only means the connector
    redirects as it always has.
    """
    _renew_listener_lease_best_effort(client, code_challenge)
    stop_event = threading.Event()
    renew_thread = threading.Thread(
        target=_renew_listener_lease_until_stopped,
        args=(client, code_challenge, stop_event),
        daemon=True,
        name="imbue-cloud-login-lease",
    )
    renew_thread.start()
    try:
        with _exit_cleanly_on_sigterm():
            yield
    finally:
        stop_event.set()
        _release_listener_lease_best_effort(client, code_challenge)


def build_login_url(login_base_url: str, callback_url: str, code_challenge: str, state: str) -> str:
    """The hosted login page URL that authorizes a device handoff back to ``callback_url``.

    ``login_base_url`` must be the tier's browser accounts origin when it has
    one (Google's OAuth redirect URI and the session cookie's Domain are bound
    to it); only tiers without a dedicated accounts origin serve the page on
    the connector host itself.
    """
    authorize_query = urllib.parse.urlencode(
        {"redirect_uri": callback_url, "code_challenge": code_challenge, "state": state}
    )
    next_path = f"/accounts/authorize?{authorize_query}"
    return f"{login_base_url.rstrip('/')}/login?" + urllib.parse.urlencode({"next": next_path})


def build_manage_url(login_base_url: str) -> str:
    """The hosted account page, on the origin the sign-in's session belongs to."""
    return f"{login_base_url.rstrip('/')}/manage"


@auth.command(name="login")
@click.option(
    "--account",
    default=None,
    help=(
        "Optional account email. When set, the browser login must come back with the same "
        "email or the call fails (useful when re-authing a known account). When omitted, "
        "whatever account signs in on the hosted page becomes this session's account."
    ),
)
@click.option(
    "--callback-port",
    default=None,
    type=int,
    help="Bind the local callback listener to a specific port (default: auto-pick free port).",
)
@click.option(
    "--no-browser",
    is_flag=True,
    default=False,
    help=(
        "Print the sign-in URL instead of launching the browser. The URL only works in a "
        "browser on THIS machine (it redirects back to a localhost listener); on a headless "
        "machine use `auth signin` instead."
    ),
)
@click.option(
    "--success-redirect-url",
    default=None,
    help=(
        "URL the success page links to once the callback lands (e.g. an imbue-studio:// "
        "deeplink so a click returns the user to the desktop app). Default: no link; "
        "the page just says to close the tab."
    ),
)
@click.option(
    "--url-file",
    default=None,
    type=click.Path(dir_okay=False),
    help=(
        "Write the sign-in URL to this file once the callback listener is up. Lets an "
        "embedder (the Imbue Studio desktop client) offer a copy-the-link fallback without "
        "parsing stderr."
    ),
)
@click.option(
    "--listen-timeout",
    default=_DEFAULT_LOGIN_LISTEN_TIMEOUT_SECONDS,
    type=click.FloatRange(min=1.0),
    show_default=True,
    help=(
        "Seconds to keep waiting for the browser to finish signing in. A browser that finishes "
        "after this lands on a closed local port, so embedders that stay open (the Imbue Studio desktop "
        "app) pass a long window."
    ),
)
@click.option("--connector-url", default=None, help="Override connector URL")
@click.option(
    "--accounts-url",
    default=None,
    help=(
        "Override the browser accounts-origin URL the login page is opened on "
        "(default: $MNGR__PROVIDERS__IMBUE_CLOUD__ACCOUNTS_URL, else the connector URL). "
        "Tiers with a dedicated accounts domain (e.g. production) only complete Google "
        "sign-in and session cookies on that origin."
    ),
)
@handle_imbue_cloud_errors
def login(
    account: str | None,
    callback_port: int | None,
    no_browser: bool,
    success_redirect_url: str | None,
    url_file: str | None,
    listen_timeout: float,
    connector_url: str | None,
    accounts_url: str | None,
) -> None:
    """Sign in via the hosted browser page (email/password, sign-up, or Google).

    Spins up a localhost callback listener, opens the hosted login page in
    the system browser (on the tier's accounts origin when one is configured,
    else on the connector host), and exchanges the one-time code the page
    hands back (PKCE-bound) for this machine's own session. The browser
    session established along the way stays in the browser; this device gets
    independent tokens.

    An account whose email is not verified is not signed in: the callback
    page shows the verification reminder, nothing is saved, and the command
    fails with ``ImbueCloudEmailNotVerifiedError``.

    The emitted JSON's ``active_workspace_count`` is how many active
    workspaces the hosted page said the account has (null when it did not
    say), so an embedder can tell at once whether this is the account's
    first workspace.
    """
    parsed_account = parse_account(account) if account else None

    client = make_connector_client(connector_url)
    store = make_session_store()
    _ensure_connector_supports_browser_login(client)

    code_verifier = make_pkce_verifier()
    code_challenge = compute_pkce_challenge(code_verifier)
    state = secrets.token_urlsafe(16)

    # Tiers without a dedicated accounts origin serve the page on the connector host.
    login_base_url = resolve_accounts_url(accounts_url) or str(client.base_url)
    capture_box = _CallbackCaptureBox()
    handler_class = _make_callback_handler_class(
        capture_box, success_redirect_url, _LOGIN_OUTCOME_WAIT_SECONDS, build_manage_url(login_base_url)
    )
    server = _bind_callback_listener(callback_port, handler_class)
    port = server.server_address[1]
    callback_url = f"http://127.0.0.1:{port}{_LOGIN_CALLBACK_PATH}"
    login_url = build_login_url(login_base_url, callback_url, code_challenge, state)

    # The browser tab is still waiting on the callback page while the code is
    # exchanged, so the listener stays up until the outcome is known. The
    # listener sits inside the lease so the page gets its outcome before the
    # lease-release round trip.
    with _hold_listener_lease(client, code_challenge), _serve_login_callback(server, capture_box):
        if url_file is not None:
            # The listener is live, so the URL is usable the moment this appears.
            _write_login_url_file(url_file, login_url)

        if no_browser:
            click.echo(f"Open this URL in your browser to sign in:\n  {login_url}", err=True)
        else:
            click.echo(f"Opening browser to: {login_url}", err=True)
            try:
                webbrowser.open(login_url)
            except webbrowser.Error:
                click.echo(
                    "Failed to launch browser; visit the URL above manually.",
                    err=True,
                )

        captured = capture_box.wait_for_callback(listen_timeout)
        if not captured:
            fail_with_json("Timed out waiting for the browser sign-in", error_class="LoginTimeout")
        if captured.get("state") != state:
            fail_with_json("Login callback state mismatch; refusing the response", error_class="LoginStateMismatch")
        if captured.get("verified") == "0":
            # CLEANUP: drop once every tier's connector refuses an unverified
            # account before the hand-off (its redirect then always says 1).
            raise _make_email_not_verified_error(captured.get("email") or None)
        code = captured.get("code", "")
        if not code:
            fail_with_json("Login callback carried no code", error_class="LoginCallbackMissingCode")

        token_response = client.auth_device_token(code=code, code_verifier=code_verifier, redirect_uri=callback_url)
        payload = _persist_auth_response(token_response, parsed_account, store, client, is_verified_by_handoff=True)
        capture_box.publish_outcome(_LoginPageOutcome.SIGNED_IN)
    emit_json({**payload, "active_workspace_count": _active_workspace_count_from_callback(captured)})


@auth.command(name="forgot-password")
@click.option("--account", default=None, help="Account email (defaults to the active account)")
@click.option("--connector-url", default=None, help="Override connector URL")
@handle_imbue_cloud_errors
def forgot_password(account: str | None, connector_url: str | None) -> None:
    """Send a password-reset email. The connector returns OK regardless to avoid enumeration."""
    store = make_session_store()
    parsed_account = resolve_account_or_active(store, account)
    client = make_connector_client(connector_url)
    client.auth_forgot_password(str(parsed_account))
    emit_json({"sent": True, "email": str(parsed_account)})


@auth.command(name="resend-verification")
@click.option("--account", default=None, help="Account email (defaults to the active account)")
@click.option("--connector-url", default=None, help="Override connector URL")
@handle_imbue_cloud_errors
def resend_verification(account: str | None, connector_url: str | None) -> None:
    """(Re-)send the email verification message for the given account.

    Needs a saved session, and a session is only saved for an account with a
    verified email, so there is normally nothing left to send.
    ``already_verified`` is True when nothing was sent because the address
    needs no link. Otherwise ``sent`` is False when the connector suppressed
    the send because one went out moments ago (its per-user cooldown).
    """
    store = make_session_store()
    parsed_account = resolve_account_or_active(store, account)
    session = require_session(store, parsed_account)
    client = make_connector_client(connector_url)
    access_token = get_active_token(store, client, parsed_account)
    send_result = client.auth_send_verification_email(access_token, str(session.email))
    emit_json(
        {
            "sent": send_result.is_sent,
            "already_verified": send_result.is_already_verified,
            "email": str(session.email),
        }
    )


@auth.command(name="is-verified")
@click.option("--account", default=None, help="Account email (defaults to the active account)")
@click.option("--connector-url", default=None, help="Override connector URL")
@handle_imbue_cloud_errors
def is_verified(account: str | None, connector_url: str | None) -> None:
    """Check whether the account's email is verified (a plain status query).

    A session is only saved for an account with a verified email, so this
    normally answers true. Safe to poll repeatedly.
    """
    store = make_session_store()
    parsed_account = resolve_account_or_active(store, account)
    session = require_session(store, parsed_account)
    client = make_connector_client(connector_url)
    access_token = get_active_token(store, client, parsed_account)
    is_email_verified = client.auth_is_email_verified(access_token, str(session.email))
    emit_json(
        {
            "verified": is_email_verified,
            "user_id": str(session.user_id),
            "email": str(session.email),
            "display_name": session.display_name,
        }
    )


@auth.command(name="browser-session-code")
@click.option("--account", default=None, help="Account email (defaults to the active account)")
@click.option("--connector-url", default=None, help="Override connector URL")
@handle_imbue_cloud_errors
def browser_session_code(account: str | None, connector_url: str | None) -> None:
    """Mint the single-use code the desktop's embedded browser redeems for a session on the accounts origin.

    The reverse of the device handoff (specs/shared-with-me/spec.md, section
    4.8): the code lives sixty seconds, is consumed by one redemption at
    ``GET /accounts/session?code=...``, and signs that browser in as this account.
    """
    client = make_connector_client(connector_url)
    store = make_session_store()
    parsed_account = resolve_account_or_active(store, account)
    token = get_active_token(store, client, parsed_account)
    emit_json(browser_session_code_payload(client.mint_browser_session_code(token)))


@pure
def browser_session_code_payload(minted: BrowserSessionCode) -> dict[str, object]:
    """What ``auth browser-session-code`` prints: the code revealed, since the caller builds the redeem URL from it."""
    return {"code": minted.code.get_secret_value(), "expires_in_seconds": minted.expires_in_seconds}
