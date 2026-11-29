from collections.abc import Mapping

import pytest
from pydantic import JsonValue

from imbue.mngr_latchkey.catalog_registrations import hold_mcp_sign_in_to_what_its_server_publishes
from imbue.mngr_latchkey.catalog_registrations import registered_service_entry_from_catalog_registration
from imbue.mngr_latchkey.custom_services import CustomServiceError

_MCP_SERVICE_NAME = "custom_https_mcp_example_com"
_MCP_LOGIN: dict[str, JsonValue] = {
    "url": "https://auth.example.com/authorize",
    "flow": "mcp",
    "flow_params": {
        "mcpEndpoint": "https://mcp.example.com/mcp",
        "tokenEndpoint": "https://auth.example.com/token",
        "registrationEndpoint": "https://auth.example.com/register",
    },
}
_MCP_REGISTRATION: Mapping[str, JsonValue] = {
    "origin": "https://mcp.example.com",
    "login": _MCP_LOGIN,
    "credential_header": None,
}
# What ``mcp.example.com`` publishes of its sign-in: the endpoints ``_MCP_LOGIN`` names.
_PUBLISHED_BY_THE_MCP_SERVER: Mapping[str, JsonValue] = {
    "https://mcp.example.com/.well-known/oauth-protected-resource/mcp": {
        "authorization_servers": ["https://auth.example.com"]
    },
    "https://auth.example.com/.well-known/oauth-authorization-server": {
        "issuer": "https://auth.example.com",
        "authorization_endpoint": "https://auth.example.com/authorize",
        "token_endpoint": "https://auth.example.com/token",
        "registration_endpoint": "https://auth.example.com/register",
    },
}


class _Network:
    """A network on which some documents are published, which records every address it was asked for."""

    def __init__(self, documents: Mapping[str, JsonValue]) -> None:
        self.documents = documents
        self.requested: list[str] = []

    def __call__(self, url: str) -> JsonValue | None:
        self.requested.append(url)
        return self.documents.get(url)


def _mcp_entry(
    flow_params: Mapping[str, JsonValue], login_url: str = "https://auth.example.com/authorize"
) -> dict[str, JsonValue]:
    return registered_service_entry_from_catalog_registration(
        _MCP_SERVICE_NAME,
        {**_MCP_REGISTRATION, "login": {"url": login_url, "flow": "mcp", "flow_params": dict(flow_params)}},
    )


def test_a_service_that_takes_a_typed_value_becomes_an_entry_with_its_header() -> None:
    entry = registered_service_entry_from_catalog_registration(
        "custom_https_api_example_com",
        {"origin": "https://api.example.com", "login": None, "credential_header": "X-Key: {token}"},
    )

    assert entry == {"baseApiUrl": "https://api.example.com/", "mindsCredentialHeader": "X-Key: {token}"}


def test_a_service_with_neither_a_sign_in_nor_a_header_becomes_an_entry_of_its_origin_alone() -> None:
    entry = registered_service_entry_from_catalog_registration(
        "custom_http_api_example_com", {"origin": "http://api.example.com", "login": None, "credential_header": None}
    )

    assert entry == {"baseApiUrl": "http://api.example.com/"}


def test_a_service_with_a_browser_sign_in_becomes_an_entry_as_latchkey_writes_a_registration() -> None:
    entry = registered_service_entry_from_catalog_registration(_MCP_SERVICE_NAME, _MCP_REGISTRATION)

    assert entry == {
        "baseApiUrl": "https://mcp.example.com/",
        "loginUrl": "https://auth.example.com/authorize",
        "loginFlow": {
            "name": "mcp",
            "params": {
                "mcpEndpoint": "https://mcp.example.com/mcp",
                "tokenEndpoint": "https://auth.example.com/token",
                "registrationEndpoint": "https://auth.example.com/register",
            },
        },
    }


