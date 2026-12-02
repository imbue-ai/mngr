"""The /ui session check and the pass-through check, in a leaf module every /ui area can import.

``ui_api`` imports each area module to register its routes, so an area module
importing a check back from ``ui_api`` would be circular; this module imports
nothing from the /ui surface.
"""

import os
from enum import auto
from typing import Final

from flask import request

from imbue.imbue_common.enums import UpperCaseStrEnum
from imbue.minds.desktop_client.api_transport import is_local_trusted_environ
from imbue.minds.desktop_client.request_session import is_request_session_cookie_accepted

# What every caller of a pass-through sends. A page of another origin cannot add a header of its own
# without a preflight, and the backend answers no preflight with permission.
PASSTHROUGH_REQUEST_HEADER: Final[str] = "X-Imbue-Studio-Passthrough"
_PASSTHROUGH_REQUEST_HEADER_VALUE: Final[str] = "1"


class PassthroughAdmission(UpperCaseStrEnum):
    """What the pass-through check made of a request."""

    ADMITTED = auto()
    # No session cookie of the window's, and not the same-machine socket.
    NOT_AUTHENTICATED = auto()
    # The caller is the user, and the request is still not one the app's own page sent.
    REFUSED = auto()


def is_ui_request_authenticated() -> bool:
    """Whether the current request carries a valid global session cookie, or came over the local socket.

    The one check the SPA and the remaining legacy routes share (including the
    ``SKIP_AUTH`` test/dev escape hatch), so they always agree on who is signed
    in. A request the local-socket listener accepted is the user (see
    ``api_transport``), so it needs no cookie.
    """
    return is_local_trusted_environ(request.environ) or is_window_request_authenticated()


def is_window_request_authenticated() -> bool:
    """Whether the current request carries a valid global session cookie, which only the window holds.

    For what the account's owner alone does: arrival over the local socket,
    which is how an agent on this machine calls, is not enough. ``SKIP_AUTH``
    stands in for the cookie, as it does everywhere.
    """
    if os.getenv("SKIP_AUTH", "0") == "1":
        return True
    return is_request_session_cookie_accepted()


def check_passthrough_request() -> PassthroughAdmission:
    """Whether the current request may use a pass-through, which adds an account's token or the owner's identity.

    The caller has to pass the /ui session check (the key the gateway gives an
    agent is never looked at), send the pass-through header, and, when the
    request names an ``Origin``, name the one this backend is served on. That
    origin is read off the request itself (its scheme as the server reports it,
    and the ``Host`` it was sent to), so it holds whichever port and scheme the
    app is served on; a page of another origin names its own, and a sandboxed
    frame names ``null``. A request with no ``Origin`` is admitted: a browser
    names one on every request a page of another origin sends with a header of
    its own, and a caller that is not a browser has none to name.
    """
    if not is_ui_request_authenticated():
        return PassthroughAdmission.NOT_AUTHENTICATED
    if request.headers.get(PASSTHROUGH_REQUEST_HEADER) != _PASSTHROUGH_REQUEST_HEADER_VALUE:
        return PassthroughAdmission.REFUSED
    origin = request.headers.get("Origin")
    if origin is not None and origin.lower() != request.host_url.rstrip("/").lower():
        return PassthroughAdmission.REFUSED
    return PassthroughAdmission.ADMITTED
