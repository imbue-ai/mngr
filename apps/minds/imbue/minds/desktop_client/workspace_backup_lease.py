"""The workspace's backup lease, as the desktop's backup programs take it.

A workspace that sets up its own backups keeps one backup operation apart
from another with a lease it holds itself (a file under ``/run`` naming the
holder and when it runs out). The workspace's own setup takes it, and so does
each of the desktop's programs that changes backups: the restore, the update
of the backup service and the migration of the backup store. Each is several
``mngr exec`` commands, so it takes the lease at its start, keeps it renewed
across its commands, and gives it back at its end. One that finds the lease
held does not start, and says who holds it. One whose take is never answered
does not start either, and gives back the lease that take took.

Every taker goes through the template's own program
(``system/scripts/backup_lease.py``), which this module runs by ``mngr exec``.
A workspace on a template from before the lease has no such program: the
command that takes the lease finds that out, the program then runs without a
lease, and the backend's own slot (the operation registry) is all that keeps
its operations apart. The program is looked for in the workspace's checkout
and not asked of the workspace's status, because the status is the shell's to
answer, and a workspace that needs a restore may not be running one. A restore
also runs without a lease where the program is there and cannot run, since a
restore is what repairs such a checkout.

A lease lasts ten minutes from its last renewal. A command of the program's
is run under the lease program's ``hold --keep``, which renews the lease
before the command, every minute while it runs, and when it ends, and leaves
it held for the next command.
"""

import json
import shlex
import time
from collections.abc import Sequence
from enum import auto
from typing import Final

from loguru import logger
from pydantic import Field

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.imbue_common.enums import UpperCaseStrEnum
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.pure import pure
from imbue.minds.desktop_client.backup_provisioning import run_mngr_exec_on_agent
from imbue.minds.desktop_client.workspace_operations import OperationFailureReason
from imbue.minds.desktop_client.workspace_operations import WorkspaceOperationRegistryInterface
from imbue.minds.errors import BackupProvisioningError
from imbue.minds.workspace_programs.workspace_command_contract import BACKUP_LEASE
from imbue.minds.workspace_programs.workspace_command_contract import BACKUP_LEASE_EXIT_NOT_HELD
from imbue.minds.workspace_programs.workspace_command_contract import backup_lease_hold_head
from imbue.minds.workspace_programs.workspace_command_contract import backup_lease_read_arguments
from imbue.minds.workspace_programs.workspace_command_contract import backup_lease_release_arguments
from imbue.minds.workspace_programs.workspace_command_contract import backup_lease_take_arguments
from imbue.minds.workspace_programs.workspace_command_contract import command_argv
from imbue.mngr.primitives import AgentId

# Printed after the lease program's own answer, with its exit code: ``mngr exec`` is not relied on to carry it.
_EXIT_MARKER: Final[str] = "MINDS_BACKUP_LEASE_EXIT="
# Printed in the lease program's place by a checkout that has none.
_ABSENT_MARKER: Final[str] = "MINDS_BACKUP_LEASE_ABSENT"
_LEASE_EXEC_TIMEOUT_SECONDS: Final[float] = 60.0
# Printed after a read of the lease, with the time on the workspace's own clock.
_CLOCK_MARKER: Final[str] = "MINDS_BACKUP_LEASE_CLOCK="
_HELD_COMMAND_VARIABLE: Final[str] = "minds_held_command"

_SENTENCE_BY_HOLDER_NAME: Final[dict[str, str]] = {
    "setup": "This workspace is setting up its backups.",
    "restore": "A restore is running in this workspace.",
    "backup-service-update": "This workspace's backup software is being updated.",
    "store-migration": "This workspace's backups are being moved to new storage.",
}


class BackupLeaseHolder(UpperCaseStrEnum):
    """The desktop's programs that take a workspace's backup lease; ``backup_lease_holder_name`` is each one's name."""

    RESTORE = auto()
    BACKUP_SERVICE_UPDATE = auto()
    STORE_MIGRATION = auto()


@pure
def backup_lease_holder_name(holder: BackupLeaseHolder) -> str:
    """The name the lease is held under (``backup-service-update``), which the workspace's backup state answers."""
    return holder.value.lower().replace("_", "-")


