import re
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from pathlib import Path

import pytest
from inline_snapshot import snapshot

from imbue.imbue_common.primitives import NonEmptyStr
from imbue.imbue_common.primitives import PositiveFloat
from imbue.minds.errors import WebCreateTimingsError
from imbue.minds.utils.web_create_timings_testing import WebCreateTiming
from imbue.minds.utils.web_create_timings_testing import judge_web_create_timings
from imbue.minds.utils.web_create_timings_testing import read_web_create_timings
from imbue.minds.utils.web_create_timings_testing import render_unreadable_web_create_timings_report
from imbue.minds.utils.web_create_timings_testing import render_web_create_timings_report
from imbue.minds.utils.web_create_timings_testing import write_web_create_timing

_FIRST_SUBMITTED_AT = datetime(2026, 12, 12, 20, 15, 30, tzinfo=timezone.utc)


def _timing(seconds: float, *, idx: int = 0) -> WebCreateTiming:
    return WebCreateTiming(
        test_id=NonEmptyStr(f"apps/minds/test_web_workspace_e2e.py::test_create_{idx}"),
        workspace_name=NonEmptyStr(f"web-7f3a91c{idx}"),
        agent_id=NonEmptyStr(f"agent-5cdc020f65c24d14b821bcabbf3e4b7{idx}"),
        submitted_at=_FIRST_SUBMITTED_AT + timedelta(seconds=idx),
        seconds_to_first_page=PositiveFloat(seconds),
    )


def _timings(*seconds: float) -> tuple[WebCreateTiming, ...]:
    return tuple(_timing(value, idx=idx) for idx, value in enumerate(seconds))


def test_timings_written_in_separate_sandbox_directories_are_all_read_in_submission_order(tmp_path: Path) -> None:
    later, earlier = _timing(24.5, idx=1), _timing(19.25, idx=0)
    # Where offload puts what each sandbox handed back.
    write_web_create_timing(tmp_path / "sb-01M9J30KGGJA1KPXQTFATWZ0KE" / "1" / ".test_output", later)
    write_web_create_timing(tmp_path / "sb-01M9J30MFXH96D8ZH3QWH80VEP" / "9" / ".test_output", earlier)

    assert read_web_create_timings(tmp_path) == (earlier, later)


def test_two_timings_written_to_one_directory_are_both_kept(tmp_path: Path) -> None:
    first, second = _timing(19.25, idx=0), _timing(24.5, idx=1)

    first_path = write_web_create_timing(tmp_path, first)
    second_path = write_web_create_timing(tmp_path, second)

    assert first_path != second_path
    assert read_web_create_timings(tmp_path) == (first, second)


def test_a_timing_a_sandbox_handed_back_after_each_of_its_batches_is_counted_once(tmp_path: Path) -> None:
    first, second = _timing(19.25, idx=0), _timing(24.5, idx=1)
    sandbox_directory = tmp_path / "sb-01M9J30KGGJA1KPXQTFATWZ0KE"
    first_path = write_web_create_timing(sandbox_directory / "3" / ".test_output", first)
    # The sandbox's next batch made a create of its own, and its download holds the earlier file again.
    later_batch_directory = sandbox_directory / "17" / ".test_output"
    write_web_create_timing(later_batch_directory, second)
    (later_batch_directory / first_path.name).write_text(first_path.read_text())

    assert read_web_create_timings(tmp_path) == (first, second)


def test_a_results_directory_with_no_timing_reads_as_none(tmp_path: Path) -> None:
    (tmp_path / "junit.xml").write_text("<testsuites/>")

    assert read_web_create_timings(tmp_path) == ()


def test_a_results_directory_that_does_not_exist_reads_as_none(tmp_path: Path) -> None:
    assert read_web_create_timings(tmp_path / "test-results") == ()


@pytest.mark.parametrize(
    "damaged_content",
    [
        b"",
        b"not json",
        b'{"test_id": "apps/minds/test_web_workspace_e2e.py::test_create_0"}',
        _timing(19.25).model_dump_json().replace("19.25", "-3.0").encode(),
        # Not UTF-8.
        _timing(19.25).model_dump_json().encode().replace(b"web-", b"\xff\xfe-"),
    ],
)
def test_a_file_that_is_not_a_timing_fails_the_read_naming_the_file(tmp_path: Path, damaged_content: bytes) -> None:
    write_web_create_timing(tmp_path, _timing(19.25))
    damaged_path = tmp_path / "web_create_timing_damaged.json"
    damaged_path.write_bytes(damaged_content)

    with pytest.raises(WebCreateTimingsError, match="web_create_timing_damaged.json"):
        read_web_create_timings(tmp_path)


def test_a_timing_that_cannot_be_opened_fails_the_read_naming_it(tmp_path: Path) -> None:
    write_web_create_timing(tmp_path, _timing(19.25))
    unreadable_path = tmp_path / "web_create_timing_unreadable.json"
    unreadable_path.mkdir()

    expected_message = re.escape(f"Could not read the web create timing at {unreadable_path}")
    with pytest.raises(WebCreateTimingsError, match=expected_message):
        read_web_create_timings(tmp_path)


def test_a_run_whose_creates_are_fast_passes() -> None:
    verdict = judge_web_create_timings(_timings(19.0, 20.5, 21.9), is_run_filtered=False)

    assert verdict.failures == ()
    assert verdict.fastest_seconds == 19.0
    assert verdict.average_seconds == pytest.approx(20.4666, abs=0.001)
    assert len(verdict.timings) == 3


