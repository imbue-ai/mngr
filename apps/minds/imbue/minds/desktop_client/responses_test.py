import json

import pytest

from imbue.minds.desktop_client.responses import make_json_error_response
from imbue.minds.desktop_client.responses import make_newer_workspace_response
from imbue.minds.desktop_client.responses import safe_local_redirect_path
from imbue.minds.desktop_client.ui_models import ErrorRemedy
from imbue.minds.desktop_client.workspace_routes import NEWER_WORKSPACE_CODE
from imbue.minds.desktop_client.workspace_routes import NEWER_WORKSPACE_SENTENCE


@pytest.mark.parametrize(
    "raw",
    [
        "/create",
        "/post-login?return_to=%2Fcreate",
        "/accounts",
        "/",
    ],
)
@pytest.mark.witnesses(
    "browser-authorization.no-open-redirects",
    partial="witnesses the confinement predicate's accept side; per-route application is witnessed separately",
)
def test_safe_local_redirect_path_accepts_same_origin_paths(raw: str) -> None:
    assert safe_local_redirect_path(raw) == raw


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "",
        "create",
        "//evil.com",
        "/\\evil.com",
        "https://evil.com",
        "http://evil.com/create",
        "javascript:alert(1)",
    ],
)
@pytest.mark.witnesses(
    "browser-authorization.no-open-redirects",
    partial="witnesses the confinement predicate's reject side (incl. the '/\\host' form); per-route application is witnessed separately",
)
def test_safe_local_redirect_path_rejects_unsafe_values(raw: str | None) -> None:
    assert safe_local_redirect_path(raw) is None


def test_json_error_response_carries_detail_and_remedy_keys_only_when_given() -> None:
    plain = make_json_error_response("Not ready", 409)
    assert plain.status_code == 409
    assert plain.mimetype == "application/json"
    assert json.loads(plain.get_data(as_text=True)) == {"error": "Not ready"}

    detailed = make_json_error_response("Refused", 502, detail="the chat app answered HTTP 400")
    assert json.loads(detailed.get_data(as_text=True)) == {
        "error": "Refused",
        "detail": "the chat app answered HTTP 400",
    }

    with_remedy = make_json_error_response("Service down", 503, remedy=ErrorRemedy.RESTART_APP)
    assert json.loads(with_remedy.get_data(as_text=True)) == {
        "error": "Service down",
        "remedy": "RESTART_APP",
    }


def test_the_newer_workspace_refusal_is_a_409_with_the_sentence_the_code_and_the_remedy_that_updates_the_app() -> None:
    response = make_newer_workspace_response()

    assert response.status_code == 409
    assert response.mimetype == "application/json"
    assert json.loads(response.get_data(as_text=True)) == {
        "error": NEWER_WORKSPACE_SENTENCE,
        "code": NEWER_WORKSPACE_CODE,
        "remedy": str(ErrorRemedy.UPDATE_APP),
    }


def test_the_newer_workspace_refusal_carries_the_reason_of_a_route_whose_refusals_name_one() -> None:
    body = json.loads(make_newer_workspace_response(reason="NEWER_WORKSPACE").get_data(as_text=True))

    assert body["reason"] == "NEWER_WORKSPACE"
    assert body["error"] == NEWER_WORKSPACE_SENTENCE