class BackupLeaseHeldError(BackupProvisioningError):
    """Raised when a program finds the workspace's backup lease held, and so does not start."""

    def __init__(self, holder_name: str) -> None:
        sentence = _SENTENCE_BY_HOLDER_NAME.get(
            holder_name,
            f"Another backup operation ({holder_name}) is running in this workspace."
            if holder_name
            else "Another backup operation is running in this workspace.",
        )
        super().__init__(f"{sentence} Try again once it has finished.")
        self.holder_name = holder_name


class BackupLeaseUnreadableError(BackupProvisioningError):
    """Raised when the command that takes the lease gave no answer this app can read."""


class BackupLeaseProgramFailedError(BackupLeaseUnreadableError):
    """Raised when the workspace's lease program ran and ended as neither of its answers: it cannot run there."""


class BackupLeaseAnswer(FrozenModel):
    """What one run of the lease program came to."""

    is_program_present: bool = Field(description="Whether the workspace's checkout has a lease program at all")
    exit_code: int | None = Field(description="The lease program's exit code; None when it has none or printed none")
    holder_name: str = Field(description="The holder the program's answer named; '' when it named none")


@pure
def parse_backup_lease_output(stdout: str) -> BackupLeaseAnswer:
    """Read the lease program's exit code and the holder it named out of a lease command's output."""
    exit_code: int | None = None
    holder_name = ""
    for line in stdout.splitlines():
        stripped = line.strip()
        if stripped == _ABSENT_MARKER:
            return BackupLeaseAnswer(is_program_present=False, exit_code=None, holder_name="")
        if stripped.startswith(_EXIT_MARKER):
            code_text = stripped.removeprefix(_EXIT_MARKER)
            exit_code = int(code_text) if code_text.isdigit() else None
            continue
        if not stripped.startswith("{"):
            continue
        try:
            document = json.loads(stripped)
        except ValueError:
            continue
        named = document.get("holder") if isinstance(document, dict) else None
        if isinstance(named, str):
            holder_name = named
    return BackupLeaseAnswer(is_program_present=True, exit_code=exit_code, holder_name=holder_name)


class _BackupLeaseReading(FrozenModel):
    """A held lease as the workspace's lease program read it, timed on the workspace's own clock."""

    holder_name: str = Field(description="Who holds the lease")
    taken_at: float = Field(description="When it was taken, in seconds since the epoch on the workspace's clock")
    read_at: float = Field(description="When it was read, on the same clock")


@pure
def _parse_backup_lease_reading(stdout: str) -> _BackupLeaseReading | None:
    """Read a held lease and the workspace's clock out of a read command's output; None when either is missing."""
    documents = [_parse_json_object(line.strip()) for line in stdout.splitlines() if line.strip().startswith("{")]
    clock_texts = [
        line.strip().removeprefix(_CLOCK_MARKER)
        for line in stdout.splitlines()
        if line.strip().startswith(_CLOCK_MARKER)
    ]
    lease = next((document for document in reversed(documents) if document is not None), None)
    if lease is None or not clock_texts or not clock_texts[-1].isdigit():
        return None
    holder_name = lease.get("holder")
    taken_at = lease.get("taken_at")
    if not isinstance(holder_name, str) or isinstance(taken_at, bool) or not isinstance(taken_at, (int, float)):
        return None
    return _BackupLeaseReading(holder_name=holder_name, taken_at=float(taken_at), read_at=float(clock_texts[-1]))


@pure
def _parse_json_object(text: str) -> dict[str, object] | None:
    try:
        document = json.loads(text)
    except ValueError:
        return None
    return document if isinstance(document, dict) else None


@pure
def _lease_program_command(arguments: Sequence[str]) -> str:
    """Run the lease program with ``arguments`` where the checkout has one, and say so where it has none."""
    program = shlex.quote(BACKUP_LEASE["target"])
    return (
        f"if [ -f {program} ]; then {shlex.join(command_argv(BACKUP_LEASE, arguments))}; echo {_EXIT_MARKER}$?; "
        f"else echo {_ABSENT_MARKER}; fi"
    )


