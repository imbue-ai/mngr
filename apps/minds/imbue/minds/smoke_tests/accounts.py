"""The connector and pool-DB calls the smoke suite's accounts and cleanup need.

Every request carries the smoke User-Agent, so the connector's access log (and
the download events it records) can tell a smoke run apart from a real user.

The owner routes (sign in, list leases, workspaces, workspace records and
backup repositories, release, retire or remove a record, delete a backup,
unshare) are what a smoke test's own account can do; the admin routes (test
signup, account lookup, operator release) and the pool-DB read are what only
the setup and teardown jobs hold credentials for. Both live here because
teardown drives them in one pass: release what the run leased, then delete the
account that leased it.
"""

import json
import os
import threading
import time
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from typing import Final
from typing import assert_never
from urllib.parse import quote

import httpx2
import psycopg2
from loguru import logger
from pydantic import AnyUrl
from pydantic import SecretStr
from pydantic import ValidationError

from imbue.imbue_common.primitives import NonEmptyStr
from imbue.imbue_common.pure import pure
from imbue.minds.deployment_tests.primitives import TEST_INBOX_TOKEN_ENV_VAR
from imbue.minds.deployment_tests.signup_inbox import read_test_inbox_token
from imbue.minds.desktop_client.session_store import derive_user_id_prefix
from imbue.minds.envs.primitives import DevEnvName
from imbue.minds.envs.primitives import VaultSecretNotFoundError
from imbue.minds.envs.vault_reader import VaultPath
from imbue.minds.envs.vault_reader import read_vault_kv
from imbue.minds.envs.vault_reader import read_vault_kv_leaf
from imbue.minds.envs.vault_reader import write_vault_kv
from imbue.minds.smoke_tests.backend import persistent_account_file_or_none
from imbue.minds.smoke_tests.data_types import SmokeAccountCredentials
from imbue.minds.smoke_tests.data_types import SmokeAccountDeletionReport
from imbue.minds.smoke_tests.data_types import SmokeBackupCleanup
from imbue.minds.smoke_tests.primitives import PERSISTENT_ACCOUNT_EMAIL_VAULT_KEY
from imbue.minds.smoke_tests.primitives import PERSISTENT_ACCOUNT_PASSWORD_VAULT_KEY
from imbue.minds.smoke_tests.primitives import SMOKE_ACCOUNT_EMAIL_ENV_VAR
from imbue.minds.smoke_tests.primitives import SMOKE_ACCOUNT_PASSWORD_ENV_VAR
from imbue.minds.smoke_tests.primitives import SmokeAccountError
from imbue.minds.smoke_tests.primitives import SmokeAccountExistsError
from imbue.minds.smoke_tests.primitives import SmokeAccountHoldsWorkspacesError
from imbue.minds.smoke_tests.primitives import SmokeSignInRefusedError
from imbue.minds.smoke_tests.primitives import TEST_INBOX_TOKEN_VAULT_KEY
from imbue.minds.smoke_tests.primitives import is_smoke_email
from imbue.minds.smoke_tests.primitives import persistent_account_vault_dir
from imbue.minds.smoke_tests.wire_types import SmokeBackupRepository
from imbue.minds.smoke_tests.wire_types import SmokeWorkspaceRecord
from imbue.minds.smoke_tests.wire_types import SmokeWorkspaceRecordState
from imbue.mngr_imbue_cloud.primitives import tier_for_env_name
from imbue.mngr_imbue_cloud.wire import validate_wire

# Sent on every request a smoke run makes.
SMOKE_USER_AGENT: Final[str] = "imbue-studio-smoke-test/1"
_TIERS_WITH_AN_INBOX_TOKEN_OF_THEIR_OWN: Final[frozenset[str]] = frozenset({"staging", "production"})

_HTTP_TIMEOUT_SECONDS: Final[float] = 60.0
# A release destroys a slice VM synchronously, so it is the slowest owner call.
_RELEASE_TIMEOUT_SECONDS: Final[float] = 900.0
_POOL_DB_CONNECT_TIMEOUT_SECONDS: Final[int] = 30
# The ``state`` a share row carries while the workspace is actually shared.
_ACTIVE_SHARE_STATE: Final[str] = "active"
# What ``POST /auth/signin`` answers for an unknown address or a wrong password.
_WRONG_CREDENTIALS_STATUS: Final[str] = "WRONG_CREDENTIALS"
# The pool-row attribute naming the default-workspace-template tag the row's slice was baked at.
_TEMPLATE_REF_ATTRIBUTE: Final[str] = "repo_branch_or_tag"
# The lifecycle ``status`` values ``GET /workspaces`` reports that the suite waits on.
_RUNNING_WORKSPACE_STATUS: Final[str] = "running"
_STOPPED_WORKSPACE_STATUS: Final[str] = "stopped"
_WORKSPACE_POLL_SECONDS: Final[float] = 10.0
_FIRST_SERVER_ERROR_STATUS: Final[int] = 500
# The persistent account file holds a password, so only its owner may read it.
_ACCOUNT_FILE_MODE: Final[int] = 0o600
# The connector deletes a bounded number of a repository's objects per call and answers 202 while some remain.
_REPOSITORY_DELETE_MAX_CALLS: Final[int] = 50


