"""A browser sign-in, run on this computer for one workspace's machine.

A sign-in needs the computer the user sits at, so the backend runs it: as a
program of its own, which the page can end, and which stores the account where
the workspace's machine reads it.

* For a workspace on this computer the sign-in runs against this computer's own
  latchkey directory.
* For a remote machine with no doorway it runs against this computer's copy of
  the machine's store, and the account is then pushed to the machine.
* For a remote machine whose doorway takes credentials it runs in a directory
  made for this one sign-in. The one account is exported from it under a key
  made for the delivery and handed to the doorway's ``credentials/add``, and
  the directory is removed. The machine's own key is not read for it.

Each is one blocking call that returns when the sign-in has ended.

A sign-in may name a method the service has beside its own sign-in
(:data:`~imbue.mngr_latchkey.core.SIGN_IN_METHODS_BY_SERVICE`). GitHub's own
creates a personal access token in the browser latchkey drives, and its
``APP`` method authorizes a GitHub app in the user's own browser.
"""

# CLEANUP: drop the sign-in against this computer's copy of a remote machine (and the push that follows
# it) in phase 14 of specs/web-desktop-consolidation/spec.md, once every machine runs a doorway.

import base64
import json
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Final
from uuid import uuid4

from loguru import logger
from pydantic import Field
from pydantic import JsonValue
from pydantic import PrivateAttr

from imbue.concurrency_group.concurrency_group import ConcurrencyExceptionGroup
from imbue.concurrency_group.event_utils import ShutdownEvent
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.model_update import to_update
from imbue.imbue_common.mutable_model import MutableModel
from imbue.minds.desktop_client.latchkey.machine_latchkey import machine_latchkey_for_host
from imbue.minds.desktop_client.latchkey.machine_operations import MachineOperator
from imbue.minds.desktop_client.latchkey.owner_operations import OperationContext
from imbue.minds.desktop_client.latchkey.owner_operations import OperationErrorCode
from imbue.minds.desktop_client.latchkey.owner_operations import OperationRefusedError
from imbue.minds.desktop_client.latchkey.owner_operations import build_snapshot_from_copies
from imbue.minds.desktop_client.latchkey.owner_operations import require_host_id
from imbue.minds.desktop_client.latchkey.permission_overview import probe_system_browser_login_support
from imbue.mngr_latchkey.catalog_registrations import hold_mcp_sign_in_to_what_its_server_publishes
from imbue.mngr_latchkey.catalog_registrations import registered_service_entry_from_catalog_registration
from imbue.mngr_latchkey.core import Latchkey
from imbue.mngr_latchkey.core import LatchkeyError
from imbue.mngr_latchkey.core import SIGN_IN_METHODS_BY_SERVICE
from imbue.mngr_latchkey.core import SignInMethod
from imbue.mngr_latchkey.core import is_account_chosen_in_system_browser_login
from imbue.mngr_latchkey.custom_services import CustomServiceError
from imbue.mngr_latchkey.custom_services import is_custom_service_name
from imbue.mngr_latchkey.custom_services import is_mcp_login_registration
from imbue.mngr_latchkey.mcp_metadata import FetchJson
from imbue.mngr_latchkey.remote.doorway_owner import DOORWAY_OWNER_PATH_PREFIX
from imbue.mngr_latchkey.remote.doorway_owner import DoorwayOwnerRequest
from imbue.mngr_latchkey.remote.doorway_owner import DoorwayOwnerResponse
from imbue.mngr_latchkey.remote.sign_in_store import export_account_bundle
from imbue.mngr_latchkey.remote.sign_in_store import generate_delivery_key
from imbue.mngr_latchkey.remote.sign_in_store import materialize_sign_in_store
from imbue.mngr_latchkey.remote.sign_in_store import remove_sign_in_store
from imbue.mngr_latchkey.remote.sign_in_store import sign_in_stores_dir
from imbue.mngr_latchkey.store import LatchkeyStoreError

# The operation that takes a signed-in account, as a doorway's status names it.
CREDENTIALS_ADD_OPERATION: Final[str] = "credentials.add"
_CREDENTIALS_ADD_PATH: Final[str] = f"{DOORWAY_OWNER_PATH_PREFIX}credentials/add"
_CATALOG_PATH: Final[str] = f"{DOORWAY_OWNER_PATH_PREFIX}catalog"
_REGISTERED_SERVICE_KIND: Final[str] = "REGISTERED"
# The account ``MachineOperator.connect_service`` takes for every stored account of a service.
_EVERY_ACCOUNT: Final[str] = ""


