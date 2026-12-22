import base64
import json
import os
import re
import subprocess
import threading
import time
import tomllib
from collections.abc import Callable
from collections.abc import Generator
from collections.abc import Mapping
from collections.abc import Sequence
from contextlib import contextmanager
from datetime import datetime
from datetime import timezone
from http import HTTPMethod
from importlib import metadata as importlib_metadata
from pathlib import Path
from types import ModuleType
from typing import Any
from typing import Final
from typing import TypeVar
from urllib.parse import urlsplit

import httpx2
import pytest
import tomlkit
from loguru import logger
from playwright.sync_api import BrowserContext
from playwright.sync_api import BrowserType
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Frame
from playwright.sync_api import Page
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from pydantic import AnyUrl
from pydantic import Field
from pydantic import SecretStr

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.primitives import NonEmptyStr
from imbue.imbue_common.primitives import PositiveFloat
from imbue.imbue_common.pure import pure
from imbue.minds.bootstrap import CI_SNAPSHOT_MINDS_ROOT_NAME
from imbue.minds.bootstrap import MindsPathRole
from imbue.minds.bootstrap import env_name_from_root_name
from imbue.minds.bootstrap import minds_dir_for_role
from imbue.minds.bootstrap import mngr_host_dir_for
from imbue.minds.bootstrap import mngr_prefix_for
from imbue.minds.config.loader import repo_tier_client_config_path
from imbue.minds.desktop_client.connections.primitives import imbue_cloud_provider_name_for_user
from imbue.minds.desktop_client.e2e_workspace_runner import FIRST_RUN_PROVIDERS_TIMEOUT_SECONDS
from imbue.minds.desktop_client.e2e_workspace_runner import FirstRunProviderChoice
from imbue.minds.desktop_client.e2e_workspace_runner import WorkspaceCreateAttemptFailedError
from imbue.minds.desktop_client.e2e_workspace_runner import backend_origin_from_page
from imbue.minds.desktop_client.e2e_workspace_runner import complete_first_run
from imbue.minds.desktop_client.e2e_workspace_runner import configure_logging
from imbue.minds.desktop_client.e2e_workspace_runner import ensure_minds_env_defaults
from imbue.minds.desktop_client.e2e_workspace_runner import fetch_from_page
from imbue.minds.desktop_client.e2e_workspace_runner import first_run_providers_frame
from imbue.minds.desktop_client.e2e_workspace_runner import resolve_default_workspace_template_path
from imbue.minds.desktop_client.e2e_workspace_runner import wait_out_first_run_cover
from imbue.minds.desktop_client.latchkey.local_doorway import DOORWAY_MACHINE_PACKAGE_DIRECTORY_ENV_VAR
from imbue.minds.desktop_client.latchkey.local_doorway import resolve_doorway_machine_package_directory
from imbue.minds.desktop_client.ui_account_scope import ACCOUNT_QUERY_PARAMETER
from imbue.minds.desktop_client.ui_account_scope import ACCOUNT_SETTINGS_ROUTE
from imbue.minds.desktop_client.ui_auth import PASSTHROUGH_REQUEST_HEADER
from imbue.minds.desktop_client.workspace_program_command import build_workspace_program_command
from imbue.minds.errors import MindError
from imbue.minds.mngr_settings.profile_paths import resolve_active_settings_path_in
from imbue.minds.utils.snapshot_container_states_testing import DockerContainerState
from imbue.minds.utils.web_create_timings_testing import WebCreateTiming
from imbue.minds.utils.web_create_timings_testing import write_web_create_timing
from imbue.mngr.primitives import PublishedPortDeclaration
from imbue.mngr.primitives import parse_published_port_declarations
from imbue.mngr.utils.testing import get_short_random_string
from imbue.mngr_imbue_cloud.connector.client import ImbueCloudConnectorClient
from imbue.mngr_imbue_cloud.errors import ImbueCloudError
from imbue.mngr_vps.container_setup import LABEL_HOST_ID
from imbue.mngr_vps.container_setup import container_tmp_tmpfs_size_mib
from imbue.mngr_vps.host_setup import SCALED_RESERVE_VM_MEMORY_GUARD
from imbue.mngr_vps.host_setup import expected_container_memory_cap_bytes

DEFAULT_WORKSPACE_TEMPLATE_OWNER_REPO: Final[str] = "imbue-ai/default-workspace-template"


def _github_api_headers() -> dict[str, str]:
    """The contents-API headers, authenticated when the shell carries a GitHub token.

    The repo is public, so the token adds no access; it lifts the request out of
    the anonymous per-IP rate limit that GitHub-hosted runners share, which is
    what makes an unauthenticated fetch fail there.
    """
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "mngr-template-alignment-test"}
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token:
        return {**headers, "Authorization": f"Bearer {token}"}
    return headers


def fetch_default_workspace_template_file(repo_relative_path: str) -> str | None:
    """Fetch a file from default-workspace-template's default branch via the GitHub contents API.

    Returns None on any fetch or decode failure, so the caller can surface a
    single "could not fetch" assertion.
    """
    url = f"https://api.github.com/repos/{DEFAULT_WORKSPACE_TEMPLATE_OWNER_REPO}/contents/{repo_relative_path}"
    try:
        response = httpx2.get(url, headers=_github_api_headers(), timeout=30.0, follow_redirects=True)
        response.raise_for_status()
    except httpx2.HTTPError as e:
        logger.warning("Failed to fetch {}: {}", url, e)
        return None
    try:
        payload = response.json()
    except ValueError as e:
        logger.trace("JSON parse of {} failed: {}", url, e)
        return None
    # GitHub answers a directory path with a list, and an odd error path with a non-object body.
    if not isinstance(payload, dict):
        return None
    content_b64 = payload.get("content")
    if not isinstance(content_b64, str):
        return None
    try:
        return base64.b64decode(content_b64).decode("utf-8")
    except (ValueError, UnicodeDecodeError) as e:
        logger.trace("base64/utf-8 decode of {} failed: {}", url, e)
        return None


def is_default_workspace_template_file_absent(repo_relative_path: str) -> bool:
    """Whether GitHub answers that default-workspace-template's default branch has no such file (a 404).

    For a test of a file that a template change not yet on the default branch adds: there is nothing to hold
    until it lands, which is not the same as the fetch failing.
    """
    url = f"https://api.github.com/repos/{DEFAULT_WORKSPACE_TEMPLATE_OWNER_REPO}/contents/{repo_relative_path}"
    try:
        response = httpx2.get(url, headers=_github_api_headers(), timeout=30.0, follow_redirects=True)
    except httpx2.HTTPError as e:
        logger.warning("Failed to ask whether {} exists: {}", url, e)
        return False
    return response.status_code == 404


def stacked_create_template_published_ports(
    settings: Mapping[str, Any], template_names: Sequence[str]
) -> tuple[PublishedPortDeclaration, ...]:
    """The ports a create stacking ``template_names`` (in order) declares, read from a parsed ``.mngr/settings.toml``.

    Resolved the way mngr reads the stack: each template's ``publish`` replaces the
    list so far and its ``publish__extend`` extends it. Raises
    InvalidPublishedPortError for a malformed or duplicated declaration.
    """
    create_templates = settings.get("create_templates", {})
    declared: list[str] = []
    for template_name in template_names:
        template = create_templates.get(template_name, {})
        declared = [str(value) for value in template.get("publish", declared)]
        declared.extend(str(value) for value in template.get("publish__extend", ()))
    return parse_published_port_declarations(declared)


# The mngr profile id ``stub_mngr_host_dir`` activates.
_STUB_MNGR_PROFILE_ID: Final[str] = "testprofile"

_GIT_TEST_ENV_KEYS: Final[dict[str, str]] = {
    "GIT_AUTHOR_NAME": "test",
    "GIT_AUTHOR_EMAIL": "test@test",
    "GIT_COMMITTER_NAME": "test",
    "GIT_COMMITTER_EMAIL": "test@test",
}


def _git_test_env(tmp_path: Path) -> dict[str, str]:
    """Build an environment dict for git commands in tests.

    Uses deterministic author/committer info and a minimal PATH so that
    git operations are reproducible and don't depend on the user's config.
    """
    return {
        **_GIT_TEST_ENV_KEYS,
        "HOME": str(tmp_path),
        "PATH": "/usr/bin:/bin:/usr/local/bin",
    }


def init_and_commit_git_repo(repo_dir: Path, tmp_path: Path, allow_empty: bool = False) -> None:
    """Initialize a git repo and commit all files in repo_dir.

    If allow_empty is True, creates an empty commit even when there are no
    staged files. Otherwise, all files in the directory are staged and committed.
    """
    cg = ConcurrencyGroup(name="test-git-init")
    with cg:
        cg.run_process_to_completion(command=["git", "init"], cwd=repo_dir)
        cg.run_process_to_completion(command=["git", "add", "."], cwd=repo_dir)

        commit_cmd = ["git", "commit", "-m", "init"]
        if allow_empty:
            commit_cmd.append("--allow-empty")

        cg.run_process_to_completion(
            command=commit_cmd,
            cwd=repo_dir,
            env=_git_test_env(tmp_path),
        )


def make_git_repo(tmp_path: Path, name: str = "repo") -> Path:
    """Create a minimal git repo with a committed file.

    Shared helper for tests that need a local git repo to operate on.
    Creates a directory under tmp_path with a single ``hello.txt`` file,
    initializes a git repo, and commits the file.
    """
    repo = tmp_path / name
    repo.mkdir()
    (repo / "hello.txt").write_text("hello")
    init_and_commit_git_repo(repo, tmp_path)
    return repo


def add_and_commit_git_repo(repo_dir: Path, tmp_path: Path, message: str = "update") -> None:
    """Stage all changes and commit in an existing git repo.

    Unlike init_and_commit_git_repo, this does not run ``git init`` and is
    intended for adding follow-up commits to an already-initialized repo.
    """
    cg = ConcurrencyGroup(name="test-git-commit")
    with cg:
        cg.run_process_to_completion(command=["git", "add", "."], cwd=repo_dir)
        cg.run_process_to_completion(
            command=["git", "commit", "-m", message],
            cwd=repo_dir,
            env=_git_test_env(tmp_path),
        )