@pure
def origin_of(url: AnyUrl) -> str:
    """The URL without its trailing slash, ready to have a route path appended."""
    return str(url).rstrip("/")


@pure
def bearer_header(token: SecretStr) -> dict[str, str]:
    """The Authorization header for a bearer token (an access token or the admin key)."""
    return {"Authorization": f"Bearer {token.get_secret_value()}"}


@pure
def smoke_headers(token: SecretStr | None) -> dict[str, str]:
    """The headers every smoke request carries, with a bearer when one applies."""
    headers = {"User-Agent": SMOKE_USER_AGENT}
    if token is None:
        return headers
    return {**headers, **bearer_header(token)}


@pure
def persistent_account_credentials_from_env_or_none(environ: Mapping[str, str]) -> SmokeAccountCredentials | None:
    """The persistent account's credentials as the CI test job exports them, or None when the environment has none."""
    email = environ.get(SMOKE_ACCOUNT_EMAIL_ENV_VAR, "")
    password = environ.get(SMOKE_ACCOUNT_PASSWORD_ENV_VAR, "")
    if not email or not password:
        return None
    return SmokeAccountCredentials(email=NonEmptyStr(email), password=SecretStr(password))


def persistent_account_store(env_name: DevEnvName) -> Path | VaultPath:
    """Where ``env_name``'s persistent-account credentials are kept: a dev or ci env's own file, else its tier's Vault entry."""
    account_file = persistent_account_file_or_none(env_name)
    if account_file is not None:
        return account_file
    return persistent_account_vault_dir(tier_for_env_name(str(env_name)))


def _read_persistent_account_file(account_file: Path) -> dict[str, str]:
    try:
        parsed = json.loads(account_file.read_text())
    except json.JSONDecodeError as exc:
        raise SmokeAccountError(f"The persistent smoke account file {account_file} is not JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise SmokeAccountError(
            f"The persistent smoke account file {account_file} holds a {type(parsed).__name__}, expected an object."
        )
    return {str(key): str(value) for key, value in parsed.items()}


def read_persistent_account_credentials_or_none(env_name: DevEnvName) -> SmokeAccountCredentials | None:
    """The env's stored persistent-account credentials, or None when it has none yet."""
    match persistent_account_store(env_name):
        case Path() as account_file:
            if not account_file.is_file():
                return None
            values = _read_persistent_account_file(account_file)
        case VaultPath() as vault_dir:
            try:
                values = read_vault_kv(vault_dir)
            except VaultSecretNotFoundError:
                return None
        case _ as unreachable:
            assert_never(unreachable)
    email = values.get(PERSISTENT_ACCOUNT_EMAIL_VAULT_KEY, "")
    password = values.get(PERSISTENT_ACCOUNT_PASSWORD_VAULT_KEY, "")
    if not email or not password:
        return None
    return SmokeAccountCredentials(email=NonEmptyStr(email), password=SecretStr(password))


def read_smoke_test_inbox_token(tier: str) -> SecretStr:
    """The test inbox's token, as whoever runs the suite against ``tier`` can read it.

    Staging and production keep a copy beside the persistent account's credentials, since a login for either tier
    reads no other tier's entries. Raises VaultReadError when it is not there.
    """
    if tier not in _TIERS_WITH_AN_INBOX_TOKEN_OF_THEIR_OWN or os.environ.get(TEST_INBOX_TOKEN_ENV_VAR):
        return read_test_inbox_token()
    return SecretStr(read_vault_kv_leaf(persistent_account_vault_dir(tier), TEST_INBOX_TOKEN_VAULT_KEY))


def write_persistent_account_credentials(env_name: DevEnvName, credentials: SmokeAccountCredentials) -> None:
    """Store the env's persistent-account credentials where :func:`read_persistent_account_credentials_or_none` reads them."""
    values = {
        PERSISTENT_ACCOUNT_EMAIL_VAULT_KEY: str(credentials.email),
        PERSISTENT_ACCOUNT_PASSWORD_VAULT_KEY: credentials.password.get_secret_value(),
    }
    match persistent_account_store(env_name):
        case Path() as account_file:
            account_file.touch(mode=_ACCOUNT_FILE_MODE)
            account_file.chmod(_ACCOUNT_FILE_MODE)
            account_file.write_text(json.dumps(values, indent=2, sort_keys=True))
        case VaultPath() as vault_dir:
            write_vault_kv(vault_dir, values)
        case _ as unreachable:
            assert_never(unreachable)


def create_test_account(
    *,
    connector_url: AnyUrl,
    admin_api_key: SecretStr,
    email: str,
    password: SecretStr,
    is_verified: bool,
    plan: str,
) -> tuple[NonEmptyStr, SecretStr]:
    """Mint an account through ``POST /admin/test-signup``; return its user id and access token.

    The operator-trust path past the signup form's Turnstile and signup-code waitlist,
    which is why the suite can create accounts on a tier whose browser signup
    automation cannot drive. Raises :class:`SmokeAccountExistsError` when the
    address is already taken, which is the signal the persistent-account
    command treats as "already created".
    """
    with httpx2.Client(timeout=_HTTP_TIMEOUT_SECONDS) as client:
        response = client.post(
            f"{origin_of(connector_url)}/admin/test-signup",
            headers=smoke_headers(admin_api_key),
            json={
                "email": email,
                "password": password.get_secret_value(),
                "verified": is_verified,
                "plan": plan,
            },
        )
    if response.status_code != 200:
        raise SmokeAccountError(
            f"POST /admin/test-signup for {email} answered {response.status_code}: {response.text[:300]!r}"
        )
    body = response.json()
    status = body.get("status")
    if status == "EMAIL_ALREADY_EXISTS":
        raise SmokeAccountExistsError(f"An account already exists at {email}.")
    if status != "OK":
        raise SmokeAccountError(f"POST /admin/test-signup for {email} answered a non-OK body: {body!r}")
    return NonEmptyStr(str(body["user"]["user_id"])), SecretStr(str(body["tokens"]["access_token"]))


