"""The inbox the signup tests receive real email in.

It is the inbound address of one Postmark server, the ci tier's, which every
Postmark server has: ``<hash>+<anything>@inbound.postmarkapp.com`` delivers to
it, and the server's API token reads what arrived. A test takes an address with
a suffix of its own, so there is nothing to create or delete, and messages
expire with the server's retention.

That server is a Sandbox one that delivers nothing it sends, so its token can
neither mail anyone nor read a real user's mail.
"""

import os
import re
import time
from collections.abc import Callable
from typing import Final

import httpx2
from loguru import logger
from pydantic import Field
from pydantic import PrivateAttr
from pydantic import SecretStr

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.mutable_model import MutableModel
from imbue.imbue_common.primitives import NonEmptyStr
from imbue.imbue_common.pure import pure
from imbue.minds.deployment_tests.primitives import InboxAddress
from imbue.minds.deployment_tests.primitives import SignupEmailAddress
from imbue.minds.deployment_tests.primitives import SignupInboxError
from imbue.minds.deployment_tests.primitives import TEST_INBOX_TOKEN_ENV_VAR
from imbue.minds.deployment_tests.primitives import VerificationToken
from imbue.minds.envs.vault_reader import VaultPath
from imbue.minds.envs.vault_reader import read_vault_kv_leaf

POSTMARK_API_BASE_URL: Final[str] = "https://api.postmarkapp.com"

# The inbox is the ci tier's Postmark server, whose token this entry holds.
_CI_POSTMARK_VAULT_DIR: Final[VaultPath] = VaultPath("secrets/minds/ci/postmark")
_CI_POSTMARK_TOKEN_VAULT_KEY: Final[str] = "POSTMARK_SERVER_TOKEN"

# Real email delivery can take many seconds.
_DEFAULT_TIMEOUT_SECONDS: Final[float] = 60.0
_POLL_INTERVAL_SECONDS: Final[float] = 2.0
_REQUEST_TIMEOUT_SECONDS: Final[float] = 15.0
_MESSAGES_PER_SEARCH: Final[int] = 50
# The longest local part an address may have (RFC 5321, 4.5.3.1.1).
_MAX_LOCAL_PART_LENGTH: Final[int] = 64
# Postmark's search leaves out a message it has yet to hand to a webhook unless asked for that status by name.
# The test server has no webhook, so its messages wait as "scheduled" and then end as "failed", readable in both.
_MESSAGE_STATUSES: Final[tuple[str, ...]] = ("scheduled", "queued", "processed", "failed")


class _InboundMessage(FrozenModel):
    """One message of the inbox's listing."""

    message_id: NonEmptyStr = Field(description="Postmark's id of the message")
    subject: str = Field(description="The message's subject line")


@pure
def make_signup_address(inbox_address: InboxAddress, *, suffix: str) -> SignupEmailAddress:
    """The inbox's address with ``+<suffix>``. Raises SignupInboxError when that is no valid address."""
    local, separator, domain = str(inbox_address).partition("@")
    if not local or not separator or not domain:
        raise SignupInboxError(f"The test inbox's address {inbox_address!r} is malformed.")
    suffixed_local = f"{local}+{suffix}"
    if len(suffixed_local) > _MAX_LOCAL_PART_LENGTH:
        raise SignupInboxError(
            f"The suffix {suffix!r} makes the address's local part {len(suffixed_local)} characters long; "
            f"an address allows {_MAX_LOCAL_PART_LENGTH}."
        )
    return SignupEmailAddress(f"{suffixed_local}@{domain}")


def read_test_inbox_token() -> SecretStr:
    """The test inbox's token: ``$TEST_INBOX_SERVER_TOKEN``, else the ci tier's Postmark entry in Vault.

    Raises VaultReadError when neither holds it.
    """
    injected_token = os.environ.get(TEST_INBOX_TOKEN_ENV_VAR)
    if injected_token:
        return SecretStr(injected_token)
    return SecretStr(read_vault_kv_leaf(_CI_POSTMARK_VAULT_DIR, _CI_POSTMARK_TOKEN_VAULT_KEY))


def _inbox_client(server_token: SecretStr, base_url: str) -> httpx2.Client:
    return httpx2.Client(
        base_url=base_url,
        headers={"X-Postmark-Server-Token": server_token.get_secret_value(), "Accept": "application/json"},
        timeout=_REQUEST_TIMEOUT_SECONDS,
    )


def fetch_inbox_address(server_token: SecretStr, *, base_url: str) -> InboxAddress:
    """The inbound address of the server ``server_token`` belongs to. Raises SignupInboxError when it cannot be read."""
    try:
        with _inbox_client(server_token, base_url) as client:
            response = client.get("/server")
            response.raise_for_status()
    except httpx2.HTTPError as exc:
        raise SignupInboxError(f"Could not read the test inbox's address from Postmark: {exc}") from exc
    address = response.json().get("InboundAddress") or ""
    if not address:
        raise SignupInboxError("The test inbox's Postmark server has no inbound address.")
    return InboxAddress(address)