def stub_mngr_host_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, root_name: str) -> Path:
    """Redirect ``Path.home()`` to ``tmp_path`` and seed a minimal mngr profile.

    Returns the active ``settings.toml`` path (the file itself may not exist
    on return -- callers populate it as needed). The bootstrap helpers refuse
    to write anything until ``config.toml`` and the matching profile dir
    exist, so we materialize them up front. ``Path.home()`` consults ``$HOME``
    on Linux/macOS, so swapping that in via ``monkeypatch.setenv`` is enough
    to redirect the helpers without touching ``Path`` itself.
    """
    monkeypatch.setenv("HOME", str(tmp_path))
    mngr_host_dir = mngr_host_dir_for(root_name)
    mngr_host_dir.mkdir(parents=True, exist_ok=True)
    (mngr_host_dir / "config.toml").write_text(f'profile = "{_STUB_MNGR_PROFILE_ID}"\n')
    settings_dir = mngr_host_dir / "profiles" / _STUB_MNGR_PROFILE_ID
    settings_dir.mkdir(parents=True, exist_ok=True)
    return settings_dir / "settings.toml"


def write_imbue_cloud_accounts_index(root_name: str, entries: Sequence[object]) -> Path:
    """Write the imbue_cloud plugin's ``accounts.json`` (its signed-in session index) under the profile
    ``stub_mngr_host_dir`` activated, with ``entries`` verbatim; returns the index path."""
    sessions_dir = (
        mngr_host_dir_for(root_name) / "profiles" / _STUB_MNGR_PROFILE_ID / "providers" / "imbue_cloud" / "sessions"
    )
    sessions_dir.mkdir(parents=True, exist_ok=True)
    accounts_path = sessions_dir / "accounts.json"
    accounts_path.write_text(json.dumps({"entries": list(entries)}))
    return accounts_path


def extract_response(exec_result: subprocess.CompletedProcess[str]) -> str:
    """Extract the model response from mngr exec output.

    Filters out mngr's "Command succeeded/failed" status lines,
    returning only the first line of actual model output.
    """
    response_lines = [
        line for line in exec_result.stdout.strip().splitlines() if line and not line.startswith("Command ")
    ]
    if not response_lines:
        raise AssertionError(f"No response from model: {exec_result.stdout!r}")
    return response_lines[0]


_BACKUP_TEST_GIT_IDENTITY: Final[tuple[str, ...]] = (
    "-c",
    "user.name=test",
    "-c",
    "user.email=test@example.com",
)