def resolve_account_user_id_or_none(
    *, connector_url: AnyUrl, admin_api_key: SecretStr, email: str
) -> NonEmptyStr | None:
    """The user id the connector resolves ``email`` to, or None when no such account exists."""
    with httpx2.Client(timeout=_HTTP_TIMEOUT_SECONDS) as client:
        response = client.get(
            f"{origin_of(connector_url)}/admin/accounts/{quote(email, safe='@')}",
            headers=smoke_headers(admin_api_key),
        )
    if response.status_code == 404:
        return None
    if response.status_code != 200:
        raise SmokeAccountError(
            f"GET /admin/accounts/{email} answered {response.status_code}: {response.text[:300]!r}"
        )
    return NonEmptyStr(str(response.json()["user_id"]))


def sign_in(*, connector_url: AnyUrl, credentials: SmokeAccountCredentials) -> SecretStr:
    """Sign the account in through ``POST /auth/signin``; return its access token.

    Raises :class:`SmokeSignInRefusedError` when the connector refuses the
    credentials, which is also how a deleted account answers -- the signal a
    teardown reads as "this account is already gone".
    """
    with httpx2.Client(timeout=_HTTP_TIMEOUT_SECONDS) as client:
        response = client.post(
            f"{origin_of(connector_url)}/auth/signin",
            headers=smoke_headers(None),
            json={"email": str(credentials.email), "password": credentials.password.get_secret_value()},
        )
    if response.status_code != 200:
        raise SmokeAccountError(
            f"POST /auth/signin for {credentials.email} answered {response.status_code}: {response.text[:300]!r}"
        )
    body = response.json()
    status = body.get("status")
    if status == _WRONG_CREDENTIALS_STATUS:
        raise SmokeSignInRefusedError(f"The connector refused the credentials of {credentials.email}.")
    if status != "OK":
        raise SmokeAccountError(f"POST /auth/signin for {credentials.email} answered a non-OK body: {body!r}")
    return SecretStr(str(body["tokens"]["access_token"]))


@pure
def workspace_host_db_ids_of(listing: Sequence[Mapping[str, Any]]) -> list[str]:
    """The pool-row ids in a ``GET /workspaces`` listing, whatever lifecycle state each row is in.

    ``host_db_id`` is the id the release routes take, which is why the listing
    is read for its ids rather than for the workspaces themselves.
    """
    return [str(entry["host_db_id"]) for entry in listing]


@pure
def is_workspace_running(workspace: Mapping[str, Any]) -> bool:
    return workspace.get("status") == _RUNNING_WORKSPACE_STATUS


@pure
def is_workspace_stopped(workspace: Mapping[str, Any]) -> bool:
    """Whether the connector reports the workspace stopped, which it does only once its disks are verified in storage."""
    return workspace.get("status") == _STOPPED_WORKSPACE_STATUS


@pure
def is_workspace_held_only_in_storage(workspace: Mapping[str, Any]) -> bool:
    """Whether a stopped workspace has given up its server, so that a start has to restore it from storage.

    A just-stopped workspace keeps its halted machine on its server for the
    tier's retention window, and a start inside the window restarts it in
    place. The connector clears the row's address when the window closes.
    """
    return is_workspace_stopped(workspace) and workspace.get("vps_address") is None


@pure
def is_connector_unavailable(status_code: int) -> bool:
    """Whether a status says the connector could not answer this time, rather than that it refused the request."""
    return status_code >= _FIRST_SERVER_ERROR_STATUS


@pure
def leased_host_db_id_for_host_id(listing: Sequence[Mapping[str, Any]], host_id: str) -> str | None:
    """The pool-row id of the leased row whose host coordinate is ``host_id``, or None when none is."""
    for entry in listing:
        if str(entry.get("host_id", "")) == host_id:
            return str(entry["host_db_id"])
    return None


@pure
def leased_template_ref_for_host_id(listing: Sequence[Mapping[str, Any]], host_id: str) -> str | None:
    """The template tag the leased row whose host coordinate is ``host_id`` was baked at, or None.

    A row's tag is the one its slice was baked at, which is the template the
    workspace runs only when the create took the fast path: a slow-path create
    leases a row baked at another tag and rebuilds its container, and the row
    keeps its own tag. None when the listing has no such row, or the row
    declares no tag.
    """
    for entry in listing:
        if str(entry.get("host_id", "")) != host_id:
            continue
        attributes = entry.get("attributes")
        if not isinstance(attributes, Mapping):
            return None
        template_ref = attributes.get(_TEMPLATE_REF_ATTRIBUTE)
        return str(template_ref) if template_ref else None
    return None


