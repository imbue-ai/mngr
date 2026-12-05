"""The loop by which a client writes something the connector stores for more than one writer.

A workspace record and an account document each have several writers: every
desktop signed in to the account, and the web client. Each holds a copy that
can be a minute old, so a write is built on the copy the writer holds, sent at
the next revision, and built again on the copy the connector answers when it
refuses the write because the stored one moved. What was built before a
refusal is never sent again.

``workspace_record_changes.py`` and ``account_documents/store.py`` hold what a
write of each is built from. The front end's twin of this loop is
``frontend/src/platform/rebuiltWrite.ts``.
"""

from collections.abc import Callable
from typing import Final
from typing import Generic
from typing import TypeVar

from pydantic import Field

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.minds.errors import StoredCopyKeptMovingError

# How many times a refused write is built again on the copy the refusal answered.
REWRITE_LIMIT: Final[int] = 3

StoredT = TypeVar("StoredT")
ResultT = TypeVar("ResultT")


class WriteEnded(FrozenModel, Generic[ResultT]):
    """A write came to an end: the connector accepted it, or it turned out not to be needed."""

    result: ResultT = Field(description="What the write came to")


class MovedCopy(FrozenModel, Generic[StoredT]):
    """The connector refused a write because what it stores had moved."""

    stored: StoredT = Field(description="What the connector stores now, which the next write is built on")


def write_rebuilding_on_refusal(
    stored: StoredT,
    # Builds one write on the copy it is handed and sends it, given also how many writes were refused before it.
    # Returns what the write came to, or the copy the connector refused it for.
    attempt_write: Callable[[StoredT, int], WriteEnded[ResultT] | MovedCopy[StoredT]],
) -> ResultT:
    """Make a write, building it again each time the connector refuses it for a copy that moved.

    Raises ``StoredCopyKeptMovingError`` when the stored copy is still moving
    after ``REWRITE_LIMIT`` rebuilt writes.
    """
    current = stored
    for refusal_count in range(REWRITE_LIMIT + 1):
        answer = attempt_write(current, refusal_count)
        if isinstance(answer, WriteEnded):
            return answer.result
        current = answer.stored
    raise StoredCopyKeptMovingError(f"What the connector stores kept changing under {REWRITE_LIMIT + 1} writes")
