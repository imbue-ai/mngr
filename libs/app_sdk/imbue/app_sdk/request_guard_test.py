import pytest
from flask import Flask
from flask import Response
from flask import request
from flask.testing import FlaskClient

from imbue.app_sdk.app_testing import CROSS_SITE_FETCH_HEADERS
from imbue.app_sdk.app_testing import OWNER_IDENTITY_HEADERS
from imbue.app_sdk.app_testing import assert_request_guard_refuses_unknown_provenance
from imbue.app_sdk.identity import IDENTITY_HEADER
from imbue.app_sdk.identity import OTHER_ORIGIN_REFUSAL
from imbue.app_sdk.identity import UNTRUSTED_LOOPBACK_REFUSAL
from imbue.app_sdk.identity import parse_identity_header
from imbue.app_sdk.request_guard import install_request_guard
from imbue.app_sdk.request_guard import install_request_guard_with_web_client_routes
from imbue.app_sdk.request_guard import request_provenance

_PUBLIC_MODULE_RULE = "/_static/module.js"


def _guarded_app() -> Flask:
    app = Flask("guarded", static_folder=None)
    app.config["PROPAGATE_EXCEPTIONS"] = True
    order: list[str] = []
    install_request_guard(app, exempt_rules=frozenset({_PUBLIC_MODULE_RULE}))

    @app.before_request
    def note_the_later_hook_ran() -> None:
        order.append("later hook")

    @app.post("/act")
    def act() -> Response:
        return Response("acted", mimetype="text/plain")

    @app.get("/page")
    def page() -> Response:
        return Response("<p>page</p>", mimetype="text/html")

    @app.get(_PUBLIC_MODULE_RULE)
    def module() -> Response:
        return Response("export const built = true;", mimetype="text/javascript")

    @app.get("/who")
    def who() -> Response:
        return Response(
            str(parse_identity_header(request.headers.get(IDENTITY_HEADER)).owner),
            mimetype="text/plain",
        )

    app.extensions["hook_order"] = order
    return app


@pytest.fixture
def guarded() -> FlaskClient:
    return _guarded_app().test_client()


def test_an_in_container_caller_and_a_proxied_request_reach_their_route(
    guarded: FlaskClient,
) -> None:
    # The test client is loopback under a localhost Host, as an agent's command or the shell is.
    assert guarded.post("/act").get_data(as_text=True) == "acted"
    # A proxied request carries the header, whatever Host the proxy kept.
    stamped = guarded.post(
        "/act",
        headers=OWNER_IDENTITY_HEADERS,
        base_url="http://screen-x.agent-1.localhost:8421",
    )
    assert stamped.get_data(as_text=True) == "acted"
    # The viewer's own page calls its own origin.
    own = guarded.post("/act", headers={"Sec-Fetch-Site": "same-origin", "Sec-Fetch-Mode": "cors"})
    assert own.get_data(as_text=True) == "acted"
    assert_request_guard_refuses_unknown_provenance(guarded, "POST", "/act")


def test_a_page_of_another_origin_is_refused_before_any_other_hook_runs(
    guarded: FlaskClient,
) -> None:
    refused = guarded.post("/act", headers=CROSS_SITE_FETCH_HEADERS)
    assert refused.status_code == 403
    assert refused.get_json() == {"detail": OTHER_ORIGIN_REFUSAL}
    assert guarded.application.extensions["hook_order"] == []
    # Nor does a stamped header let it through, nor a path with no route.
    assert guarded.post("/act", headers={**CROSS_SITE_FETCH_HEADERS, **OWNER_IDENTITY_HEADERS}).status_code == 403
    assert guarded.post("/nowhere", headers=CROSS_SITE_FETCH_HEADERS).status_code == 403


def test_a_get_navigation_from_another_origin_and_a_public_module_are_admitted(
    guarded: FlaskClient,
) -> None:
    framed = guarded.get("/page", headers={"Sec-Fetch-Site": "same-site", "Sec-Fetch-Mode": "navigate"})
    assert framed.status_code == 200
    imported = guarded.get(_PUBLIC_MODULE_RULE, headers=CROSS_SITE_FETCH_HEADERS)
    assert imported.status_code == 200
    assert guarded.get("/page", headers=CROSS_SITE_FETCH_HEADERS).status_code == 403


def test_a_header_less_request_is_admitted_from_loopback_alone_under_a_loopback_host(
    guarded: FlaskClient,
) -> None:
    rebound = guarded.post("/act", base_url="http://rebound.example:8090")
    assert rebound.status_code == 403
    assert rebound.get_json() == {"detail": UNTRUSTED_LOOPBACK_REFUSAL}
    assert guarded.post("/act", environ_base={"REMOTE_ADDR": "10.0.0.7"}).status_code == 403
    assert guarded.post("/act", base_url="http://127.0.0.1:8090").status_code == 200
    assert guarded.post("/act", base_url="http://[::1]:8090", environ_base={"REMOTE_ADDR": "::1"}).status_code == 200


