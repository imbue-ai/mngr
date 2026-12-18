"""Verify the web client keeps out of the owner's own browser every service whose sign-in there is refused.

The web client decides that a sign-in runs in the owner's own browser (``frontend/src/machine/signInBrowser.ts``),
and the sandbox then runs it with ``Latchkey.auth_browser_in_own_browser``, which refuses some services. A service
refused there and missing from the front end's exclusion list could not be signed in to from the web at all: every
try would fail in the sandbox, where the sandbox's own browser would have signed it in.
"""

import re
from pathlib import Path
from typing import Final

from imbue.mngr_latchkey.core import MINDS_GOOGLE_OAUTH_SERVICES
from imbue.mngr_latchkey.core import SERVICES_SIGNED_IN_WITHOUT_PREPARATION

_SIGN_IN_BROWSER_PATH: Final[Path] = (
    Path(__file__).resolve().parents[2] / "frontend" / "src" / "machine" / "signInBrowser.ts"
)
_EXCLUSION_LIST_DECLARATION: Final[re.Pattern[str]] = re.compile(
    r"^export const OWN_BROWSER_EXCLUDED_SERVICES: ReadonlySet<string> = new Set\(\[\n(.*?)^\]\);$",
    re.MULTILINE | re.DOTALL,
)
_STRING_LITERAL_ENTRY: Final[re.Pattern[str]] = re.compile(r'"([^"\\]*)",')


def _front_end_excluded_services() -> list[str]:
    """The services of the front end's exclusion list, each written on a line of its own under its reason."""
    bodies = _EXCLUSION_LIST_DECLARATION.findall(_SIGN_IN_BROWSER_PATH.read_text())
    assert len(bodies) == 1, f"expected one OWN_BROWSER_EXCLUDED_SERVICES set in {_SIGN_IN_BROWSER_PATH}"
    entry_lines = [
        line.strip() for line in bodies[0].splitlines() if line.strip() and not line.strip().startswith("//")
    ]
    entries = [_STRING_LITERAL_ENTRY.fullmatch(line) for line in entry_lines]
    services = [entry.group(1) for entry in entries if entry is not None]
    assert len(services) == len(entry_lines), (
        f"OWN_BROWSER_EXCLUDED_SERVICES in {_SIGN_IN_BROWSER_PATH} holds something other than one string literal "
        "to a line"
    )
    return services


def test_the_web_keeps_every_service_latchkey_refuses_out_of_the_owners_own_browser() -> None:
    front_end_excluded = _front_end_excluded_services()

    assert len(set(front_end_excluded)) == len(front_end_excluded)
    assert set(front_end_excluded) == MINDS_GOOGLE_OAUTH_SERVICES | SERVICES_SIGNED_IN_WITHOUT_PREPARATION
