from pathlib import Path

import httpx2
import pytest

from imbue.minds.deployment_tests.helpers import _request_supertokens_app
from imbue.minds.deployment_tests.helpers import pool_lease_published_ports
from imbue.mngr.primitives import InvalidPublishedPortError

_APP_NOT_LOADED_BODY = (
    "AppId or tenantId not found => Tenant with the following connectionURIDomain, appId and tenantId "
    "combination not found: (core.example.test, dev-env, public)\n"
)
_SIGNUP_URL = "https://core.example.test/appid-dev-env/public/recipe/signup"


def _client_of_a_core_that_answers(answers: list[httpx2.Response]) -> tuple[httpx2.Client, list[httpx2.Request]]:
    """A client whose core gives ``answers`` in order, repeating the last, and the requests it was sent."""
    sent: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        return answers[min(len(sent), len(answers)) - 1]

    return httpx2.Client(transport=httpx2.MockTransport(handler)), sent


def _sign_up(client: httpx2.Client) -> httpx2.Response:
    return _request_supertokens_app(
        client,
        "POST",
        _SIGNUP_URL,
        headers={"api-key": "key", "rid": "emailpassword"},
        json_body={"email": "someone@example.test", "password": "pw"},
        params=None,
        retry_wait_seconds=0.0,
    )


def test_a_request_is_sent_again_while_the_core_has_not_loaded_the_app() -> None:
    client, sent = _client_of_a_core_that_answers(
        [
            httpx2.Response(400, text=_APP_NOT_LOADED_BODY),
            httpx2.Response(400, text=_APP_NOT_LOADED_BODY),
            httpx2.Response(200, json={"status": "OK", "recipeUserId": "user-1"}),
        ]
    )

    answer = _sign_up(client)

    assert answer.status_code == 200
    assert answer.json()["recipeUserId"] == "user-1"
    assert [(request.method, str(request.url)) for request in sent] == [("POST", _SIGNUP_URL)] * 3
    assert all(request.content == sent[0].content for request in sent)


def test_an_app_that_is_really_missing_gets_its_last_answer_back_after_a_few_tries() -> None:
    client, sent = _client_of_a_core_that_answers([httpx2.Response(400, text=_APP_NOT_LOADED_BODY)])

    answer = _sign_up(client)

    assert answer.status_code == 400
    assert answer.text == _APP_NOT_LOADED_BODY
    assert len(sent) == 5


def test_any_other_refusal_is_returned_without_asking_again() -> None:
    client, sent = _client_of_a_core_that_answers(
        [httpx2.Response(400, text="Field name 'email' is invalid in JSON input\n"), httpx2.Response(200, json={})]
    )

    answer = _sign_up(client)

    assert answer.status_code == 400
    assert len(sent) == 1


def _write_settings(tmp_path: Path, body: str) -> Path:
    template = tmp_path / "template"
    (template / ".mngr").mkdir(parents=True)
    (template / ".mngr" / "settings.toml").write_text(body)
    return template


def test_pool_lease_published_ports_reads_the_bake_templates_extended_declarations(tmp_path: Path) -> None:
    template = _write_settings(
        tmp_path,
        '[create_templates.main]\npublish = [8080]\n\n[create_templates.pool_host]\npublish__extend = ["59000/udp", "59000/tcp"]\n',
    )

    assert pool_lease_published_ports(template) == [
        {"guest_port": 8080, "protocol": "tcp"},
        {"guest_port": 59000, "protocol": "udp"},
        {"guest_port": 59000, "protocol": "tcp"},
    ]


def test_pool_lease_published_ports_lets_the_pool_host_template_replace_the_main_list(tmp_path: Path) -> None:
    template = _write_settings(
        tmp_path,
        '[create_templates.main]\npublish = [8080]\n\n[create_templates.pool_host]\npublish = ["443/tcp"]\n',
    )

    assert pool_lease_published_ports(template) == [{"guest_port": 443, "protocol": "tcp"}]


def test_pool_lease_published_ports_is_empty_for_a_template_declaring_none(tmp_path: Path) -> None:
    template = _write_settings(tmp_path, "[create_templates.main]\nname = 'main'\n")

    assert pool_lease_published_ports(template) == []


def test_pool_lease_published_ports_refuses_a_duplicate_declaration(tmp_path: Path) -> None:
    template = _write_settings(
        tmp_path,
        '[create_templates.main]\npublish = ["59000/tcp"]\n\n[create_templates.pool_host]\npublish__extend = ["59000/tcp"]\n',
    )

    with pytest.raises(InvalidPublishedPortError):
        pool_lease_published_ports(template)