def list_leased_hosts(*, connector_url: AnyUrl, bearer: SecretStr) -> list[dict[str, Any]]:
    """Every workspace the signed-in account currently leases, as the connector lists it."""
    with httpx2.Client(timeout=_HTTP_TIMEOUT_SECONDS) as client:
        response = client.get(f"{origin_of(connector_url)}/hosts", headers=smoke_headers(bearer))
    if response.status_code != 200:
        raise SmokeAccountError(f"GET /hosts answered {response.status_code}: {response.text[:300]!r}")
    return [entry for entry in response.json() if isinstance(entry, dict)]


def list_workspace_host_db_ids(*, connector_url: AnyUrl, bearer: SecretStr) -> list[str]:
    """The pool-row ids of every workspace the signed-in account holds, running or not.

    Read from ``GET /workspaces`` rather than ``GET /hosts``, which lists only
    running machines: a run that died with its workspace stopped still holds
    the row, and its disks in storage, until the row is released.
    """
    with httpx2.Client(timeout=_HTTP_TIMEOUT_SECONDS) as client:
        response = client.get(f"{origin_of(connector_url)}/workspaces", headers=smoke_headers(bearer))
    if response.status_code != 200:
        raise SmokeAccountError(f"GET /workspaces answered {response.status_code}: {response.text[:300]!r}")
    return workspace_host_db_ids_of([entry for entry in response.json() if isinstance(entry, dict)])


@pure
def held_workspaces_refusal(email: str, host_db_ids: Sequence[str]) -> str:
    """What a journey through the first run says of an account that still holds workspaces, naming each."""
    return (
        f"{email} still holds {len(host_db_ids)} workspace(s) (pool rows {', '.join(host_db_ids)}), and the "
        "app's first run creates a workspace only for an account that has none. Release them first: "
        "`just minds-smoke-teardown <tier> <run-id>` releases whatever the account holds."
    )


@pure
def _describe_validation_problems(exc: ValidationError) -> str:
    """What made one listed entry unreadable, as ``<field>: <problem>`` for each, without the entry's contents."""
    return "; ".join(
        f"{'.'.join(str(part) for part in error['loc']) or 'entry'}: {error['msg']}" for error in exc.errors()
    )


def workspace_records_of(payload: object) -> tuple[SmokeWorkspaceRecord, ...]:
    """Every record in a ``GET /sync/records`` payload, tombstones included.

    An entry that cannot be read fails the whole listing instead of being left
    out of it: it may be the active record the connector counts, and a listing
    read without it would pass the account as having none.
    """
    raw_records = payload.get("records") if isinstance(payload, Mapping) else None
    if not isinstance(raw_records, list):
        raise SmokeAccountError(
            f"GET /sync/records answered a {type(payload).__name__} with no list of records in it."
        )
    records: list[SmokeWorkspaceRecord] = []
    for entry_idx, raw_record in enumerate(raw_records):
        try:
            records.append(validate_wire(SmokeWorkspaceRecord, raw_record))
        except ValidationError as exc:
            raise SmokeAccountError(
                f"Record {entry_idx + 1} of the {len(raw_records)} that GET /sync/records listed could not be read "
                f"({_describe_validation_problems(exc)}), so whether the account has an active workspace record "
                "is unknown."
            ) from exc
    return tuple(records)


@pure
def active_workspace_records_of(records: Sequence[SmokeWorkspaceRecord]) -> tuple[SmokeWorkspaceRecord, ...]:
    """The records the connector counts as workspaces of the account, which leaves out every tombstone."""
    return tuple(record for record in records if record.state == SmokeWorkspaceRecordState.ACTIVE)


def list_workspace_records(*, connector_url: AnyUrl, bearer: SecretStr) -> tuple[SmokeWorkspaceRecord, ...]:
    """Every workspace record of the signed-in account, tombstones included.

    Read from ``GET /sync/records``: its active rows are what the connector
    counts when it tells the app at sign-in whether the account has a
    workspace. ``GET /workspaces`` lists pool leases only, so the record of a
    workspace on someone's own machine appears here alone.
    """
    with httpx2.Client(timeout=_HTTP_TIMEOUT_SECONDS) as client:
        response = client.get(f"{origin_of(connector_url)}/sync/records", headers=smoke_headers(bearer))
    if response.status_code != 200:
        raise SmokeAccountError(f"GET /sync/records answered {response.status_code}: {response.text[:300]!r}")
    return workspace_records_of(response.json())


@pure
def describe_workspace_record(record: SmokeWorkspaceRecord) -> str:
    """One record as a refusal or a teardown names it: its workspace id, display name and provider."""
    return f"{record.agent_id} ({record.display_name!r}, provider {record.provider_kind!r})"


@pure
def active_records_refusal(email: str, active_records: Sequence[SmokeWorkspaceRecord]) -> str:
    """What a journey through the first run says of an account that still has active workspace records, naming each."""
    described_records = "; ".join(describe_workspace_record(record) for record in active_records)
    return (
        f"{email} still has {len(active_records)} active workspace record(s): {described_records}. The connector "
        "counts each as a workspace of the account, and the app's first run creates a workspace only for an "
        "account that has none. Retire them first: `just minds-smoke-teardown <tier> <run-id>` retires whatever "
        "records the account still has active."
    )


