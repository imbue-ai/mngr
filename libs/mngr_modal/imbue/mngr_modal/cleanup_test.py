from datetime import timedelta

from imbue.concurrency_group.subprocess_utils import FinishedProcess
from imbue.mngr.utils.testing import ModalCleanupOutcome
from imbue.mngr_modal.cleanup import ModalEnvironmentDeleteResult
from imbue.mngr_modal.cleanup import ModalTestEnvironmentSweepResult
from imbue.mngr_modal.cleanup import _classify_environment_delete
from imbue.mngr_modal.cleanup import _environment_delete_result
from imbue.mngr_modal.cleanup import _failure_detail
from imbue.mngr_modal.cleanup import cleanup_old_modal_test_environments
from imbue.mngr_modal.cleanup import delete_modal_environment_retrying_failures

_ENV_A = "mngr_test-2026-07-30-18-23-24-5b1f9a04e7c34d17"
_ENV_B = "mngr_test-2026-07-30-19-25-15-c82d6e40fa1b4937"
_ENV_C = "mngr_test-2026-08-17-22-47-45-9e3a7c15bd684f20"


def _finished(stdout: str = "", stderr: str = "", is_timed_out: bool = False, returncode: int = 1) -> FinishedProcess:
    return FinishedProcess(
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
        command=("uv", "run", "modal", "environment", "list"),
        is_timed_out=is_timed_out,
        is_output_already_logged=False,
    )


def test_cleanup_separates_environments_that_are_gone_from_those_that_are_not() -> None:
    outcomes = {
        _ENV_A: ModalCleanupOutcome.DELETED,
        _ENV_B: ModalCleanupOutcome.FAILED,
        _ENV_C: ModalCleanupOutcome.NOT_FOUND,
    }

    result = cleanup_old_modal_test_environments(
        find_old_environments=lambda max_age: list(outcomes),
        sweep_environment=lambda environment_name: outcomes[environment_name],
    )

    # NOT_FOUND counts as gone: someone else deleted it, which is the outcome we wanted.
    assert result.deleted_environment_names == (_ENV_A, _ENV_C)
    assert result.failed_environment_names == (_ENV_B,)


def test_cleanup_sweeps_every_environment_even_after_one_fails() -> None:
    swept: list[str] = []
    outcomes = {
        _ENV_A: ModalCleanupOutcome.FAILED,
        _ENV_B: ModalCleanupOutcome.FAILED,
        _ENV_C: ModalCleanupOutcome.DELETED,
    }

    def find_old_environments(max_age: timedelta) -> list[str]:
        del max_age
        return list(outcomes)

    def sweep_environment(environment_name: str) -> ModalCleanupOutcome:
        swept.append(environment_name)
        return outcomes[environment_name]

    result = cleanup_old_modal_test_environments(
        find_old_environments=find_old_environments,
        sweep_environment=sweep_environment,
    )

    assert swept == [_ENV_A, _ENV_B, _ENV_C]
    assert result.failed_environment_names == (_ENV_A, _ENV_B)


def test_cleanup_of_an_empty_account_reports_nothing_failed() -> None:
    result = cleanup_old_modal_test_environments(
        find_old_environments=lambda max_age: [],
        sweep_environment=lambda name: ModalCleanupOutcome.DELETED,
    )

    assert result == ModalTestEnvironmentSweepResult(deleted_environment_names=(), failed_environment_names=())


def test_failure_detail_says_so_when_the_command_timed_out() -> None:
    # A timed-out modal invocation leaves both streams empty, so reporting stderr
    # alone would explain nothing.
    assert _failure_detail(_finished(is_timed_out=True)) == "timed out after 30.0s"


def test_failure_detail_prefers_stderr() -> None:
    assert _failure_detail(_finished(stdout="ignored", stderr="  Environment not found\n")) == "Environment not found"


def test_failure_detail_falls_back_to_stdout() -> None:
    assert _failure_detail(_finished(stdout="  something went wrong\n")) == "something went wrong"