def run_git_for_backup_test(repo: Path, *args: str, env_overrides: Mapping[str, str] | None = None) -> str:
    result = subprocess.run(
        ["git", *_BACKUP_TEST_GIT_IDENTITY, *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
        env={**os.environ, **env_overrides} if env_overrides is not None else None,
    )
    return result.stdout


def write_stub_supervisorctl(
    stub_bin: Path,
    *,
    is_restart_ok: bool = True,
    call_log_path: Path | None = None,
    status_lines: Sequence[str] | None = None,
    status_lines_after_restart: Sequence[str] | None = None,
    is_reread_ok: bool = True,
    manual_programs: Sequence[str] = (),
) -> Path:
    """Write a stub ``supervisorctl`` into ``stub_bin`` and return its path.

    ``status`` prints the roster in ``status_lines`` (defaulting to a healthy
    ``host-backup`` + ``system_interface``, with ``host-backup`` STOPPED when
    ``is_restart_ok=False``); ``status <name>`` filters it like the real tool.
    Once a ``restart`` or ``reload`` has been attempted, ``status`` switches to
    ``status_lines_after_restart`` when given -- so tests can model a machine
    whose service states differ before and after the restore's restart.
    ``avail`` lists the programs of the current roster, those named in
    ``manual_programs`` as autostart=false ("manual") and the rest as "auto".

    The ``is_restart_ok=False`` variant additionally fails ``restart`` and
    ``reload``, for exercising the update script's rollback path and the
    restore's resume-exit-code independence. ``is_reread_ok=False`` fails
    ``reread`` the way supervisorctl does on a config it cannot parse.

    ``call_log_path`` appends each invocation's arguments as one line, so tests
    can assert on service-lifecycle ordering (e.g. ``stop all`` before
    ``reload``).
    """
    if status_lines is None:
        status_lines = (
            ("host-backup RUNNING pid 123, uptime 0:00:01" if is_restart_ok else "host-backup STOPPED"),
            "system_interface RUNNING pid 124, uptime 0:00:01",
        )
    if status_lines_after_restart is None:
        status_lines_after_restart = status_lines
    restart_marker = stub_bin / ".supervisorctl-restarted"

    def _printf(lines: Sequence[str]) -> str:
        return "printf '%s\\n' " + " ".join(f"'{line}'" for line in lines)

    stub = stub_bin / "supervisorctl"
    lines = ["#!/bin/bash"]
    if call_log_path is not None:
        lines.append(f'echo "$@" >> "{call_log_path}"')
    lines.append(f'if [ "$1" = "restart" ] || [ "$1" = "reload" ]; then touch "{restart_marker}"; fi')
    if not is_restart_ok:
        lines.append('if [ "$1" = "restart" ] || [ "$1" = "reload" ]; then echo "failed" >&2; exit 1; fi')
    if is_reread_ok:
        lines.append('if [ "$1" = "reread" ]; then echo "No config updates to processes"; exit 0; fi')
    else:
        lines.append(
            'if [ "$1" = "reread" ]; then echo "ERROR: CANT_REREAD: File contains no section headers."; exit 1; fi'
        )
    if manual_programs:
        manual_pattern = "|".join(manual_programs)
        avail_mode = f'case "$name" in {manual_pattern}) mode=manual ;; *) mode=auto ;; esac; '
    else:
        avail_mode = "mode=auto; "
    lines += [
        'if [ "$1" = "avail" ]; then',
        f'    if [ -e "{restart_marker}" ]; then',
        f"        roster=$({_printf(status_lines_after_restart)})",
        "    else",
        f"        roster=$({_printf(status_lines)})",
        "    fi",
        "    printf '%s\\n' \"$roster\" | while read -r name _; do",
        f'        {avail_mode}printf \'%-32s in use    %-9s 999:999\\n\' "$name" "$mode"',
        "    done",
        "    exit 0",
        "fi",
    ]
    lines += [
        'if [ "$1" = "status" ]; then',
        f'    if [ -e "{restart_marker}" ]; then',
        f"        roster=$({_printf(status_lines_after_restart)})",
        "    else",
        f"        roster=$({_printf(status_lines)})",
        "    fi",
        '    if [ -n "$2" ]; then',
        '        printf \'%s\\n\' "$roster" | grep -E "^$2 " || true',
        "    else",
        "        printf '%s\\n' \"$roster\"",
        "    fi",
        "    exit 0",
        "fi",
    ]
    if is_restart_ok:
        lines.append('echo "host-backup RUNNING pid 123, uptime 0:00:01"')
    else:
        lines.append('echo "host-backup STOPPED"')
    lines.append("exit 0")
    stub.write_text("\n".join(lines) + "\n")
    stub.chmod(0o755)
    return stub


def tag_newer_release_content(
    repo: Path, *, removed_file: str | None = None, code_path: str = "libs/host_backup"
) -> None:
    """Commit newer backup code on a side branch and tag it ``minds-v2.0.0``.

    HEAD (main) then reads as *outdated* relative to the tag. ``removed_file``
    additionally deletes that path inside the release commit, for exercising
    convergence onto a tag that removed a file. ``code_path`` is the repo-relative
    backup-service directory (pass ``system/services/host_backup`` for a repo shaped
    like the creation-rename template).
    """
    run_git_for_backup_test(repo, "checkout", "-q", "-b", "release")
    if removed_file is not None:
        run_git_for_backup_test(repo, "rm", "-q", removed_file)
    (repo / code_path / "service.py").write_text("VERSION = 2\n")
    run_git_for_backup_test(repo, "add", "-A")
    run_git_for_backup_test(repo, "commit", "-q", "-m", "release content")
    run_git_for_backup_test(repo, "tag", "minds-v2.0.0")
    run_git_for_backup_test(repo, "checkout", "-q", "main")


def tag_cross_layout_release_content(repo: Path, *, workspace_code_path: str, tag_code_path: str) -> None:
    """Commit newer backup code at the *other* declutter-era path and tag it ``minds-v2.0.0``.

    The release commit moves the backup-service directory from
    ``workspace_code_path`` to ``tag_code_path`` before writing the newer
    content, so the tag's tree carries the code only at ``tag_code_path`` --
    the shape of a pre-declutter tag seen from a decluttered workspace (or
    the reverse). HEAD (main) keeps the workspace layout and reads as
    *outdated* relative to the tag.
    """
    run_git_for_backup_test(repo, "checkout", "-q", "-b", "release")
    (repo / tag_code_path).parent.mkdir(parents=True, exist_ok=True)
    run_git_for_backup_test(repo, "mv", workspace_code_path, tag_code_path)
    (repo / tag_code_path / "service.py").write_text("VERSION = 2\n")
    run_git_for_backup_test(repo, "add", "-A")
    run_git_for_backup_test(repo, "commit", "-q", "-m", "release content")
    run_git_for_backup_test(repo, "tag", "minds-v2.0.0")
    run_git_for_backup_test(repo, "checkout", "-q", "main")


# The sync e2e release tests (apps/minds/test_sync_e2e.py) run in the
# minds-snapshot offload sandbox against a real per-run CI connector env.
# The env's coordinates + admin secrets are forwarded into the sandbox as
# env vars (only on run_minds_release_tests CI runs); these helpers hold the
# contract in one place so the conftest fixture and any future consumer agree.

SYNC_E2E_CONNECTOR_URL_ENV: Final[str] = "MINDS_SYNC_E2E_CONNECTOR_URL"
SYNC_E2E_LITELLM_URL_ENV: Final[str] = "MINDS_SYNC_E2E_LITELLM_URL"
SYNC_E2E_SUPERTOKENS_URI_ENV: Final[str] = "MINDS_SYNC_E2E_SUPERTOKENS_CONNECTION_URI"
SYNC_E2E_SUPERTOKENS_API_KEY_ENV: Final[str] = "MINDS_SYNC_E2E_SUPERTOKENS_API_KEY"


class SyncE2EEnv(FrozenModel):
    """Coordinates + admin secrets of the real connector env the sync e2e tests target."""

    connector_url: str = Field(description="Base URL of the deployed remote_service_connector")
    litellm_proxy_url: str = Field(description="Base URL of the deployed litellm proxy")
    supertokens_connection_uri: SecretStr = Field(description="SuperTokens core URI for admin user provisioning")
    supertokens_api_key: SecretStr = Field(description="SuperTokens core admin api-key")


class SyncE2EAccount(FrozenModel):
    """A per-test, pre-verified, paid account on the sync e2e connector env."""

    email: str = Field(description="Unique per-test address under the env's seeded paid domain")
    password: SecretStr = Field(description="The account's sign-in password (typed into the real UI)")
    user_id: str = Field(description="SuperTokens user id (used for teardown and record assertions)")
    access_token: SecretStr = Field(
        description="A session JWT for the test's own connector calls: its polling, and cleanup of what the account holds"
    )


# The per-cloud release tests (apps/minds/test_*_workspace_release.py) create a
# real VM through a minds-shaped provider block and assert the agent container
# has the shape minds relies on: a gVisor (runsc) sandbox, /run and /tmp on
# tmpfs, and a memory cap derived from the VM's RAM. Each test differs only in
# its provider block and credentials; the mngr driving and the assertions are
# shared here so the per-cloud tests cannot drift.

# Disable every provider a minds profile might otherwise enable, so a release
# test's ``mngr list`` fans out to its one cloud provider only.
_CLOUD_WORKSPACE_RELEASE_TEST_DISABLED_PROVIDERS: Final[str] = (
    "\n[providers.modal]\nis_enabled = false\n"
    "\n[providers.vultr]\nis_enabled = false\n"
    "\n[providers.ovh]\nis_enabled = false\n"
    "\n[providers.imbue_cloud]\nis_enabled = false\n"
    "\n[providers.aws]\nis_enabled = false\n"
    "\n[providers.gcp]\nis_enabled = false\n"
    "\n[providers.azure]\nis_enabled = false\n"
)

# Hard timeout for one mngr command in a cloud release test; a create that
# provisions a VM and builds the container routinely runs several minutes.
_CLOUD_WORKSPACE_MNGR_COMMAND_TIMEOUT_SECONDS: Final[int] = 600


def make_cloud_workspace_release_env(
    tmp_path: Path, provider_block: str, base_env: Mapping[str, str]
) -> dict[str, str]:
    """The subprocess env a cloud workspace release test drives mngr with.

    Writes a self-contained project ``settings.toml`` under ``tmp_path`` holding
    ``provider_block`` (the cloud's ``[providers.<name>]`` block, written exactly
    as minds writes it plus the release-test-only ``auto_shutdown_seconds`` safety
    net the cloud providers require under pytest) with every other provider
    disabled, and points ``MNGR_PROJECT_CONFIG_DIR`` at it. ``MNGR_HOST_DIR`` and
    ``HOME`` are isolated under ``tmp_path`` so no developer mngr profile or config
    is loaded (every loaded config must opt into pytest, and a developer's would
    not); ``base_env`` supplies everything else, such as the cloud credentials.
    """
    settings_dir = tmp_path / "config"
    settings_dir.mkdir()
    (settings_dir / "settings.toml").write_text(
        "is_allowed_in_pytest = true\n" + provider_block + _CLOUD_WORKSPACE_RELEASE_TEST_DISABLED_PROVIDERS
    )
    env = dict(base_env)
    env["MNGR_PROJECT_CONFIG_DIR"] = str(settings_dir)
    env["MNGR_HOST_DIR"] = str(tmp_path / "mngr_home")
    env["HOME"] = str(tmp_path / "home")
    Path(env["HOME"]).mkdir()
    return env


def run_mngr_for_cloud_workspace_release_test(
    env: Mapping[str, str], cwd: Path, *args: str
) -> subprocess.CompletedProcess[str]:
    """Run the monorepo's ``mngr`` (the dev shim on PATH) with the release env in scope.

    Invokes the bare ``mngr`` shim rather than ``uv run mngr``: ``uv run`` in an
    arbitrary cwd would try to build that directory's own venv, whereas the shim
    always routes to this checkout's mngr. Streams stdout+stderr to a file so a
    stuck create is still diagnosable on timeout. The log is written *outside*
    ``cwd`` so it doesn't dirty the source git repo (``mngr create`` enforces a
    clean working tree).
    """
    log_path = cwd.parent / f"mngr-{args[0] if args else 'cmd'}.log"
    with log_path.open("w") as log_file:
        proc = subprocess.Popen(
            ["mngr", *args],
            stdout=log_file,
            stderr=subprocess.STDOUT,
            text=True,
            cwd=str(cwd),
            env=env,
        )
        try:
            returncode = proc.wait(timeout=_CLOUD_WORKSPACE_MNGR_COMMAND_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            returncode = 124
    return subprocess.CompletedProcess(args=list(args), returncode=returncode, stdout=log_path.read_text(), stderr="")


def assert_cloud_workspace_container_shape(
    env: Mapping[str, str], repo: Path, *, agent_address: str, host_name: str, provider_name: str
) -> None:
    """Assert a created cloud workspace has the container shape minds relies on.

    The host lists as running on its provider; the agent runs inside a gVisor
    (runsc) sandbox (gVisor advertises itself in the emulated kernel log and in
    /proc/version, a normal kernel does neither, and either also proves the agent
    is containerized rather than on the bare VM); /run and /tmp are tmpfs (the
    mounts runsc needs for supervisord's control socket), /tmp executable and
    capped at the mngr_vps fraction of the VM's RAM; and the container's memory
    is capped at the VM's RAM minus the reserve mngr_vps keeps back on a cloud VM.
    """
    listing = run_mngr_for_cloud_workspace_release_test(env, repo, "list")
    assert listing.returncode == 0, f"list failed:\n{listing.stdout}"
    assert host_name in listing.stdout
    assert provider_name in listing.stdout

    inner_probe = run_mngr_for_cloud_workspace_release_test(
        env,
        repo,
        "exec",
        agent_address,
        "cat /proc/version; echo '---dmesg---'; dmesg 2>/dev/null | head -5; echo '---mounts---'; mount | grep -E ' /(run|tmp) '",
    )
    assert inner_probe.returncode == 0, f"exec failed:\n{inner_probe.stdout}"
    assert "gvisor" in inner_probe.stdout.lower(), (
        f"expected a gVisor (runsc) signature in /proc/version or dmesg, got:\n{inner_probe.stdout}"
    )
    assert " /run type tmpfs " in inner_probe.stdout, f"expected /run on tmpfs, got:\n{inner_probe.stdout}"
    tmp_mount_lines = [line for line in inner_probe.stdout.splitlines() if " /tmp type tmpfs " in line]
    assert len(tmp_mount_lines) == 1, f"expected /tmp on tmpfs, got:\n{inner_probe.stdout}"
    assert "noexec" not in tmp_mount_lines[0], f"expected an executable /tmp, got:\n{tmp_mount_lines[0]}"

    outer_probe = run_mngr_for_cloud_workspace_release_test(
        env,
        repo,
        "exec",
        "--outer",
        agent_address,
        "awk '/^MemTotal:/{print $2}' /proc/meminfo; "
        f"docker inspect --format '{{{{.HostConfig.Memory}}}}' $(docker ps -q --filter label={LABEL_HOST_ID})",
    )
    assert outer_probe.returncode == 0, f"outer exec failed:\n{outer_probe.stdout}"
    probe_lines = [line.strip() for line in outer_probe.stdout.splitlines() if line.strip().isdigit()]
    assert len(probe_lines) == 2, f"expected MemTotal and the container memory cap, got:\n{outer_probe.stdout}"
    mem_total_kib, container_memory_bytes = (int(line) for line in probe_lines)
    expected_memory_bytes = expected_container_memory_cap_bytes(
        mem_total_kib, SCALED_RESERVE_VM_MEMORY_GUARD.reserve_policy
    )
    assert container_memory_bytes == expected_memory_bytes, (
        f"container memory cap {container_memory_bytes} does not match the VM's RAM ({mem_total_kib} KiB)"
    )
    expected_tmp_size_option = f"size={container_tmp_tmpfs_size_mib(mem_total_kib) * 1024}k"
    assert expected_tmp_size_option in tmp_mount_lines[0], (
        f"expected /tmp capped at {expected_tmp_size_option} for a VM with {mem_total_kib} KiB, got:\n{tmp_mount_lines[0]}"
    )


MINDS_APP_DIR: Final[Path] = Path(__file__).resolve().parents[2]
_REPO_ROOT: Final[Path] = MINDS_APP_DIR.parents[1]


class MindsInstall(FrozenModel):
    """One way of installing minds, named by the pyproject whose dependencies decide what it carries."""

    test_id: str = Field(description="The pytest id for tests parametrized over installs")
    description: str = Field(description="How the install is named in failure messages")
    pyproject_path: Path = Field(description="The pyproject whose [project.dependencies] the install carries")
    fix_instructions: str = Field(description="How to add a missing package to this install")


MINDS_INSTALLS: Final[tuple[MindsInstall, ...]] = (
    MindsInstall(
        test_id="packaged_app",
        description="the packaged desktop app",
        pyproject_path=MINDS_APP_DIR / "electron" / "pyproject" / "pyproject.toml",
        fix_instructions=(
            "add it to ALL FOUR mirrored workspace-package lists: "
            "apps/minds/scripts/build.js (WORKSPACE_PACKAGES), apps/minds/electron/env-setup.js "
            "(WORKSPACE_PACKAGES), apps/minds/electron/pyproject/pyproject.toml "
            "([project.dependencies] AND [tool.uv.sources], then run `uv lock` in that directory), "
            "and apps/minds/scripts/build_test.py (WORKSPACE_PACKAGES)."
        ),
    ),
    MindsInstall(
        test_id="source_install",
        description="minds run from source",
        pyproject_path=MINDS_APP_DIR / "pyproject.toml",
        fix_instructions=(
            "add it to apps/minds/pyproject.toml ([project.dependencies] AND [tool.uv.sources]), "
            "then run `uv lock` at the repo root and in apps/minds/electron/pyproject"
            "."
        ),
    ),
)


def read_pyproject_dependency_names(pyproject_path: Path) -> frozenset[str]:
    """The lowercased distribution names in a pyproject's ``[project.dependencies]``."""
    dependencies = tomllib.loads(pyproject_path.read_text())["project"]["dependencies"]
    return frozenset(
        re.split(r"[><=!~\[; ]", dependency, maxsplit=1)[0].strip().lower() for dependency in dependencies
    )


def get_mngr_plugin_package_names() -> dict[str, str]:
    """Map each installed mngr plugin's entry-point name to its distribution, e.g. ``pi_coding`` -> ``imbue-mngr-pi-coding``."""
    return {
        entry_point.name: entry_point.dist.metadata["Name"]
        for entry_point in importlib_metadata.entry_points(group="mngr")
        if entry_point.dist is not None
    }


# The docker provider keeps a singleton ``*docker-state*`` sidecar container per
# workspace; the workspace agent container is the one that is NOT the
# docker-state sidecar.
_DOCKER_STATE_CONTAINER_MARKER: Final[str] = "docker-state"
# Where the workspace's repo checkout lives inside its container, and where
# every in-workspace command the app runs starts.
WORKSPACE_CONTAINER_ROOT: Final[str] = "/home/user/workspace"
# system_interface's in-container port. It is a core bootstrap-managed
# app with a fixed port (registered in the data/.state app registry);
# kept as a constant so a drift shows up as a clear assertion failure.
SYSTEM_INTERFACE_PORT: Final[int] = 8000
MNGR_START_TIMEOUT_SECONDS: Final[int] = 300
_SYSTEM_INTERFACE_READY_TIMEOUT_SECONDS: Final[int] = 120


class RunningWorkspaceContainer(FrozenModel):
    """A running workspace container built from the default workspace template, and its system-services agent."""

    container_name: str = Field(description="The workspace's Docker container (not its docker-state sidecar)")
    services_agent_id: str = Field(description="The id of the primary system-services agent")


def snapshot_workspace_container_prefix() -> str:
    """The container-name prefix of the minds env under test.

    mngr names docker hosts ``{mngr_prefix}-{host_name}`` and the sandbox's
    conftest pins ``MINDS_ROOT_NAME`` to the snapshot's root, so in CI this is
    the ``minds-ci-snapshot-`` prefix every baked container carries. Scoping by
    the env (rather than a bare ``minds-``) is what makes these tests runnable
    on a dev machine, where containers from many envs coexist: only the named
    env's containers are started or selected, never a colleague env's.
    """
    return f"{os.environ.get('MINDS_ROOT_NAME', CI_SNAPSHOT_MINDS_ROOT_NAME)}-"


def format_container_states(states: Mapping[str, DockerContainerState]) -> str:
    """Render container states for an assertion message, sorted so the text is stable."""
    return ", ".join(f"{name}={state.value}" for name, state in sorted(states.items()))


def _recorded_env_container_names(snapshot_container_states: Mapping[str, DockerContainerState]) -> list[str]:
    """The containers under the env's prefix that the snapshot was resumed with."""
    prefix = snapshot_workspace_container_prefix()
    return sorted(name for name in snapshot_container_states if name.startswith(prefix))


def snapshot_workspace_container_name(snapshot_container_states: Mapping[str, DockerContainerState]) -> str:
    """The workspace container (not the docker-state sidecar) the snapshot was resumed with.

    Read from the snapshot's recording rather than from the daemon: offload reuses a sandbox
    across batches, so workspaces other tests created can be running beside it under the same prefix.
    """
    workspace_names = [
        name
        for name in _recorded_env_container_names(snapshot_container_states)
        if _DOCKER_STATE_CONTAINER_MARKER not in name
    ]
    assert len(workspace_names) == 1, (
        f"Expected exactly one {snapshot_workspace_container_prefix()}* workspace container among those the "
        f"snapshot was resumed with: {format_container_states(snapshot_container_states)}"
    )
    return workspace_names[0]


def running_workspace_container_names(container_name_prefix: str) -> list[str]:
    """The running workspace containers named with ``container_name_prefix``, their docker-state sidecars left out."""
    listed = subprocess.run(
        ["docker", "ps", "--filter", f"name={container_name_prefix}", "--format", "{{.Names}}"],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return sorted(
        name
        for name in listed.stdout.splitlines()
        if name.startswith(container_name_prefix) and _DOCKER_STATE_CONTAINER_MARKER not in name
    )


def start_snapshot_containers(snapshot_container_states: Mapping[str, DockerContainerState]) -> None:
    """Start the snapshot's workspace and docker-state containers; already-running ones are left as they are."""
    subprocess.run(
        ["docker", "start", *_recorded_env_container_names(snapshot_container_states)],
        check=True,
        capture_output=True,
        text=True,
        timeout=120,
    )


def exec_in_workspace_container(
    container_name: str, command: str, *, timeout: int
) -> subprocess.CompletedProcess[str]:
    """Run a shell command inside ``container_name`` via ``docker exec``."""
    return subprocess.run(
        ["docker", "exec", container_name, "bash", "-lc", command],
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def list_agents_in_workspace_container(container_name: str) -> list[dict[str, Any]]:
    """Return the agents mngr sees from inside the workspace container.

    Run from inside the host (the container), where mngr uses the local
    provider and the baked-in ``MNGR_HOST_DIR=/home/user/.mngr`` -- no desktop-side
    provider fan-out, so an unrelated (uncredentialed) provider can't blank
    the listing. ``--on-error continue`` keeps any single provider failure
    from aborting the list.
    """
    result = exec_in_workspace_container(
        container_name,
        f"cd {WORKSPACE_CONTAINER_ROOT} && mngr list --format json --on-error continue",
        timeout=60,
    )
    assert result.returncode == 0, f"`mngr list` failed inside {container_name}: {result.stderr}"
    return json.loads(result.stdout)["agents"]


def system_services_agent_id(container_name: str) -> str:
    """Return the id of the primary system-services agent (runs the bootstrap)."""
    agents = list_agents_in_workspace_container(container_name)
    for agent in agents:
        if agent.get("labels", {}).get("is_primary") == "true" or agent.get("name") == "system-services":
            return agent["id"]
    raise AssertionError(f"No primary system-services agent among {[a.get('name') for a in agents]!r}")


def wait_for_system_interface_up(container_name: str) -> bool:
    """Poll system_interface from inside the container until it answers, or time out.

    The poll loop (and its sleeps) run in shell inside ``docker exec`` rather
    than Python so the test never calls ``time.sleep``. Any 2xx/3xx/401 means
    the interface is serving (it may redirect to auth); a connection refused
    surfaces as ``000``.
    """
    poll = (
        "for i in $(seq 1 40); do "
        f"code=$(curl -s -o /dev/null -w '%{{http_code}}' http://localhost:{SYSTEM_INTERFACE_PORT}/ 2>/dev/null); "
        'case "$code" in 200|301|302|307|401) exit 0;; esac; '
        "sleep 3; done; exit 1"
    )
    return (
        exec_in_workspace_container(
            container_name, poll, timeout=_SYSTEM_INTERFACE_READY_TIMEOUT_SECONDS + 30
        ).returncode
        == 0
    )


def resume_snapshot_workspace(
    snapshot_container_states: Mapping[str, DockerContainerState],
) -> RunningWorkspaceContainer:
    """Resume the minds snapshot's workspace container and return it once system_interface serves.

    The captured container is stopped, so a sandbox booted from the snapshot
    must (1) ``docker start`` it and (2) restart the system-services agent so
    the bootstrap respawns system_interface. This is the mngr-level building
    block behind minds' own recovery flow.
    """
    container_name = snapshot_workspace_container_name(snapshot_container_states)
    start_snapshot_containers(snapshot_container_states)
    services_agent_id = system_services_agent_id(container_name)
    start_result = exec_in_workspace_container(
        container_name,
        f"cd {WORKSPACE_CONTAINER_ROOT} && mngr start {services_agent_id} --quiet",
        timeout=MNGR_START_TIMEOUT_SECONDS,
    )
    assert start_result.returncode == 0, f"`mngr start` failed for system-services: {start_result.stderr}"
    assert wait_for_system_interface_up(container_name), (
        "system_interface never answered after resuming the system-services agent."
    )
    return RunningWorkspaceContainer(container_name=container_name, services_agent_id=services_agent_id)


def run_workspace_program_in_container(
    workspace: RunningWorkspaceContainer, program: ModuleType, args: Sequence[str], *, timeout: int
) -> subprocess.CompletedProcess[str]:
    """Run a workspace program at the workspace root, through the same command the app ships it with."""
    command = build_workspace_program_command(program, args)
    return exec_in_workspace_container(
        workspace.container_name, f"cd {WORKSPACE_CONTAINER_ROOT} && {command}", timeout=timeout
    )


# The hosted web client (``<connector>/web``) is the same front end as the desktop app's, so the create form and a
# workspace's first run are driven with the selectors ``desktop_client/e2e_workspace_runner.py`` drives them
# with. What differs is how a browser gets in (a session cookie from the hosted sign-in, where the app has its
# own backend), how a workspace is reached (its share's origin, where the app frames ``agent-<id>.localhost``),
# and that a create is one request to the connector, which leases a slice of the env's own pool.

# Set on a release run alone, for the release tests of the snapshot stage that need nothing else of the run.
RELEASE_E2E_ENV: Final[str] = "MINDS_RELEASE_E2E"
RELEASE_E2E_POOL_REPO_URL_ENV: Final[str] = "MINDS_RELEASE_E2E_POOL_REPO_URL"
RELEASE_E2E_POOL_REF_ENV: Final[str] = "MINDS_RELEASE_E2E_POOL_REF"
RELEASE_E2E_POOL_REGION_ENV: Final[str] = "MINDS_RELEASE_E2E_POOL_REGION"

_PAGE_TIMEOUT_MS: Final[float] = 60_000.0
_POLL_INTERVAL_MS: Final[float] = 1_000.0
# A create is timed to its first page, so the wait for its workspace looks twice a second: the time it
# reports is then late by half a second at most.
_WEB_CREATE_POLL_INTERVAL_MS: Final[float] = 500.0
# Where a create leaves how long it took, unless the environment names another place. The default is the
# checkout's ``.test_output``, which offload downloads from every sandbox; a test's own working directory is
# elsewhere. A release run's job names a directory for the create its runner makes itself, which no download
# would bring to the others.
WEB_CREATE_TIMINGS_DIRECTORY_ENV: Final[str] = "MINDS_WEB_CREATE_TIMINGS_DIRECTORY"
_DEFAULT_WEB_CREATE_TIMINGS_DIRECTORY: Final[Path] = _REPO_ROOT / ".test_output"
# A claim leases a slice, adopts it, starts its services and brings its share up before it answers.
_WEB_CREATE_TIMEOUT_SECONDS: Final[float] = 600.0
# The client keeps its cover over a web create's workspace until the create has ended. It gives a create three
# minutes from its claim's answer (``READY_LIMIT_MS`` in its ``lifecycle/context.ts``), and the request the
# create is on when they are up its own time on top.
_WEB_CREATE_COVER_DOWN_TIMEOUT_SECONDS: Final[float] = 360.0
_WEB_DESTROY_TIMEOUT_SECONDS: Final[float] = 300.0

_LANDING_CREATE_SELECTOR: Final[str] = "#landing-create"
_CREATE_FORM_SELECTOR: Final[str] = "#create-form"
_ADVANCED_TOGGLE_SELECTOR: Final[str] = "#toggle-advanced"
_HOST_NAME_SELECTOR: Final[str] = "#host_name"
_REGION_SELECTOR: Final[str] = "#region"
_CREATE_SUBMIT_SELECTOR: Final[str] = "#create-submit"
_FAILURE_VIEW_SELECTOR: Final[str] = "#failure-view"
_DESTROY_BUTTON_SELECTOR: Final[str] = "#destroy-btn"
_DESTROY_CONFIRM_SELECTOR: Final[str] = "#destroy-confirm-btn"

_WORKSPACE_ROUTE_MARKER: Final[str] = "/workspace/"
_GENERAL_SETTINGS_PATH_TEMPLATE: Final[str] = "/settings?workspace={agent_id}&tab=workspace&group=general"
# The label a workspace's shell is shared under, which starts the host name of its share's origin.
_SHELL_SERVICE_LABEL: Final[str] = "system-interface"
# What the web client loads, on that origin, in a frame nobody sees, to sign the browser in to a workspace
# (``HANDOFF_FRAME_PATH`` in its ``reach.ts``). A create has that frame open beside the workspace's own for a moment.
WEB_SIGN_IN_FRAME_PATH: Final[str] = "/api/health"


class WebClientError(MindError):
    """The hosted web client did not do what a release test drove it to do."""


class ReleaseE2EPool(FrozenModel):
    """What a release run's pool bake stamped on its slices, as a test names it to a client."""

    repo_url: NonEmptyStr = Field(description="The repo identity stamped on every slice of the run")
    ref: NonEmptyStr = Field(description="The template commit stamped on every slice of the run")
    region: NonEmptyStr = Field(description="The lease region of the run's slices, as a create form names it")


class WebSession(FrozenModel):
    """A browser context signed in to the hosted web client as one account."""

    model_config = {"arbitrary_types_allowed": True}

    context: BrowserContext = Field(description="The signed-in browser context")
    connector_url: NonEmptyStr = Field(description="The env's connector, with no trailing slash")
    web_url: NonEmptyStr = Field(description="The web client's base address, ``<connector>/web``")


class WebWorkspace(FrozenModel):
    """A workspace created from the web client, on the page that is showing it."""

    model_config = {"arbitrary_types_allowed": True}

    session: WebSession = Field(description="The session the workspace was created in")
    page: Page = Field(description="The web client's page, routed onto the workspace")
    agent_id: NonEmptyStr = Field(description="The workspace's agent id")


def sign_in_web_context(context: BrowserContext, connector_url: str, email: str, password: str) -> None:
    """Give ``context`` the session cookies of ``email``, through the hosted sign-in's own request."""
    response = context.request.post(
        f"{connector_url}/accounts/api/signin",
        data={"email": email, "password": password, "turnstile_token": ""},
    )
    if not response.ok or response.json().get("status") != "OK":
        raise WebClientError(f"The hosted sign-in refused {email}: HTTP {response.status} {response.text()[:300]}")


@contextmanager
def signed_in_web_session(
    browser_type: BrowserType, connector_url: str, account: SyncE2EAccount
) -> Generator[WebSession, None, None]:
    """A browser signed in to the hosted web client of the env at ``connector_url`` as ``account``.

    ``browser_type`` is one of a Playwright that is already running. The sync API allows one driver per
    thread, so a test that also drives the desktop app passes its session's (``Browser.browser_type``).
    """
    base_url = connector_url.rstrip("/")
    browser = browser_type.launch()
    try:
        context = browser.new_context()
        sign_in_web_context(context, base_url, account.email, account.password.get_secret_value())
        yield WebSession(context=context, connector_url=NonEmptyStr(base_url), web_url=NonEmptyStr(f"{base_url}/web"))
    finally:
        browser.close()


@pure
def is_web_workspace_page_address(url: str) -> bool:
    """Whether ``url`` is a page of a workspace's shared shell, and not what the client's sign-in frame loads there."""
    address = urlsplit(url)
    return address.netloc.startswith(_SHELL_SERVICE_LABEL) and address.path != WEB_SIGN_IN_FRAME_PATH


def find_web_workspace_frame(page: Page) -> Frame | None:
    """The frame of ``page`` on a workspace's shared shell, or None while the page frames none."""
    for frame in page.frames:
        if is_web_workspace_page_address(frame.url):
            return frame
    return None


def _agent_id_of_workspace_route(url: str) -> str | None:
    _, marker, rest = url.partition(_WORKSPACE_ROUTE_MARKER)
    agent_id = rest.partition("?")[0].partition("/")[0]
    return agent_id if marker and agent_id else None


def submit_web_create_form(session: WebSession, name: str, region: str) -> Page:
    """Open the web client's create form, fill it in and submit it; the page is left on the creating page."""
    page = session.context.new_page()
    page.goto(str(session.web_url), wait_until="domcontentloaded")
    page.wait_for_selector(_LANDING_CREATE_SELECTOR, timeout=_PAGE_TIMEOUT_MS)
    page.click(_LANDING_CREATE_SELECTOR)
    page.wait_for_selector(_CREATE_FORM_SELECTOR, state="attached", timeout=_PAGE_TIMEOUT_MS)
    if not page.is_visible(_HOST_NAME_SELECTOR):
        page.click(_ADVANCED_TOGGLE_SELECTOR)
    page.wait_for_selector(_HOST_NAME_SELECTOR, state="visible", timeout=_PAGE_TIMEOUT_MS)
    page.fill(_HOST_NAME_SELECTOR, name)
    page.wait_for_selector(_REGION_SELECTOR, state="visible", timeout=_PAGE_TIMEOUT_MS)
    page.select_option(_REGION_SELECTOR, region)
    logger.info("Submitting the web create form for {} in {}", name, region)
    page.click(_CREATE_SUBMIT_SELECTOR)
    return page


def wait_for_web_create(page: Page, name: str) -> tuple[Frame, NonEmptyStr]:
    """Wait for the create ``page`` submitted to open its workspace; return the workspace's frame and agent id.

    The client opens the workspace under its cover while the last of the create still runs, so the create may
    not have ended by then: ``wait_for_web_create_to_end`` waits for that too. A create the client reports as
    failed raises with the sentence the client showed.
    """
    deadline = time.monotonic() + _WEB_CREATE_TIMEOUT_SECONDS
    workspace_frame: Frame | None = None
    while time.monotonic() < deadline:
        workspace_frame = find_web_workspace_frame(page)
        if workspace_frame is not None and _agent_id_of_workspace_route(page.url) is not None:
            break
        try:
            is_failure_shown = page.is_visible(_FAILURE_VIEW_SELECTOR)
        except PlaywrightError:
            # The page routes onto the workspace as the create ends, which can end the check's own document.
            is_failure_shown = False
        if is_failure_shown:
            raise WorkspaceCreateAttemptFailedError(
                f"The web create of {name} failed: {page.inner_text(_FAILURE_VIEW_SELECTOR)[:1000]}"
            )
        page.wait_for_timeout(_WEB_CREATE_POLL_INTERVAL_MS)
    agent_id = _agent_id_of_workspace_route(page.url)
    if workspace_frame is None or agent_id is None:
        raise WebClientError(
            f"The web create of {name} neither opened a workspace nor reported a failure within "
            f"{_WEB_CREATE_TIMEOUT_SECONDS:.0f}s (the page is at {page.url!r})"
        )
    logger.info("The web create of {} opened workspace {}", name, agent_id)
    return workspace_frame, NonEmptyStr(agent_id)


def wait_for_web_create_to_end(page: Page, name: str) -> tuple[Frame, NonEmptyStr]:
    """Wait for the create ``page`` submitted to end; return its workspace's frame and agent id.

    The create has ended once the client's cover over the workspace has lowered. A create the client reports as
    failed raises with the sentence the client showed, whether it failed before or after its workspace opened.
    """
    opened = wait_for_web_create(page, name)
    wait_out_first_run_cover(page, _WEB_CREATE_COVER_DOWN_TIMEOUT_SECONDS)
    if _agent_id_of_workspace_route(page.url) is None:
        # The create failed under the cover: the client took the cover down and went back to the creating page,
        # which says how the create ended. The wait raises with that sentence.
        opened = wait_for_web_create(page, name)
        wait_out_first_run_cover(page, _WEB_CREATE_COVER_DOWN_TIMEOUT_SECONDS)
    return opened


def create_workspace_from_web(
    session: WebSession,
    name: str,
    region: str,
    provider_choice: FirstRunProviderChoice,
    # The test the create is made for, which its timing is recorded under.
    test_id: str,
) -> WebWorkspace:
    """Create a workspace from the web client's create form and go through its first run.

    Returns once the workspace's desktop has rendered, on the page that is showing it. A create the client
    reports as failed raises with the sentence the client showed.

    The create is timed from the click on Create to its first page: the provider page drawn, with the client's
    cover gone. A create that gets there leaves that time in ``.test_output`` (or the directory the environment
    names), for the check a release run makes of all its web creates once its tests have ended
    (``utils/web_create_timings_testing.py``). A create that fails before then leaves none.
    """
    page = submit_web_create_form(session, name, region)
    submitted_at = datetime.now(timezone.utc)
    submitted_at_monotonic = time.monotonic()
    workspace_frame, agent_id = wait_for_web_create_to_end(page, name)
    first_run_providers_frame(workspace_frame, FIRST_RUN_PROVIDERS_TIMEOUT_SECONDS)
    seconds_to_first_page = time.monotonic() - submitted_at_monotonic
    logger.info(
        "The web create of {} reached its first page {:.1f}s after its form was submitted", name, seconds_to_first_page
    )
    write_web_create_timing(
        Path(os.environ.get(WEB_CREATE_TIMINGS_DIRECTORY_ENV) or _DEFAULT_WEB_CREATE_TIMINGS_DIRECTORY),
        WebCreateTiming(
            test_id=NonEmptyStr(test_id),
            workspace_name=NonEmptyStr(name),
            agent_id=agent_id,
            submitted_at=submitted_at,
            seconds_to_first_page=PositiveFloat(seconds_to_first_page),
        ),
    )
    complete_first_run(page, workspace_frame, provider_choice, label="web")
    return WebWorkspace(session=session, page=page, agent_id=agent_id)


def list_web_workspace_ids(session: WebSession) -> list[str]:
    """The ids of the pool hosts the session's account holds, as the connector lists them."""
    response = session.context.request.get(f"{session.connector_url}/workspaces")
    if not response.ok:
        raise WebClientError(f"The connector's workspace listing answered HTTP {response.status}")
    return [str(row.get("id")) for row in response.json()]


def destroy_workspace_from_web(workspace: WebWorkspace) -> None:
    """Destroy ``workspace`` from its settings, and wait until its account holds no pool host."""
    page = workspace.page
    session = workspace.session
    page.goto(
        f"{session.web_url}{_GENERAL_SETTINGS_PATH_TEMPLATE.format(agent_id=workspace.agent_id)}",
        wait_until="domcontentloaded",
    )
    page.wait_for_selector(_DESTROY_BUTTON_SELECTOR, state="visible", timeout=_PAGE_TIMEOUT_MS)
    page.click(_DESTROY_BUTTON_SELECTOR)
    page.wait_for_selector(_DESTROY_CONFIRM_SELECTOR, state="visible", timeout=_PAGE_TIMEOUT_MS)
    page.click(_DESTROY_CONFIRM_SELECTOR)
    logger.info("Confirmed the destroy of web workspace {}", workspace.agent_id)
    deadline = time.monotonic() + _WEB_DESTROY_TIMEOUT_SECONDS
    remaining: list[str] = []
    while time.monotonic() < deadline:
        remaining = list_web_workspace_ids(session)
        if not remaining:
            return
        page.wait_for_timeout(_POLL_INTERVAL_MS)
    raise WebClientError(
        f"The account still held pool hosts {remaining} {_WEB_DESTROY_TIMEOUT_SECONDS:.0f}s after the destroy of "
        f"{workspace.agent_id} was confirmed"
    )


def destroy_web_workspace_best_effort(workspace: WebWorkspace) -> None:
    """Teardown: destroy ``workspace`` from its settings, unless its account already holds no pool host.

    A destroy that fails is logged and not raised, since teardown must not mask the test's result: the slice
    is then left to the CI slice sweep.
    """
    try:
        if list_web_workspace_ids(workspace.session):
            destroy_workspace_from_web(workspace)
    except (WebClientError, PlaywrightError) as e:
        logger.warning("Could not destroy web workspace {}: {}", workspace.agent_id, e)


# A workspace's Updates tab is one component for both clients (``frontend/src/views/pages/workspace/UpdatesGroup.ts``),
# so its element ids are the same in the desktop app and in the hosted web client, and only the address of the
# settings page differs. What an update comes to is the workspace's own to say: its ``GET /api/workspace/update``
# names the run's verdict and the version the workspace is on.

# What an update release test updates to. A workspace of a release run's pool holds the tag from its bake
# (``apps/minds_admin/scripts/test_deployments.py``); a test of a local workspace makes it itself.
UPDATE_TARGET_TAG: Final[str] = "ci-update-target"
UPDATE_TARGET_MARKER_PATH: Final[str] = "ci-update-target-marker.txt"
UPDATE_TARGET_MARKER_TEXT: Final[str] = "The release tests' update target landed here.\n"

UPDATED_VERDICT: Final[str] = "UPDATED"

_UPDATES_TAB_PATH_TEMPLATE: Final[str] = "/settings?workspace={agent_id}&tab=workspace&group=updates"
_WORKSPACE_UPDATE_PATH: Final[str] = "/api/workspace/update"
_PASSTHROUGH_UPDATE_PATH_TEMPLATE: Final[str] = (
    "/ui/api/passthrough/workspace/{agent_id}/system_interface" + _WORKSPACE_UPDATE_PATH
)

_TAB_SELECTOR: Final[str] = "#ws-updates-group"
_STATUS_SELECTOR: Final[str] = "#update-status"
# The collapsible's own button, whose id the front end builds from the box's (``triggerIdFor``).
_SPECIFIC_VERSION_TOGGLE: Final[str] = "#update-override-trigger"
_SPECIFIC_VERSION_INPUT: Final[str] = "#update-override-input"
_SPECIFIC_VERSION_UPDATE_BUTTON: Final[str] = "#update-override-btn"
_SPECIFIC_VERSION_SCHEDULE_BUTTON: Final[str] = "#update-override-schedule-btn"
_NO_BACKUPS_PROMPT: Final[str] = "#ws-update-no-backups"
SIGN_IN_BUTTON_SELECTOR: Final[str] = "#ws-update-sign-in"

_TAB_TIMEOUT_MS: Final[float] = 60_000.0
_CONTROL_TIMEOUT_MS: Final[float] = 15_000.0
_NO_BACKUPS_PROMPT_WAIT_MS: Final[float] = 3_000.0
_TAB_POLL_INTERVAL_MS: Final[float] = 1_000.0
_TAB_REOPEN_SECONDS: Final[float] = 20.0
_OUTCOME_POLL_INTERVAL_SECONDS: Final[float] = 10.0

# The activities in which a run that has a verdict is over.
_SETTLED_ACTIVITIES: Final[frozenset[str]] = frozenset({"IDLE", "STALLED"})

_READ_TAB_SCRIPT: Final[str] = """
() => {
  const one = (selector) => document.querySelector(selector);
  const textOf = (selector) => {
    const element = one(selector);
    return element === null ? null : element.textContent.trim();
  };
  const status = one('#update-status');
  const versions = one('#ws-update-versions');
  return {
    situation: status === null ? null : status.dataset.situation ?? null,
    title: textOf('#update-status-title'),
    versions: versions === null ? null : versions.textContent.trim(),
    machine_version_line: textOf('#ws-machine-version'),
    action_labels: Array.from(document.querySelectorAll('#update-status [id^="ws-update-"]'))
      .filter((element) => element.tagName === 'BUTTON')
      .map((button) => button.textContent.trim()),
  };
}
"""

_FETCH_UPDATE_STATE_SCRIPT: Final[str] = (
    "(path) => fetch(path, {credentials: 'include'}).then((answer) => (answer.status === 200 ? answer.json() : null))"
)

UpdateStateReader = Callable[[], Mapping[str, Any] | None]


class UpdateDidNotFinishError(MindError):
    """A workspace's update named no verdict within the time a test gave it."""


class UpdatesTabReading(FrozenModel):
    """What a workspace's Updates tab shows at one moment."""

    situation: str | None = Field(description="The situation the status block was drawn from; None before it is")
    title: str | None = Field(description="The status block's title")
    versions: str | None = Field(description="The version text beside the title; None when the block draws none")
    machine_version_line: str | None = Field(description="The line that names the machine's software version")
    action_labels: tuple[str, ...] = Field(description="What the status block's buttons read")


class UpdateOutcome(FrozenModel):
    """What a workspace says its update came to."""

    verdict: str = Field(description="The run's verdict")
    detail: str = Field(description="What the run's agent said of it; '' when it said nothing")
    installed_version: str = Field(description="The version the workspace reports itself on after the run")


def read_updates_tab(page: Page) -> UpdatesTabReading:
    """What the Updates tab on ``page`` shows now."""
    return UpdatesTabReading.model_validate(page.evaluate(_READ_TAB_SCRIPT))


def open_updates_tab(page: Page, client_base_url: str, agent_id: str) -> None:
    """Open the workspace's Updates tab on ``page``, and return once its status block is drawn.

    ``client_base_url`` is the app's backend origin on the desktop, and the connector's ``/web`` on the web.
    """
    page.goto(
        f"{client_base_url.rstrip('/')}{_UPDATES_TAB_PATH_TEMPLATE.format(agent_id=agent_id)}",
        wait_until="domcontentloaded",
    )
    page.wait_for_selector(_TAB_SELECTOR, state="visible", timeout=_TAB_TIMEOUT_MS)
    page.wait_for_selector(_STATUS_SELECTOR, state="visible", timeout=_TAB_TIMEOUT_MS)


def wait_for_updates_tab(
    page: Page, description: str, timeout_seconds: float, is_reached: Callable[[UpdatesTabReading], bool]
) -> UpdatesTabReading:
    """Read the tab until ``is_reached`` holds of a reading, and return that reading."""
    deadline = time.monotonic() + timeout_seconds
    reading = read_updates_tab(page)
    while not is_reached(reading):
        if time.monotonic() >= deadline:
            raise AssertionError(f"The Updates tab did not come to {description} in {timeout_seconds:.0f}s: {reading}")
        page.wait_for_timeout(_TAB_POLL_INTERVAL_MS)
        reading = read_updates_tab(page)
    return reading


def open_updates_tab_until(
    page: Page,
    client_base_url: str,
    agent_id: str,
    description: str,
    timeout_seconds: float,
    is_reached: Callable[[UpdatesTabReading], bool],
) -> UpdatesTabReading:
    """Open the workspace's Updates tab, again every so often, until ``is_reached`` holds of a reading.

    An open tab asks a workspace about itself again only every few minutes. What its first read of a new
    workspace came back without, such as the machine's software line, shows on a tab opened later.
    """
    deadline = time.monotonic() + timeout_seconds
    open_updates_tab(page, client_base_url, agent_id)
    reading = read_updates_tab(page)
    opened_at = time.monotonic()
    while not is_reached(reading):
        if time.monotonic() >= deadline:
            raise AssertionError(f"The Updates tab did not come to {description} in {timeout_seconds:.0f}s: {reading}")
        if time.monotonic() - opened_at >= _TAB_REOPEN_SECONDS:
            open_updates_tab(page, client_base_url, agent_id)
            opened_at = time.monotonic()
        else:
            page.wait_for_timeout(_TAB_POLL_INTERVAL_MS)
        reading = read_updates_tab(page)
    return reading


def _name_specific_version(page: Page, target_ref: str) -> None:
    if not page.is_visible(_SPECIFIC_VERSION_INPUT):
        page.click(_SPECIFIC_VERSION_TOGGLE, timeout=_CONTROL_TIMEOUT_MS)
    page.wait_for_selector(_SPECIFIC_VERSION_INPUT, state="visible", timeout=_CONTROL_TIMEOUT_MS)
    page.fill(_SPECIFIC_VERSION_INPUT, target_ref)


def _go_ahead_without_backups_when_asked(page: Page) -> None:
    """A workspace with no backups is asked once before an update starts or is scheduled."""
    try:
        page.wait_for_selector(_NO_BACKUPS_PROMPT, state="visible", timeout=_NO_BACKUPS_PROMPT_WAIT_MS)
    except PlaywrightTimeoutError:
        logger.debug("The tab asked nothing about backups after the press")
        return
    page.locator(f"{_NO_BACKUPS_PROMPT} button").first.click(timeout=_CONTROL_TIMEOUT_MS)


def press_update_to_specific_version(page: Page, target_ref: str) -> None:
    """Name ``target_ref`` under "Update to a specific version" and press "Update to this version"."""
    _name_specific_version(page, target_ref)
    page.click(_SPECIFIC_VERSION_UPDATE_BUTTON, timeout=_CONTROL_TIMEOUT_MS)
    _go_ahead_without_backups_when_asked(page)
    logger.info("Pressed 'Update to this version' for {}", target_ref)


def press_schedule_specific_version(page: Page, target_ref: str) -> None:
    """Name ``target_ref`` under "Update to a specific version" and press "Schedule"."""
    _name_specific_version(page, target_ref)
    page.click(_SPECIFIC_VERSION_SCHEDULE_BUTTON, timeout=_CONTROL_TIMEOUT_MS)
    _go_ahead_without_backups_when_asked(page)
    logger.info("Pressed 'Schedule' for {}", target_ref)


def read_update_state_through_app(page: Page, backend_origin: str, agent_id: str) -> Mapping[str, Any] | None:
    """The workspace's own account of its update, asked for through the desktop app; None when it gave none."""
    answer = fetch_from_page(
        page,
        backend_origin,
        HTTPMethod.GET,
        _PASSTHROUGH_UPDATE_PATH_TEMPLATE.format(agent_id=agent_id),
        None,
        {PASSTHROUGH_REQUEST_HEADER: "1"},
    )
    return answer.json_body() if answer.status == 200 else None


def read_update_state_through_frame(workspace_frame: Frame) -> Mapping[str, Any] | None:
    """The workspace's own account of its update, asked for from the workspace's own page; None when it gave none."""
    return workspace_frame.evaluate(_FETCH_UPDATE_STATE_SCRIPT, _WORKSPACE_UPDATE_PATH)


def update_outcome_or_none(state: Mapping[str, Any] | None) -> UpdateOutcome | None:
    """The outcome ``state`` names, or None while the workspace's update has not ended."""
    if state is None:
        return None
    run = state.get("run") or {}
    verdict = run.get("verdict")
    if not verdict or state.get("activity") not in _SETTLED_ACTIVITIES:
        return None
    return UpdateOutcome(
        verdict=str(verdict),
        detail=str(run.get("verdict_detail") or ""),
        installed_version=str(state.get("installed_version") or ""),
    )


def wait_for_update_outcome(read_state: UpdateStateReader, timeout_seconds: float) -> UpdateOutcome:
    """Ask the workspace how its update stands until the run has a verdict, and return what it came to.

    A read that gets no answer is asked again: an update takes the workspace's services down while it applies,
    and the page the read is made from can be navigating.
    """
    deadline = time.monotonic() + timeout_seconds
    last_state: Mapping[str, Any] | None = None
    while time.monotonic() < deadline:
        try:
            state = read_state()
        except PlaywrightError as e:
            logger.debug("The workspace's update state could not be read this time: {}", e)
            state = None
        if state is not None:
            last_state = state
        outcome = update_outcome_or_none(state)
        if outcome is not None:
            return outcome
        threading.Event().wait(timeout=_OUTCOME_POLL_INTERVAL_SECONDS)
    raise UpdateDidNotFinishError(
        f"The workspace's update named no verdict in {timeout_seconds:.0f}s; it last answered {last_state}"
    )


# A test that launches this checkout's Electron in the minds-snapshot offload sandbox and points it at the
# per-run CI env gets a minds root of its own, an mngr project config that opts into the pytest config guard,
# and an Imbue account signed in the way the app's own ``mngr imbue_cloud`` subprocesses read it.

# Headless `auth signin` + the app's account poll showing it on Settings' Account tab.
SIGN_IN_TIMEOUT_SECONDS: Final[int] = 90
_TEMPLATE_CLONE_TIMEOUT_SECONDS: Final[int] = 300
# A release stops the workspace and destroys its slice before it answers.
_POOL_HOST_RELEASE_TIMEOUT_SECONDS: Final[float] = 300.0
# The app's sync pass, which writes an account's provider, runs once a minute.
_ACCOUNT_PROVIDER_TIMEOUT_SECONDS: Final[int] = 180

_DOCKER_LIST_TIMEOUT_SECONDS: Final[int] = 30
_DOCKER_REMOVE_TIMEOUT_SECONDS: Final[int] = 120

_T = TypeVar("_T")


def opt_into_pytest_config_guard(settings_path: Path) -> None:
    """Set ``is_allowed_in_pytest = true`` in a throwaway ``settings.toml``.

    mngr's config guard refuses to run under ``PYTEST_CURRENT_TEST`` unless every
    config file it loads opts in. This writes the file in place with no restore,
    so ``settings_path`` must live under a throwaway tree (``tmp_path`` or a DEFAULT_WORKSPACE_TEMPLATE
    clone) -- never a real checkout.
    """
    doc = tomlkit.parse(settings_path.read_text()) if settings_path.exists() else tomlkit.document()
    doc["is_allowed_in_pytest"] = True
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(tomlkit.dumps(doc))


def isolated_host_config_root(scratch_dir: Path) -> Path:
    """Build a throwaway git repo holding an opted-in copy of the repo's mngr config.

    The Electron app runs from the returned directory (passed as
    ``create_workspace_via_electron``'s ``host_config_dir``), so the host-side
    ``mngr`` it spawns resolves its project config here instead of the real repo
    ``.mngr/``. We copy the repo's ``settings.toml`` verbatim and add the pytest
    opt-in, deliberately omitting any ``settings.local.toml``. ``git init`` makes
    this the worktree root mngr's project-config walk stops at.
    """
    root = scratch_dir / "mngr_host_config"
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", str(root)], check=True, capture_output=True, text=True, timeout=30)
    settings_path = root / ".mngr" / "settings.toml"
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text((_REPO_ROOT / ".mngr" / "settings.toml").read_text())
    opt_into_pytest_config_guard(settings_path)
    return root


def prepare_electron_workspace_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_name: str
) -> tuple[Path, Path]:
    """Set the minds env + provider overrides and materialize the throwaway DEFAULT_WORKSPACE_TEMPLATE + host config.

    Returns ``(default_workspace_template_path, host_config_root)`` for ``create_workspace_via_electron``.
    """
    configure_logging()
    # A root of its own gives the created workspace a container prefix of its
    # own, so it is never taken for the snapshot's workspace and can be removed
    # by that prefix. The client config stays the committed ci-snapshot tier's.
    monkeypatch.setenv("MINDS_ROOT_NAME", root_name)
    monkeypatch.setenv(
        "MINDS_CLIENT_CONFIG_PATH",
        str(repo_tier_client_config_path(env_name_from_root_name(CI_SNAPSHOT_MINDS_ROOT_NAME))),
    )
    ensure_minds_env_defaults(setenv=monkeypatch.setenv)
    # No Modal creds here, so silence the Electron-spawned mngr's Modal discovery.
    monkeypatch.setenv("MNGR__PROVIDERS__MODAL__IS_ENABLED", "false")
    # Pin the local-docker workspace to runc; gVisor (runsc) is absent in CI /
    # the sandbox. MINDS_DOCKER_RUNTIME_DEFAULT pins the create form / API default
    # to runc so minds never stacks the `docker_runsc` create-template -- the only
    # way runsc gets selected, now that the pinned DEFAULT_WORKSPACE_TEMPLATE `docker` template already
    # defaults to runc. (A provider-config env var like
    # MNGR__PROVIDERS__DOCKER__DOCKER_RUNTIME cannot help: an explicitly stacked
    # template's docker_runtime outranks it.)
    monkeypatch.setenv("MINDS_DOCKER_RUNTIME_DEFAULT", "RUNC")
    # The Electron-spawned mngr loads two project-config trees under
    # PYTEST_CURRENT_TEST: the host-side config (a throwaway opted-in copy built
    # here) and the DEFAULT_WORKSPACE_TEMPLATE worktree. The DEFAULT_WORKSPACE_TEMPLATE worktree is materialized ahead of time
    # by ``materialize_paired_default_workspace_template_worktree`` (baked into the snapshot image in
    # CI, or created by the local test recipe) with its pytest opt-in already
    # committed, so this only resolves it -- and errors loudly if the materialize
    # step never ran.
    default_workspace_template_path = resolve_default_workspace_template_path()
    host_config_root = isolated_host_config_root(tmp_path)
    return default_workspace_template_path, host_config_root


def remove_containers_named_with_prefix(prefix: str) -> None:
    """Remove every container, running or not, whose name carries ``prefix``."""
    listed = subprocess.run(
        ["docker", "ps", "--all", "--quiet", "--filter", f"name={prefix}"],
        check=True,
        capture_output=True,
        text=True,
        timeout=_DOCKER_LIST_TIMEOUT_SECONDS,
    )
    container_ids = listed.stdout.split()
    if container_ids:
        subprocess.run(
            ["docker", "rm", "--force", *container_ids],
            check=True,
            capture_output=True,
            text=True,
            timeout=_DOCKER_REMOVE_TIMEOUT_SECONDS,
        )


class DesktopE2ERuntime(FrozenModel):
    """Per-test app runtime: the private minds root and how to reach everything."""

    root_name: str
    state_root: Path
    mngr_prefix: str
    host_config_root: Path
    template_path: Path
    connector: ImbueCloudConnectorClient


def prepare_desktop_e2e_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sync_e2e_env: SyncE2EEnv
) -> DesktopE2ERuntime:
    """Point the app (and every mngr subprocess it spawns) at a private root + the real env."""
    configure_logging()
    root_name = f"minds-ci-e2e{get_short_random_string()}"
    client_toml = tmp_path / "client.toml"
    client_toml.write_text(
        f'connector_url = "{sync_e2e_env.connector_url}"\nlitellm_proxy_url = "{sync_e2e_env.litellm_proxy_url}"\n'
    )
    monkeypatch.setenv("MINDS_ROOT_NAME", root_name)
    monkeypatch.setenv("MINDS_CLIENT_CONFIG_PATH", str(client_toml))
    # The sandbox has no Modal/AWS creds; silence those providers for every
    # mngr the app spawns. DEFAULT_WORKSPACE_TEMPLATE pins gVisor, absent here.
    monkeypatch.setenv("MNGR__PROVIDERS__MODAL__IS_ENABLED", "false")
    monkeypatch.setenv("MNGR__PROVIDERS__AWS__IS_ENABLED", "false")
    monkeypatch.setenv("MNGR__PROVIDERS__DOCKER__DOCKER_RUNTIME", "runc")
    # The create form POSTs an explicit `runtime`, which wins over the mngr-level
    # env var above; this is the knob that pins the form's own default (the
    # sandbox has no gVisor).
    monkeypatch.setenv("MINDS_DOCKER_RUNTIME_DEFAULT", "RUNC")
    monkeypatch.setenv("LATCHKEY_DISABLE_COUNTING", "1")
    ensure_minds_env_defaults(setenv=monkeypatch.setenv)
    return DesktopE2ERuntime(
        root_name=root_name,
        state_root=minds_dir_for_role(MindsPathRole.STATE, root_name),
        mngr_prefix=mngr_prefix_for(root_name),
        host_config_root=isolated_host_config_root(tmp_path),
        template_path=resolve_default_workspace_template_path(),
        connector=ImbueCloudConnectorClient(base_url=AnyUrl(sync_e2e_env.connector_url)),
    )


def release_account_pool_hosts_best_effort(connector_url: AnyUrl, account: SyncE2EAccount) -> None:
    """Teardown: release every pool host the account holds, whatever state its workspace is in.

    A CI env's teardown destroys only the slices nobody holds, so a workspace a test leaves leased keeps its
    slice until the CI slice sweep. A release that fails is logged, since teardown must not mask the test's
    result.
    """
    connector = ImbueCloudConnectorClient(base_url=connector_url, timeout_seconds=_POOL_HOST_RELEASE_TIMEOUT_SECONDS)
    try:
        workspaces = connector.list_workspaces(account.access_token)
    except (ImbueCloudError, httpx2.HTTPError, OSError) as e:
        logger.warning("Could not list the pool hosts of {} for cleanup: {}", account.email, e)
        return
    for workspace in workspaces:
        try:
            connector.release_host(account.access_token, str(workspace.host_db_id))
            logger.info("Released pool host {} of {} ({})", workspace.host_db_id, account.email, workspace.status)
        except (ImbueCloudError, httpx2.HTTPError, OSError) as e:
            logger.warning("Could not release pool host {} of {}: {}", workspace.host_db_id, account.email, e)


def require_the_checkouts_doorway_machine_package() -> None:
    """Fail where the app under test, launched from this checkout, would hold nothing that installs the doorway on a machine.

    An app that holds none leaves a machine that runs the doorway alone: it reads nothing from it and
    registers no agent on it, so a workspace leased from a pool whose machines run the doorway shows no
    machine software, and its update cannot ask its machine anything. The app finds the installer where its
    checkout's build writes it, which is where the snapshot image builds it and where a start of the app from
    a checkout does.
    """
    directory = _REPO_ROOT / "libs" / "doorway" / "dist-package"
    usable_directory = resolve_doorway_machine_package_directory(
        {DOORWAY_MACHINE_PACKAGE_DIRECTORY_ENV_VAR: str(directory)}, None
    )
    assert usable_directory is not None, (
        f"This app would hold no doorway package, so it would leave the pool's machines alone: {directory} "
        "holds none it can use. Build one with `just doorway-package`, or start the app once from this checkout."
    )


def wait_for_account_imbue_cloud_provider(runtime: DesktopE2ERuntime, user_id: str) -> None:
    """Wait until the app's mngr settings define the account's Imbue Cloud provider.

    A create on an account's Imbue Cloud is addressed to that provider. The headless sign-in writes the
    session alone, and the app derives the provider from its accounts on its next sync pass.
    """
    provider_name = imbue_cloud_provider_name_for_user(user_id)
    mngr_host_dir = mngr_host_dir_for(runtime.root_name)

    def is_provider_defined() -> bool | None:
        settings_path = resolve_active_settings_path_in(mngr_host_dir)
        if settings_path is None or not settings_path.is_file():
            return None
        return True if provider_name in tomllib.loads(settings_path.read_text()).get("providers", {}) else None

    wait_until(
        f"the app's mngr settings to define {provider_name}", _ACCOUNT_PROVIDER_TIMEOUT_SECONDS, is_provider_defined
    )


def clone_template_at_commit(template_path: Path, commit: str, scratch_dir: Path) -> Path:
    """Clone the template checkout into ``scratch_dir`` on ``commit``, opted into the pytest config guard.

    The app checks out the ref a create names in its template directory and names that same ref to the pool,
    and a release run's pool is stamped with a commit. Checking that commit out of the image's checkout would
    leave the opt-in commit it carries on top, so the clone carries the opt-in in its working tree, where the
    app's checkout of the commit it is already on keeps it. Its ``origin`` is the checkout's own, which is
    what the lease names as the repo.
    """
    clone_path = scratch_dir / "template-at-pool-commit"
    origin_url = _git_stdout(template_path, "remote", "get-url", "origin")
    subprocess.run(
        ["git", "clone", "--quiet", "--no-checkout", str(template_path), str(clone_path)],
        check=True,
        capture_output=True,
        text=True,
        timeout=_TEMPLATE_CLONE_TIMEOUT_SECONDS,
    )
    checked_out = subprocess.run(
        ["git", "-C", str(clone_path), "checkout", "--quiet", "--detach", commit],
        check=False,
        capture_output=True,
        text=True,
        timeout=_TEMPLATE_CLONE_TIMEOUT_SECONDS,
    )
    assert checked_out.returncode == 0, (
        f"The template checkout this app creates from ({template_path}) does not hold {commit}, the commit the "
        "run's pool was baked from: the snapshot image and the pool were made from different templates, so no "
        f"slice would match a create. git said: {checked_out.stderr.strip()}"
    )
    _git_stdout(clone_path, "remote", "set-url", "origin", origin_url)
    opt_into_pytest_config_guard(clone_path / ".mngr" / "settings.toml")
    return clone_path


def _git_stdout(repo_path: Path, *args: str) -> str:
    finished = subprocess.run(
        ["git", "-C", str(repo_path), *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=_TEMPLATE_CLONE_TIMEOUT_SECONDS,
    )
    return finished.stdout.strip()


def wait_until(description: str, timeout_seconds: float, probe: Callable[[], _T | None]) -> _T:
    """Poll ``probe`` (None = not yet) until it yields a value, or fail loudly.

    Transient errors from the probe count as "not yet": the Electron content
    view can navigate out from under a Playwright read (the landing page's
    discovering auto-reload, post-auth redirects), and a read-only connector
    poll can hit a transient platform 500 (e.g. Modal's "Server has lost
    track of input"). Deliberate assertion failures raised by probes
    propagate.
    """
    deadline = time.monotonic() + timeout_seconds
    last_transient_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            result = probe()
        except (PlaywrightError, ImbueCloudError, httpx2.HTTPError) as e:
            last_transient_error = e
            result = None
        if result is not None:
            return result
        threading.Event().wait(timeout=3.0)
    raise AssertionError(
        f"Timed out after {timeout_seconds}s waiting for {description} (last transient error: {last_transient_error})"
    )


def run_mngr_for_profile(
    args: Sequence[str], *, mngr_host_dir: Path, mngr_prefix: str, cwd: Path, timeout: int
) -> subprocess.CompletedProcess[str]:
    """Run ``mngr <args>`` from this checkout against one mngr profile (host dir + container prefix)."""
    return subprocess.run(
        ["uv", "run", "--project", str(_REPO_ROOT), "mngr", *args],
        env={**os.environ, "MNGR_HOST_DIR": str(mngr_host_dir), "MNGR_PREFIX": mngr_prefix},
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def auth_signin_args(email: str, password: str, connector_url: str) -> list[str]:
    """The headless ``mngr imbue_cloud auth signin`` argv."""
    return [
        "imbue_cloud",
        "auth",
        "signin",
        "--account",
        email,
        "--password",
        password,
        "--connector-url",
        connector_url.rstrip("/"),
    ]


def mark_onboarding_complete(page: Page) -> None:
    """Record the install as past the start flow, the way the flow's own "Already set up? Log in" does.

    A home page redirects a fresh install to the start flow until onboarding is complete
    or a workspace exists (LandingPage.ts), and these tests reach every page by URL.
    """
    status = page.evaluate(
        """() => fetch('/ui/api/onboarding/complete', {method: 'POST', credentials: 'same-origin'})
               .then((resp) => resp.status)"""
    )
    assert status == 200, f"marking onboarding complete failed: HTTP {status}"


def account_card_url(origin: str, account_id: str) -> str:
    """Settings on the Account tab, in a window for the account."""
    return f"{origin}{ACCOUNT_SETTINGS_ROUTE}&{ACCOUNT_QUERY_PARAMETER}={account_id}"


def sign_in_desktop_headless(runtime: DesktopE2ERuntime, page: Page, account: SyncE2EAccount) -> str:
    """Sign in via the headless ``auth signin`` CLI; returns the backend origin.

    The in-app email/password form was replaced by the hosted browser flow
    (``mngr imbue_cloud auth login``), which opens a real system browser this
    sandbox cannot drive; the hosted pages themselves are covered by the
    connector deployment tests (apps/minds/deployment_tests/test_accounts_web.py).
    The headless signin writes the same on-disk session store the app's own
    ``mngr imbue_cloud`` subprocesses read, so the wait below, for the account's
    card on Settings' Account tab, still proves the app discovered the session.

    The subprocess runs from ``runtime.host_config_root`` (whose settings.toml
    carries the pytest config-guard opt-in; the repo root's does not) with the
    app's own MNGR_HOST_DIR/MNGR_PREFIX, after waiting for the app to have
    initialized that mngr profile (the plugin's session store needs its
    config.toml).
    """
    account_id, email, password = account.user_id, account.email, account.password.get_secret_value()
    origin = backend_origin_from_page(page)
    profile_config = mngr_host_dir_for(runtime.root_name) / "config.toml"
    wait_until(
        f"the app's mngr profile config at {profile_config}",
        SIGN_IN_TIMEOUT_SECONDS,
        lambda: True if profile_config.is_file() else None,
    )
    result = run_mngr_for_profile(
        auth_signin_args(email, password, str(runtime.connector.base_url)),
        mngr_host_dir=mngr_host_dir_for(runtime.root_name),
        mngr_prefix=runtime.mngr_prefix,
        cwd=runtime.host_config_root,
        timeout=SIGN_IN_TIMEOUT_SECONDS,
    )
    assert result.returncode == 0, (
        f"auth signin for {email} failed (exit {result.returncode}): {result.stderr.strip() or result.stdout.strip()}"
    )

    # Only a signed-in account's card carries its email under this id.
    def account_shown() -> bool | None:
        page.goto(account_card_url(origin, account_id), wait_until="domcontentloaded")
        shown_email = page.query_selector("#account-email")
        return True if shown_email is not None and email in shown_email.inner_text() else None

    wait_until(
        f"the signed-in account {email} to appear on Settings' Account tab", SIGN_IN_TIMEOUT_SECONDS, account_shown
    )
    mark_onboarding_complete(page)
    logger.info("Signed in as {}", email)
    return origin
