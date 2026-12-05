"""/ui/api routes for an account's master password (``specs/master-password/spec.md``, section 5.8).

Each names one signed-in account, by its user id:

- ``GET  /ui/api/accounts/<user_id>/master-password`` reads where the
  account's master password stands on this device.
- ``POST .../master-password/set`` gives an account that has none a first one.
- ``POST .../master-password/change`` changes it, with no need of the old one.
- ``POST .../master-password/remove`` leaves the account with none.
- ``POST .../master-password/unlock`` enters it on this device.
- ``POST .../master-password/confirm-removal`` has this device follow Imbue
  Cloud's answer that an account it knows to have a master password has none.
- ``POST .../master-password/decline-local-backups`` records "Not now": the
  answer to whether to set one, asked when a workspace that is not on Imbue
  Cloud is to be backed up under an account that has none (section 5.11).

A write that completes answers the account's status after it, in the shape of
the read. One that is refused answers a ``refusal`` from one vocabulary
(``MasterPasswordRefusal``), which the web client's own implementation of the
same operations shares, with a sentence fit to show and, for a removal, what
stands in its way. The bodies are wire models of ``ui_models``, so the front
end's generated types carry them.

"Not now" is kept for the account on this device, in ``config.toml``, and is
forgotten when a master password is set here: the account's owner has then
answered the other way, and an account that later has none again is asked
afresh.

These routes require the window's session cookie and are no part of
``/api/v1``, so no agent can call them: an agent must never be handed a master
password, nor be able to change or remove one. A request over the
same-machine socket, which every other ``/ui`` route admits, is refused here.
"""

from typing import Final

from flask import Blueprint
from flask import Response
from flask import request
from loguru import logger
from pydantic import Field
from pydantic import SecretStr
from pydantic import ValidationError

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.minds.desktop_client.connections.data_types import ProviderMaterializationOutcome
from imbue.minds.desktop_client.master_password import change_master_password
from imbue.minds.desktop_client.master_password import confirm_master_password_removal
from imbue.minds.desktop_client.master_password import name_removal_blockers
from imbue.minds.desktop_client.master_password import read_master_password_status
from imbue.minds.desktop_client.master_password import remove_master_password
from imbue.minds.desktop_client.master_password import set_master_password
from imbue.minds.desktop_client.master_password import unlock_with_master_password
from imbue.minds.desktop_client.state import get_state
from imbue.minds.desktop_client.supertokens_routes import bounce_latchkey_forward_supervisor
from imbue.minds.desktop_client.ui_auth import is_ui_request_authenticated
from imbue.minds.desktop_client.ui_auth import is_window_request_authenticated
from imbue.minds.desktop_client.ui_models import MasterPasswordRefusal
from imbue.minds.desktop_client.ui_models import UiMasterPasswordRefusal
from imbue.minds.desktop_client.ui_models import UiMasterPasswordStatus
from imbue.minds.desktop_client.ui_models import UiMasterPasswordWrite
from imbue.minds.desktop_client.workspace_record_store import WorkspaceRecordStore
from imbue.minds.errors import AccountKeyLockedError
from imbue.minds.errors import AccountKeyNotCurrentError
from imbue.minds.errors import DamagedKeyBundleError
from imbue.minds.errors import DefaultKeyUnavailableError
from imbue.minds.errors import MasterPasswordAlreadySetError
from imbue.minds.errors import MasterPasswordError
from imbue.minds.errors import MasterPasswordNotSetError
from imbue.minds.errors import MasterPasswordRemovalBlockedError
from imbue.minds.errors import MasterPasswordTooShortError
from imbue.minds.errors import MindsConfigError
from imbue.minds.errors import SealedBlobsKeptChangingError
from imbue.minds.errors import SyncCryptoError
from imbue.minds.errors import WrongMasterPasswordError