def test_an_environment_another_run_already_deleted_counts_as_gone() -> None:
    stderr = (
        "╭─ Error ──────────────────────────────────────────────────────────────────────╮\n"
        f"│ No such environment '{_ENV_A}'      │\n"
        "╰──────────────────────────────────────────────────────────────────────────────╯\n"
    )
    assert _classify_environment_delete(_ENV_A, _finished(stderr=stderr)) is ModalCleanupOutcome.NOT_FOUND


def test_an_absence_error_that_does_not_name_the_environment_is_a_failure() -> None:
    stderr = "Error: credentials not found\n"
    assert _classify_environment_delete(_ENV_A, _finished(stderr=stderr)) is ModalCleanupOutcome.FAILED


_REFUSED = ModalEnvironmentDeleteResult(
    outcome=ModalCleanupOutcome.FAILED, failure_detail="the environment has running apps"
)
_GONE = ModalEnvironmentDeleteResult(outcome=ModalCleanupOutcome.DELETED, failure_detail=None)


def test_a_failed_environment_delete_carries_what_the_command_reported() -> None:
    result = _environment_delete_result(_ENV_A, _finished(stderr="  Deadline exceeded\n"))

    assert result == ModalEnvironmentDeleteResult(
        outcome=ModalCleanupOutcome.FAILED, failure_detail="Deadline exceeded"
    )


def test_an_environment_delete_that_left_it_gone_carries_no_failure() -> None:
    deleted = _environment_delete_result(_ENV_A, _finished(returncode=0))
    already_gone = _environment_delete_result(_ENV_A, _finished(stderr=f"No such environment '{_ENV_A}'"))

    assert deleted == ModalEnvironmentDeleteResult(outcome=ModalCleanupOutcome.DELETED, failure_detail=None)
    assert already_gone == ModalEnvironmentDeleteResult(outcome=ModalCleanupOutcome.NOT_FOUND, failure_detail=None)


def test_an_environment_delete_that_fails_at_first_is_asked_again_until_it_succeeds() -> None:
    results = [_REFUSED, _REFUSED, _GONE]
    asked: list[str] = []

    def delete_once(environment_name: str) -> ModalEnvironmentDeleteResult:
        asked.append(environment_name)
        return results[len(asked) - 1]

    result = delete_modal_environment_retrying_failures(
        _ENV_A, retry_budget_seconds=30.0, retry_interval_seconds=0.001, delete_once=delete_once
    )

    assert result == _GONE
    assert asked == [_ENV_A, _ENV_A, _ENV_A]


def test_an_environment_delete_that_succeeds_is_not_asked_again() -> None:
    asked: list[str] = []

    def delete_once(environment_name: str) -> ModalEnvironmentDeleteResult:
        asked.append(environment_name)
        return ModalEnvironmentDeleteResult(outcome=ModalCleanupOutcome.NOT_FOUND, failure_detail=None)

    result = delete_modal_environment_retrying_failures(
        _ENV_A, retry_budget_seconds=30.0, retry_interval_seconds=0.001, delete_once=delete_once
    )

    assert result.outcome is ModalCleanupOutcome.NOT_FOUND
    assert asked == [_ENV_A]


def test_an_environment_delete_that_keeps_failing_ends_with_its_last_failure() -> None:
    asked: list[str] = []

    def delete_once(environment_name: str) -> ModalEnvironmentDeleteResult:
        asked.append(environment_name)
        return ModalEnvironmentDeleteResult(outcome=ModalCleanupOutcome.FAILED, failure_detail=f"refusal {len(asked)}")

    result = delete_modal_environment_retrying_failures(
        _ENV_A, retry_budget_seconds=0.05, retry_interval_seconds=0.01, delete_once=delete_once
    )

    assert len(asked) > 1
    assert result == ModalEnvironmentDeleteResult(
        outcome=ModalCleanupOutcome.FAILED, failure_detail=f"refusal {len(asked)}"
    )