class SignInAnswer(FrozenModel):
    """What a sign-in answers the page with."""

    status_code: int = Field(description="The status of the answer")
    body: dict[str, JsonValue] = Field(description="The answer's body")


class SignIns(MutableModel):
    """The browser sign-ins this app is running, so that the page can end the one it started."""

    _shutdown_event_by_workspace: dict[str, ShutdownEvent] = PrivateAttr(default_factory=dict)
    _lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)

    def begin(self, workspace_agent_id: str) -> ShutdownEvent:
        """Record a sign-in for the workspace as running, ending one it still had, and return what ends this one."""
        shutdown_event = ShutdownEvent.build_root()
        with self._lock:
            previous = self._shutdown_event_by_workspace.get(workspace_agent_id)
            self._shutdown_event_by_workspace[workspace_agent_id] = shutdown_event
        if previous is not None:
            previous.set()
        return shutdown_event

    def finish(self, workspace_agent_id: str, shutdown_event: ShutdownEvent) -> None:
        """Forget a sign-in that has ended."""
        with self._lock:
            if self._shutdown_event_by_workspace.get(workspace_agent_id) is shutdown_event:
                del self._shutdown_event_by_workspace[workspace_agent_id]

    def cancel(self, workspace_agent_id: str) -> None:
        """End the sign-in the workspace has running, if it has one."""
        with self._lock:
            shutdown_event = self._shutdown_event_by_workspace.get(workspace_agent_id)
        if shutdown_event is not None:
            shutdown_event.set()

    def cancel_all(self) -> None:
        """End every sign-in that is running, as the page's Cancel ends one: for when the app stops."""
        with self._lock:
            shutdown_events = tuple(self._shutdown_event_by_workspace.values())
        for shutdown_event in shutdown_events:
            shutdown_event.set()


def _cancellation() -> OperationRefusedError:
    return OperationRefusedError(OperationErrorCode.SIGN_IN_CANCELLED, "The sign-in was cancelled.")


def _refuse_when_cancelled(shutdown_event: ShutdownEvent) -> None:
    """Refuse a sign-in that has been ended.

    Raises:
        OperationRefusedError: when the sign-in was ended.
    """
    if shutdown_event.is_set():
        raise _cancellation()


def _stored_accounts(store: Latchkey, service_name: str) -> tuple[str, ...]:
    return tuple(entry.account for entry in store.auth_list(is_offline=True).get(service_name, ()))


def _run_browser_sign_in(
    store: Latchkey,
    shutdown_event: ShutdownEvent,
    service_name: str,
    # The account to sign in again, or None for a sign-in whose account the browser names.
    account: str | None,
    is_new_account: bool,
    method: SignInMethod | None,
) -> str | None:
    """Run latchkey's browser sign-in against ``store`` and return the account it stored, or None when that is not known.

    Latchkey files the credential under whoever signed in, so the account is
    read back from the store: the one that was not there before, else the one
    asked for, else the service's only one. A sign-in to an account the store
    already held, of a service with several, leaves none of the three.

    Raises:
        OperationRefusedError: when the sign-in was ended or failed.
    """
    _refuse_when_cancelled(shutdown_event)
    accounts_before = _stored_accounts(store, service_name)
    try:
        if method is not None:
            # A method is an authorization in the user's own browser, another account's too: the service asks
            # there which account to continue as.
            is_success, detail = store.auth_browser_by_method(
                service_name, method, is_ephemeral=False, is_system_browser=True
            )
        elif is_new_account:
            # Another account needs a sign-in that lets the user pick one other than the one logged in: the user's
            # own browser where the service asks there which account to use, an empty browser otherwise.
            is_success, detail = store.add_account(
                service_name,
                is_system_browser=is_account_chosen_in_system_browser_login(service_name)
                and probe_system_browser_login_support(store, service_name),
            )
        else:
            is_success, detail = store.auth_browser(
                service_name,
                # Latchkey refuses an account its directory does not store.
                account=account if account in accounts_before else None,
                is_system_browser=probe_system_browser_login_support(store, service_name),
            )
    except ConcurrencyExceptionGroup as group:
        # A sign-in is several latchkey commands, and one that is to start after the sign-in was ended raises.
        if shutdown_event.is_set():
            raise _cancellation() from group
        raise
    _refuse_when_cancelled(shutdown_event)
    if not is_success:
        raise OperationRefusedError(
            OperationErrorCode.SIGN_IN_FAILED,
            f"The sign-in to '{service_name}' did not finish.",
            detail=detail or None,
        )
    accounts_after = _stored_accounts(store, service_name)
    added = tuple(stored for stored in accounts_after if stored not in accounts_before)
    if len(added) == 1:
        return added[0]
    elif account is not None and account in accounts_after:
        return account
    elif len(accounts_after) == 1:
        return accounts_after[0]
    else:
        return None


