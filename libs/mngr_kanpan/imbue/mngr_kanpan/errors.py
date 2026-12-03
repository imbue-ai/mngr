from imbue.mngr.errors import MngrError


class KanpanError(MngrError):
    """Base exception for all kanpan errors.

    Inherits `MngrError` so an uncaught instance renders as a clean ``Error: ...``
    at the CLI rather than a traceback.
    """

    ...


class BoardQuitError(KanpanError):
    """Raised when a board read finds the board has quit."""

    ...
