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
from typing import Final

import pytest
from tenacity import RetryError
from tenacity import Retrying
from tenacity import retry_if_result
from tenacity import stop_after_attempt
from tenacity import wait_fixed

from imbue.mngr.cli.doc_links import _IMBUE_MNGR_REPO_URL
from imbue.mngr.cli.doc_links import imbue_mngr_doc_url

# A long-standing doc present on main and in tagged releases. (Docs added on an
# unmerged branch can 404 at an older release tag -- the documented
# version-pinning caveat -- so we deliberately pick a stable one.)
_STABLE_DOC = "libs/mngr/docs/concepts/idle_detection.md"

# Must stay above curl's --max-time (30s) so a slow github.com surfaces as a clean
# curl error rather than an ambient pytest-timeout SIGALRM.
_NETWORK_TEST_TIMEOUT_SECONDS = 60

_FIRST_SERVER_ERROR_STATUS: Final[int] = 500
_SERVER_ERROR_ATTEMPT_COUNT: Final[int] = 3
_SERVER_ERROR_WAIT_SECONDS: Final[float] = 2.0


def _http_status_of_one_request(url: str) -> int:
    result = subprocess.run(
        ["curl", "-sSL", "-o", "/dev/null", "-w", "%{http_code}", "--max-time", "30", url],
        capture_output=True,
        text=True,
        check=True,
    )
    return int(result.stdout.strip())


def _http_status(url: str) -> int:
    """The HTTP status code curl gets for ``url`` (following redirects).

    A 5xx answer is the server's own trouble, which a live link and a dead one get alike, so the URL is asked
    again a few times. The last answer stands when none of them was anything else.
    """
    retrying = Retrying(
        retry=retry_if_result(lambda status: status >= _FIRST_SERVER_ERROR_STATUS),
        stop=stop_after_attempt(_SERVER_ERROR_ATTEMPT_COUNT),
        wait=wait_fixed(_SERVER_ERROR_WAIT_SECONDS),
    )
    try:
        return retrying(_http_status_of_one_request, url)
    except RetryError as error:
        return error.last_attempt.result()


def _is_published_on_pypi(mngr_version: str) -> bool:
    status = _http_status(f"https://pypi.org/pypi/imbue-mngr/{mngr_version}/json")
    assert status in (200, 404), f"PyPI answered {status} for imbue-mngr {mngr_version}"
    return status == 200


@pytest.mark.release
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