class HeldBackupLease(FrozenModel):
    """A workspace's backup lease as one of the desktop's programs holds it, for as long as the program runs."""

    agent_address: str = Field(description="How mngr reaches the workspace")
    holder: BackupLeaseHolder = Field(description="The program that holds it")
    is_leased: bool = Field(
        description=(
            "Whether the workspace has a backup lease and the program took it. False for a workspace on a "
            "template from before the lease, and for a restore in a checkout whose lease program cannot run: "
            "nothing is held there and every method here does nothing"
        )
    )

    def holding(self, command_str: str) -> str:
        """``command_str`` as run under the lease: renewed before it, while it runs and when it ends, and kept.

        The command exits with its own exit code. A checkout the command itself replaced (a restore brings
        back the template of the snapshot) may no longer have a lease program by the next command, which is
        then run as it is.
        """
        if not self.is_leased:
            return command_str
        program = shlex.quote(BACKUP_LEASE["target"])
        hold = shlex.join(command_argv(BACKUP_LEASE, backup_lease_hold_head(backup_lease_holder_name(self.holder))))
        return (
            f"{_HELD_COMMAND_VARIABLE}={shlex.quote(command_str)}; "
            f"if [ -f {program} ]; then "
            f'{hold} sh -c "${_HELD_COMMAND_VARIABLE}"; '
            f'else sh -c "${_HELD_COMMAND_VARIABLE}"; fi'
        )

    def renew(self, parent_cg: ConcurrencyGroup | None) -> None:
        """Make the lease last ten minutes from now, before a command that is not run under ``holding``.

        A lease that ran out meanwhile is taken again when it is free. Raises ``BackupLeaseHeldError`` when
        someone else took it, and ``BackupLeaseUnreadableError`` when the workspace gave no readable answer.
        """
        if not self.is_leased:
            return
        answer = _run_lease_command(
            self.agent_address,
            [*backup_lease_hold_head(backup_lease_holder_name(self.holder)), "true"],
            parent_cg=parent_cg,
        )
        if answer.exit_code == BACKUP_LEASE_EXIT_NOT_HELD:
            raise BackupLeaseHeldError(answer.holder_name)

    def release(self, parent_cg: ConcurrencyGroup | None) -> None:
        """Give the lease back. Never raises: a lease that could not be given back runs out by itself."""
        if not self.is_leased:
            return
        try:
            _run_lease_command(
                self.agent_address,
                backup_lease_release_arguments(backup_lease_holder_name(self.holder)),
                parent_cg=parent_cg,
            )
        except BackupLeaseUnreadableError as e:
            logger.warning(
                "Could not give back the backup lease of {} (it runs out by itself): {}", self.agent_address, e
            )


def _run_lease_command(
    agent_address: str, arguments: Sequence[str], *, parent_cg: ConcurrencyGroup | None
) -> BackupLeaseAnswer:
    result = run_mngr_exec_on_agent(
        agent_address,
        _lease_program_command(arguments),
        parent_cg=parent_cg,
        timeout_seconds=_LEASE_EXEC_TIMEOUT_SECONDS,
    )
    answer = parse_backup_lease_output(result.stdout)
    if not answer.is_program_present:
        return answer
    if answer.exit_code is None:
        detail = (result.stderr or result.stdout).strip()[-500:]
        raise BackupLeaseUnreadableError(f"Could not reach the workspace's backup lease: {detail}")
    if answer.exit_code not in (0, BACKUP_LEASE_EXIT_NOT_HELD):
        raise BackupLeaseProgramFailedError(
            f"The workspace's backup lease program exited {answer.exit_code}: {result.stderr.strip()[-500:]}"
        )
    return answer