# The refusal and the HTTP status each error of an operation is answered with. An error that is
# in no row is a request that failed.
_REFUSAL_AND_STATUS_BY_ERROR_TYPE: Final[tuple[tuple[type[MasterPasswordError], MasterPasswordRefusal, int], ...]] = (
    (MasterPasswordTooShortError, MasterPasswordRefusal.PASSWORD_TOO_SHORT, 400),
    (WrongMasterPasswordError, MasterPasswordRefusal.WRONG_PASSWORD, 403),
    (AccountKeyLockedError, MasterPasswordRefusal.LOCKED, 409),
    (AccountKeyNotCurrentError, MasterPasswordRefusal.KEY_NOT_CURRENT, 409),
    (MasterPasswordAlreadySetError, MasterPasswordRefusal.ALREADY_SET, 409),
    (MasterPasswordNotSetError, MasterPasswordRefusal.NOT_SET, 409),
    (MasterPasswordRemovalBlockedError, MasterPasswordRefusal.REMOVAL_BLOCKED, 409),
    (SealedBlobsKeptChangingError, MasterPasswordRefusal.BLOBS_KEPT_CHANGING, 409),
    (DamagedKeyBundleError, MasterPasswordRefusal.DAMAGED_KEY_BUNDLE, 422),
    (DefaultKeyUnavailableError, MasterPasswordRefusal.DEFAULT_KEY_UNAVAILABLE, 503),
)
_REQUEST_FAILED_STATUS: Final[int] = 502

_WINDOW_ONLY_MESSAGE: Final[str] = (
    "An account's master password is set, changed, removed and entered by the account's owner in the app's "
    "window for that account, under Settings > Account. It is not available to an agent."
)


class UiMasterPasswordError(FrozenModel):
    """A request that could not be acted on at all (no session, no such account, a malformed body)."""

    error: str = Field(description="What was wrong with the request")


class _RequestedAccount(FrozenModel):
    """The signed-in account a request names, with the store that holds its key."""

    user_id: str = Field(description="The account's user id")
    email: str = Field(description="The account's email, which the plugin's commands take")
    record_store: WorkspaceRecordStore = Field(description="Holds the account's key files and records")


def _json_response(payload: FrozenModel, status_code: int) -> Response:
    return Response(payload.model_dump_json(), status=status_code, mimetype="application/json")


def _error_response(message: str, status_code: int) -> Response:
    return _json_response(UiMasterPasswordError(error=message), status_code)


def _requested_account(user_id: str) -> _RequestedAccount | Response:
    """The signed-in account the path names, or the response that says why the request cannot be acted on."""
    if not is_window_request_authenticated():
        if is_ui_request_authenticated():
            return _error_response(_WINDOW_ONLY_MESSAGE, 403)
        return _error_response("Not authenticated", 401)
    session_store = get_state().session_store
    if session_store is None or session_store.record_store is None:
        return _error_response("Sync is unavailable in this configuration", 503)
    email = session_store.get_account_email(user_id)
    if email is None and session_store.is_last_identity_read_failed:
        return _error_response("Couldn't check which accounts are signed in. Try again in a moment.", 503)
    if email is None:
        return _error_response("No signed-in account has that id", 404)
    return _RequestedAccount(user_id=user_id, email=email, record_store=session_store.record_store)


def _read_password() -> SecretStr | Response:
    body = request.get_json(silent=True, force=True)
    if not isinstance(body, dict):
        return _error_response("Invalid JSON body", 400)
    try:
        return UiMasterPasswordWrite.model_validate(body).password
    except ValidationError as e:
        # The error quotes what it was given, which is the password.
        logger.debug("Rejected a malformed master password body ({} problem(s))", e.error_count())
        return _error_response("Invalid JSON body", 400)


def _status_response(account: _RequestedAccount) -> Response:
    status = read_master_password_status(account.record_store, account.user_id)
    return _json_response(
        UiMasterPasswordStatus(state=status.state, removal_blockers=status.removal_blockers), status_code=200
    )


