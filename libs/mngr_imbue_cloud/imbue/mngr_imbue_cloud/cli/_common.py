"""Shared helpers for imbue_cloud CLI subcommands.

Each subcommand needs to find the on-disk session store and to build a
connector client. We deliberately don't bring up the full mngr command
context here -- these commands are plugin-local and don't need to load
plugins, agent types, or providers.
"""

import functools as _functools
import json as _json
import os
import sys
from pathlib import Path
from typing import Any
from typing import NoReturn

import click
from pydantic import AnyUrl

from imbue.mngr_imbue_cloud.config import ACCOUNTS_URL_ENV_VAR
from imbue.mngr_imbue_cloud.config import CONNECTOR_URL_ENV_VAR
from imbue.mngr_imbue_cloud.config import get_active_profile_dir
from imbue.mngr_imbue_cloud.config import get_sessions_dir
from imbue.mngr_imbue_cloud.connector.client import ImbueCloudConnectorClient
from imbue.mngr_imbue_cloud.connector.session_store import ImbueCloudSessionStore
from imbue.mngr_imbue_cloud.errors import ImbueCloudAccountDeletedError
from imbue.mngr_imbue_cloud.errors import ImbueCloudAccountSuspendedError
from imbue.mngr_imbue_cloud.errors import ImbueCloudClientTooOldError
from imbue.mngr_imbue_cloud.errors import ImbueCloudDataKeyError
from imbue.mngr_imbue_cloud.errors import ImbueCloudEmailNotVerifiedError
from imbue.mngr_imbue_cloud.errors import ImbueCloudError
from imbue.mngr_imbue_cloud.errors import ImbueCloudPlanRefusedError
from imbue.mngr_imbue_cloud.errors import ImbueCloudQuotaExceededError
from imbue.mngr_imbue_cloud.errors import ImbueCloudRateLimitedError
from imbue.mngr_imbue_cloud.errors import ImbueCloudSealedBlobsRefusedError
from imbue.mngr_imbue_cloud.errors import ImbueCloudSessionExpiredError
from imbue.mngr_imbue_cloud.errors import ImbueCloudShareRefusedError
from imbue.mngr_imbue_cloud.errors import ImbueCloudUserNotFoundError
from imbue.mngr_imbue_cloud.errors import RATE_LIMITED_CODE
from imbue.mngr_imbue_cloud.primitives import ImbueCloudAccount

_DEFAULT_HOST_DIR_ENV_VAR = "MNGR_HOST_DIR"


def get_default_host_dir() -> Path:
    """Resolve the active mngr default host dir.

    Honors ``MNGR_HOST_DIR`` (the same env var mngr uses), defaulting to ``~/.mngr``.
    """
    env_value = os.environ.get(_DEFAULT_HOST_DIR_ENV_VAR)
    if env_value:
        return Path(env_value).expanduser()
    return Path("~/.mngr").expanduser()


def make_session_store() -> ImbueCloudSessionStore:
    """Build a session store rooted at the current mngr profile.

    Plugin CLI subcommands run outside the full ``MngrContext`` (we don't
    load plugins/agent types/providers for plugin-local commands), so we
    resolve the active profile by reading ``<host_dir>/config.toml``
    directly, mirroring what mngr does internally.
    """
    profile_dir = get_active_profile_dir(get_default_host_dir())
    return ImbueCloudSessionStore(sessions_dir=get_sessions_dir(profile_dir))


def resolve_connector_url(override: str | None) -> str:
    """Resolve the connector URL: explicit flag > env var.

    There is no baked-in default; callers must either pass ``--connector-url``
    or set ``MNGR__PROVIDERS__IMBUE_CLOUD__CONNECTOR_URL`` in the environment.
    minds always passes the env var via the ImbueCloudCli wrapper, so this
    only fires when someone invokes the CLI directly without setting up.
    """
    if override:
        return override.rstrip("/")
    env_value = os.environ.get(CONNECTOR_URL_ENV_VAR)
    if env_value:
        return env_value.rstrip("/")
    fail_with_json(
        f"No connector URL configured: pass --connector-url <url> or set ${CONNECTOR_URL_ENV_VAR}.",
        error_class="UsageError",
        exit_code=2,
    )


def resolve_accounts_url(override: str | None) -> str | None:
    """Resolve the browser accounts-origin URL: explicit flag > env var > None.

    None means the tier has no dedicated accounts origin (dev/CI tiers), so
    browser pages are served on the connector host itself and callers should
    fall back to the connector URL.
    """
    if override:
        return override.rstrip("/")
    env_value = os.environ.get(ACCOUNTS_URL_ENV_VAR)
    if env_value:
        return env_value.rstrip("/")
    return None


def make_connector_client(connector_url: str | None) -> ImbueCloudConnectorClient:
    return ImbueCloudConnectorClient(base_url=AnyUrl(resolve_connector_url(connector_url)))


def emit_json(data: Any) -> None:
    """Print a JSON-serialisable object to stdout, followed by a newline."""
    click.echo(_json.dumps(data, indent=2, default=str))


