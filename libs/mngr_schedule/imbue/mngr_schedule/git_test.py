"""Unit tests for git utilities."""

import subprocess
from pathlib import Path

import pytest

from imbue.mngr.utils.testing import NON_GITHUB_ORIGIN_URLS
from imbue.mngr.utils.testing import ORIGIN_URL_CREDENTIAL
from imbue.mngr.utils.testing import PACKAGED_URL_BY_GITHUB_ORIGIN_URL
from imbue.mngr_schedule.errors import ScheduleDeployError
from imbue.mngr_schedule.git import get_current_mngr_git_hash
from imbue.mngr_schedule.git import is_github_remote_url
from imbue.mngr_schedule.git import read_origin_url
from imbue.mngr_schedule.git import resolve_current_branch_name
from imbue.mngr_schedule.git import resolve_git_ref
from imbue.mngr_schedule.git import strip_url_credentials


def _init_git_repo(path: Path) -> None:
    """Initialize a git repo with an initial commit.

    Explicitly sets init.defaultBranch to 'master' so the test is
    deterministic regardless of the system git configuration.
    """
    subprocess.run(["git", "init", "--initial-branch=master", str(path)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "test@test.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "Test"], check=True, capture_output=True)
    (path / "README.md").write_text("init")
    subprocess.run(["git", "-C", str(path), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "commit", "-m", "init"], check=True, capture_output=True)


def test_resolve_git_ref_resolves_head(tmp_path: Path) -> None:
    """resolve_git_ref should resolve HEAD to a full SHA."""
    _init_git_repo(tmp_path)
    result = resolve_git_ref("HEAD", cwd=tmp_path)
    assert len(result) == 40
    assert all(c in "0123456789abcdef" for c in result)


def test_resolve_git_ref_raises_for_invalid_ref(tmp_path: Path) -> None:
    """resolve_git_ref should raise ScheduleDeployError for invalid refs."""
    _init_git_repo(tmp_path)
    with pytest.raises(ScheduleDeployError, match="Could not resolve git ref"):
        resolve_git_ref("nonexistent-ref-xyz", cwd=tmp_path)


def test_resolve_current_branch_name_succeeds(tmp_path: Path) -> None:
    """resolve_current_branch_name should return the current branch name."""
    _init_git_repo(tmp_path)
    result = resolve_current_branch_name(cwd=tmp_path)
    assert result == "master"


def test_resolve_current_branch_name_raises_on_detached_head(tmp_path: Path) -> None:
    """resolve_current_branch_name should raise on a detached HEAD."""
    _init_git_repo(tmp_path)
    head_sha = subprocess.run(
        ["git", "-C", str(tmp_path), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    subprocess.run(["git", "-C", str(tmp_path), "checkout", head_sha], check=True, capture_output=True)
    with pytest.raises(ScheduleDeployError, match="detached HEAD"):
        resolve_current_branch_name(cwd=tmp_path)


def test_resolve_current_branch_name_raises_outside_git_repo(tmp_path: Path) -> None:
    """resolve_current_branch_name should raise outside a git repo."""
    with pytest.raises(ScheduleDeployError, match="Could not determine current branch"):
        resolve_current_branch_name(cwd=tmp_path)


def test_get_current_mngr_git_hash_returns_hash(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """get_current_mngr_git_hash should return a hash in a git repo."""
    _init_git_repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    result = get_current_mngr_git_hash()
    assert result != "unknown"
    assert len(result) == 40


def test_get_current_mngr_git_hash_returns_unknown_outside_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """get_current_mngr_git_hash should return 'unknown' outside a git repo."""
    monkeypatch.chdir(tmp_path)
    result = get_current_mngr_git_hash()
    assert result == "unknown"


def test_read_origin_url_returns_the_origin_remote_url(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    subprocess.run(
        ["git", "-C", str(tmp_path), "remote", "add", "origin", "git@gitlab.com:someone/proj.git"],
        check=True,
        capture_output=True,
    )

    assert read_origin_url(tmp_path) == "git@gitlab.com:someone/proj.git"


def test_read_origin_url_returns_none_without_an_origin(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)

    assert read_origin_url(tmp_path) is None


@pytest.mark.parametrize("origin_url", PACKAGED_URL_BY_GITHUB_ORIGIN_URL)
def test_is_github_remote_url_accepts_every_origin_packaging_keeps(origin_url: str) -> None:
    assert is_github_remote_url(origin_url)


@pytest.mark.parametrize("origin_url", NON_GITHUB_ORIGIN_URLS)
def test_is_github_remote_url_rejects_every_origin_packaging_drops(origin_url: str) -> None:
    assert not is_github_remote_url(origin_url)


def test_strip_url_credentials_removes_the_user_and_password_of_a_url() -> None:
    assert strip_url_credentials(f"https://oauth2:{ORIGIN_URL_CREDENTIAL}@gitlab.com/someone/proj.git") == (
        "https://gitlab.com/someone/proj.git"
    )


def test_strip_url_credentials_keeps_an_scp_style_url() -> None:
    assert strip_url_credentials("git@gitlab.com:someone/proj.git") == "git@gitlab.com:someone/proj.git"