def _require_known_account(signed_in_account: str | None, service_name: str) -> str:
    """The account a sign-in stored.

    Raises:
        OperationRefusedError: when the sign-in left it unknown which account it stored.
    """
    if signed_in_account is None:
        raise OperationRefusedError(
            OperationErrorCode.SIGN_IN_ACCOUNT_UNKNOWN,
            f"The sign-in to '{service_name}' finished, but it is not known which account it stored.",
        )
    return signed_in_account


def _cancellable(store: Latchkey, shutdown_event: ShutdownEvent) -> Latchkey:
    return store.model_copy_update(to_update(store.field_ref().shutdown_event, shutdown_event))


def _parsed_json_object(answer: DoorwayOwnerResponse) -> dict[str, JsonValue]:
    """The JSON object a doorway answered with; empty when its body is not one."""
    try:
        parsed = json.loads(answer.body)
    except ValueError as e:
        logger.debug("A doorway's answer is not JSON: {}", e)
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _registered_service_entries(
    operator: MachineOperator, workspace_agent_id: str, signed_in_service_name: str, fetch_json: FetchJson
) -> dict[str, JsonValue]:
    """The registered services of the workspace's machine, as entries of a latchkey config, read from its catalog.

    A service whose name or description a registration could not have is left
    out and logged. So is ``signed_in_service_name``, the one whose sign-in
    opens a browser, when it is an MCP server's and its server does not
    publish the sign-in the machine describes.

    Raises:
        MachineOperationError: when the machine cannot be asked.
        OperationRefusedError: when the machine does not answer its catalog.
    """
    answer = operator.send_doorway_request(workspace_agent_id, DoorwayOwnerRequest(method="GET", path=_CATALOG_PATH))
    if answer.status_code != 200:
        raise OperationRefusedError(
            OperationErrorCode.SIGN_IN_FAILED,
            "The machine did not answer what it supports.",
            detail=f"The machine's catalog answered HTTP {answer.status_code}.",
        )
    services = _parsed_json_object(answer).get("services")
    entries: dict[str, JsonValue] = {}
    for service in services if isinstance(services, list) else ():
        if not isinstance(service, dict) or service.get("kind") != _REGISTERED_SERVICE_KIND:
            continue
        name, registration = service.get("name"), service.get("registration")
        if not isinstance(name, str) or not isinstance(registration, dict):
            continue
        try:
            if not is_custom_service_name(name):
                raise CustomServiceError("its name is not one a machine registers a service under.")
            entry = registered_service_entry_from_catalog_registration(name, registration)
            if name == signed_in_service_name and is_mcp_login_registration(entry):
                hold_mcp_sign_in_to_what_its_server_publishes(entry, fetch_json)
            entries[name] = entry
        except CustomServiceError as e:
            logger.warning("Left the service {!r} a machine says it registered out of a sign-in: {}", name, e)
    return entries


def _sign_in_and_hand_to_doorway(
    context: OperationContext,
    operator: MachineOperator,
    shutdown_event: ShutdownEvent,
    workspace_agent_id: str,
    service_name: str,
    account: str | None,
    is_new_account: bool,
    method: SignInMethod | None,
) -> SignInAnswer:
    """Sign in inside a directory made for it, and hand the one account to the machine's doorway."""
    latchkey = context.access.latchkey
    entries = _registered_service_entries(
        operator, workspace_agent_id, service_name, context.access.fetch_well_known_json
    )
    _refuse_when_cancelled(shutdown_event)
    store_dir = sign_in_stores_dir(latchkey.plugin_data_dir) / uuid4().hex
    try:
        signed_in_account, body = _export_signed_in_account(
            latchkey, store_dir, entries, shutdown_event, service_name, account, is_new_account, method
        )
    finally:
        remove_sign_in_store(store_dir)
    answer = operator.send_doorway_request(
        workspace_agent_id,
        DoorwayOwnerRequest(
            method="POST",
            path=_CREDENTIALS_ADD_PATH,
            headers={"Content-Type": "application/json"},
            body=json.dumps(body).encode("utf-8"),
        ),
    )
    answered = _parsed_json_object(answer)
    if answer.status_code >= 400:
        return SignInAnswer(status_code=answer.status_code, body=answered)
    return SignInAnswer(status_code=answer.status_code, body={**answered, "account": signed_in_account})