def test_a_run_with_no_create_fails() -> None:
    verdict = judge_web_create_timings((), is_run_filtered=False)

    assert verdict.fastest_seconds is None
    assert verdict.average_seconds is None
    assert len(verdict.failures) == 1
    assert "recorded no web create" in verdict.failures[0]


def test_a_filtered_run_with_no_create_passes() -> None:
    verdict = judge_web_create_timings((), is_run_filtered=True)

    assert verdict.failures == ()
    assert verdict.fastest_seconds is None


def test_a_filtered_run_is_still_judged_on_the_creates_it_made() -> None:
    verdict = judge_web_create_timings(_timings(40.0), is_run_filtered=True)

    assert len(verdict.failures) == 2


def test_one_fast_create_alone_passes() -> None:
    assert judge_web_create_timings(_timings(21.5), is_run_filtered=False).failures == ()


@pytest.mark.parametrize(
    ("fastest_seconds", "is_passing"),
    [(24.99, True), (25.0, False), (25.01, False)],
)
def test_the_fastest_create_has_to_be_under_its_limit(fastest_seconds: float, is_passing: bool) -> None:
    # The other creates keep the average under its own limit, so only the fastest create decides.
    verdict = judge_web_create_timings(_timings(fastest_seconds, 26.0, 27.0), is_run_filtered=False)

    assert (verdict.failures == ()) is is_passing
    if not is_passing:
        assert len(verdict.failures) == 1
        assert "fastest web create" in verdict.failures[0]


@pytest.mark.parametrize(
    ("slowest_seconds", "is_passing"),
    [(49.9, True), (50.0, False), (50.1, False)],
)
def test_the_average_has_to_be_under_its_limit(slowest_seconds: float, is_passing: bool) -> None:
    # With creates of 20 and 20 seconds, a third of 50 puts the average at exactly its limit.
    verdict = judge_web_create_timings(_timings(20.0, 20.0, slowest_seconds), is_run_filtered=False)

    assert (verdict.failures == ()) is is_passing
    if not is_passing:
        assert len(verdict.failures) == 1
        assert "on average" in verdict.failures[0]


def test_one_very_slow_create_among_fast_ones_fails_the_average_alone() -> None:
    verdict = judge_web_create_timings(_timings(19.0, 20.0, 21.0, 70.0), is_run_filtered=False)

    assert verdict.fastest_seconds == 19.0
    assert verdict.average_seconds == 32.5
    assert verdict.failures == snapshot(("The web creates took 32.5s on average; the average has to be under 30s.",))


def test_a_run_whose_every_create_is_slow_fails_both_limits() -> None:
    verdict = judge_web_create_timings(_timings(51.2, 56.0, 50.5), is_run_filtered=False)

    assert verdict.failures == snapshot(
        (
            "The fastest web create took 50.5s; at least one has to take under 25s.",
            "The web creates took 52.6s on average; the average has to be under 30s.",
        )
    )


def test_the_report_of_a_passing_run_lists_every_create_and_both_figures() -> None:
    verdict = judge_web_create_timings(_timings(19.04, 21.5), is_run_filtered=False)

    assert render_web_create_timings_report(verdict) == snapshot(
        """\
## Web create times: passed

Seconds from the click on Create to the workspace's first page (its provider page drawn, the Studio cover gone), for every workspace the run's tests created from the web client.

| Test | Workspace | Submitted (UTC) | Seconds |
| --- | --- | --- | ---: |
| `apps/minds/test_web_workspace_e2e.py::test_create_0` | `web-7f3a91c0` | 20:15:30 | 19.0 |
| `apps/minds/test_web_workspace_e2e.py::test_create_1` | `web-7f3a91c1` | 20:15:31 | 21.5 |

| | Seconds | Limit |
| --- | ---: | --- |
| Fastest create | 19.0 | under 25 |
| Average of 2 | 20.3 | under 30 |
"""
    )


def test_the_report_of_a_failing_run_says_why_under_the_creates() -> None:
    verdict = judge_web_create_timings(_timings(19.0, 70.0), is_run_filtered=False)

    report = render_web_create_timings_report(verdict)

    assert report.startswith("## Web create times: failed\n")
    assert "| `web-7f3a91c1` | 20:15:31 | 70.0 |" in report
    assert report.endswith("**The web creates took 44.5s on average; the average has to be under 30s.**\n")


def test_the_report_of_a_run_with_no_create_says_so_and_why_it_failed() -> None:
    report = render_web_create_timings_report(judge_web_create_timings((), is_run_filtered=False))

    assert report.startswith("## Web create times: failed\n")
    assert "| Test |" not in report
    assert "narrowed" not in report
    assert "**The run recorded no web create, so there is nothing to show" in report


def test_the_report_of_a_filtered_run_with_no_create_passes_and_says_none_was_recorded() -> None:
    report = render_web_create_timings_report(judge_web_create_timings((), is_run_filtered=True))

    assert report.startswith("## Web create times: passed\n")
    assert report.endswith("The run was narrowed to some of its tests, and those made no web create.\n")


def test_the_report_of_timings_that_could_not_be_read_fails_and_says_what_could_not_be_read(tmp_path: Path) -> None:
    damaged_path = tmp_path / "web_create_timing_damaged.json"
    damaged_path.write_text("{")
    with pytest.raises(WebCreateTimingsError) as raised:
        read_web_create_timings(tmp_path)

    report = render_unreadable_web_create_timings_report(raised.value)

    assert report.startswith(f"## Web create times: failed\n\nThe file at {damaged_path} is not a web create timing")
    assert report == f"## Web create times: failed\n\n{raised.value}\n"
