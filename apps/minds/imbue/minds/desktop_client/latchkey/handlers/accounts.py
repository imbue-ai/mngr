"""Accounts permission grant/deny flow (wire ``request_type == "accounts"``).

This module is a sibling handler under
:mod:`imbue.minds.desktop_client.latchkey.handlers`. It owns the flow for
*accounts* permission requests: an agent asking the user to let it list the
device's signed-in accounts (``GET /api/v1/accounts``) so it can discover an
account id/email to associate a workspace with.

Like the :mod:`.file_sharing` sibling -- and unlike :mod:`.workspace` -- the
grant is all-or-nothing with no parameters: there are no verb checkboxes, no
target, and nothing to edit before approving. Approval calls
``POST /permission-requests/approve/<id>`` on the gateway's
``permission-requests`` extension with no override body, so the gateway splices
the precomputed effect (a single fixed ``minds-accounts-read`` permission under
the pre-existing ``latchkey-self`` scope) into the requesting agent's per-host
``latchkey_permissions.json``. Denial drops the pending record via
``DELETE /permission-requests/<id>``.
"""

from collections.abc import Callable
from pathlib import Path
from typing import Final

from flask import Request
from flask import Response
from loguru import logger
from pydantic import Field

from imbue.minds.desktop_client.backend_resolver import BackendResolverInterface
from imbue.minds.desktop_client.backend_resolver import resolve_workspace_display_name
from imbue.minds.desktop_client.latchkey.gateway_client import AccountsRequestPayload
from imbue.minds.desktop_client.latchkey.gateway_client import LatchkeyGatewayClient
from imbue.minds.desktop_client.latchkey.gateway_client import LatchkeyGatewayClientError
from imbue.minds.desktop_client.latchkey.gateway_client import REQUEST_TYPE_ACCOUNTS
from imbue.minds.desktop_client.latchkey.gateway_client import StreamedPermissionRequest
from imbue.minds.desktop_client.latchkey.handlers.messaging import MngrMessageSender
from imbue.minds.desktop_client.latchkey.handlers.resolution import answer_verdict
from imbue.minds.desktop_client.latchkey.handlers.resolution import carry_grant_to_machine
from imbue.minds.desktop_client.latchkey.handlers.resolution import deny_request
from imbue.minds.desktop_client.latchkey.handlers.resolution import gateway_approval_failure_response
from imbue.minds.desktop_client.latchkey.response_events import RequestStatus
from imbue.minds.desktop_client.request_handler import RequestDetailPayload
from imbue.minds.desktop_client.request_handler import RequestEventHandler
from imbue.minds.desktop_client.request_handler import UiAccountsPermissionDetail
from imbue.minds.desktop_client.request_handler import UiUnsupportedDetail
from imbue.minds.desktop_client.responses import make_json_error_response
from imbue.mngr.primitives import AgentId
from imbue.mngr_latchkey.core import Latchkey

# Label shown on the inbox list card (lower-case, short).
_KIND_LABEL: Final[str] = "account access"


def _format_granted_message() -> str:
    return "Your request to list this device's signed-in accounts was granted."


def _format_denied_message() -> str:
    return "Your request to list this device's signed-in accounts was denied."


class AccountsPermissionGrantHandler(RequestEventHandler):
    """Handler for accounts permission requests.

    Thin, like the file-sharing sibling: it renders the yes/no dialog, asks the
    gateway to approve (no override -- the effect is fixed) or delete the pending
    request via :class:`LatchkeyGatewayClient`, writes the response event, and
    nudges the request's chat with the verdict (:mod:`.messaging`).
    """

    data_dir: Path = Field(frozen=True, description="Imbue Studio data directory (typically ``~/.minds``).")
    latchkey: Latchkey = Field(
        description="Latchkey wrapper, used to reach the plugin data dir a grant's permissions file lives under."
    )
    gateway_client: LatchkeyGatewayClient = Field(
        description=(
            "HTTP client used to call ``POST /permission-requests/approve/<id>`` and "
            "``DELETE /permission-requests/<id>`` on the gateway's bundled "
            "``permission-requests`` extension."
        ),
    )
    mngr_message_sender: MngrMessageSender = Field(
        description="Nudges the request's chat with the verdict on resolution (see :mod:`.messaging`).",
    )
    push_permissions_to_machine: Callable[[str], None] = Field(
        description=(
            "Pushes the freshly-spliced policy to the workspace's own machine, blocking until it lands "
            "there, and raising MachineOperationError when it does not. A no-op for a workspace whose "
            "agents run on this computer."
        ),
    )

    def handles_request_type(self) -> str:
        return REQUEST_TYPE_ACCOUNTS

    def kind_label(self) -> str:
        return _KIND_LABEL

    def display_name_for_event(self, permission_request: StreamedPermissionRequest) -> str:
        if not isinstance(permission_request.payload, AccountsRequestPayload):
            return ""
        return "Account access"

    def build_request_detail_payload(
        self,
        permission_request: StreamedPermissionRequest,
        backend_resolver: BackendResolverInterface,
    ) -> RequestDetailPayload:
        if not isinstance(permission_request.payload, AccountsRequestPayload):
            return UiUnsupportedDetail(message="Unsupported request type")
        parsed_agent_id = AgentId(permission_request.agent_id)
        ws_name = resolve_workspace_display_name(
            backend_resolver, parsed_agent_id, fallback=permission_request.agent_id
        )
        return UiAccountsPermissionDetail(
            request_id=permission_request.request_id,
            agent_id=permission_request.agent_id,
            ws_name=ws_name,
            rationale=permission_request.rationale,
        )

    def apply_grant_request(
        self,
        request: Request,
        permission_request: StreamedPermissionRequest,
        is_kept_on_machine: bool,
    ) -> Response:
        if not isinstance(permission_request.payload, AccountsRequestPayload):
            return make_json_error_response("Unsupported request type", status_code=500)
        request_event_id = permission_request.request_id

        # All-or-nothing grant: no override body, so the gateway applies the
        # precomputed fixed effect (the ``minds-accounts-read`` permission)
        # verbatim.
        try:
            self.gateway_client.approve_permission_request(request_event_id)
        except LatchkeyGatewayClientError as e:
            logger.warning("Could not approve accounts request {} via gateway: {}", request_event_id, e)
            return gateway_approval_failure_response(e)
        failure = carry_grant_to_machine(
            self.push_permissions_to_machine,
            self.mngr_message_sender,
            self.data_dir,
            permission_request,
            is_kept_on_machine,
        )
        if failure is not None:
            return failure

        return answer_verdict(
            self.mngr_message_sender,
            self.data_dir,
            permission_request,
            RequestStatus.GRANTED,
            _format_granted_message(),
            is_kept_on_machine,
        )

    def apply_deny_request(
        self,
        request: Request,
        permission_request: StreamedPermissionRequest,
        is_kept_on_machine: bool,
    ) -> Response:
        if not isinstance(permission_request.payload, AccountsRequestPayload):
            return make_json_error_response("Unsupported request type", status_code=500)
        return deny_request(
            self.gateway_client,
            self.mngr_message_sender,
            self.data_dir,
            permission_request,
            _format_denied_message(),
            is_kept_on_machine,
        )