def require_account_holds_no_workspace(*, connector_url: AnyUrl, credentials: SmokeAccountCredentials) -> None:
    """Fail, naming them, when the account still holds workspaces: pool leases, running or stopped, or active records.

    The leases are checked first because releasing one retires its record too,
    so an active record found after them is one no lease backs.
    """
    bearer = sign_in(connector_url=connector_url, credentials=credentials)
    host_db_ids = list_workspace_host_db_ids(connector_url=connector_url, bearer=bearer)
    if host_db_ids:
        raise SmokeAccountHoldsWorkspacesError(held_workspaces_refusal(str(credentials.email), host_db_ids))
    active_records = active_workspace_records_of(list_workspace_records(connector_url=connector_url, bearer=bearer))
    if active_records:
        raise SmokeAccountHoldsWorkspacesError(active_records_refusal(str(credentials.email), active_records))


def _read_workspace_or_none(*, connector_url: AnyUrl, bearer: SecretStr, host_db_id: str) -> dict[str, Any] | None:
    """One workspace's lifecycle view, as the connector reports it to its owner; None when it could not answer.

    A dropped connection or a 5xx is the connector having a bad moment rather
    than anything about the workspace, so a poll goes on past it. Any other
    refusal is an error.
    """
    try:
        with httpx2.Client(timeout=_HTTP_TIMEOUT_SECONDS) as client:
            response = client.get(f"{origin_of(connector_url)}/workspaces/{host_db_id}", headers=smoke_headers(bearer))
    except httpx2.TransportError as exc:
        logger.warning("Could not reach the connector for workspace {}: {!r}", host_db_id, exc)
        return None
    if is_connector_unavailable(response.status_code):
        logger.warning(
            "The connector answered {} for workspace {}: {!r}", response.status_code, host_db_id, response.text[:300]
        )
        return None
    if response.status_code != 200:
        raise SmokeAccountError(
            f"GET /workspaces/{host_db_id} answered {response.status_code}: {response.text[:300]!r}"
        )
    return dict(response.json())


def wait_for_workspace(
    *,
    connector_url: AnyUrl,
    credentials: SmokeAccountCredentials,
    host_db_id: str,
    is_reached: Callable[[Mapping[str, Any]], bool],
    description: str,
    timeout_seconds: float,
) -> dict[str, Any]:
    """Poll the owner's view of one workspace until ``is_reached`` holds for it; return that view.

    Signs in for itself, so a wait that follows a long step never polls on a
    token that step outlived.
    """
    bearer = sign_in(connector_url=connector_url, credentials=credentials)
    deadline = time.monotonic() + timeout_seconds
    last_reported = "nothing"
    workspace = _read_workspace_or_none(connector_url=connector_url, bearer=bearer, host_db_id=host_db_id)
    while workspace is None or not is_reached(workspace):
        if workspace is not None:
            last_reported = (
                f"status {workspace.get('status')!r}, address {workspace.get('vps_address')!r} and "
                f"transition error {workspace.get('transition_error')!r}"
            )
        if time.monotonic() >= deadline:
            raise SmokeAccountError(
                f"Workspace {host_db_id} was not {description} within {timeout_seconds:.0f}s; "
                f"the connector last reported {last_reported}."
            )
        threading.Event().wait(timeout=_WORKSPACE_POLL_SECONDS)
        workspace = _read_workspace_or_none(connector_url=connector_url, bearer=bearer, host_db_id=host_db_id)
    return workspace


@pure
def active_share_host_ids_of(payload: Mapping[str, Any]) -> list[str]:
    """The host ids of the shares a ``GET /shares`` payload reports as still on.

    An inactive row is a share the owner already turned off; its relay token is
    already gone, so teardown has nothing left to do for it.
    """
    shares = payload.get("shares", [])
    return [str(share["host_id"]) for share in shares if str(share.get("state", "")) == _ACTIVE_SHARE_STATE]


def list_active_share_host_ids(*, connector_url: AnyUrl, bearer: SecretStr) -> list[str]:
    """Every workspace the signed-in account still has sharing on.

    How teardown finds a share to turn off when the run recorded no manifest
    (a test process that died before writing one still shared a workspace).
    """
    with httpx2.Client(timeout=_HTTP_TIMEOUT_SECONDS) as client:
        response = client.get(f"{origin_of(connector_url)}/shares", headers=smoke_headers(bearer))
    if response.status_code != 200:
        raise SmokeAccountError(f"GET /shares answered {response.status_code}: {response.text[:300]!r}")
    return active_share_host_ids_of(response.json())


def release_host(*, connector_url: AnyUrl, bearer: SecretStr, host_db_id: str) -> str:
    """Release one leased workspace as its owner; return the status the connector reported.

    Idempotent: a row that is already gone answers ``already_released``, which
    is a success here -- teardown runs over whatever the test may already have
    cleaned up.
    """
    with httpx2.Client(timeout=_RELEASE_TIMEOUT_SECONDS) as client:
        response = client.post(f"{origin_of(connector_url)}/hosts/{host_db_id}/release", headers=smoke_headers(bearer))
    if response.status_code != 200:
        raise SmokeAccountError(
            f"POST /hosts/{host_db_id}/release answered {response.status_code}: {response.text[:300]!r}"
        )
    return str(response.json().get("status", ""))


