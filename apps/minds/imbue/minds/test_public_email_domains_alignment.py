"""Verify the front end's file of public email providers is the list the backend and the connector hold.

A share by email domain is refused for a provider anyone can sign up at. The desktop's backend sends the share
panel that list among a workspace's options; the web build has no such backend and reads
``frontend/public-email-domains.json`` in its place. A provider added to the Python list alone would be refused
as a domain grant on the desktop and accepted on the web.
"""

import json
from pathlib import Path
from typing import Final

from imbue.imbue_common.public_email_domains import PUBLIC_EMAIL_DOMAINS

_FRONT_END_DOMAINS_PATH: Final[Path] = Path(__file__).resolve().parents[2] / "frontend" / "public-email-domains.json"

_REGENERATE_COMMAND: Final[str] = (
    'uv run python -c "import json; from pathlib import Path; '
    "from imbue.imbue_common.public_email_domains import PUBLIC_EMAIL_DOMAINS; "
    "Path('apps/minds/frontend/public-email-domains.json').write_text("
    "json.dumps(sorted(PUBLIC_EMAIL_DOMAINS), indent=2) + '\\n')\""
)


def test_the_front_end_file_lists_the_public_email_providers_as_the_backend_sends_them() -> None:
    front_end_domains = json.loads(_FRONT_END_DOMAINS_PATH.read_text())

    assert front_end_domains == sorted(PUBLIC_EMAIL_DOMAINS), (
        f"{_FRONT_END_DOMAINS_PATH.name} differs from PUBLIC_EMAIL_DOMAINS. Regenerate it from the root of the "
        f"checkout with: {_REGENERATE_COMMAND}"
    )
