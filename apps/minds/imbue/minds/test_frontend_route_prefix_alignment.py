"""Verify the front end's lint rule knows every prefix the backend serves requests under.

Only ``src/platform`` of the front end may name a backend route, and an ESLint
rule enforces it by refusing a string that begins with one of the prefixes in
``frontend/backend-route-prefixes.json``. The rule is only as good as that
list: a route registered under a prefix the list lacks could be named anywhere
in the front end without the rule noticing. This asserts every route the
backend registers falls under a listed prefix, apart from the paths the front
end's own router serves and the few a browser is only ever sent to.
"""

import json
from pathlib import Path
from typing import Final

from flask import Flask

from imbue.minds.config.data_types import InstallationPaths
from imbue.minds.desktop_client.conftest import build_desktop_client_for_test
from imbue.minds.desktop_client.conftest import make_fake_imbue_cloud_cli
from imbue.minds.desktop_client.conftest import make_session_store_for_test
from imbue.minds.desktop_client.ui_api import SPA_INDEX_ENDPOINT_PREFIX

_ROUTE_PREFIXES_PATH: Final[Path] = Path(__file__).resolve().parents[2] / "frontend" / "backend-route-prefixes.json"

# Routes a browser is navigated to or posts a server-rendered form to: the
# login pages, the redirects that follow a sign-in, and the legacy share links.
# The front end never requests them, and ``/consent`` is also a page its own
# router serves, so none of them can be a prefix the lint rule refuses.
_NAVIGATION_ONLY_ROUTE_PREFIXES: Final[tuple[str, ...]] = (
    "/login",
    "/authenticate",
    "/post-login",
    "/consent",
    "/sharing/",
)


def _app_with_every_route_group(tmp_path: Path) -> Flask:
    """An app with an account and an installation, so the sign-in and API groups are mounted too."""
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id="user-1", email="user-1@example.com")
    _client, app, _auth_store = build_desktop_client_for_test(
        tmp_path,
        is_authenticated=True,
        imbue_cloud_cli=cli,
        session_store=make_session_store_for_test(tmp_path / "session-store", cli),
        paths=InstallationPaths(data_dir=tmp_path / "minds"),
    )
    return app


def test_every_backend_route_falls_under_a_prefix_the_front_end_lint_rule_refuses(tmp_path: Path) -> None:
    lint_prefixes = tuple(json.loads(_ROUTE_PREFIXES_PATH.read_text()))
    app = _app_with_every_route_group(tmp_path)

    request_routes = [
        rule.rule
        for rule in app.url_map.iter_rules()
        if rule.endpoint != "static" and not rule.endpoint.startswith(SPA_INDEX_ENDPOINT_PREFIX)
    ]
    uncovered = sorted(
        route
        for route in request_routes
        if not route.startswith(lint_prefixes) and not route.startswith(_NAVIGATION_ONLY_ROUTE_PREFIXES)
    )

    # The sign-in and API groups are only mounted on an app that was given an
    # account and an installation, so an app built without them would make
    # this pass over half the routes.
    assert any(route.startswith("/auth/") for route in request_routes)
    assert any(route.startswith("/api/v1/") for route in request_routes)
    assert uncovered == [], (
        f"Backend route(s) under no prefix in {_ROUTE_PREFIXES_PATH.name}: {uncovered}. Add the prefix there so "
        "the front end's lint rule refuses it outside src/platform, or, for a route a browser is only navigated "
        "to, add it to _NAVIGATION_ONLY_ROUTE_PREFIXES."
    )


def test_no_lint_prefix_is_a_path_the_front_end_router_serves(tmp_path: Path) -> None:
    lint_prefixes = tuple(json.loads(_ROUTE_PREFIXES_PATH.read_text()))
    app = _app_with_every_route_group(tmp_path)

    page_routes = sorted(
        rule.rule for rule in app.url_map.iter_rules() if rule.endpoint.startswith(SPA_INDEX_ENDPOINT_PREFIX)
    )
    refused_pages = [route for route in page_routes if route.startswith(lint_prefixes)]

    # The front end names its own pages freely, so a prefix that also matched
    # one would make the lint rule refuse the router's own table. The page the
    # backend serves at /ui/ is the one path of its own it serves the page at.
    assert [route for route in refused_pages if not route.startswith("/ui/")] == []