def _refusal_response(account: _RequestedAccount, error: MasterPasswordError) -> Response:
    refusal, status_code = next(
        (
            (row_refusal, row_status)
            for error_type, row_refusal, row_status in _REFUSAL_AND_STATUS_BY_ERROR_TYPE
            if isinstance(error, error_type)
        ),
        (MasterPasswordRefusal.REQUEST_FAILED, _REQUEST_FAILED_STATUS),
    )
    removal_blockers = (
        name_removal_blockers(account.record_store, account.user_id, error.workspace_ids, error.document_keys)
        if isinstance(error, MasterPasswordRemovalBlockedError)
        else ()
    )
    logger.info("Refused a master password operation for account {}: {}", account.user_id[:8], refusal)
    return _json_response(
        UiMasterPasswordRefusal(refusal=refusal, error=str(error), removal_blockers=removal_blockers), status_code
    )


def _key_file_failure_response(error: SyncCryptoError) -> Response:
    """The connector accepted the operation and this device could not write its key files: its next check settles it."""
    logger.warning("Could not write an account's key files after a master password operation: {}", error)
    return _json_response(
        UiMasterPasswordRefusal(refusal=MasterPasswordRefusal.REQUEST_FAILED, error=str(error)),
        _REQUEST_FAILED_STATUS,
    )


def _make_workspaces_reachable_with_the_new_key(account: _RequestedAccount) -> None:
    """This device now holds a key it did not hold: apply what the account's records carry under it, at once.

    The page that follows then draws the account's cloud workspaces as
    connecting, and its connections as usable, without waiting for a sync
    pass. The pass is asked for all the same.
    """
    state = get_state()
    is_ssh_material_written = account.record_store.materialize_account_synced_secrets(account.user_id, account.email)
    if state.sync_scheduler is not None:
        state.sync_scheduler.kick()
    provider_materializer = state.provider_materializer
    is_provider_settings_changed = (
        provider_materializer is not None
        and provider_materializer.materialize() is ProviderMaterializationOutcome.CHANGED
    )
    # The materializer bounces discovery itself when the settings file changed.
    if is_ssh_material_written and not is_provider_settings_changed:
        bounce_latchkey_forward_supervisor(state.latchkey_forward_supervisor)


def _wake_ui_publisher() -> None:
    """Have every window's frames derived again after a write, done or refused.

    The providers frame says whether an account is locked on this device and
    whether it can own a connection here, both read from its key files. A
    refusal moves them too, where the write found the account's bundle
    changed on another device.
    """
    ui_publisher = get_state().ui_publisher
    if ui_publisher is not None:
        ui_publisher.notify_change()


def _handle_master_password_read(user_id: str) -> Response:
    """GET /ui/api/accounts/<user_id>/master-password."""
    account = _requested_account(user_id)
    if isinstance(account, Response):
        return account
    return _status_response(account)


def _handle_master_password_set(user_id: str) -> Response:
    """POST /ui/api/accounts/<user_id>/master-password/set."""
    account = _requested_account(user_id)
    if isinstance(account, Response):
        return account
    password = _read_password()
    if isinstance(password, Response):
        return password
    try:
        set_master_password(
            account.record_store, get_state().backend_resolver, account.user_id, account.email, password
        )
    except MasterPasswordError as e:
        return _refusal_response(account, e)
    except SyncCryptoError as e:
        return _key_file_failure_response(e)
    finally:
        _wake_ui_publisher()
    _forget_declined_local_backups(account)
    _make_workspaces_reachable_with_the_new_key(account)
    return _status_response(account)


def _handle_master_password_change(user_id: str) -> Response:
    """POST /ui/api/accounts/<user_id>/master-password/change."""
    account = _requested_account(user_id)
    if isinstance(account, Response):
        return account
    password = _read_password()
    if isinstance(password, Response):
        return password
    try:
        change_master_password(account.record_store, account.user_id, account.email, password)
    except MasterPasswordError as e:
        return _refusal_response(account, e)
    except SyncCryptoError as e:
        return _key_file_failure_response(e)
    finally:
        _wake_ui_publisher()
    return _status_response(account)