def take_workspace_backup_lease(
    agent_address: str, holder: BackupLeaseHolder, *, parent_cg: ConcurrencyGroup | None
) -> HeldBackupLease:
    """Take the workspace's backup lease for ``holder``, at the start of one of the desktop's backup programs.

    Raises ``BackupLeaseHeldError`` while anyone holds it, a run of the same program included, and
    ``BackupLeaseUnreadableError`` when the workspace gave no readable answer, after giving back a lease the
    unanswered command took. A workspace on a template from before the lease answers a lease that holds
    nothing. So does one whose lease program cannot run, for a restore alone: a restore is what repairs such
    a checkout, and the workspace's own setup runs the same program, so it holds no lease there either.
    """
    holder_name = backup_lease_holder_name(holder)
    take_started_at = time.monotonic()
    try:
        answer = _run_lease_command(agent_address, backup_lease_take_arguments(holder_name), parent_cg=parent_cg)
    except BackupLeaseProgramFailedError as e:
        if holder is not BackupLeaseHolder.RESTORE:
            raise
        logger.warning("Restoring {} without its backup lease, whose program cannot run there: {}", agent_address, e)
        return HeldBackupLease(agent_address=agent_address, holder=holder, is_leased=False)
    except BackupLeaseUnreadableError:
        _give_back_what_a_lost_take_took(agent_address, holder, take_started_at, parent_cg=parent_cg)
        raise
    if answer.exit_code == BACKUP_LEASE_EXIT_NOT_HELD:
        raise BackupLeaseHeldError(answer.holder_name)
    return HeldBackupLease(agent_address=agent_address, holder=holder, is_leased=answer.is_program_present)


def _give_back_what_a_lost_take_took(
    agent_address: str, holder: BackupLeaseHolder, take_started_at: float, *, parent_cg: ConcurrencyGroup | None
) -> None:
    """Give back the lease a take may have taken before its answer was lost, which would otherwise block for
    ten minutes.

    ``take_started_at`` is on this process's monotonic clock. Only the lease this take took is given back.
    Never raises: a lease left held runs out by itself.
    """
    result = run_mngr_exec_on_agent(
        agent_address,
        f"{_lease_program_command(backup_lease_read_arguments())}; echo {_CLOCK_MARKER}$(date +%s)",
        parent_cg=parent_cg,
        timeout_seconds=_LEASE_EXEC_TIMEOUT_SECONDS,
    )
    seconds_since_take_started = time.monotonic() - take_started_at
    reading = _parse_backup_lease_reading(result.stdout)
    if reading is None or not _is_lease_of_the_take(
        reading, backup_lease_holder_name(holder), seconds_since_take_started
    ):
        return
    logger.warning("Giving back the backup lease of {}, taken by a command whose answer was lost", agent_address)
    HeldBackupLease(agent_address=agent_address, holder=holder, is_leased=True).release(parent_cg)


@pure
def _is_lease_of_the_take(reading: _BackupLeaseReading, holder_name: str, seconds_since_take_started: float) -> bool:
    """Whether a lease read after a take is the one that take took: held under its name and no older than it.

    An older lease of the same name is another run's of the same program (another computer's), which a
    release by name would free. The take's own lease never reads older than the take: the workspace's clock
    is read in whole seconds, rounded down, and the time since the take is measured once the read is back.
    """
    return reading.holder_name == holder_name and reading.read_at - reading.taken_at <= seconds_since_take_started


def take_backup_lease_or_end(
    *,
    agent_id: AgentId,
    agent_address: str,
    holder: BackupLeaseHolder,
    registry: WorkspaceOperationRegistryInterface,
    parent_cg: ConcurrencyGroup | None,
) -> HeldBackupLease | None:
    """Take the workspace's backup lease for a program about to start; None when the operation was ended instead.

    A lease someone else holds ends the operation with who holds it, before the program has touched anything.
    """
    try:
        return take_workspace_backup_lease(agent_address, holder, parent_cg=parent_cg)
    except BackupLeaseHeldError as exc:
        logger.info("Not starting {} for {}: {}", holder, agent_id, exc)
        registry.fail_with_reason(agent_id, str(exc), OperationFailureReason.BACKUP_OPERATION_RUNNING)
    except BackupLeaseUnreadableError as exc:
        logger.warning("Could not take the backup lease of {}: {}", agent_id, exc)
        registry.fail_with_reason(agent_id, str(exc), OperationFailureReason.WORKSPACE_PROBE_FAILED)
    return None
