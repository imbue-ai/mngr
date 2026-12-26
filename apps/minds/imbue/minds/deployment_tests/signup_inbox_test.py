import json
import threading
from collections.abc import Generator
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs
from urllib.parse import urlsplit

import pytest
from pydantic import SecretStr

from imbue.minds.deployment_tests.primitives import InboxAddress
from imbue.minds.deployment_tests.primitives import SignupEmailAddress
from imbue.minds.deployment_tests.primitives import SignupInboxError
from imbue.minds.deployment_tests.signup_inbox import SignupInbox
from imbue.minds.deployment_tests.signup_inbox import fetch_inbox_address
from imbue.minds.deployment_tests.signup_inbox import make_signup_address
from imbue.minds.deployment_tests.signup_inbox import wait_for_verification_token_with_resends

_TOKEN = SecretStr("inbox-token")
_ADDRESS = SignupEmailAddress("0a1b2c+ci-first@inbound.postmarkapp.com")
_OTHER_ADDRESS = "0a1b2c+ci-second@inbound.postmarkapp.com"


class _FakePostmarkServer(ThreadingHTTPServer):
    """Answers the three inbound routes as Postmark does: a search lists the messages of the one status it names."""

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _FakePostmarkHandler)
        self.inbound_address = "0a1b2c@inbound.postmarkapp.com"
        self.messages: list[dict[str, Any]] = []

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"

    def receive(self, *, to: str, subject: str, html_body: str, status: str) -> None:
        self.messages.append(
            {
                "MessageID": f"message-{len(self.messages)}",
                "Subject": subject,
                "Status": status,
                "ToFull": [{"Email": to}],
                "HtmlBody": html_body,
            }
        )


class _FakePostmarkHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        postmark_server = self.server
        assert isinstance(postmark_server, _FakePostmarkServer)
        url = urlsplit(self.path)
        if self.headers.get("X-Postmark-Server-Token") != _TOKEN.get_secret_value():
            self._answer(401, {"ErrorCode": 10})
        elif url.path == "/server":
            self._answer(200, {"InboundAddress": postmark_server.inbound_address})
        elif url.path == "/messages/inbound":
            status = parse_qs(url.query)["status"][0]
            listed = [message for message in postmark_server.messages if message["Status"].lower() == status]
            self._answer(200, {"TotalCount": len(listed), "InboundMessages": listed})
        else:
            message_id = url.path.split("/")[3]
            self._answer(200, next(each for each in postmark_server.messages if each["MessageID"] == message_id))

    def _answer(self, status: int, body: dict[str, Any]) -> None:
        encoded = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, format: str, *args: Any) -> None:
        pass


@pytest.fixture
def postmark() -> Generator[_FakePostmarkServer, None, None]:
    server = _FakePostmarkServer()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)


def _inbox(postmark: _FakePostmarkServer) -> SignupInbox:
    return SignupInbox(address=_ADDRESS, server_token=_TOKEN, base_url=postmark.base_url)


def _verification_link(token: str) -> str:
    return f'<a href="https://accounts.example.com/auth/verify-email?token={token}&amp;x=1">Verify</a>'


@pytest.mark.parametrize("status", ["Scheduled", "Queued", "Processed", "Failed"])
def test_the_token_is_read_whatever_status_postmark_gives_the_message(
    postmark: _FakePostmarkServer, status: str
) -> None:
    postmark.receive(
        to=str(_ADDRESS),
        subject="Verify your email for Imbue Studio",
        html_body=_verification_link("abc123"),
        status=status,
    )

    assert _inbox(postmark).wait_for_verification_token(timeout_seconds=5.0) == "abc123"


def test_another_addresss_mail_and_other_subjects_are_never_read(postmark: _FakePostmarkServer) -> None:
    postmark.receive(
        to=_OTHER_ADDRESS, subject="Verify your email", html_body=_verification_link("theirs"), status="Scheduled"
    )
    postmark.receive(
        to=str(_ADDRESS), subject="Welcome", html_body=_verification_link("not-this-one"), status="Scheduled"
    )

    with pytest.raises(SignupInboxError, match="Timed out"):
        _inbox(postmark).wait_for_verification_token(timeout_seconds=0.5)


def test_a_second_wait_reads_the_next_message_and_not_the_first_again(postmark: _FakePostmarkServer) -> None:
    inbox = _inbox(postmark)
    for token in ("first", "second"):
        postmark.receive(
            to=str(_ADDRESS), subject="Verify your email", html_body=_verification_link(token), status="Scheduled"
        )

    assert [inbox.wait_for_verification_token(timeout_seconds=5.0) for _ in range(2)] == ["first", "second"]


def test_a_missed_email_is_sent_again(postmark: _FakePostmarkServer) -> None:
    def resend() -> None:
        postmark.receive(
            to=str(_ADDRESS), subject="Verify your email", html_body=_verification_link("resent"), status="Scheduled"
        )

    token = wait_for_verification_token_with_resends(
        _inbox(postmark), resend_verification_email=resend, wait_seconds_per_round=0.5, round_count=2
    )

    assert token == "resent"


def test_the_inbox_address_is_read_from_the_server(postmark: _FakePostmarkServer) -> None:
    assert fetch_inbox_address(_TOKEN, base_url=postmark.base_url) == "0a1b2c@inbound.postmarkapp.com"


def test_a_refused_token_and_a_server_with_no_inbox_are_errors(postmark: _FakePostmarkServer) -> None:
    with pytest.raises(SignupInboxError, match="401"):
        fetch_inbox_address(SecretStr("another-token"), base_url=postmark.base_url)
    postmark.inbound_address = ""
    with pytest.raises(SignupInboxError, match="no inbound address"):
        fetch_inbox_address(_TOKEN, base_url=postmark.base_url)


def test_a_ci_runs_address_fits_and_one_that_would_be_too_long_is_refused() -> None:
    inbox_address = InboxAddress(f"{'a' * 32}@inbound.postmarkapp.com")

    address = make_signup_address(inbox_address, suffix="studio-smoke-gh-51234567890-1")

    assert address == f"{'a' * 32}+studio-smoke-gh-51234567890-1@inbound.postmarkapp.com"
    with pytest.raises(SignupInboxError, match="64"):
        make_signup_address(inbox_address, suffix="studio-smoke-gh-51234567890-1-more")
    with pytest.raises(SignupInboxError, match="malformed"):
        make_signup_address(InboxAddress("no-domain"), suffix="x")