def _handle_master_password_remove(user_id: str) -> Response:
    """POST /ui/api/accounts/<user_id>/master-password/remove."""
    account = _requested_account(user_id)
    if isinstance(account, Response):
        return account
    try:
        remove_master_password(account.record_store, account.user_id, account.email)
    except MasterPasswordError as e:
        return _refusal_response(account, e)
    except SyncCryptoError as e:
        return _key_file_failure_response(e)
    finally:
        _wake_ui_publisher()
    sync_scheduler = get_state().sync_scheduler
    if sync_scheduler is not None:
        sync_scheduler.kick()
    return _status_response(account)


def _handle_master_password_unlock(user_id: str) -> Response:
    """POST /ui/api/accounts/<user_id>/master-password/unlock."""
    account = _requested_account(user_id)
    if isinstance(account, Response):
        return account
    password = _read_password()
    if isinstance(password, Response):
        return password
    try:
        unlock_with_master_password(account.record_store, account.user_id, account.email, password)
    except MasterPasswordError as e:
        return _refusal_response(account, e)
    except SyncCryptoError as e:
        return _key_file_failure_response(e)
    finally:
        _wake_ui_publisher()
    _make_workspaces_reachable_with_the_new_key(account)
    return _status_response(account)


def _handle_master_password_confirm_removal(user_id: str) -> Response:
    """POST /ui/api/accounts/<user_id>/master-password/confirm-removal."""
    account = _requested_account(user_id)
    if isinstance(account, Response):
        return account
    try:
        confirm_master_password_removal(account.record_store, account.user_id, account.email)
    except MasterPasswordError as e:
        return _refusal_response(account, e)
    except SyncCryptoError as e:
        return _key_file_failure_response(e)
    finally:
        _wake_ui_publisher()
    sync_scheduler = get_state().sync_scheduler
    if sync_scheduler is not None:
        sync_scheduler.kick()
    return _status_response(account)


def _forget_declined_local_backups(account: _RequestedAccount) -> None:
    """Forget the account's "Not now" on this device. A config file that cannot be written leaves the set as done."""
    minds_config = get_state().minds_config
    if minds_config is None:
        return
    try:
        minds_config.set_is_master_password_declined_for_local_backups(account.user_id, False)
    except MindsConfigError as e:
        logger.warning("Could not forget the declined master password of account {}: {}", account.user_id[:8], e)


def _handle_decline_local_backups(user_id: str) -> Response:
    """POST /ui/api/accounts/<user_id>/master-password/decline-local-backups."""
    account = _requested_account(user_id)
    if isinstance(account, Response):
        return account
    minds_config = get_state().minds_config
    if minds_config is None:
        return _error_response("Settings storage is not configured", 503)
    try:
        minds_config.set_is_master_password_declined_for_local_backups(account.user_id, True)
    except MindsConfigError as e:
        logger.warning("Could not record the declined master password of account {}: {}", account.user_id[:8], e)
        return _error_response(f"Could not save the answer: {e}", 500)
    return Response(status=204)


def register_master_password_routes(blueprint: Blueprint) -> None:
    """Register this area's /ui/api routes on the shared /ui blueprint."""
    base = "/api/accounts/<user_id>/master-password"
    blueprint.add_url_rule(base, view_func=_handle_master_password_read)
    blueprint.add_url_rule(f"{base}/set", view_func=_handle_master_password_set, methods=["POST"])
    blueprint.add_url_rule(f"{base}/change", view_func=_handle_master_password_change, methods=["POST"])
    blueprint.add_url_rule(f"{base}/remove", view_func=_handle_master_password_remove, methods=["POST"])
    blueprint.add_url_rule(f"{base}/unlock", view_func=_handle_master_password_unlock, methods=["POST"])
    blueprint.add_url_rule(
        f"{base}/confirm-removal", view_func=_handle_master_password_confirm_removal, methods=["POST"]
    )
    blueprint.add_url_rule(f"{base}/decline-local-backups", view_func=_handle_decline_local_backups, methods=["POST"])
