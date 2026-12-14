"""How long a release run's creates from the hosted web client took, and whether that is fast enough.

Test-only. The ``exclude`` list in ``apps/minds/pyproject.toml`` names this file
to keep it out of the shipped app, so renaming it puts it back in the wheel.

A release test that creates a workspace from the web client times the create
from the click on Create to the workspace's first page
(``create_workspace_from_web`` in ``imbue/minds/testing.py``). The tests run in
pytest processes of their own, one for each batch of an offload sandbox and one
on a runner for the create made alone, so no test sees another's timing. Each
create therefore writes a file of its own: into its sandbox's ``.test_output/``,
which offload hands back to its runner, or, on a runner, into the directory the
job names. The job that makes the create alone gathers both under
``test-results/``, where ``scripts/check_web_create_timings.py`` judges them
all once the tests have ended.
"""

from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Final
from uuid import uuid4

from pydantic import Field
from pydantic import ValidationError

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.primitives import NonEmptyStr
from imbue.imbue_common.primitives import PositiveFloat
from imbue.imbue_common.pure import pure
from imbue.minds.errors import WebCreateTimingsError

# A run's creates are fast enough when at least one took less than the first of these and their average is
# less than the second. Both were set in December 2026 and are meant to stay tight: raising them is a decision
# about how slow a create may get, not a fix for a run that missed them. A create made alone took 18.4 seconds
# then when its certificate's DNS record was out after one three-second wait and 23.5 when it needed a second,
# so the first limit allows the second wait and no slower boot with it.
FASTEST_WEB_CREATE_LIMIT_SECONDS: Final[float] = 25.0
AVERAGE_WEB_CREATE_LIMIT_SECONDS: Final[float] = 30.0

_TIMING_FILE_PREFIX: Final[str] = "web_create_timing_"
_TIMING_FILE_SUFFIX: Final[str] = ".json"


class WebCreateTiming(FrozenModel):
    """How long one create from the hosted web client took to reach its first page."""

    test_id: NonEmptyStr = Field(description="The test that made the create")
    workspace_name: NonEmptyStr = Field(description="The name the create asked for")
    agent_id: NonEmptyStr = Field(description="The agent id of the workspace the create made")
    submitted_at: datetime = Field(description="When the create form was submitted, in UTC")
    seconds_to_first_page: PositiveFloat = Field(
        description="Seconds from the click on Create until the provider page was drawn with the Studio cover gone"
    )


class WebCreateTimingsVerdict(FrozenModel):
    """Whether a run's web creates were fast enough, with what it was decided from."""

    timings: tuple[WebCreateTiming, ...] = Field(description="The run's creates, in the order they were submitted")
    fastest_seconds: float | None = Field(description="The shortest create; None for a run that made none")
    average_seconds: float | None = Field(description="The mean of the creates; None for a run that made none")
    failures: tuple[str, ...] = Field(description="Each way the run fell short, as a sentence; empty when it passed")


def write_web_create_timing(output_directory: Path, timing: WebCreateTiming) -> Path:
    """Write ``timing`` to a file of its own in ``output_directory``, and return the file."""
    output_directory.mkdir(parents=True, exist_ok=True)
    timing_path = output_directory / f"{_TIMING_FILE_PREFIX}{uuid4().hex}{_TIMING_FILE_SUFFIX}"
    timing_path.write_text(timing.model_dump_json())
    return timing_path


def read_web_create_timings(results_directory: Path) -> tuple[WebCreateTiming, ...]:
    """Every timing written anywhere under ``results_directory``, in the order the creates were submitted.

    Raises ``WebCreateTimingsError`` for a file that cannot be read as a timing: a run whose record of a
    create is damaged is not one to pass on the creates that are left.
    """
    # A sandbox keeps its ``.test_output`` from one batch to the next, and offload downloads all of it after
    # each batch, so a create's file comes back once for every batch its sandbox ran from then on. The name
    # is the create's own, so each name is read once.
    timing_path_by_file_name: dict[str, Path] = {}
    for timing_path in sorted(results_directory.rglob(f"{_TIMING_FILE_PREFIX}*{_TIMING_FILE_SUFFIX}")):
        timing_path_by_file_name.setdefault(timing_path.name, timing_path)

    timings: list[WebCreateTiming] = []
    for timing_path in timing_path_by_file_name.values():
        # Read as bytes, which the validation below decodes: a file that is not UTF-8 is then one more file
        # that is not a timing.
        try:
            raw_timing = timing_path.read_bytes()
        except OSError as e:
            raise WebCreateTimingsError(f"Could not read the web create timing at {timing_path}: {e}") from e
        try:
            timings.append(WebCreateTiming.model_validate_json(raw_timing))
        except ValidationError as e:
            raise WebCreateTimingsError(
                f"The file at {timing_path} is not a web create timing ({raw_timing!r}): {e}"
            ) from e
    return tuple(sorted(timings, key=lambda timing: timing.submitted_at))


