"""Primitives + errors for the Imbue Studio deployment / services test suite.

Kept small and focused: a strongly-typed handle on the run id the
orchestrator stamps into every CI-created resource, the role name for a
shared dev env, and the email-shaped types the signup test threads
through the test inbox.
"""

from typing import Final

from imbue.imbue_common.primitives import NonEmptyStr
from imbue.minds.errors import MindError

# ``MINDS_DEPLOYMENT_TEST_ENVS_JSON`` -- env var the orchestrator sets to the
# absolute path of the per-run ``deployment_envs.json`` file. The fixtures
# read this on demand; tests never touch it directly.
DEPLOYMENT_ENVS_JSON_ENV_VAR: Final[str] = "MINDS_DEPLOYMENT_TEST_ENVS_JSON"

# Server API token of the Postmark server whose inbound address is the test inbox
# (see ``signup_inbox.py``). It reads that server's messages and nothing else.
TEST_INBOX_TOKEN_ENV_VAR: Final[str] = "TEST_INBOX_SERVER_TOKEN"
# The domain every Postmark server's own inbound address is at.
TEST_INBOX_DOMAIN: Final[str] = "inbound.postmarkapp.com"
# The inbox's own address, for a job that mints accounts at it and holds no token.
TEST_INBOX_ADDRESS_ENV_VAR: Final[str] = "TEST_INBOX_ADDRESS"

# Per-shared-env secret env var prefix. The full name is
# ``MINDS_DEPLOYMENT_TEST_SHARED_<ROLE_UPPER>_<KEY>``. Keeps secrets out of
# the on-disk deployment_envs.json file (which carries only URLs).
SHARED_ENV_SECRET_ENV_VAR_PREFIX: Final[str] = "MINDS_DEPLOYMENT_TEST_SHARED_"


class RunId(NonEmptyStr):
    """Identifier the orchestrator stamps into every CI-created resource for a run.

    Compact ISO 8601 UTC, ``YYYYMMDDtHHMMSSz`` (lowercase t/z so the value
    can be embedded in a ``DevEnvName`` whose regex is lowercase-only).
    """

    ...


class SharedEnvRole(NonEmptyStr):
    """Name of a shared dev env role configured by the orchestrator.

    Initial roster is a single ``default`` role; the structure supports any
    number even though only one is shipped now.
    """

    ...


class InboxAddress(NonEmptyStr):
    """The test inbox's own address, ``<hash>@<inbound domain>``."""

    ...


class SignupEmailAddress(NonEmptyStr):
    """An address in the test inbox, ``<inbox-local>+<suffix>@<inbox-domain>``.

    Every address delivers to the one shared inbox; the suffix is unique to
    the test or run that uses it, so concurrent ones never read each other's mail.
    """

    ...


class VerificationToken(NonEmptyStr):
    """A token extracted from a verification email."""

    ...


class DeploymentTestConfigError(MindError):
    """Raised when the orchestrator-provided test config can't be located or parsed."""


class SignupInboxError(MindError):
    """Raised when the test inbox cannot be reached, read, or addressed, or no expected email arrived in time."""