def fail_with_json(message: str, *, exit_code: int = 1, **extra: Any) -> NoReturn:
    """Print a JSON error body to stderr and exit with the given code."""
    body: dict[str, Any] = {"error": message}
    body.update(extra)
    click.echo(_json.dumps(body, indent=2, default=str), err=True)
    sys.exit(exit_code)


def parse_account(value: str) -> ImbueCloudAccount:
    try:
        return ImbueCloudAccount(value)
    except ValueError as exc:
        fail_with_json(f"Invalid account email: {exc}")


def resolve_account_or_active(store: ImbueCloudSessionStore, value: str | None) -> ImbueCloudAccount:
    """Parse ``value`` if present, else fall back to the active account.

    Used by every ``mngr imbue_cloud ...`` sub-command that takes
    ``--account``. ``--account`` can be omitted; we resolve to the
    active account written by ``auth use`` (or implicitly by ``auth
    signin``). Errors with a helpful message when neither path produces
    an account, listing the signed-in candidates if any.
    """
    if value:
        return parse_account(value)
    active = store.get_active_account()
    if active is not None:
        return active
    known = store.list_accounts()
    if known:
        candidate_list = ", ".join(str(account) for account in known)
        fail_with_json(
            "No active account is set; pass --account <email> or run `mngr imbue_cloud "
            f"auth use --account <email>`. Signed-in accounts: {candidate_list}",
            error_class="UsageError",
        )
    fail_with_json(
        "No imbue_cloud accounts are signed in; run `mngr imbue_cloud auth signin --account <email>` first.",
        error_class="UsageError",
    )


def handle_imbue_cloud_errors(func):
    """Decorator that translates ImbueCloudError into structured JSON failures.

    Quota rejections keep their structured detail (``code: quota_exceeded``
    plus entitlement/limit/current) so callers -- e.g. minds' quota-pressure
    eviction -- can key off the code instead of parsing message text.
    Verification rejections likewise keep ``code: email_not_verified`` (plus
    the email) so callers can prompt the user contextually, and a session that
    can no longer be refreshed keeps ``code: session_expired`` (plus the
    account) so callers can ask for a fresh sign-in. A refusal over the
    account's data key keeps the connector's ``code``, and the rows it names
    under ``records`` and ``documents``.
    """

    @_functools.wraps(func)
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except ImbueCloudQuotaExceededError as exc:
            fail_with_json(
                str(exc),
                error_class=type(exc).__name__,
                code="quota_exceeded",
                entitlement=exc.entitlement,
                limit=exc.limit,
                current=exc.current,
            )
        except ImbueCloudEmailNotVerifiedError as exc:
            fail_with_json(
                str(exc),
                error_class=type(exc).__name__,
                code="email_not_verified",
                email=exc.email,
            )
        except ImbueCloudAccountSuspendedError as exc:
            # The message carries the support contact; the code lets callers
            # (e.g. the minds desktop client) key off the refusal structurally.
            fail_with_json(
                str(exc),
                error_class=type(exc).__name__,
                code="account_suspended",
            )
        except ImbueCloudAccountDeletedError as exc:
            fail_with_json(
                str(exc),
                error_class=type(exc).__name__,
                code="account_deleted",
            )
        except ImbueCloudClientTooOldError as exc:
            fail_with_json(
                str(exc),
                error_class=type(exc).__name__,
                code="client_too_old",
                min_version=exc.min_version,
                sunset_date=exc.sunset_date,
            )
        except ImbueCloudUserNotFoundError as exc:
            # A miss is an expected answer (the address may simply have no
            # account yet), so callers key off the code rather than the text.
            fail_with_json(str(exc), error_class=type(exc).__name__, code="user_not_found")
        except ImbueCloudRateLimitedError as exc:
            fail_with_json(str(exc), error_class=type(exc).__name__, code=RATE_LIMITED_CODE)
        except ImbueCloudSessionExpiredError as exc:
            fail_with_json(str(exc), error_class=type(exc).__name__, code="session_expired", account=exc.account)
        except ImbueCloudPlanRefusedError as exc:
            # The message is the connector's own reason, which no retry changes.
            fail_with_json(str(exc), error_class=type(exc).__name__, code="plan_refused")
        except ImbueCloudShareRefusedError as exc:
            # The desktop keys off the code: grants_out_of_date means push, then
            # retry once; grants_refused carries the refused entries.
            if exc.refusals:
                fail_with_json(str(exc), error_class=type(exc).__name__, code=exc.code, refusals=list(exc.refusals))
            fail_with_json(str(exc), error_class=type(exc).__name__, code=exc.code)
        except ImbueCloudSealedBlobsRefusedError as exc:
            # The rows are named in the shape the connector names them, and both
            # keys are always present, so the desktop reads one shape whether
            # or not the refusal named any.
            fail_with_json(
                str(exc),
                error_class=type(exc).__name__,
                code=exc.code,
                records=[{"workspace_id": workspace_id} for workspace_id in exc.workspace_ids],
                documents=[{"kind": kind, "doc_id": doc_id} for kind, doc_id in exc.document_keys],
            )
        except ImbueCloudDataKeyError as exc:
            fail_with_json(str(exc), error_class=type(exc).__name__, code=exc.code)
        except ImbueCloudError as exc:
            fail_with_json(str(exc), error_class=type(exc).__name__)

    return wrapper