@pure
def judge_web_create_timings(
    timings: Sequence[WebCreateTiming],
    # Whether the run was narrowed to some of its tests, which may leave it without a web create to judge.
    is_run_filtered: bool,
) -> WebCreateTimingsVerdict:
    """Decide whether a release run's web creates were fast enough.

    A run that recorded no create fails, since nothing was measured, unless the run was filtered. A filtered
    run that did make creates is judged on them like any other.
    """
    if not timings:
        no_create_failures = (
            ()
            if is_run_filtered
            else (
                "The run recorded no web create, so there is nothing to show that a web create is still fast. "
                "Every release run makes several; look at why their tests recorded none.",
            )
        )
        return WebCreateTimingsVerdict(
            timings=(), fastest_seconds=None, average_seconds=None, failures=no_create_failures
        )
    seconds = [float(timing.seconds_to_first_page) for timing in timings]
    fastest_seconds = min(seconds)
    average_seconds = sum(seconds) / len(seconds)
    failures: list[str] = []
    if fastest_seconds >= FASTEST_WEB_CREATE_LIMIT_SECONDS:
        failures.append(
            f"The fastest web create took {fastest_seconds:.1f}s; at least one has to take under "
            f"{FASTEST_WEB_CREATE_LIMIT_SECONDS:.0f}s."
        )
    if average_seconds >= AVERAGE_WEB_CREATE_LIMIT_SECONDS:
        failures.append(
            f"The web creates took {average_seconds:.1f}s on average; the average has to be under "
            f"{AVERAGE_WEB_CREATE_LIMIT_SECONDS:.0f}s."
        )
    return WebCreateTimingsVerdict(
        timings=tuple(timings),
        fastest_seconds=fastest_seconds,
        average_seconds=average_seconds,
        failures=tuple(failures),
    )


@pure
def _render_report_heading(is_passing: bool) -> str:
    return f"## Web create times: {'passed' if is_passing else 'failed'}"


@pure
def render_unreadable_web_create_timings_report(error: WebCreateTimingsError) -> str:
    """The markdown report of a run whose timings could not be read, which fails it: what could not be read."""
    return "\n".join([_render_report_heading(is_passing=False), "", str(error), ""])


@pure
def render_web_create_timings_report(verdict: WebCreateTimingsVerdict) -> str:
    """The verdict as markdown: every create with its time, the two figures the limits are held to, and why it failed."""
    lines = [
        _render_report_heading(is_passing=not verdict.failures),
        "",
        "Seconds from the click on Create to the workspace's first page (its provider page drawn, the Studio "
        "cover gone), for every workspace the run's tests created from the web client.",
        "",
    ]
    if verdict.fastest_seconds is None or verdict.average_seconds is None:
        if not verdict.failures:
            lines.extend(["The run was narrowed to some of its tests, and those made no web create.", ""])
    else:
        lines.extend(["| Test | Workspace | Submitted (UTC) | Seconds |", "| --- | --- | --- | ---: |"])
        lines.extend(
            f"| `{timing.test_id}` | `{timing.workspace_name}` | {timing.submitted_at:%H:%M:%S} | "
            f"{timing.seconds_to_first_page:.1f} |"
            for timing in verdict.timings
        )
        lines.extend(
            [
                "",
                "| | Seconds | Limit |",
                "| --- | ---: | --- |",
                f"| Fastest create | {verdict.fastest_seconds:.1f} | under {FASTEST_WEB_CREATE_LIMIT_SECONDS:.0f} |",
                f"| Average of {len(verdict.timings)} | {verdict.average_seconds:.1f} | "
                f"under {AVERAGE_WEB_CREATE_LIMIT_SECONDS:.0f} |",
                "",
            ]
        )
    for failure in verdict.failures:
        lines.extend([f"**{failure}**", ""])
    return "\n".join(lines)