def _export_signed_in_account(
    latchkey: Latchkey,
    store_dir: Path,
    registered_service_entries: Mapping[str, JsonValue],
    shutdown_event: ShutdownEvent,
    service_name: str,
    account: str | None,
    is_new_account: bool,
    method: SignInMethod | None,
) -> tuple[str, dict[str, JsonValue]]:
    """Sign in inside ``store_dir`` and return the account it stored with the body that hands it to a doorway."""
    try:
        materialize_sign_in_store(latchkey.latchkey_directory, store_dir, registered_service_entries)
    except LatchkeyStoreError as e:
        raise OperationRefusedError(
            OperationErrorCode.SIGN_IN_FAILED, "The sign-in could not be prepared.", detail=str(e)
        ) from e
    store = Latchkey(
        latchkey_directory=store_dir, latchkey_binary=latchkey.latchkey_binary, shutdown_event=shutdown_event
    )
    signed_in_account = _require_known_account(
        _run_browser_sign_in(store, shutdown_event, service_name, account, is_new_account, method),
        service_name,
    )
    delivery_key = generate_delivery_key()
    try:
        bundle = export_account_bundle(store, service_name, signed_in_account, delivery_key)
    except LatchkeyError as e:
        raise OperationRefusedError(
            OperationErrorCode.SIGN_IN_FAILED,
            "The signed-in account could not be handed to the machine.",
            detail=str(e),
        ) from e
    return signed_in_account, {
        "service": service_name,
        "account": signed_in_account,
        "bundle": {
            "store": base64.b64encode(bundle.content).decode("ascii"),
            "data_format_version": base64.b64encode(bundle.data_format_version.encode("utf-8")).decode("ascii"),
            "key": delivery_key.get_secret_value(),
        },
    }


def _sign_in_on_copy(
    context: OperationContext,
    shutdown_event: ShutdownEvent,
    workspace_agent_id: str,
    service_name: str,
    account: str | None,
    is_new_account: bool,
    method: SignInMethod | None,
) -> SignInAnswer:
    """Sign in against the store this computer keeps for the workspace's machine, and push the account to it."""
    host_id = require_host_id(context, workspace_agent_id)
    operator = context.machine_operator
    if operator is not None:
        operator.read(workspace_agent_id)
    machine_latchkey = machine_latchkey_for_host(context.access.latchkey, host_id)
    stored_account = _run_browser_sign_in(
        _cancellable(machine_latchkey, shutdown_event),
        shutdown_event,
        service_name,
        account,
        is_new_account,
        method,
    )
    if operator is not None:
        # A sign-in whose account is not known still renewed a credential in the copy, which the next read of the
        # machine would write over: the service's accounts are all handed over, and the sign-in is refused after.
        operator.connect_service(
            workspace_agent_id, service_name, _EVERY_ACCOUNT if stored_account is None else stored_account
        )
    signed_in_account = _require_known_account(stored_account, service_name)
    snapshot = build_snapshot_from_copies(context, host_id)
    return SignInAnswer(
        status_code=200, body={"snapshot": snapshot.model_dump(mode="json"), "account": signed_in_account}
    )


def run_sign_in(
    context: OperationContext,
    sign_ins: SignIns,
    workspace_agent_id: str,
    service_name: str,
    # The account to sign in again, or None for a sign-in whose account the browser names.
    account: str | None,
    is_new_account: bool,
    # The way to sign in to the service in place of its own sign-in, or None for its own.
    method: SignInMethod | None,
) -> SignInAnswer:
    """``credentials/sign-in``: run one browser sign-in for a workspace's machine, to its end.

    Raises:
        OperationRefusedError: when the sign-in was cancelled or failed, or
            the service has no such ``method``.
        MachineOperationError: when the workspace's machine cannot be reached.
    """
    if method is not None and method not in SIGN_IN_METHODS_BY_SERVICE.get(service_name, frozenset()):
        raise OperationRefusedError(
            OperationErrorCode.BAD_REQUEST, f"The service '{service_name}' is not signed in to by the method {method}."
        )
    operator = context.machine_operator
    # Recorded before the machine is asked anything, so that a Cancel sent while it is asked ends this sign-in.
    shutdown_event = sign_ins.begin(workspace_agent_id)
    try:
        operations = frozenset[str]() if operator is None else operator.read_doorway_operations(workspace_agent_id)
        if operator is not None and CREDENTIALS_ADD_OPERATION in operations:
            return _sign_in_and_hand_to_doorway(
                context,
                operator,
                shutdown_event,
                workspace_agent_id,
                service_name,
                account,
                is_new_account,
                method,
            )
        return _sign_in_on_copy(
            context, shutdown_event, workspace_agent_id, service_name, account, is_new_account, method
        )
    finally:
        sign_ins.finish(workspace_agent_id, shutdown_event)