def release_host_as_admin(*, connector_url: AnyUrl, admin_api_key: SecretStr, host_db_id: str) -> str:
    """Release one workspace as the operator, whoever owns it; return the reported status.

    The path for a stale account's leases: nobody holds that account's
    password any more, and the deletion tool refuses an account that still
    holds a pool row.
    """
    with httpx2.Client(timeout=_RELEASE_TIMEOUT_SECONDS) as client:
        response = client.post(
            f"{origin_of(connector_url)}/admin/workspaces/{host_db_id}/release",
            headers=smoke_headers(admin_api_key),
        )
    if response.status_code != 200:
        raise SmokeAccountError(
            f"POST /admin/workspaces/{host_db_id}/release answered {response.status_code}: {response.text[:300]!r}"
        )
    return str(response.json().get("status", ""))


def retire_workspace_record(*, connector_url: AnyUrl, bearer: SecretStr, workspace_id: str) -> str:
    """Retire one workspace record as its owner; return the status the connector reported.

    The route takes the account from the session alone, so this can only
    retire a record of the account ``bearer`` belongs to. The connector
    refuses a record whose workspace still holds a pool lease, which releasing
    the lease is the way out of.
    """
    with httpx2.Client(timeout=_HTTP_TIMEOUT_SECONDS) as client:
        response = client.post(
            f"{origin_of(connector_url)}/sync/records/by-workspace/{quote(workspace_id, safe='')}/retire",
            headers=smoke_headers(bearer),
        )
    if response.status_code != 200:
        raise SmokeAccountError(
            f"POST /sync/records/by-workspace/{workspace_id}/retire answered {response.status_code}: "
            f"{response.text[:300]!r}"
        )
    return str(response.json().get("status", ""))


def retire_active_workspace_records(*, connector_url: AnyUrl, credentials: SmokeAccountCredentials) -> list[str]:
    """Retire every workspace record a smoke account still has active; return ``<workspace id>=<status>`` for each.

    Refuses any address that is not a smoke account's before signing in. Signs
    in for itself, so it never acts on a token the releases before it outlived.
    Every record is tried before a refusal is raised, so one the connector will
    not retire does not leave the others active.
    """
    if not is_smoke_email(str(credentials.email)):
        raise SmokeAccountError(
            f"Refusing to retire the workspace records of {credentials.email}: not a smoke address."
        )
    bearer = sign_in(connector_url=connector_url, credentials=credentials)
    retired: list[str] = []
    refusals: list[str] = []
    for record in active_workspace_records_of(list_workspace_records(connector_url=connector_url, bearer=bearer)):
        try:
            status = retire_workspace_record(
                connector_url=connector_url, bearer=bearer, workspace_id=str(record.agent_id)
            )
        except SmokeAccountError as exc:
            logger.warning("Could not retire workspace record {} of {}: {}", record.agent_id, credentials.email, exc)
            refusals.append(f"{describe_workspace_record(record)}: {exc}")
        else:
            logger.info("Retired workspace record {} of {}: {}", record.agent_id, credentials.email, status)
            retired.append(f"{record.agent_id}={status}")
    if refusals:
        raise SmokeAccountError(
            f"Could not retire {len(refusals)} active workspace record(s): {'; '.join(refusals)}. "
            f"Retired {len(retired)} other(s) [{', '.join(retired)}]."
        )
    return retired


@pure
def backup_repository_workspace_ids_of(payload: object) -> tuple[str, ...]:
    """The workspace id of every repository in a ``GET /backups/repositories`` payload.

    An entry that cannot be read fails the whole listing instead of being left
    out of it: a repository the listing skipped would stay behind, still
    holding one of the account's repository slots.
    """
    if not isinstance(payload, list):
        raise SmokeAccountError(
            f"GET /backups/repositories answered a {type(payload).__name__} where a list of repositories was expected."
        )
    workspace_ids: list[str] = []
    for entry_idx, raw_repository in enumerate(payload):
        try:
            repository = validate_wire(SmokeBackupRepository, raw_repository)
        except ValidationError as exc:
            raise SmokeAccountError(
                f"Repository {entry_idx + 1} of the {len(payload)} that GET /backups/repositories listed could not "
                f"be read ({_describe_validation_problems(exc)}), so which repositories the account holds is unknown."
            ) from exc
        workspace_ids.append(str(repository.workspace_id))
    return tuple(workspace_ids)


def list_backup_repository_workspace_ids(*, connector_url: AnyUrl, bearer: SecretStr) -> tuple[str, ...]:
    """The workspace id of every backup repository the signed-in account holds in the backup store.

    Read from the store's own listing, not from the account's workspace
    records, so a repository whose record is already gone is listed too.
    """
    with httpx2.Client(timeout=_HTTP_TIMEOUT_SECONDS) as client:
        response = client.get(f"{origin_of(connector_url)}/backups/repositories", headers=smoke_headers(bearer))
    if response.status_code != 200:
        raise SmokeAccountError(f"GET /backups/repositories answered {response.status_code}: {response.text[:300]!r}")
    return backup_repository_workspace_ids_of(response.json())


