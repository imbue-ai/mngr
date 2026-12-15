"""Shared git utilities for the mngr_schedule plugin."""

import re
from pathlib import Path
from typing import Final

from loguru import logger

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.imbue_common.pure import pure
from imbue.mngr_schedule.errors import ScheduleDeployError

# A GitHub remote URL, e.g. git@github.com:owner/repo.git.
_GITHUB_REMOTE_URL_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^(([a-z][a-z0-9+.-]*://)([^@/]*@)?github\.com(:[0-9]+)?/|([^@/]*@)?github\.com:)(.+)$"
)

# The user and password part of a URL with a scheme, e.g. `user:token@` in https://user:token@host/path.
_URL_CREDENTIALS_PATTERN: Final[re.Pattern[str]] = re.compile(r"(?<=://)[^@/]*@")


def resolve_git_ref(ref: str, cwd: Path | None = None) -> str:
    """Resolve a git ref (e.g. HEAD, branch name) to a full commit SHA.

    Raises ScheduleDeployError if the ref cannot be resolved.
    """
    with ConcurrencyGroup(name="git-rev-parse") as cg:
        result = cg.run_process_to_completion(
            ["git", "rev-parse", ref],
            is_checked_after=False,
            cwd=cwd,
        )
    if result.returncode != 0:
        raise ScheduleDeployError(f"Could not resolve git ref '{ref}': {result.stderr.strip()}") from None
    return result.stdout.strip()


def resolve_current_branch_name(cwd: Path | None = None) -> str:
    """Resolve the current git branch name.

    Raises ScheduleDeployError if the branch cannot be determined or if
    the repository is in a detached HEAD state.
    """
    with ConcurrencyGroup(name="git-branch-name") as cg:
        result = cg.run_process_to_completion(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            is_checked_after=False,
            cwd=cwd,
        )
    if result.returncode != 0:
        raise ScheduleDeployError(f"Could not determine current branch: {result.stderr.strip()}") from None
    branch_name = result.stdout.strip()
    if branch_name == "HEAD":
        raise ScheduleDeployError("Cannot determine branch name from a detached HEAD.") from None
    return branch_name


def get_current_mngr_git_hash() -> str:
    """Get the git commit hash of the current mngr codebase.

    Returns 'unknown' if the current directory is not inside a git repository.
    """
    try:
        return resolve_git_ref("HEAD")
    except ScheduleDeployError:
        logger.warning("Could not determine mngr git hash (not in a git repository?)")
        return "unknown"


def read_origin_url(cwd: Path) -> str | None:
    """The URL of the origin remote of the repository at ``cwd``, or None when it has none."""
    with ConcurrencyGroup(name="git-origin-url") as cg:
        result = cg.run_process_to_completion(
            ["git", "remote", "get-url", "origin"],
            is_checked_after=False,
            cwd=cwd,
        )
    if result.returncode != 0:
        return None
    return result.stdout.strip()


@pure
def is_github_remote_url(remote_url: str) -> bool:
    return _GITHUB_REMOTE_URL_PATTERN.match(remote_url) is not None


@pure
def strip_url_credentials(remote_url: str) -> str:
    return _URL_CREDENTIALS_PATTERN.sub("", remote_url)
