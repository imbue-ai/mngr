from collections.abc import Mapping
from typing import Final
from typing import assert_never

from pydantic import JsonValue

from imbue.imbue_common.pure import pure
from imbue.mngr_latchkey.custom_services import CustomServiceError
from imbue.mngr_latchkey.custom_services import LoginFlow
from imbue.mngr_latchkey.custom_services import McpParams
from imbue.mngr_latchkey.custom_services import build_custom_service_registration
from imbue.mngr_latchkey.custom_services import custom_service_label
from imbue.mngr_latchkey.custom_services import custom_service_name
from imbue.mngr_latchkey.custom_services import domain_from_base_api_url
from imbue.mngr_latchkey.custom_services import registration_login_url
from imbue.mngr_latchkey.custom_services import scheme_from_base_api_url
from imbue.mngr_latchkey.custom_services import validate_credential_header
from imbue.mngr_latchkey.custom_services import validate_domain
from imbue.mngr_latchkey.custom_services import validate_login_flow
from imbue.mngr_latchkey.custom_services import validate_mcp_login_on_domain
from imbue.mngr_latchkey.mcp_metadata import FetchJson
from imbue.mngr_latchkey.mcp_metadata import McpLoginVerdictKind
from imbue.mngr_latchkey.mcp_metadata import verify_mcp_login

_LOGIN_FLOW_NAMES: Final[frozenset[str]] = frozenset(flow.value for flow in LoginFlow)


@pure
def registered_service_entry_from_catalog_registration(
    name: str, registration: Mapping[str, JsonValue]
) -> dict[str, JsonValue]:
    """A registered service as an entry of a latchkey config, from how a machine's catalog describes it.

    The entry goes into a directory a browser sign-in runs against, so a
    machine's word is held to what ``services/register`` holds a registration
    to: the name its origin gives, a sign-in that stays with that origin's
    domain, and a header that carries a credential nowhere else. The OAuth
    endpoints of an MCP server's sign-in may be anywhere its server publishes,
    which only the network says: the caller holds the one sign-in it runs to
    that (:func:`hold_mcp_sign_in_to_what_its_server_publishes`).

    Raises:
        CustomServiceError: when the description is not one a registration could have.
    """
    origin = registration.get("origin")
    scheme = scheme_from_base_api_url(origin) if isinstance(origin, str) else None
    raw_domain = domain_from_base_api_url(origin) if isinstance(origin, str) else None
    if scheme is None or raw_domain is None:
        raise CustomServiceError(f"its origin {origin!r} is not an http or https origin.")
    domain = validate_domain(raw_domain)
    if origin != custom_service_label(domain, scheme):
        raise CustomServiceError(f"its origin {origin!r} is more than a scheme and a domain.")
    if name != custom_service_name(domain, scheme):
        raise CustomServiceError(f"its name is not the one {origin} gives.")
    credential_header = registration.get("credential_header")
    if credential_header is not None:
        if not isinstance(credential_header, str):
            raise CustomServiceError("its credential header is not text.")
        validate_credential_header(credential_header, "credential_header")
    login = registration.get("login")
    if login is None:
        return build_custom_service_registration(domain, scheme, credential_header=credential_header)
    login_url, flow_name, flow_params = (
        (login.get("url"), login.get("flow"), login.get("flow_params"))
        if isinstance(login, dict)
        else (None, None, None)
    )
    if (
        not isinstance(login_url, str)
        or not isinstance(flow_name, str)
        or flow_name not in _LOGIN_FLOW_NAMES
        or not isinstance(flow_params, dict)
    ):
        raise CustomServiceError("its browser sign-in is not described as one.")
    login_flow = LoginFlow(flow_name)
    validate_login_flow(domain, scheme, login_url, login_flow, flow_params)
    return build_custom_service_registration(domain, scheme, login_url, login_flow, flow_params, credential_header)


def hold_mcp_sign_in_to_what_its_server_publishes(entry: Mapping[str, JsonValue], fetch_json: FetchJson) -> None:
    """Refuse an MCP server's sign-in, as a machine describes it, that ``services/register`` would not have registered.

    The token endpoint receives the authorization code, so it has to be one
    the server publishes, or, for a server that publishes none, one on its
    domain.

    Raises:
        CustomServiceError: when the server publishes other endpoints, or
            publishes none and these leave its domain.
    """
    base_api_url, login_url, login_flow = (
        entry.get("baseApiUrl"),
        registration_login_url(entry),
        entry.get("loginFlow"),
    )
    domain = domain_from_base_api_url(base_api_url) if isinstance(base_api_url, str) else None
    if domain is None or login_url is None or not isinstance(login_flow, dict):
        raise CustomServiceError("its browser sign-in is not described as one.")
    params = McpParams.model_validate(login_flow.get("params"))
    verdict = verify_mcp_login(
        params.mcp_endpoint, login_url, params.token_endpoint, params.registration_endpoint, fetch_json
    )
    match verdict.kind:
        case McpLoginVerdictKind.VERIFIED:
            return
        case McpLoginVerdictKind.MISMATCH:
            raise CustomServiceError(f"{params.mcp_endpoint} publishes other sign-in endpoints than it names.")
        case McpLoginVerdictKind.UNPUBLISHED:
            validate_mcp_login_on_domain(domain, login_url, params)
        case _ as unreachable:
            assert_never(unreachable)