def test_a_present_header_that_does_not_parse_is_answered_with_a_400_on_every_route(
    guarded: FlaskClient,
) -> None:
    assert guarded.get("/who").get_data(as_text=True) == "True"
    refused = guarded.get("/who", headers={IDENTITY_HEADER: "{not json"})
    assert refused.status_code == 400
    assert IDENTITY_HEADER in refused.get_json()["detail"]


_WEB_CLIENT_RULE = "/api/workspace/thing"
_WEB_CLIENT_IDENTITY_HEADERS = {
    IDENTITY_HEADER: '{"owner":true,"user_id":"u-1","email":"o@example.com","is_from_web_client":true}'
}
_SHARE_BASE_URL = "https://shell-x.ws.example"


def _client_of_an_app_with_a_web_client_route() -> FlaskClient:
    app = Flask("guarded-web", static_folder=None)
    app.config["PROPAGATE_EXCEPTIONS"] = True
    install_request_guard_with_web_client_routes(
        app, exempt_rules=frozenset(), web_client_rules=frozenset({_WEB_CLIENT_RULE})
    )

    @app.put(_WEB_CLIENT_RULE)
    def change_the_thing() -> Response:
        return Response("changed", mimetype="text/plain")

    @app.post("/act")
    def act() -> Response:
        return Response("acted", mimetype="text/plain")

    return app.test_client()


def test_the_web_clients_page_reaches_a_route_named_for_it_on_the_gateways_word() -> None:
    admitted = _client_of_an_app_with_a_web_client_route().put(
        _WEB_CLIENT_RULE,
        headers={**CROSS_SITE_FETCH_HEADERS, **_WEB_CLIENT_IDENTITY_HEADERS},
        base_url=_SHARE_BASE_URL,
    )
    assert admitted.status_code == 200
    assert admitted.get_data(as_text=True) == "changed"


def test_the_web_clients_page_is_refused_on_every_other_route() -> None:
    refused = _client_of_an_app_with_a_web_client_route().post(
        "/act",
        headers={**CROSS_SITE_FETCH_HEADERS, **_WEB_CLIENT_IDENTITY_HEADERS},
        base_url=_SHARE_BASE_URL,
    )
    assert refused.status_code == 403
    assert refused.get_json() == {"detail": OTHER_ORIGIN_REFUSAL}


def test_a_page_of_another_origin_without_the_gateways_word_is_refused_on_a_route_named_for_the_web_client() -> None:
    client = _client_of_an_app_with_a_web_client_route()
    # Another site's page, through a proxy that vouched for the owner and not for the web client.
    unvouched = client.put(
        _WEB_CLIENT_RULE,
        headers={**CROSS_SITE_FETCH_HEADERS, **OWNER_IDENTITY_HEADERS},
        base_url=_SHARE_BASE_URL,
    )
    assert unvouched.status_code == 403
    assert unvouched.get_json() == {"detail": OTHER_ORIGIN_REFUSAL}
    # And one that reached the app with no proxy at all.
    assert client.put(_WEB_CLIENT_RULE, headers=CROSS_SITE_FETCH_HEADERS).status_code == 403
    # The route still serves its own callers: a proxied request, and one from inside the container.
    assert_request_guard_refuses_unknown_provenance(client, "PUT", _WEB_CLIENT_RULE)


def test_an_app_that_names_no_route_for_the_web_client_refuses_its_page_everywhere(
    guarded: FlaskClient,
) -> None:
    refused = guarded.post(
        "/act",
        headers={**CROSS_SITE_FETCH_HEADERS, **_WEB_CLIENT_IDENTITY_HEADERS},
        base_url=_SHARE_BASE_URL,
    )
    assert refused.status_code == 403


def _answer_whether_the_route_is_the_web_clients() -> Response:
    return Response(str(request_provenance().is_web_client_route), mimetype="text/plain")


def _app_answering_its_provenance_at(*rules: str) -> Flask:
    app = Flask("provenance", static_folder=None)
    app.config["PROPAGATE_EXCEPTIONS"] = True
    for rule in rules:
        app.add_url_rule(rule, view_func=_answer_whether_the_route_is_the_web_clients)
    return app


def test_the_provenance_names_a_route_as_the_web_clients_only_where_the_guard_was_installed_with_it() -> None:
    unguarded = _app_answering_its_provenance_at(_WEB_CLIENT_RULE)
    naming_the_route = _app_answering_its_provenance_at(_WEB_CLIENT_RULE, "/other")
    install_request_guard_with_web_client_routes(
        naming_the_route, exempt_rules=frozenset(), web_client_rules=frozenset({_WEB_CLIENT_RULE})
    )
    naming_none = _app_answering_its_provenance_at(_WEB_CLIENT_RULE)
    install_request_guard(naming_none, exempt_rules=frozenset())

    # An app that installed no guard can still ask for a request's provenance.
    assert unguarded.test_client().get(_WEB_CLIENT_RULE).get_data(as_text=True) == "False"
    assert naming_the_route.test_client().get(_WEB_CLIENT_RULE).get_data(as_text=True) == "True"
    assert naming_the_route.test_client().get("/other").get_data(as_text=True) == "False"
    assert naming_none.test_client().get(_WEB_CLIENT_RULE).get_data(as_text=True) == "False"