def delete_backup_repository(*, connector_url: AnyUrl, bearer: SecretStr, workspace_id: str) -> None:
    """Delete one backup repository as its owner, asking again while the connector reports objects remaining.

    The connector refuses the repository of a workspace whose record is still
    active, which retiring the record is the way out of.
    """
    route = f"/backups/repositories/{quote(workspace_id, safe='')}"
    with httpx2.Client(timeout=_HTTP_TIMEOUT_SECONDS) as client:
        for _ in range(_REPOSITORY_DELETE_MAX_CALLS):
            response = client.delete(f"{origin_of(connector_url)}{route}", headers=smoke_headers(bearer))
            if response.status_code == 200:
                return
            if response.status_code != 202:
                raise SmokeAccountError(f"DELETE {route} answered {response.status_code}: {response.text[:300]!r}")
    raise SmokeAccountError(
        f"DELETE {route} still reported objects remaining after {_REPOSITORY_DELETE_MAX_CALLS} calls."
    )


def remove_workspace_record(*, connector_url: AnyUrl, bearer: SecretStr, workspace_id: str) -> None:
    """Remove one workspace record outright as its owner, tombstone or not.

    The connector refuses a record whose workspace still holds a pool lease.
    """
    route = f"/sync/records/by-workspace/{quote(workspace_id, safe='')}"
    with httpx2.Client(timeout=_HTTP_TIMEOUT_SECONDS) as client:
        response = client.delete(f"{origin_of(connector_url)}{route}", headers=smoke_headers(bearer))
    if response.status_code != 200:
        raise SmokeAccountError(f"DELETE {route} answered {response.status_code}: {response.text[:300]!r}")


def delete_destroyed_workspace_backups(
    *, connector_url: AnyUrl, credentials: SmokeAccountCredentials
) -> SmokeBackupCleanup:
    """Delete every backup repository a smoke account holds, then remove every destroyed record it has.

    The connector keeps a destroyed workspace's backup for a retention window,
    and each one holds a repository slot of the account's plan. An account that
    runs the journey again and again therefore reaches the plan's cap, and
    every create after that goes through the app's quota eviction instead of
    the create a new account gets.

    Refuses any address that is not a smoke account's before signing in. Signs
    in for itself, so it never acts on a token the steps before it outlived.
    Every repository and record is tried before a refusal is raised, so one the
    connector will not delete does not leave the others behind.
    """
    if not is_smoke_email(str(credentials.email)):
        raise SmokeAccountError(
            f"Refusing to delete the workspace backups of {credentials.email}: not a smoke address."
        )
    bearer = sign_in(connector_url=connector_url, credentials=credentials)
    deleted_repository_workspace_ids: list[str] = []
    removed_record_workspace_ids: list[str] = []
    refusals: list[str] = []
    for workspace_id in list_backup_repository_workspace_ids(connector_url=connector_url, bearer=bearer):
        try:
            delete_backup_repository(connector_url=connector_url, bearer=bearer, workspace_id=workspace_id)
        except SmokeAccountError as exc:
            logger.warning("Could not delete backup repository {} of {}: {}", workspace_id, credentials.email, exc)
            refusals.append(f"repository {workspace_id}: {exc}")
        else:
            logger.info("Deleted backup repository {} of {}", workspace_id, credentials.email)
            deleted_repository_workspace_ids.append(workspace_id)
    for record in list_workspace_records(connector_url=connector_url, bearer=bearer):
        if record.state != SmokeWorkspaceRecordState.DESTROYED:
            continue
        try:
            remove_workspace_record(connector_url=connector_url, bearer=bearer, workspace_id=str(record.agent_id))
        except SmokeAccountError as exc:
            logger.warning(
                "Could not remove destroyed workspace record {} of {}: {}", record.agent_id, credentials.email, exc
            )
            refusals.append(f"record {describe_workspace_record(record)}: {exc}")
        else:
            logger.info("Removed destroyed workspace record {} of {}", record.agent_id, credentials.email)
            removed_record_workspace_ids.append(str(record.agent_id))
    if refusals:
        raise SmokeAccountError(
            f"Could not delete {len(refusals)} workspace backup(s) or destroyed record(s): {'; '.join(refusals)}. "
            f"Deleted {len(deleted_repository_workspace_ids)} repositor(ies) "
            f"[{', '.join(deleted_repository_workspace_ids)}] and removed {len(removed_record_workspace_ids)} "
            f"record(s) [{', '.join(removed_record_workspace_ids)}]."
        )
    return SmokeBackupCleanup(
        deleted_repository_workspace_ids=tuple(deleted_repository_workspace_ids),
        removed_record_workspace_ids=tuple(removed_record_workspace_ids),
    )


def disable_share(*, connector_url: AnyUrl, bearer: SecretStr, host_id: str) -> bool:
    """Turn sharing off for one workspace as its owner; False when it had no share at all.

    A workspace the account never shared has no share row, which answers 404 --
    nothing left for teardown to do. One that is already off still has its row,
    so turning it off again is the connector's own idempotent path.
    """
    with httpx2.Client(timeout=_HTTP_TIMEOUT_SECONDS) as client:
        response = client.delete(f"{origin_of(connector_url)}/shares/{host_id}", headers=smoke_headers(bearer))
    if response.status_code == 404:
        return False
    if response.status_code != 200:
        raise SmokeAccountError(f"DELETE /shares/{host_id} answered {response.status_code}: {response.text[:300]!r}")
    return True


