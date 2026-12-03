"""Release tests: the GitHub doc URLs that imbue_mngr_doc_url builds actually resolve.

They hit github.com and PyPI over the network, so they run in the release lane, not
on the per-PR merge gate: a third-party outage should not block merges. They fail
closed, so a red run means either a service is down or a link is genuinely dead --
check which before merging past. They guard the version-pinning ref policy in doc_links
against silent breakage (a wrong tag format, or the repo being renamed/made private)
that would turn every terminal help-topic link into a dead 404. The deterministic
half of that policy, the URL shape, is covered without the network on every PR in
doc_links_test.py.
"""

import subprocess
from importlib.metadata import version

import pytest

from imbue.mngr.cli.doc_links import _IMBUE_MNGR_REPO_URL
from imbue.mngr.cli.doc_links import imbue_mngr_doc_url

# A long-standing doc present on main and in tagged releases. (Docs added on an
# unmerged branch can 404 at an older release tag -- the documented
# version-pinning caveat -- so we deliberately pick a stable one.)
_STABLE_DOC = "libs/mngr/docs/concepts/idle_detection.md"

# Must stay above curl's worst case in _http_status, so a slow github.com surfaces as a
# clean curl error rather than an ambient pytest-timeout SIGALRM. --retry-max-time does
# not bound the total: a retry started just inside it still waits --retry-delay and then
# runs a full --max-time attempt.
_NETWORK_TEST_TIMEOUT_SECONDS = 60


def _http_status(url: str) -> int:
    """The HTTP status code curl gets for ``url`` (following redirects), retrying a transient 5xx, 408 or 429."""
    result = subprocess.run(
        [
            "curl",
            "-sSL",
            "-o",
            "/dev/null",
            "-w",
            "%{http_code}",
            "--max-time",
            "20",
            "--retry",
            "12",
            "--retry-delay",
            "2",
            "--retry-max-time",
            "25",
            url,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return int(result.stdout.strip())


def _is_published_on_pypi(mngr_version: str) -> bool:
    status = _http_status(f"https://pypi.org/pypi/imbue-mngr/{mngr_version}/json")
    assert status in (200, 404), f"PyPI answered {status} for imbue-mngr {mngr_version}"
    return status == 200


@pytest.mark.release
@pytest.mark.flaky
@pytest.mark.timeout(2 * _NETWORK_TEST_TIMEOUT_SECONDS)
def test_release_pinned_doc_url_resolves() -> None:
    """The version-pinned URL imbue_mngr_doc_url builds resolves (no 404) once that version is on PyPI.

    The release pipeline (publish.yml) runs this suite before it publishes the version and tags it.
    """
    mngr_version = version("imbue-mngr")
    if not _is_published_on_pypi(mngr_version):
        pytest.skip(f"imbue-mngr {mngr_version} is not on PyPI yet, so v{mngr_version} is not tagged yet")
    url = imbue_mngr_doc_url(_STABLE_DOC)
    assert _http_status(url) == 200, f"version-pinned doc URL 404s: {url}"


@pytest.mark.release
@pytest.mark.flaky
@pytest.mark.timeout(_NETWORK_TEST_TIMEOUT_SECONDS)
def test_main_pinned_doc_url_resolves() -> None:
    """The same doc resolves on main (the ref policy's fallback)."""
    url = f"{_IMBUE_MNGR_REPO_URL}/blob/main/{_STABLE_DOC}"
    assert _http_status(url) == 200, f"main doc URL 404s: {url}"


@pytest.mark.release
@pytest.mark.flaky
@pytest.mark.timeout(_NETWORK_TEST_TIMEOUT_SECONDS)
def test_missing_doc_url_404s() -> None:
    """Negative control: a nonexistent doc 404s, so the 200 checks above aren't vacuous."""
    url = f"{_IMBUE_MNGR_REPO_URL}/blob/main/libs/mngr/docs/concepts/this_doc_does_not_exist_zzz.md"
    assert _http_status(url) == 404