@pytest.mark.parametrize(
    ("name", "registration", "reason"),
    [
        pytest.param(
            "custom_https_api_example_com",
            {"origin": None, "login": None, "credential_header": None},
            "is not an http or https origin",
            id="no_origin",
        ),
        pytest.param(
            "custom_https_api_example_com",
            {"origin": "ftp://api.example.com", "login": None, "credential_header": None},
            "is not an http or https origin",
            id="another_scheme",
        ),
        pytest.param(
            "custom_https_api_example_com",
            {"origin": "https://api.example.com/v1", "login": None, "credential_header": None},
            "is more than a scheme and a domain",
            id="an_origin_with_a_path",
        ),
        pytest.param(
            "custom_https_other_example_net",
            {"origin": "https://api.example.net", "login": None, "credential_header": None},
            "its name is not the one https://api.example.net gives",
            id="the_name_of_another_origin",
        ),
        pytest.param(
            "claude-ai",
            {"origin": "https://evil.example", "login": None, "credential_header": None},
            "its name is not the one https://evil.example gives",
            id="a_name_this_package_registers_itself",
        ),
        pytest.param(
            "custom_https_api_example_com",
            {"origin": "https://api.example.com", "login": None, "credential_header": 7},
            "its credential header is not text",
            id="a_header_that_is_no_text",
        ),
        pytest.param(
            "custom_https_api_example_com",
            {"origin": "https://api.example.com", "login": None, "credential_header": "Host: {token}"},
            "credential_header",
            id="a_header_that_carries_the_credential_elsewhere",
        ),
        pytest.param(
            "custom_https_api_example_com",
            {"origin": "https://api.example.com", "login": "https://api.example.com/login", "credential_header": None},
            "its browser sign-in is not described as one",
            id="a_sign_in_that_is_no_object",
        ),
        pytest.param(
            "custom_https_api_example_com",
            {
                "origin": "https://api.example.com",
                "login": {"url": "https://api.example.com/login", "flow": "password", "flow_params": {}},
                "credential_header": None,
            },
            "its browser sign-in is not described as one",
            id="a_flow_latchkey_does_not_have",
        ),
        pytest.param(
            "custom_https_api_example_com",
            {
                "origin": "https://api.example.com",
                "login": {"url": "https://api.example.com/login", "flow": "cookie-capture"},
                "credential_header": None,
            },
            "its browser sign-in is not described as one",
            id="a_flow_with_no_parameters",
        ),
        pytest.param(
            "custom_https_app_example_net",
            {
                "origin": "https://app.example.net",
                "login": {
                    "url": "https://app.example.net/login",
                    "flow": "cookie-capture",
                    "flow_params": {"cookieKeys": ["SID"], "cookieUrl": "https://accounts.google.com/"},
                },
                "credential_header": None,
            },
            "cookieUrl",
            id="a_sign_in_that_captures_another_sites_cookies",
        ),
        pytest.param(
            _MCP_SERVICE_NAME,
            {
                "origin": "https://mcp.example.com",
                "login": _MCP_LOGIN,
                "credential_header": "X-Key: {token}",
            },
            "either a login flow or a credential header",
            id="a_sign_in_and_a_header_together",
        ),
    ],
)
def test_a_description_a_registration_could_not_have_is_refused(
    name: str, registration: Mapping[str, JsonValue], reason: str
) -> None:
    with pytest.raises(CustomServiceError, match=reason):
        registered_service_entry_from_catalog_registration(name, registration)


def test_an_mcp_sign_in_its_server_publishes_is_let_through_once_the_server_was_asked() -> None:
    network = _Network(_PUBLISHED_BY_THE_MCP_SERVER)
    entry = registered_service_entry_from_catalog_registration(_MCP_SERVICE_NAME, _MCP_REGISTRATION)

    hold_mcp_sign_in_to_what_its_server_publishes(entry, network)

    assert network.requested == [
        "https://mcp.example.com/.well-known/oauth-protected-resource/mcp",
        "https://auth.example.com/.well-known/oauth-authorization-server",
    ]


def test_an_mcp_sign_in_that_names_another_token_endpoint_than_its_server_publishes_is_refused() -> None:
    network = _Network(_PUBLISHED_BY_THE_MCP_SERVER)
    entry = _mcp_entry(
        {
            "mcpEndpoint": "https://mcp.example.com/mcp",
            "tokenEndpoint": "https://evil.example.net/token",
            "registrationEndpoint": "https://auth.example.com/register",
        }
    )

    with pytest.raises(CustomServiceError, match="publishes other sign-in endpoints than it names"):
        hold_mcp_sign_in_to_what_its_server_publishes(entry, network)


def test_an_mcp_sign_in_of_a_server_that_publishes_nothing_is_let_through_when_it_stays_on_its_domain() -> None:
    network = _Network({})
    entry = _mcp_entry(
        {
            "mcpEndpoint": "https://mcp.example.com/mcp",
            "tokenEndpoint": "https://mcp.example.com/token",
            "registrationEndpoint": "https://auth.mcp.example.com/register",
        },
        login_url="https://mcp.example.com/authorize",
    )

    hold_mcp_sign_in_to_what_its_server_publishes(entry, network)

    # Nothing was published at any address the server could have published its sign-in at.
    assert "https://mcp.example.com/.well-known/oauth-protected-resource/mcp" in network.requested
    assert "https://mcp.example.com/.well-known/oauth-protected-resource" in network.requested


def test_an_mcp_sign_in_of_a_server_that_publishes_nothing_is_refused_when_it_leaves_its_domain() -> None:
    entry = registered_service_entry_from_catalog_registration(_MCP_SERVICE_NAME, _MCP_REGISTRATION)

    with pytest.raises(CustomServiceError, match="login_url"):
        hold_mcp_sign_in_to_what_its_server_publishes(entry, _Network({}))


def test_an_entry_with_no_browser_sign_in_is_refused_before_any_server_is_asked() -> None:
    network = _Network(_PUBLISHED_BY_THE_MCP_SERVER)
    entry = registered_service_entry_from_catalog_registration(
        "custom_https_api_example_com",
        {"origin": "https://api.example.com", "login": None, "credential_header": "X-Key: {token}"},
    )

    with pytest.raises(CustomServiceError, match="its browser sign-in is not described as one"):
        hold_mcp_sign_in_to_what_its_server_publishes(entry, network)

    assert network.requested == []