def list_leased_host_db_ids_by_user_prefix(*, dsn: SecretStr, user_id: str) -> list[str]:
    """The pool-row ids naming ``user_id``, read straight from the tier's pool DB.

    For an account the teardown cannot sign in as. Matches on ``leased_to_user``
    alone, with no status filter, exactly as ``scripts/delete_accounts.py``
    does: a released row is deleted and an available row's ``leased_to_user``
    is NULL, so any surviving row naming the user is one the deletion tool
    would refuse the account for, whatever lifecycle status it is in.
    """
    connection = psycopg2.connect(dsn.get_secret_value(), connect_timeout=_POOL_DB_CONNECT_TIMEOUT_SECONDS)
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT id FROM pool_hosts WHERE leased_to_user = %s",
                (str(derive_user_id_prefix(user_id)),),
            )
            rows = cursor.fetchall()
    finally:
        connection.close()
    return [str(row[0]) for row in rows]


# The header ``POST /account/deletion-token`` names and ``DELETE /account``
# requires. Declared here rather than imported: apps/minds and the connector are
# separate deployables sharing no package (``account_deletion_tokens.py`` holds
# the connector's copy), so a test pins this literal against drift.
ACCOUNT_DELETION_TOKEN_HEADER: Final[str] = "X-Imbue-Deletion-Token"


def mint_account_deletion_token(*, connector_url: AnyUrl, bearer: SecretStr) -> SecretStr:
    """Mint the short-lived token ``DELETE /account`` requires, as the signed-in account."""
    with httpx2.Client(timeout=_HTTP_TIMEOUT_SECONDS) as client:
        response = client.post(f"{origin_of(connector_url)}/account/deletion-token", headers=smoke_headers(bearer))
    if response.status_code != 200:
        raise SmokeAccountError(
            f"POST /account/deletion-token answered {response.status_code}: {response.text[:300]!r}"
        )
    token = response.json().get("token", "")
    if not token:
        raise SmokeAccountError(f"POST /account/deletion-token returned no token: {response.text[:300]!r}")
    return SecretStr(str(token))


def delete_own_account(*, connector_url: AnyUrl, bearer: SecretStr, deletion_token: SecretStr) -> Mapping[str, Any]:
    """Delete the signed-in account through the route a user would use.

    The route takes the account from the session alone, so this can only delete
    the account ``bearer`` belongs to. It marks the account deleted and starts
    the grace period; :func:`admin_finalize_account` is what removes it.
    """
    headers = {**smoke_headers(bearer), ACCOUNT_DELETION_TOKEN_HEADER: deletion_token.get_secret_value()}
    with httpx2.Client(timeout=_HTTP_TIMEOUT_SECONDS) as client:
        response = client.delete(f"{origin_of(connector_url)}/account", headers=headers)
    if response.status_code != 200:
        raise SmokeAccountError(f"DELETE /account answered {response.status_code}: {response.text[:300]!r}")
    return dict(response.json())


def admin_delete_account(*, connector_url: AnyUrl, admin_api_key: SecretStr, email: str) -> Mapping[str, Any]:
    """The operator delete step, for an account the suite holds no password for."""
    with httpx2.Client(timeout=_HTTP_TIMEOUT_SECONDS) as client:
        response = client.post(
            f"{origin_of(connector_url)}/admin/accounts/{quote(email, safe='@')}/delete",
            headers=smoke_headers(admin_api_key),
        )
    if response.status_code != 200:
        raise SmokeAccountError(
            f"POST /admin/accounts/{email}/delete answered {response.status_code}: {response.text[:300]!r}"
        )
    return dict(response.json())


def admin_finalize_account(
    *, connector_url: AnyUrl, admin_api_key: SecretStr, email: str
) -> SmokeAccountDeletionReport:
    """End an already-deleted account's grace period now, so it is really gone."""
    with httpx2.Client(timeout=_HTTP_TIMEOUT_SECONDS) as client:
        response = client.post(
            f"{origin_of(connector_url)}/admin/accounts/{quote(email, safe='@')}/finalize",
            headers=smoke_headers(admin_api_key),
        )
    if response.status_code != 200:
        raise SmokeAccountError(
            f"POST /admin/accounts/{email}/finalize answered {response.status_code}: {response.text[:300]!r}"
        )
    return parse_finalize_answer(response.json())


@pure
def parse_finalize_answer(payload: Mapping[str, Any]) -> SmokeAccountDeletionReport:
    """The finalize step's answer, refused unless it records an account that is now gone."""
    finalized_at = str(payload.get("finalized_at") or "")
    user_id = str(payload.get("user_id") or "")
    if not finalized_at or not user_id:
        raise SmokeAccountError(f"The finalize step did not report a finalized account: {dict(payload)!r}")
    raw_rows = payload.get("rows_deleted") or {}
    if not isinstance(raw_rows, Mapping):
        raise SmokeAccountError(f"The finalize step reported rows_deleted that is not a mapping: {raw_rows!r}")
    return SmokeAccountDeletionReport(
        user_id=NonEmptyStr(user_id),
        finalized_at=NonEmptyStr(finalized_at),
        rows_deleted_by_table={str(table): int(count) for table, count in raw_rows.items()},
        is_litellm_user_deleted=bool(payload.get("litellm_user_deleted")),
    )