class SignupInbox(MutableModel):
    """The messages the test inbox received at one address."""

    address: SignupEmailAddress = Field(frozen=True, description="The address whose messages are read")
    server_token: SecretStr = Field(frozen=True, description="Server API token of the inbox's Postmark server")
    base_url: str = Field(default=POSTMARK_API_BASE_URL, frozen=True, description="Base URL of Postmark's API")

    _seen_message_ids: set[str] = PrivateAttr(default_factory=set)

    def wait_for_verification_token(self, timeout_seconds: float = _DEFAULT_TIMEOUT_SECONDS) -> VerificationToken:
        """Poll for an email-verification message and return the token its link carries.

        Raises SignupInboxError on timeout or when the message holds no such link.
        """
        # Both senders' subjects hold "verif": "Verify your email for Imbue Studio" (Postmark) and
        # "Email verification instructions" (SuperTokens' hosted service).
        body = self._wait_for_message_body(timeout_seconds=timeout_seconds, subject_substring="verif")
        match = re.search(r"verify[^?]*\?token=([^\s&\"]+)", body, re.IGNORECASE)
        if match is None:
            raise SignupInboxError(
                f"Verification email for {self.address!r} arrived but did not contain a recognizable token: "
                f"body excerpt={body[:200]!r}"
            )
        return VerificationToken(match.group(1))

    def _wait_for_message_body(self, *, timeout_seconds: float, subject_substring: str) -> str:
        deadline = time.monotonic() + timeout_seconds
        last_error: httpx2.HTTPError | None = None
        with _inbox_client(self.server_token, self.base_url) as client:
            while time.monotonic() < deadline:
                try:
                    message = self._find_unseen_message(client, subject_substring=subject_substring)
                    if message is not None:
                        body = _fetch_message_body(client, message.message_id)
                        # Marked only once its body is read, so a failed read is tried again.
                        self._seen_message_ids.add(message.message_id)
                        return body
                except httpx2.HTTPError as exc:
                    logger.debug("Could not read the test inbox this time: {}", exc)
                    last_error = exc
                # A remote inbox offers nothing to wait on but another look.
                time.sleep(_POLL_INTERVAL_SECONDS)
        raise SignupInboxError(
            f"Timed out after {timeout_seconds:.0f}s waiting for an email to {self.address!r} "
            f"matching subject substring {subject_substring!r}. last_http_error={last_error!r}"
        )

    def _find_unseen_message(self, client: httpx2.Client, *, subject_substring: str) -> _InboundMessage | None:
        for status in _MESSAGE_STATUSES:
            response = client.get(
                "/messages/inbound",
                params={
                    "count": _MESSAGES_PER_SEARCH,
                    "offset": 0,
                    "status": status,
                    "recipient": str(self.address),
                },
            )
            response.raise_for_status()
            for raw in response.json()["InboundMessages"]:
                message = _InboundMessage(message_id=NonEmptyStr(raw["MessageID"]), subject=raw.get("Subject") or "")
                is_addressed_here = any(
                    recipient["Email"].lower() == str(self.address).lower() for recipient in raw["ToFull"]
                )
                is_wanted = subject_substring.lower() in message.subject.lower()
                if is_addressed_here and is_wanted and message.message_id not in self._seen_message_ids:
                    return message
        return None


def _fetch_message_body(client: httpx2.Client, message_id: NonEmptyStr) -> str:
    response = client.get(f"/messages/inbound/{message_id}/details")
    response.raise_for_status()
    details = response.json()
    return f"{details.get('TextBody') or ''}\n{details.get('HtmlBody') or ''}"


def wait_for_verification_token_with_resends(
    inbox: SignupInbox,
    *,
    resend_verification_email: Callable[[], None],
    # How long each round waits, which must exceed the connector's per-user send cooldown for the resend to land.
    wait_seconds_per_round: float,
    round_count: int,
) -> VerificationToken:
    """Poll the inbox for the verification token, resending after the cooldown on a miss.

    The caller has already dispatched the first email. A single silently
    dropped send (the SuperTokens SDK swallows send failures) is healed by the
    resend; a sustained outage of the hosted email path exhausts the rounds
    and re-raises the final round's :class:`SignupInboxError`.
    """
    for round_idx in range(round_count):
        try:
            return inbox.wait_for_verification_token(timeout_seconds=wait_seconds_per_round)
        except SignupInboxError:
            if round_idx == round_count - 1:
                raise
            logger.info("No verification email for {} after round {}; resending", inbox.address, round_idx + 1)
            resend_verification_email()
    raise SignupInboxError(f"No verification rounds were run for {inbox.address!r} (round_count={round_count})")
