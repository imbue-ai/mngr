"""End-to-end workspace-sync release tests: real Electron, real connector, real backups.

Each test runs in the minds-snapshot offload sandbox (warm Electron /
Playwright / Xvfb / Docker toolchain) against a REAL deployed connector env
whose coordinates arrive via the ``MINDS_SYNC_E2E_*`` env vars -- forwarded
into the sandbox only on ``run_minds_release_tests`` CI runs (the
``sync_e2e_env`` fixture skips otherwise). Everything after per-test setup is
driven through the real Electron app over Playwright/CDP: sign-in, workspace
association, the Backup page's storage form and its notice of backups that
stay on this computer, the "Master password" section of the account's card in
Settings, the landing unlock banner, and the backups page's snapshot table and
download control.
Direct connector reads (via the plugin client) are used only to *wait* for
server-side convergence, never to mutate.

The cloud-connection tests come in both shapes: one drives two
``ConnectionStore`` instances (the two "devices") over the real ``mngr
imbue_cloud sync documents`` CLI with no Electron, pinning the store-level
round trip on its own; the other adds a connection on one device and waits for
it to reach the account's providers in Settings of the real Electron app on
another.

Isolation model: every test gets its own minds root name
(``minds-ci-e2e<rand>``), so the app derives a private data root + mngr host
dir + docker container prefix under the pytest-faked ``$HOME`` -- tests never
touch the snapshot's baked ``minds-ci-snapshot`` workspace and can destroy their
own installs freely. Accounts are per-test (``sync_e2e_account``) under the
env's seeded paid domain, so imbue-cloud backups (R2 provisioning) work.
"""

import json
import os
import shutil
import subprocess
import threading
import time
import tomllib
import zipfile
from collections.abc import Callable
from collections.abc import Generator
from collections.abc import Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Final
from typing import TypeVar

import httpx2
import pytest
from argon2 import PasswordHasher
from loguru import logger
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page
from pydantic import AnyUrl
from pydantic import SecretStr
from test_snapshot_resume import _ensure_restic_on_sandbox_host
from test_snapshot_resume import _isolated_host_config_root

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.secret_wrapping import SecretWrappingError
from imbue.minds.bootstrap import MindsPathRole
from imbue.minds.bootstrap import minds_dir_for_role
from imbue.minds.bootstrap import mngr_host_dir_for
from imbue.minds.bootstrap import mngr_prefix_for
from imbue.minds.config.data_types import InstallationPaths
from imbue.minds.desktop_client.backend_resolver import MngrCliBackendResolver
from imbue.minds.desktop_client.backup_export import export_zip_path_for_host
from imbue.minds.desktop_client.connections.connection_store import ConnectionStore
from imbue.minds.desktop_client.connections.data_types import CONNECTION_STATE_ACTIVE
from imbue.minds.desktop_client.connections.data_types import CONNECTION_STATE_DELETED
from imbue.minds.desktop_client.connections.data_types import ConnectionCredentials
from imbue.minds.desktop_client.connections.primitives import CONNECTION_DOCUMENT_KIND
from imbue.minds.desktop_client.connections.primitives import ConnectionBackend
from imbue.minds.desktop_client.connections.primitives import ConnectionId
from imbue.minds.desktop_client.connections.primitives import provider_instance_name_for_connection
from imbue.minds.desktop_client.dek_store import unwrap_bundle_json
from imbue.minds.desktop_client.e2e_workspace_runner import LeaveFirstRunProviderPageSignedOut
from imbue.minds.desktop_client.e2e_workspace_runner import _REPO_ROOT
from imbue.minds.desktop_client.e2e_workspace_runner import backend_origin_from_page
from imbue.minds.desktop_client.e2e_workspace_runner import configure_logging
from imbue.minds.desktop_client.e2e_workspace_runner import create_workspace_via_electron
from imbue.minds.desktop_client.e2e_workspace_runner import electron_app_session
from imbue.minds.desktop_client.e2e_workspace_runner import ensure_minds_env_defaults
from imbue.minds.desktop_client.e2e_workspace_runner import find_free_port
from imbue.minds.desktop_client.e2e_workspace_runner import resolve_default_workspace_template_path
from imbue.minds.desktop_client.e2e_workspace_runner import workspace_coordinate_from_subdomain
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudCli
from imbue.minds.desktop_client.master_password import set_master_password
from imbue.minds.desktop_client.master_password import unlock_with_master_password
from imbue.minds.desktop_client.ui_account_scope import ACCOUNT_QUERY_PARAMETER
from imbue.minds.desktop_client.ui_account_scope import ACCOUNT_SETTINGS_ROUTE
from imbue.minds.desktop_client.workspace_record_store import WorkspaceRecordStore
from imbue.minds.mngr_settings.profile_paths import read_active_profile_dir
from imbue.minds.primitives import DeviceId
from imbue.minds.testing import SyncE2EAccount
from imbue.minds.testing import SyncE2EEnv
from imbue.minds.utils.mngr_caller import MngrCaller
from imbue.mngr.utils.testing import get_short_random_string
from imbue.mngr_imbue_cloud.connector.client import ImbueCloudConnectorClient
from imbue.mngr_imbue_cloud.errors import ImbueCloudError
from imbue.mngr_imbue_cloud.wire_types import SyncKeyBundle
from imbue.mngr_imbue_cloud.wire_types import SyncWorkspaceRecord

_SENTINEL_FILENAME: Final[str] = "e2e-backup-sentinel.txt"
# Where the export route writes its zip (backup_export._EXPORT_DIR).
_EXPORT_ZIP_DIR: Final[Path] = Path("/tmp")
_DOCKER_STATE_MARKER: Final[str] = "docker-state"

# Budgets for each UI-observable step, set from what the flows actually take
# (a passing amnesia run is ~5 minutes end to end) plus room for a loaded
# sandbox -- not from fear. The measured cost of each step is noted so a
# future regression shows up as a failure here instead of being absorbed by a
# budget nobody re-derived.
# Headless `auth signin` + the app's account poll showing it on Settings' Account tab.
_SIGN_IN_TIMEOUT_SECONDS: Final[int] = 90
# The account reaching the Owner section's "Link to <email>" button: measured ~7s.
_ACCOUNT_VISIBLE_TIMEOUT_SECONDS: Final[int] = 90
# Save on the Backup page's storage form, until the page says the change was
# taken; for Imbue Studio's storage, Imbue Cloud issues the workspace's
# repository first. Issuing the storage and a restic init together: measured ~31s.
_BACKUP_CONFIGURE_TIMEOUT_SECONDS: Final[int] = 180
# The first backup reaching the backups page's snapshot table: measured ~10s,
# with two full status-fetch cycles of headroom.
_FIRST_BACKUP_TIMEOUT_SECONDS: Final[int] = 420
# Server-side convergence: the sync scheduler ticks every 60s, so >= 2 ticks.
_SYNC_CONVERGENCE_TIMEOUT_SECONDS: Final[int] = 180
# The unlock banner appearing (needs one pull): measured ~27s.
_UNLOCK_BANNER_TIMEOUT_SECONDS: Final[int] = 180
# The download link un-hiding, gated on one settled status fetch.
_DOWNLOAD_LINK_TIMEOUT_SECONDS: Final[int] = 240
# One backups-page load's history fetch (measured ~10s; see imbue-ai/mngr issue 2470).
_STATUS_FETCH_SETTLE_SECONDS: Final[int] = 120
# The sync scheduler reconciles every 60s; two full ticks with margin is
# enough to observe "the revision did NOT advance". This one is a
# deliberate wait, not a timeout -- it is the cost of the assertion.
_REVISION_QUIET_SECONDS: Final[int] = 150

_T = TypeVar("_T")


class _SyncE2ERuntime(FrozenModel):
    """Per-test app runtime: the private minds root and how to reach everything."""

    root_name: str
    state_root: Path
    mngr_prefix: str
    host_config_root: Path
    template_path: Path
    connector: ImbueCloudConnectorClient


def _prepare_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sync_e2e_env: SyncE2EEnv) -> _SyncE2ERuntime:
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
    # sandbox has no gVisor). Same override test_snapshot_resume.py uses.
    monkeypatch.setenv("MINDS_DOCKER_RUNTIME_DEFAULT", "RUNC")
    monkeypatch.setenv("LATCHKEY_DISABLE_COUNTING", "1")
    ensure_minds_env_defaults(setenv=monkeypatch.setenv)
    return _SyncE2ERuntime(
        root_name=root_name,
        state_root=minds_dir_for_role(MindsPathRole.STATE, root_name),
        mngr_prefix=mngr_prefix_for(root_name),
        host_config_root=_isolated_host_config_root(tmp_path),
        template_path=resolve_default_workspace_template_path(),
        connector=ImbueCloudConnectorClient(base_url=AnyUrl(sync_e2e_env.connector_url)),
    )


def _wait_until(description: str, timeout_seconds: float, probe: Callable[[], _T | None]) -> _T:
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


# Docker-level setup helpers (pre/post the UI-driven story)


def _run_docker(args: list[str], *, timeout: int = 60) -> str:
    return subprocess.run(["docker", *args], check=True, capture_output=True, text=True, timeout=timeout).stdout


def _workspace_container_name(runtime: _SyncE2ERuntime) -> str:
    """The test-created workspace's agent container (not the docker-state sidecar)."""
    names = _run_docker(["ps", "--format", "{{.Names}}"]).splitlines()
    matches = [n for n in names if n.startswith(runtime.mngr_prefix) and _DOCKER_STATE_MARKER not in n]
    assert matches, f"No running workspace container with prefix {runtime.mngr_prefix!r}; running: {names!r}"
    return matches[0]


def _write_sentinel_in_container(container_name: str, content: str) -> None:
    """Drop the restore-verification sentinel into the workspace before its first backup.

    ``docker exec`` needs ``-i`` to attach stdin; without it the heredoc lands
    empty and the restore assertion compares empty strings (which is exactly
    how this was caught).
    """
    result = subprocess.run(
        ["docker", "exec", "-i", container_name, "bash", "-lc", f"cat > /home/user/workspace/{_SENTINEL_FILENAME}"],
        input=content,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, f"Could not write the sentinel: {result.stderr}"
    readback = subprocess.run(
        ["docker", "exec", container_name, "bash", "-lc", f"cat /home/user/workspace/{_SENTINEL_FILENAME}"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert readback.stdout == content, (
        f"The sentinel did not land in the workspace: {readback.stdout!r} != {content!r}"
    )


def _kill_processes_referencing(unique_marker: str) -> None:
    """Kill host-side processes whose command line names this test's private root.

    A lost machine loses its processes too: stale ``mngr observe``/tmux
    helpers from the pre-wipe app would otherwise survive holding paths under
    the deleted root. The marker is the per-test random root name, so every
    match is unambiguously ours; PIDs are collected first and killed exactly
    (never a broad pkill pattern).
    """
    result = subprocess.run(["pgrep", "-af", unique_marker], capture_output=True, text=True, timeout=30)
    for line in result.stdout.splitlines():
        pid_text, _, command = line.partition(" ")
        if not pid_text.isdigit() or unique_marker not in command:
            continue
        logger.info("Killing stale process {} from the wiped install: {}", pid_text, command[:160])
        subprocess.run(["kill", pid_text], capture_output=True, text=True, timeout=10)


def _wipe_local_install(runtime: _SyncE2ERuntime) -> None:
    """Simulate total machine loss: no minds data, no mngr host dir, no processes, no containers."""
    logger.info("Wiping local install: {} and containers with prefix {}", runtime.state_root, runtime.mngr_prefix)
    _kill_processes_referencing(runtime.root_name)
    shutil.rmtree(runtime.state_root, ignore_errors=True)
    container_ids = _run_docker(["ps", "-aq", "--filter", f"name={runtime.mngr_prefix}"]).split()
    if container_ids:
        _run_docker(["rm", "-f", *container_ids], timeout=120)


def _destroy_test_containers_best_effort(runtime: _SyncE2ERuntime) -> None:
    """Teardown: never leak this test's containers into the shared sandbox docker."""
    try:
        container_ids = _run_docker(["ps", "-aq", "--filter", f"name={runtime.mngr_prefix}"]).split()
        if container_ids:
            _run_docker(["rm", "-f", *container_ids], timeout=120)
    except (subprocess.SubprocessError, OSError) as e:
        logger.warning("Container cleanup for prefix {} failed: {}", runtime.mngr_prefix, e)


def _destroy_account_buckets_best_effort(runtime: _SyncE2ERuntime, account: SyncE2EAccount) -> None:
    """Teardown: try to remove the R2 buckets imbue-cloud backups provisioned.

    Cloudflare refuses to delete a non-empty bucket, and a bucket that
    received a real restic backup is non-empty -- so this logs (rather than
    fails on) buckets it cannot remove. The per-test account owns only this
    test's buckets, so the log line identifies exactly what leaked.
    """
    try:
        buckets = runtime.connector.list_buckets(account.access_token)
    except (ImbueCloudError, httpx2.HTTPError, OSError) as e:
        # Teardown must never mask the test result; any listing failure is logged.
        logger.warning("Could not list buckets for cleanup: {}", e)
        return
    for bucket in buckets:
        try:
            runtime.connector.destroy_bucket(account.access_token, bucket.bucket_name)
            logger.info("Deleted test bucket {}", bucket.bucket_name)
        except (ImbueCloudError, httpx2.HTTPError, OSError) as e:
            # Cloudflare refuses non-empty deletes; log the leak with its name.
            logger.warning("Could not delete test bucket {} (likely non-empty): {}", bucket.bucket_name, e)


# Connector convergence probes (read-only waits, never mutations)


def _record_for_agent(runtime: _SyncE2ERuntime, account: SyncE2EAccount, agent_id: str) -> SyncWorkspaceRecord | None:
    for record in runtime.connector.list_sync_records(account.access_token):
        if record.agent_id == agent_id:
            return record
    return None


def _wait_for_synced_secrets(
    runtime: _SyncE2ERuntime, account: SyncE2EAccount, agent_id: str, timeout_seconds: float
) -> SyncWorkspaceRecord:
    def probe() -> SyncWorkspaceRecord | None:
        record = _record_for_agent(runtime, account, agent_id)
        if record is not None and record.encrypted_secrets is not None:
            return record
        return None

    return _wait_until(f"synced record with secrets for {agent_id}", timeout_seconds, probe)


def _wait_for_synced_record(
    runtime: _SyncE2ERuntime, account: SyncE2EAccount, agent_id: str, timeout_seconds: float
) -> SyncWorkspaceRecord:
    return _wait_until(
        f"a synced record for {agent_id}", timeout_seconds, lambda: _record_for_agent(runtime, account, agent_id)
    )


def _wait_for_bundle(runtime: _SyncE2ERuntime, account: SyncE2EAccount, timeout_seconds: float) -> SyncKeyBundle:
    return _wait_until(
        "the account key bundle on the connector",
        timeout_seconds,
        lambda: runtime.connector.get_key_bundle(account.access_token),
    )


def _wait_for_rewrapped_bundle(
    runtime: _SyncE2ERuntime, account: SyncE2EAccount, previous_wrapped_dek: str, timeout_seconds: float
) -> SyncKeyBundle:
    """Wait for the connector bundle's wrapped key to differ from the previous one."""

    def probe() -> SyncKeyBundle | None:
        bundle = runtime.connector.get_key_bundle(account.access_token)
        if bundle is not None and bundle.wrapped_dek != previous_wrapped_dek:
            return bundle
        return None

    return _wait_until("the rewrapped bundle to land on the connector", timeout_seconds, probe)


def _unwrapped_dek(bundle: SyncKeyBundle, password: str) -> bytes:
    """Unwrap the bundle with ``password`` (raises SecretWrappingError when wrong)."""
    return unwrap_bundle_json(bundle.model_dump(), SecretStr(password))


# Electron UI flows


def _create_unassociated_workspace(runtime: _SyncE2ERuntime) -> str:
    """Drive the real create form (signed out, local preset) and return the agent id."""
    workspace_name = f"synce2e-{get_short_random_string()}"
    created_coordinates: list[str] = []
    create_workspace_via_electron(
        runtime.template_path,
        workspace_name,
        find_free_port(),
        host_config_dir=runtime.host_config_root,
        on_workspace_ready=lambda page: created_coordinates.append(workspace_coordinate_from_subdomain(page.url)),
        first_run_provider_choice=LeaveFirstRunProviderPageSignedOut(),
    )
    assert created_coordinates, "The create flow finished without a workspace URL"
    agent_id = _agent_id_for_coordinate(runtime, created_coordinates[0])
    logger.info("Created workspace {} -> {} (coordinate {})", workspace_name, agent_id, created_coordinates[0])
    return agent_id


def _run_mngr_for_profile(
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


def _auth_signin_args(email: str, password: str, connector_url: str) -> list[str]:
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


def _agent_id_for_coordinate(runtime: _SyncE2ERuntime, coordinate: str) -> str:
    """Map a content-URL origin coordinate to its agent id.

    New content URLs carry the workspace's agent id directly; a legacy
    ``host-<hex>`` coordinate needs the one host->agent translation via
    ``mngr list`` (the app's records, settings routes, and sync records are
    agent-keyed).
    """
    if coordinate.startswith("agent-"):
        return coordinate
    # ``--on-error continue`` with the provider-inaccessible exit code (6)
    # tolerated: the offload sandbox runs as root, where limactl refuses to
    # start, so the configured lima provider is always inaccessible there; the
    # default abort mode would fail the whole list on it, while continue mode
    # still emits every reachable provider's agents and signals the partial
    # failure through the exit code.
    # Same profile and cwd as _sign_in_headless's mngr subprocess: the APP's
    # own MNGR_HOST_DIR (where its agents' host records live -- pointing at the
    # isolated config root instead returns an empty listing), with the config
    # root as cwd so the project-config walk finds the pytest-opted-in
    # settings.toml.
    result = _run_mngr_for_profile(
        ["list", "--format", "json", "--on-error", "continue"],
        mngr_host_dir=mngr_host_dir_for(runtime.root_name),
        mngr_prefix=runtime.mngr_prefix,
        cwd=runtime.host_config_root,
        timeout=120,
    )
    assert result.returncode in (0, 6), f"`mngr list` failed (exit {result.returncode}):\n{result.stderr[-4000:]}"
    data = json.loads(result.stdout)
    for raw in data.get("agents", []) if isinstance(data, dict) else []:
        host = raw.get("host") if isinstance(raw.get("host"), dict) else {}
        if host.get("id") == coordinate and raw.get("id"):
            return str(raw["id"])
    raise AssertionError(f"No agent on host {coordinate!r} in `mngr list` output:\n{result.stdout[:4000]}")


def _sign_in_headless(runtime: _SyncE2ERuntime, page: Page, account: SyncE2EAccount) -> str:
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
    _wait_until(
        f"the app's mngr profile config at {profile_config}",
        _SIGN_IN_TIMEOUT_SECONDS,
        lambda: True if profile_config.is_file() else None,
    )
    result = _run_mngr_for_profile(
        _auth_signin_args(email, password, str(runtime.connector.base_url)),
        mngr_host_dir=mngr_host_dir_for(runtime.root_name),
        mngr_prefix=runtime.mngr_prefix,
        cwd=runtime.host_config_root,
        timeout=_SIGN_IN_TIMEOUT_SECONDS,
    )
    assert result.returncode == 0, (
        f"auth signin for {email} failed (exit {result.returncode}): {result.stderr.strip() or result.stdout.strip()}"
    )

    # Only a signed-in account's card carries its email under this id.
    def account_shown() -> bool | None:
        page.goto(_account_card_url(origin, account_id), wait_until="domcontentloaded")
        shown_email = page.query_selector("#account-email")
        return True if shown_email is not None and email in shown_email.inner_text() else None

    _wait_until(
        f"the signed-in account {email} to appear on Settings' Account tab", _SIGN_IN_TIMEOUT_SECONDS, account_shown
    )
    _mark_onboarding_complete(page)
    logger.info("Signed in as {}", email)
    return origin


def _mark_onboarding_complete(page: Page) -> None:
    """Record the install as past the start flow, the way the flow's own "Already set up? Log in" does.

    A home page redirects a fresh install to the start flow until onboarding is complete
    or a workspace exists (LandingPage.ts), and these tests reach every page by URL.
    """
    status = page.evaluate(
        """() => fetch('/ui/api/onboarding/complete', {method: 'POST', credentials: 'same-origin'})
               .then((resp) => resp.status)"""
    )
    assert status == 200, f"marking onboarding complete failed: HTTP {status}"


def _owner_section_url(origin: str, agent_id: str) -> str:
    """Settings on the workspace's General page, at its Owner section (SettingsGroups.ts)."""
    return f"{origin}/settings?workspace={agent_id}&tab=workspace&group=general&focus=owner"


def _account_section_text(page: Page) -> str:
    """The Owner section's text once the options data has loaded.

    The SPA renders `#account-section` only after its /ui/api options fetch
    resolves; the short in-page wait covers that load, and its timeout raises
    a PlaywrightError the surrounding ``_wait_until`` probes treat as "not
    yet" (they re-navigate, restarting a hung fetch).
    """
    page.wait_for_selector("#account-section", timeout=10_000)
    return page.inner_text("#account-section")


def _associate_workspace_via_ui(page: Page, origin: str, agent_id: str, email: str) -> None:
    """Associate the workspace with the signed-in account from its settings.

    General's Owner section offers one "Link to <email>" button per signed-in
    account (SettingsGroups.renderAssociatePrompt); linking swaps the prompt
    for a "Linked to <email>." line with an Unlink control.
    """
    account_url = _owner_section_url(origin, agent_id)
    link_button_selector = f'#account-section button:has-text("Link to {email}")'

    def account_link_ready() -> bool | None:
        page.goto(account_url, wait_until="domcontentloaded")
        _account_section_text(page)
        return True if page.query_selector(link_button_selector) is not None else None

    _wait_until(f"the Owner section to offer linking to {email}", _ACCOUNT_VISIBLE_TIMEOUT_SECONDS, account_link_ready)
    page.click(link_button_selector)
    # The link click PATCHes the association from the page itself; navigating
    # away immediately would abort that in-flight request, so wait for the
    # request to land first: the page either flips to the linked state or, when
    # the window was on another account, leaves for its own hub because the
    # workspace now belongs to the linked account's window (SettingsGroups.ts).
    _wait_until(
        "the link to land (the linked state, or the window leaving for its hub)",
        60,
        lambda: True
        if "/settings" not in page.url or page.query_selector('#account-section:has-text("Linked to")') is not None
        else None,
    )

    def associated() -> bool | None:
        page.goto(account_url, wait_until="domcontentloaded")
        section_text = _account_section_text(page)
        return True if ("Linked to" in section_text and email in section_text) else None

    _wait_until(f"the Owner section to show {email} as the linked account", 60, associated)
    logger.info("Associated {} with {}", agent_id, email)


def _backup_settings_url(origin: str, agent_id: str) -> str:
    """Settings on the workspace's Backup page (BackupGroup.ts)."""
    return f"{origin}/settings?workspace={agent_id}&tab=workspace&group=backup"


# The Backup page's storage form offers "My own storage", or says why it does
# not, once the page has read where the workspace's account stands. The same
# read tells Save whether to ask about a master password first.
_STORAGE_FORM_SETTLED_SELECTOR: Final[str] = (
    '#backup-provider-select option[value="API_KEY"]:not([disabled]), #backup-own-storage-needs-master-password'
)
# What the page says once a change of the storage was taken (OPERATION_SUCCESS_MESSAGES in models/backups.ts).
_BACKUP_SETTINGS_SAVED_SENTENCE: Final[str] = "Your backup settings were updated."
# The closed "See details" of each error notice on the Backup page (ErrorDisplay.ts), which holds what failed.
_BACKUP_FAILURE_DETAILS_SELECTOR: Final[str] = (
    '#backup-section button[aria-controls$="-details-panel"][aria-expanded="false"]'
)


def _backup_page_text(page: Page) -> str:
    """Best-effort text of the Backup page, with the details of its failure notices opened (for failures)."""
    try:
        for details_toggle in page.query_selector_all(_BACKUP_FAILURE_DETAILS_SELECTOR):
            details_toggle.dispatch_event("click")
        # One beat for the page to draw the details.
        page.wait_for_timeout(1_000)
        section = page.query_selector("#backup-section")
        text = section.inner_text() if section is not None else page.inner_text("body")
        return " ".join(text.split())[:2000]
    except PlaywrightError as e:
        return f"(page unavailable: {e})"


def _wait_for_backups_kept_on_this_computer(page: Page, origin: str, agent_id: str) -> str:
    """Load the Backup page until it says the workspace's backups stay on this computer; returns that notice's text.

    The notice rides the page's snapshot listing, which runs restic before it
    answers, and is drawn only once this device holds the workspace's backup
    credentials, which the record sync mirrors from the workspace. Each load
    is therefore given the listing's own worst case before the page is loaded
    again.
    """

    def notice_text() -> str | None:
        page.goto(_backup_settings_url(origin, agent_id), wait_until="domcontentloaded")
        page.wait_for_selector("#backup-restorable-here-only", timeout=_STATUS_FETCH_SETTLE_SECONDS * 1000)
        return page.inner_text("#backup-restorable-here-only")

    try:
        return _wait_until(
            f"the Backup page of {agent_id} to say its backups stay on this computer",
            _FIRST_BACKUP_TIMEOUT_SECONDS,
            notice_text,
        )
    except AssertionError as e:
        raise AssertionError(f"{e}; the Backup page reads: {_backup_page_text(page)}") from None


def _configure_backups_via_app(
    page: Page, origin: str, agent_id: str, provider: str, api_key_env: str | None = None
) -> None:
    """Send the workspace's backups to ``provider`` from the Backup page's storage form, as its owner does.

    ``provider`` is a value of the form's choice: ``IMBUE_CLOUD``, or ``API_KEY``
    with the storage's ``KEY=value`` lines in ``api_key_env``. The workspace is
    on this computer under an account with no master password, so Save may ask
    whether to set one first: "Not now" goes on to save, and sets none.

    The workspace then sets its backups up itself, and the record sync copies
    the credentials it made to this computer. A master password set before
    that copy would seal the record's secrets without them and again with
    them, so this returns only once the page says the backups stay here.
    """

    def storage_form_submitted() -> bool | None:
        page.goto(_backup_settings_url(origin, agent_id), wait_until="domcontentloaded")
        page.click("#backup-configure-toggle-btn")
        page.wait_for_selector(
            _STORAGE_FORM_SETTLED_SELECTOR, state="attached", timeout=_STATUS_FETCH_SETTLE_SECONDS * 1000
        )
        page.select_option("#backup-provider-select", provider)
        if api_key_env is not None:
            page.fill("#backup-api-key-env-input", api_key_env)
        page.click("#backup-configure-submit-btn")
        return True

    # The change runs from the page itself, so its outcome is awaited in place: loading the page again would abort it.
    def storage_change_taken() -> bool | None:
        if page.query_selector("#backups-question-error") is not None:
            raise AssertionError('The master password question did not take "Not now"')
        not_now_button = page.query_selector("#backups-question-decline:not([disabled])")
        if not_now_button is not None:
            not_now_button.click()
            return None
        if page.query_selector("#backup-operation-error") is not None:
            raise AssertionError(f"The change of {agent_id}'s backup storage to {provider} failed")
        return True if _BACKUP_SETTINGS_SAVED_SENTENCE in page.inner_text("#backup-section") else None

    try:
        _wait_until(
            f"the Backup page's storage form to take {provider} and its Save to be pressed for {agent_id}",
            _BACKUP_CONFIGURE_TIMEOUT_SECONDS,
            storage_form_submitted,
        )
        _wait_until(
            f"the Backup page to say the change of storage to {provider} was taken for {agent_id}",
            _BACKUP_CONFIGURE_TIMEOUT_SECONDS,
            storage_change_taken,
        )
    except AssertionError as e:
        raise AssertionError(f"{e}; the Backup page reads: {_backup_page_text(page)}") from None
    _wait_for_backups_kept_on_this_computer(page, origin, agent_id)
    logger.info("Backups configured ({}) for {}", provider, agent_id)


# The "Master password" section of an account's card (AccountCard.ts). Its
# `data-master-password-state` reads LOADING until the status is read, then
# NOT_SET, SET or LOCKED.
_MASTER_PASSWORD_SECTION_SELECTOR: Final[str] = "#master-password-section"
# One operation of the section, awaited in place: a set makes a new key and
# seals every blob the account holds under it (argon2id plus a connector round trip).
_MASTER_PASSWORD_OPERATION_TIMEOUT_MS: Final[int] = 120_000


def _account_card_url(origin: str, account_id: str) -> str:
    """Settings on the Account tab, in a window for the account."""
    return f"{origin}{ACCOUNT_SETTINGS_ROUTE}&{ACCOUNT_QUERY_PARAMETER}={account_id}"


def _this_computer_url(origin: str, account_id: str) -> str:
    """Settings on the Studio tab's This computer section, in a window for the account."""
    return f"{origin}/settings?tab=studio&section=this-computer&{ACCOUNT_QUERY_PARAMETER}={account_id}"


def _master_password_section_selector(state: str) -> str:
    return f'{_MASTER_PASSWORD_SECTION_SELECTOR}[data-master-password-state="{state}"]'


def _master_password_section_text(page: Page) -> str:
    """Best-effort text of the card's Master password section (for failures)."""
    try:
        return " ".join(page.inner_text(_MASTER_PASSWORD_SECTION_SELECTOR).split())[:600]
    except PlaywrightError as e:
        return f"(section unavailable: {e})"


def _open_master_password_section(page: Page, origin: str, account_id: str, state: str) -> None:
    """Open the account's card and wait until its Master password section reads ``state``.

    The section reads this device's own copy of the account's key state, which
    a sync pass keeps current, so the card is loaded again until it agrees.
    """

    def section_in_state() -> bool | None:
        page.goto(_account_card_url(origin, account_id), wait_until="domcontentloaded")
        page.wait_for_selector(_master_password_section_selector(state), timeout=10_000)
        return True

    try:
        _wait_until(
            f"the account card's Master password section to read {state}",
            _SYNC_CONVERGENCE_TIMEOUT_SECONDS,
            section_in_state,
        )
    except AssertionError as e:
        raise AssertionError(f"{e}; the section reads: {_master_password_section_text(page)}") from None


def _await_master_password_section(page: Page, selector: str, operation: str) -> None:
    """Wait, without navigating, for the section to show ``selector`` once ``operation`` is done.

    The operation's request runs from the page itself, so loading the page
    again would abort it. A refusal is drawn in the section's alert, which is
    part of what a failure here reports.
    """
    try:
        page.wait_for_selector(selector, timeout=_MASTER_PASSWORD_OPERATION_TIMEOUT_MS)
    except PlaywrightError as e:
        raise AssertionError(
            f"{operation} did not finish ({e}); the section reads: {_master_password_section_text(page)}"
        ) from None


def _type_new_master_password_and_press_enter(page: Page, new_password: str) -> None:
    """Type a new password into both fields of the section's form and submit it with Enter, as a person does."""
    page.fill("#master-password-new", new_password)
    page.fill("#master-password-confirm", new_password)
    page.press("#master-password-confirm", "Enter")


def _set_master_password_on_open_card(page: Page, new_password: str) -> None:
    """Give the account its first master password through the set form of the card that is on screen."""
    page.wait_for_selector("#master-password-set-form", state="visible", timeout=15_000)
    _type_new_master_password_and_press_enter(page, new_password)
    _await_master_password_section(page, _master_password_section_selector("SET"), "Setting the master password")
    assert page.query_selector("#master-password-error") is None, (
        f"Setting the master password surfaced an error: {_master_password_section_text(page)}"
    )
    logger.info("Master password set from the account's card")


def _set_master_password_via_account_card(page: Page, origin: str, account_id: str, new_password: str) -> None:
    """Open the card of an account that has no master password and set one there."""
    _open_master_password_section(page, origin, account_id, "NOT_SET")
    _set_master_password_on_open_card(page, new_password)


def _change_master_password_via_account_card(page: Page, origin: str, account_id: str, new_password: str) -> None:
    """Change the master password through the card's change form, which asks for no old one."""
    _open_master_password_section(page, origin, account_id, "SET")
    page.wait_for_selector("#master-password-change-form", state="visible", timeout=15_000)
    _type_new_master_password_and_press_enter(page, new_password)
    # A change that is done empties the two fields; one that is refused keeps them and draws the reason.
    try:
        page.wait_for_function(
            """() => {
                const field = document.querySelector('#master-password-new');
                const error = document.querySelector('#master-password-error');
                return error !== null || (field !== null && !field.disabled && field.value === '');
            }""",
            timeout=_MASTER_PASSWORD_OPERATION_TIMEOUT_MS,
        )
    except PlaywrightError as e:
        raise AssertionError(
            f"Changing the master password did not finish ({e}); the section reads: "
            f"{_master_password_section_text(page)}"
        ) from None
    assert page.query_selector("#master-password-error") is None, (
        f"Changing the master password surfaced an error: {_master_password_section_text(page)}"
    )
    logger.info("Master password changed from the account's card")


def _unlock_via_account_card(page: Page, origin: str, account_id: str, password: str) -> None:
    """Enter the master password through the unlock form of the account's card."""
    _open_master_password_section(page, origin, account_id, "LOCKED")
    page.fill("#master-password-unlock", password)
    page.press("#master-password-unlock", "Enter")
    _await_master_password_section(page, _master_password_section_selector("SET"), "Unlocking the account")
    logger.info("Unlocked the account from its card")


def _removal_blocked_text(page: Page, origin: str, account_id: str) -> str:
    """The card's account of what keeps the master password from being removed, once it lists something."""

    def blocked() -> str | None:
        page.goto(_account_card_url(origin, account_id), wait_until="domcontentloaded")
        page.wait_for_selector("#master-password-removal-blocked", timeout=10_000)
        return page.inner_text("#master-password-removal-blocked")

    try:
        return _wait_until(
            "the account's card to list what the master password protects",
            _SYNC_CONVERGENCE_TIMEOUT_SECONDS,
            blocked,
        )
    except AssertionError as e:
        raise AssertionError(f"{e}; the section reads: {_master_password_section_text(page)}") from None


def _follow_backup_notice_to_account_card(page: Page, origin: str, agent_id: str) -> None:
    """Read the Backup page's notice of backups that stay on this computer, and follow its link to the account's card."""
    text = _wait_for_backups_kept_on_this_computer(page, origin, agent_id)
    assert "These backups can be restored from this computer only." in text, text
    page.click("#backup-set-master-password-link")
    page.wait_for_selector(_master_password_section_selector("NOT_SET"), timeout=30_000)
    logger.info("The Backup page's notice led to the account's card")


def _goto_landing(page: Page, origin: str, account_id: str) -> None:
    """Open the account's home page.

    Every window shows one account, and a home page lists only that account's
    workspaces and its unlock banner, so the tests name
    the account rather than load ``/`` (which lands on the window's current
    account, the device's on a fresh install). No consent detour: the SPA shows
    the error-reporting consent screen only on its own /consent route, which
    nothing but the Electron shell's cold-start first-window routing opens.
    """
    page.goto(f"{origin}/account/{account_id}/", wait_until="domcontentloaded")


# The snapshot table's per-row Download control (SnapshotTable.ts; the rows
# are newest-first, so the first match is the latest snapshot).
_DOWNLOAD_BUTTON_SELECTOR: Final[str] = 'button:text-is("Download")'


def _read_settled_backups_listing(page: Page, origin: str, agent_id: str) -> str:
    """One backups-page load, waited on until its history fetch settles; returns the body text.

    The page loads its snapshot listing once on mount, and that fetch runs
    restic against the (possibly remote) repository before the route responds
    (imbue-ai/mngr issue 2470). Reloading before it resolves aborts and
    restarts it, so this reads WITHOUT navigating until the "Loading backup
    history..." status leaves. The window is generous against the measured
    ~10s fetch but deliberately well below that route's worst case: if that
    latency ever regresses this fails in minutes rather than hanging.
    """
    page.goto(f"{origin}/workspace/{agent_id}/backups", wait_until="domcontentloaded")
    deadline = time.monotonic() + _STATUS_FETCH_SETTLE_SECONDS
    body_text = page.inner_text("body")
    while time.monotonic() < deadline:
        if "Loading backup history" not in body_text and "Backups" in body_text:
            return body_text
        page.wait_for_timeout(3_000)
        body_text = page.inner_text("body")
    return body_text


def _timed_status_fetch(page: Page, agent_id: str) -> str:
    """Diagnostic: how long one full backups-status fetch takes and what it returns."""
    started = time.monotonic()
    try:
        result = page.evaluate(
            """(aid) => fetch('/api/v1/workspaces/' + aid + '/backups')
                .then((resp) => resp.text().then((body) => ({status: resp.status, body: body.slice(0, 600)})))""",
            agent_id,
        )
    except PlaywrightError as e:
        return f"status fetch failed after {time.monotonic() - started:.0f}s: {e}"
    return f"status fetch took {time.monotonic() - started:.0f}s -> {result}"


def _container_backup_diagnostics(container_name: str) -> str:
    """Tail of the workspace's backup service state, for badge-timeout failures."""
    parts: list[str] = []
    for label, command in (
        ("supervisor", "supervisorctl status host-backup"),
        (
            "events",
            "tail -c 3000 /home/user/.mngr/agents/*/events/backup/events.jsonl 2>/dev/null || echo no-events-file",
        ),
        ("env", "test -f /home/user/workspace/data/.secrets/restic.env && echo env-present || echo env-missing"),
    ):
        result = subprocess.run(
            ["docker", "exec", container_name, "bash", "-lc", command],
            capture_output=True,
            text=True,
            timeout=60,
        )
        parts.append(f"[{label}] {(result.stdout or result.stderr).strip()[:1200]}")
    return " | ".join(parts)


def _wait_for_first_backup_listed(page: Page, origin: str, agent_id: str, container_name: str) -> None:
    """Reload the workspace backups page until its snapshot table lists a completed backup.

    The SPA landing rows carry only an unwired badge slot for backup status
    (LandingPage.ts: "Slot for the backup badge"), so the observable "first
    backup finished" product surface is the /workspace/<id>/backups snapshot
    table gaining its first row.
    """

    def backed_up() -> bool | None:
        body_text = _read_settled_backups_listing(page, origin, agent_id)
        if page.query_selector(_DOWNLOAD_BUTTON_SELECTOR) is not None:
            return True
        logger.info("Backups page for {} has no snapshot rows yet: {!r}", agent_id, " ".join(body_text.split())[:200])
        return None

    try:
        _wait_until(
            f"the backups page to list a completed backup for {agent_id}",
            _FIRST_BACKUP_TIMEOUT_SECONDS,
            backed_up,
        )
    except AssertionError as e:
        try:
            container_state = _container_backup_diagnostics(container_name)
        except (subprocess.SubprocessError, OSError) as diag_error:
            container_state = f"(container diagnostics unavailable: {diag_error})"
        fetch_timing = _timed_status_fetch(page, agent_id)
        raise AssertionError(f"{e}; {container_state}; {fetch_timing}") from None
    logger.info("The backups page lists a completed backup for {}", agent_id)


def _landing_state_snapshot(page: Page) -> str:
    """Best-effort description of what the landing page currently shows (for failures)."""
    try:
        body_text = " ".join(page.inner_text("body").split())[:500]
        agent_ids = page.eval_on_selector_all(
            "[data-agent-id]", "els => els.map(e => e.getAttribute('data-agent-id'))"
        )
        return f"landing cards={agent_ids} body={body_text!r}"
    except PlaywrightError as e:
        return f"(snapshot unavailable: {e})"


def _wait_for_unlock_banner(page: Page, origin: str, account_id: str) -> None:
    def banner_present() -> bool | None:
        _goto_landing(page, origin, account_id)
        return True if page.query_selector("#sync-unlock-banner") is not None else None

    try:
        _wait_until(
            "the sync unlock banner to appear on the landing page", _UNLOCK_BANNER_TIMEOUT_SECONDS, banner_present
        )
    except AssertionError as e:
        raise AssertionError(f"{e}; {_landing_state_snapshot(page)}") from None


def _assert_no_unlock_banner(page: Page, origin: str, account_id: str, why: str) -> None:
    """The account's home page asks for no master password: its extras name no locked account, and it draws no banner."""
    # The banner rides the landing extras, which the page reads as it mounts.
    with page.expect_response(
        lambda response: "/ui/api/create/landing-extras" in response.url, timeout=60_000
    ) as extras:
        _goto_landing(page, origin, account_id)
    assert extras.value.json()["locked_account_emails"] == [], f"{why}; {_landing_state_snapshot(page)}"
    # One beat for the page to draw from that answer.
    page.wait_for_timeout(1_000)
    assert page.query_selector("#sync-unlock-banner") is None, f"{why}; {_landing_state_snapshot(page)}"


def _unlock_via_banner(page: Page, origin: str, account_id: str, password: str, expect_success: bool = True) -> None:
    """Drive the landing unlock banner; asserts the expected outcome.

    The unlock POST runs from the page itself, so both outcomes are awaited
    in place first (navigating away would abort the in-flight request): on
    success the banner unmounts once the reloaded extras drop the locked
    account, on failure its inline alert appears (LandingPage.ts).
    """
    _wait_for_unlock_banner(page, origin, account_id)
    page.fill("#sync-unlock-password", password)
    # The banner is a form: Enter in its field submits it, as its Unlock button does.
    page.press("#sync-unlock-password", "Enter")
    if expect_success:
        page.wait_for_selector("#sync-unlock-banner", state="detached", timeout=60_000)

        def banner_gone() -> bool | None:
            _goto_landing(page, origin, account_id)
            return True if page.query_selector("#sync-unlock-banner") is None else None

        _wait_until("the unlock banner to stay cleared after unlocking", 60, banner_gone)
        logger.info("Unlocked synced workspaces via the banner")
    else:
        page.wait_for_selector('#sync-unlock-banner p[role="alert"]', state="visible", timeout=30_000)
        logger.info("Wrong password was refused by the unlock banner, as expected")


def _assert_remote_row_visible(page: Page, origin: str, account_id: str, agent_id: str) -> None:
    """The workspace renders as a greyed other-device row with a remove control."""

    def remote_row() -> bool | None:
        _goto_landing(page, origin, account_id)
        card = page.query_selector(f'[data-agent-id="{agent_id}"]')
        if card is None:
            return None
        remove_button = card.query_selector('[aria-label="Remove from this list"]')
        return True if remove_button is not None else None

    try:
        _wait_until(f"a remote-device landing row for {agent_id}", 120, remote_row)
    except AssertionError as e:
        raise AssertionError(f"{e}; {_landing_state_snapshot(page)}") from None


def _download_backup_zip(page: Page, origin: str, agent_id: str, dest_dir: Path) -> Path:
    """Click Download on the workspace backups page's snapshot table and return the zip path.

    Electron's content view does not surface Playwright download events over
    CDP (the click lands in the renderer's own blob-save handling), and the
    export is ~100 MB -- far too large to verify through the renderer. So the
    click is the real product action, and the artifact we verify is the file
    the export route itself produced for that click: ``export_zip_path_for_host``
    names it deterministically, and the route streams exactly those bytes to
    the browser. Waiting for it to appear (fresh mtime) proves the click ran
    the whole restore-and-zip path.
    """

    def download_visible() -> bool | None:
        # One settled listing per attempt (the listing only loads on mount,
        # so a fresh navigation is what re-checks for rows). The first
        # Download is the newest snapshot.
        _read_settled_backups_listing(page, origin, agent_id)
        return True if page.query_selector(_DOWNLOAD_BUTTON_SELECTOR) is not None else None

    _wait_until(
        f"the backup Download control for {agent_id} on the backups page",
        _DOWNLOAD_LINK_TIMEOUT_SECONDS,
        download_visible,
    )

    # The route keys the zip by the workspace's host id, falling back to the
    # agent id when local discovery does not know the workspace -- which is
    # exactly this (post-wipe, remote-record) case. Accept either name.
    candidate_paths = (export_zip_path_for_host(agent_id), *sorted(_EXPORT_ZIP_DIR.glob("minds-backup-export-*.zip")))
    stale_mtimes = {path: path.stat().st_mtime for path in candidate_paths if path.exists()}
    clicked_at = time.time()
    page.click(_DOWNLOAD_BUTTON_SELECTOR)
    logger.info("Clicked the backup Download control for {} on the backups page", agent_id)

    def exported() -> Path | None:
        for path in (export_zip_path_for_host(agent_id), *_EXPORT_ZIP_DIR.glob("minds-backup-export-*.zip")):
            if not path.exists():
                continue
            stats = path.stat()
            if stats.st_mtime <= stale_mtimes.get(path, 0.0) or stats.st_mtime < clicked_at - 5:
                continue
            # The route builds the zip before streaming it, but guard against
            # reading one still being written: require a stable, non-zero size.
            first_size = stats.st_size
            page.wait_for_timeout(2_000)
            if first_size > 0 and path.stat().st_size == first_size:
                return path
        return None

    zip_path = _wait_until(f"the export route to produce a backup zip for {agent_id}", 300, exported)
    saved_path = dest_dir / f"{agent_id}-backup.zip"
    shutil.copyfile(zip_path, saved_path)
    logger.info("Backup export produced {} ({} bytes)", zip_path, saved_path.stat().st_size)
    return saved_path


def _assert_zip_contains_sentinel(zip_path: Path, sentinel_content: str) -> None:
    with zipfile.ZipFile(zip_path) as archive:
        matches = [name for name in archive.namelist() if name.endswith(_SENTINEL_FILENAME)]
        assert matches, (
            f"The restored backup zip has no {_SENTINEL_FILENAME}; first entries: {archive.namelist()[:40]}"
        )
        restored = archive.read(matches[0]).decode("utf-8")
        assert restored == sentinel_content, (
            f"The restored sentinel does not match: {restored!r} != {sentinel_content!r}"
        )


# The tests


@pytest.mark.minds_snapshot_resume
@pytest.mark.flaky
@pytest.mark.docker
@pytest.mark.rsync
# ~3x the measured 5-minute runtime, and strictly below offload's
# test_timeout_secs so an overrun fails INSIDE pytest (junit + failure
# diagnostics survive) instead of being killed by the sandbox.
# func_only=False covers fixture time too (the config default exempts it).
@pytest.mark.timeout(900, func_only=False)
def test_amnesia_and_recover_full_lifecycle_via_electron(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sync_e2e_env: SyncE2EEnv,
    sync_e2e_account: SyncE2EAccount,
    snapshot_sandbox_dockerd: None,
    xvfb_display: str,
) -> None:
    """Total machine loss and recovery, end to end through the product.

    Create a local docker workspace, sign in, and configure imbue-cloud backups
    (real R2 bucket + restic repo). The account has no master password, so the
    workspace's Backup page says its backups can be restored from this
    computer only, and its record carries no secrets. Follow the notice's link
    to the account's card, set a master password there, and let backups + sync
    converge. Then simulate losing the machine (quit the app, delete the
    entire local data root and mngr host dir, remove the docker containers),
    reinstall (fresh app), sign back in, unlock with the master password via
    the landing banner, and download the old workspace's backup from its
    Backups page (per-snapshot Download) -- verifying a sentinel file
    round-tripped byte-for-byte through R2.
    """
    runtime = _prepare_runtime(tmp_path, monkeypatch, sync_e2e_env)
    # The landing badge's status listing and the backup export both run restic
    # from the sandbox host (not the workspace container), and the snapshot
    # image carries no restic binary.
    _ensure_restic_on_sandbox_host(tmp_path, monkeypatch)
    master_password = f"master-{get_short_random_string()}"
    sentinel_content = f"sync-e2e sentinel {get_short_random_string()}\n"

    try:
        agent_id = _create_unassociated_workspace(runtime)
        container_name = _workspace_container_name(runtime)
        _write_sentinel_in_container(container_name, sentinel_content)

        with electron_app_session(runtime.template_path, find_free_port(), runtime.host_config_root) as (
            _browser,
            page,
        ):
            origin = _sign_in_headless(runtime, page, sync_e2e_account)
            _associate_workspace_via_ui(page, origin, agent_id, sync_e2e_account.email)
            _configure_backups_via_app(page, origin, agent_id, "IMBUE_CLOUD")
            # With no master password, a workspace on this computer keeps its backup credentials here.
            _follow_backup_notice_to_account_card(page, origin, agent_id)
            unprotected_record = _wait_for_synced_record(
                runtime, sync_e2e_account, agent_id, _SYNC_CONVERGENCE_TIMEOUT_SECONDS
            )
            assert unprotected_record.encrypted_secrets is None, (
                "A record of a workspace that is not on Imbue Cloud must carry no secrets without a master password"
            )
            assert runtime.connector.get_key_bundle(sync_e2e_account.access_token) is None
            _set_master_password_on_open_card(page, master_password)
            _wait_for_first_backup_listed(page, origin, agent_id, container_name)

        # Convergence gates before pulling the plug: the record's secrets and
        # the wrapped key are on the server (read-only connector waits).
        record = _wait_for_synced_secrets(runtime, sync_e2e_account, agent_id, _SYNC_CONVERGENCE_TIMEOUT_SECONDS)
        bundle = _wait_for_bundle(runtime, sync_e2e_account, _SYNC_CONVERGENCE_TIMEOUT_SECONDS)
        _unwrapped_dek(bundle, master_password)
        logger.info("Converged: record revision {} with secrets, bundle present; wiping the install", record.revision)

        _wipe_local_install(runtime)

        with electron_app_session(runtime.template_path, find_free_port(), runtime.host_config_root) as (
            _browser,
            page,
        ):
            origin = _sign_in_headless(runtime, page, sync_e2e_account)
            _unlock_via_banner(
                page, origin, sync_e2e_account.user_id, f"wrong-{master_password}", expect_success=False
            )
            _unlock_via_banner(page, origin, sync_e2e_account.user_id, master_password)
            _assert_remote_row_visible(page, origin, sync_e2e_account.user_id, agent_id)
            zip_path = _download_backup_zip(page, origin, agent_id, tmp_path)

        _assert_zip_contains_sentinel(zip_path, sentinel_content)
    finally:
        _destroy_test_containers_best_effort(runtime)
        _destroy_account_buckets_best_effort(runtime, sync_e2e_account)


@pytest.mark.minds_snapshot_resume
@pytest.mark.flaky
@pytest.mark.docker
@pytest.mark.rsync
@pytest.mark.timeout(900, func_only=False)
def test_legacy_association_files_migrate_into_synced_records(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sync_e2e_env: SyncE2EEnv,
    sync_e2e_account: SyncE2EAccount,
    snapshot_sandbox_dockerd: None,
    xvfb_display: str,
) -> None:
    """A pre-sync install's association file converts into a server record on first sign-in, and nothing else does.

    Fabricates the legacy layout (``workspace_associations.json`` naming a
    real local workspace, ``backup_password`` + ``backup_password_hash``, and
    a canonical restic env) before the app starts; then signs in and asserts
    the one-time migration pushed a record for the workspace, retired every
    legacy file with the ``.pre-sync`` suffix, and settled (no revision
    churn). The legacy password is not carried over: the account has no
    master password afterwards, so the connector holds no key bundle, the
    record of this workspace (which is not on Imbue Cloud) carries no
    secrets, the account's card says so, and a fresh install is asked for no
    password at all.
    """
    runtime = _prepare_runtime(tmp_path, monkeypatch, sync_e2e_env)
    legacy_password = f"legacy-{get_short_random_string()}"

    try:
        agent_id = _create_unassociated_workspace(runtime)

        # Fabricate the pre-sync generation's on-disk state (setup, pre-start).
        runtime.state_root.mkdir(parents=True, exist_ok=True)
        (runtime.state_root / "workspace_associations.json").write_text(
            json.dumps({sync_e2e_account.user_id: [agent_id]})
        )
        (runtime.state_root / "backup_password").write_text(legacy_password + "\n")
        (runtime.state_root / "backup_password_hash").write_text(PasswordHasher().hash(legacy_password))
        backup_envs_dir = runtime.state_root / "backup_envs"
        backup_envs_dir.mkdir(parents=True, exist_ok=True)
        (backup_envs_dir / f"{agent_id}.env").write_text(
            f"RESTIC_REPOSITORY={tmp_path / 'legacy-repo'}\nRESTIC_PASSWORD=ws-{get_short_random_string()}\n"
        )

        with electron_app_session(runtime.template_path, find_free_port(), runtime.host_config_root) as (
            _browser,
            page,
        ):
            origin = _sign_in_headless(runtime, page, sync_e2e_account)

            record = _wait_for_synced_record(runtime, sync_e2e_account, agent_id, _SYNC_CONVERGENCE_TIMEOUT_SECONDS)

            # The legacy files were retired, not deleted.
            assert not (runtime.state_root / "workspace_associations.json").exists()
            assert (runtime.state_root / "workspace_associations.json.pre-sync").exists()
            assert not (runtime.state_root / "backup_password").exists()
            assert (runtime.state_root / "backup_password.pre-sync").exists()
            assert not (runtime.state_root / "backup_password_hash").exists()
            assert (runtime.state_root / "backup_password_hash.pre-sync").exists()

            # The workspace shows as associated in the real settings UI: the
            # Owner section renders the linked state (never the associate
            # prompt) once the migration landed. Polled, not asserted on the
            # first paint: the SPA fills `#account-section` only after its
            # asynchronous options fetch resolves.
            def migration_shown_as_linked() -> bool | None:
                page.goto(_owner_section_url(origin, agent_id), wait_until="domcontentloaded")
                section_text = _account_section_text(page)
                if "Linked to" in section_text and sync_e2e_account.email in section_text:
                    return True
                return None

            _wait_until(
                f"the Owner section to show {sync_e2e_account.email} as linked post-migration",
                60,
                migration_shown_as_linked,
            )
            assert "Link to" not in page.inner_text("#account-section"), (
                "The associate prompt should be gone post-migration"
            )

            # No master password was made from the legacy one: the card offers to set a first one.
            _open_master_password_section(page, origin, sync_e2e_account.user_id, "NOT_SET")
            assert "Your account has no master password." in page.inner_text(_MASTER_PASSWORD_SECTION_SELECTOR)
            assert page.query_selector("#master-password-set-form") is not None

            # Reconcile settles: the revision must not creep while we watch.
            settled_revision = record.revision
            threading.Event().wait(timeout=_REVISION_QUIET_SECONDS)
            record_after = _record_for_agent(runtime, sync_e2e_account, agent_id)
            assert record_after is not None
            assert record_after.revision == settled_revision, (
                f"Revision churn after migration: {settled_revision} -> {record_after.revision}"
            )
            assert record_after.encrypted_secrets is None, (
                "A record of a workspace that is not on Imbue Cloud must carry no secrets without a master password"
            )
            assert runtime.connector.get_key_bundle(sync_e2e_account.access_token) is None, (
                "The legacy password must not become the account's master password"
            )

        # With no master password, a fresh install opens the account with no question asked.
        _wipe_local_install(runtime)
        with electron_app_session(runtime.template_path, find_free_port(), runtime.host_config_root) as (
            _browser,
            page,
        ):
            origin = _sign_in_headless(runtime, page, sync_e2e_account)
            _assert_remote_row_visible(page, origin, sync_e2e_account.user_id, agent_id)
            _assert_no_unlock_banner(
                page,
                origin,
                sync_e2e_account.user_id,
                "An account with no master password must not be asked for one on a new device",
            )
    finally:
        _destroy_test_containers_best_effort(runtime)


@pytest.mark.minds_snapshot_resume
@pytest.mark.docker
@pytest.mark.rsync
@pytest.mark.timeout(900, func_only=False)
def test_master_password_lifecycle_sets_changes_and_holds_while_it_protects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sync_e2e_env: SyncE2EEnv,
    sync_e2e_account: SyncE2EAccount,
    snapshot_sandbox_dockerd: None,
    xvfb_display: str,
) -> None:
    """The master password's whole lifecycle against the real connector, through the account's card.

    A workspace on this computer syncs no secrets while its account has no
    master password. Setting P1 from the card stores a key bundle and fills
    the record's secrets; changing to P2 wraps the SAME key (the server's
    secrets blob is byte-identical, P1 stops unwrapping); and the card then
    holds Remove, listing the workspace, because the record carries what only
    a master password may protect. A fresh install then unlocks with P2 via
    the landing banner.

    Backups use the API_KEY provider against a local restic repository --
    password mechanics are independent of the storage backend, and this keeps
    the test off the R2 budget.
    """
    runtime = _prepare_runtime(tmp_path, monkeypatch, sync_e2e_env)
    _ensure_restic_on_sandbox_host(tmp_path, monkeypatch)
    password_one = f"first-{get_short_random_string()}"
    password_two = f"second-{get_short_random_string()}"

    try:
        agent_id = _create_unassociated_workspace(runtime)

        with electron_app_session(runtime.template_path, find_free_port(), runtime.host_config_root) as (
            _browser,
            page,
        ):
            origin = _sign_in_headless(runtime, page, sync_e2e_account)
            _associate_workspace_via_ui(page, origin, agent_id, sync_e2e_account.email)
            _configure_backups_via_app(
                page, origin, agent_id, "API_KEY", api_key_env=f"RESTIC_REPOSITORY={tmp_path / 'pw-repo'}"
            )
            _set_master_password_via_account_card(page, origin, sync_e2e_account.user_id, password_one)

            record_one = _wait_for_synced_secrets(
                runtime, sync_e2e_account, agent_id, _SYNC_CONVERGENCE_TIMEOUT_SECONDS
            )
            bundle_one = _wait_for_bundle(runtime, sync_e2e_account, _SYNC_CONVERGENCE_TIMEOUT_SECONDS)
            dek = _unwrapped_dek(bundle_one, password_one)

            # P1 -> P2 is a rewrap: P1 stops unwrapping, P2 unwraps the SAME DEK.
            _change_master_password_via_account_card(page, origin, sync_e2e_account.user_id, password_two)
            bundle_two = _wait_for_rewrapped_bundle(
                runtime, sync_e2e_account, bundle_one.wrapped_dek, _SYNC_CONVERGENCE_TIMEOUT_SECONDS
            )
            assert _unwrapped_dek(bundle_two, password_two) == dek
            with pytest.raises(SecretWrappingError):
                _unwrapped_dek(bundle_two, password_one)

            # A rewrap re-wraps the account key bundle only; it never writes the
            # workspace record (push_all_secrets skips rows that already carry
            # secrets). So, with no ordering and no revision count: the secrets and
            # identity are exactly as before; the metadata and revision the
            # background reconcile may still be moving are simply not read.
            record_two = _record_for_agent(runtime, sync_e2e_account, agent_id)
            assert record_two is not None
            assert record_two.encrypted_secrets == record_one.encrypted_secrets, (
                "A password rewrap must not rewrite the synced secrets blob"
            )
            assert (record_two.host_id, record_two.state, record_two.record_format) == (
                record_one.host_id,
                record_one.state,
                record_one.record_format,
            ), "A password rewrap must not change the record's identity or lifecycle"

            # The record holds what only a master password may protect, so the card holds Remove and says why.
            blocked_text = _removal_blocked_text(page, origin, sync_e2e_account.user_id)
            assert "The master password protects these, so it cannot be removed" in blocked_text, blocked_text
            assert record_one.display_name in blocked_text, blocked_text
            assert page.is_disabled("#master-password-remove-btn"), (
                "Remove must be held while the workspace's record carries its backup credentials"
            )
            assert runtime.connector.get_key_bundle(sync_e2e_account.access_token) is not None
            # This device holds the key throughout: the landing shows no unlock banner.
            _assert_no_unlock_banner(
                page,
                origin,
                sync_e2e_account.user_id,
                "Changing the password must not lock the device that holds the key",
            )

        # A fresh install (machine loss) unlocks with the final password.
        _wipe_local_install(runtime)
        with electron_app_session(runtime.template_path, find_free_port(), runtime.host_config_root) as (
            _browser,
            page,
        ):
            origin = _sign_in_headless(runtime, page, sync_e2e_account)
            _unlock_via_banner(page, origin, sync_e2e_account.user_id, password_two)
            _assert_remote_row_visible(page, origin, sync_e2e_account.user_id, agent_id)
    finally:
        _destroy_test_containers_best_effort(runtime)


def _initialize_mngr_profile_and_sign_in(
    mngr_host_dir: Path, mngr_prefix: str, sync_e2e_env: SyncE2EEnv, account: SyncE2EAccount
) -> None:
    """Create a private mngr profile in ``mngr_host_dir`` and sign the account into it headlessly.

    The plugin's session store lives under the profile, which mngr creates on
    its first invocation (``config list`` is the cheapest one: no provider
    discovery). Both run from ``$HOME`` like the app's own ``mngr imbue_cloud``
    subprocesses, so no project config (and no pytest config guard) is involved.
    """
    for args in (
        ["config", "list"],
        _auth_signin_args(account.email, account.password.get_secret_value(), sync_e2e_env.connector_url),
    ):
        result = _run_mngr_for_profile(
            args,
            mngr_host_dir=mngr_host_dir,
            mngr_prefix=mngr_prefix,
            cwd=Path.home(),
            timeout=_SIGN_IN_TIMEOUT_SECONDS,
        )
        assert result.returncode == 0, (
            f"mngr {args[0]} {args[1]} failed (exit {result.returncode}): "
            f"{result.stderr.strip() or result.stdout.strip()}"
        )


@contextmanager
def _initialized_mngr_caller() -> Generator[MngrCaller, None, None]:
    """An initialized ``MngrCaller`` that is stopped on exit.

    Every call leaves a replacement warm ``mngr`` process idle on its socket,
    and only ``stop`` closes that socket; without it the concurrency group's
    exit waits its full timeout for the process and then fails.
    """
    mngr_caller = MngrCaller()
    with ConcurrencyGroup(name="connection-sync-e2e") as concurrency_group:
        mngr_caller.initialize(concurrency_group)
        try:
            yield mngr_caller
        finally:
            mngr_caller.stop()


@pytest.mark.minds_snapshot_resume
@pytest.mark.timeout(600, func_only=False)
def test_cloud_connection_syncs_across_devices(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sync_e2e_env: SyncE2EEnv,
    sync_e2e_account: SyncE2EAccount,
) -> None:
    """A cloud connection added on one device reaches another through the real connector.

    Two ``ConnectionStore`` instances over separate data dirs (replica + key
    store) play the two devices; they share one signed-in plugin session in a
    private mngr host dir, since what is under test is the document replica,
    not session isolation. Device A adds and pushes a Modal connection; the
    connector holds only ciphertext; device B (unlocked with the same key
    bundle) pulls and decrypts it; device B's delete tombstones the document
    on the connector and device A's next pull drops the row.
    """
    configure_logging()
    mngr_host_dir = tmp_path / "mngr_host_dir"
    mngr_prefix = f"e2e{get_short_random_string()}"
    # The warm mngr process the stores' CLI wrapper spawns inherits this env.
    monkeypatch.setenv("MNGR_HOST_DIR", str(mngr_host_dir))
    monkeypatch.setenv("MNGR_PREFIX", mngr_prefix)
    _initialize_mngr_profile_and_sign_in(mngr_host_dir, mngr_prefix, sync_e2e_env, sync_e2e_account)

    user_id = sync_e2e_account.user_id
    email = sync_e2e_account.email
    password = SecretStr(f"pw-{get_short_random_string()}")
    token_id = f"ak-e2e-{get_short_random_string()}"
    token_secret = SecretStr(f"as-e2e-{get_short_random_string()}")
    credentials = ConnectionCredentials(token_id=token_id, token_secret=token_secret)
    connection_id = ConnectionId.generate()
    paths_a = InstallationPaths(data_dir=tmp_path / "device-a")
    paths_b = InstallationPaths(data_dir=tmp_path / "device-b")
    connector = ImbueCloudConnectorClient(base_url=AnyUrl(sync_e2e_env.connector_url))

    with _initialized_mngr_caller() as mngr_caller:
        cli = ImbueCloudCli(mngr_caller=mngr_caller, connector_url=AnyUrl(sync_e2e_env.connector_url))
        # Device A sets the account's master password, which the connector must hold
        # before it takes a connection's credentials; device B enters it.
        set_master_password(
            _record_store_of_device(cli, paths_a, "device-a"), MngrCliBackendResolver(), user_id, email, password
        )
        unlock_with_master_password(_record_store_of_device(cli, paths_b, "device-b"), user_id, email, password)
        store_a = ConnectionStore(paths=paths_a, cli=cli, device_label="device-a")
        store_b = ConnectionStore(paths=paths_b, cli=cli, device_label="device-b")

        store_a.add_connection(
            user_id,
            connection_id,
            ConnectionBackend.MODAL,
            alias="e2e modal",
            identifier=token_id,
            placement={},
            credentials=credentials,
        )
        pushed = store_a.push_connection(user_id, email, str(connection_id))
        assert pushed.revision >= 1
        assert not pushed.is_dirty

        # The connector holds the metadata in the clear and the credentials only as ciphertext.
        documents = connector.list_sync_documents(sync_e2e_account.access_token, CONNECTION_DOCUMENT_KIND)
        assert [document.doc_id for document in documents] == [str(connection_id)]
        stored = documents[0]
        assert stored.state == CONNECTION_STATE_ACTIVE
        assert stored.revision == pushed.revision
        assert stored.metadata["alias"] == "e2e modal"
        assert stored.metadata["backend"] == "modal"
        assert stored.encrypted_payload is not None
        assert token_secret.get_secret_value() not in stored.encrypted_payload

        # Device B pulls the row and decrypts it under the shared key.
        outcome_b = store_b.pull(user_id, email)
        assert outcome_b.is_reached
        assert outcome_b.is_changed
        (record_b,) = store_b.list_active_connections(user_id)
        assert record_b.revision == pushed.revision
        decrypted = store_b.decrypt_credentials(user_id, record_b)
        assert decrypted is not None
        assert decrypted.to_plaintext_dict() == credentials.to_plaintext_dict()
        view = store_b.view_for(user_id, record_b)
        assert view is not None
        assert view.instance_name == provider_instance_name_for_connection(ConnectionBackend.MODAL, connection_id)
        assert view.alias == "e2e modal"

        # Device B deletes: the connector keeps a payload-less tombstone, device A drops the row.
        store_b.remove_connection(user_id, email, str(connection_id))
        assert store_b.list_connections(user_id) == []
        tombstones = connector.list_sync_documents(sync_e2e_account.access_token, CONNECTION_DOCUMENT_KIND)
        assert [(document.doc_id, document.state, document.encrypted_payload) for document in tombstones] == [
            (str(connection_id), CONNECTION_STATE_DELETED, None)
        ]
        outcome_a = store_a.pull(user_id, email)
        assert outcome_a.is_reached
        assert outcome_a.is_changed
        assert store_a.list_connections(user_id) == []


def _record_store_of_device(cli: ImbueCloudCli, paths: InstallationPaths, device_label: str) -> WorkspaceRecordStore:
    """The record store of a device that hosts no workspace, which holds the account's key files."""
    return WorkspaceRecordStore(paths=paths, cli=cli, device_id=DeviceId.generate(), device_label=device_label)


# One Playwright wait per poll of the account's providers; the timeout counts as
# transient so _wait_until keeps polling until the sync convergence deadline.
_PROVIDER_ROW_WAIT_SECONDS: Final[int] = 5


def _wait_for_connection_in_account_settings(page: Page, origin: str, account_id: str, instance_name: str) -> str:
    """Open the account's providers in Settings and wait for the connection's row; returns the row's text."""
    page.goto(_account_card_url(origin, account_id), wait_until="domcontentloaded")

    def connection_row() -> str | None:
        row = page.wait_for_selector(
            f'#account-providers [data-connection-instance="{instance_name}"]',
            timeout=_PROVIDER_ROW_WAIT_SECONDS * 1000,
        )
        return row.inner_text() if row is not None else None

    try:
        return _wait_until(
            f"the connection {instance_name} to appear among the account's providers",
            _SYNC_CONVERGENCE_TIMEOUT_SECONDS,
            connection_row,
        )
    except AssertionError as e:
        raise AssertionError(f"{e}; {_settings_state_snapshot(page)}") from None


def _settings_state_snapshot(page: Page) -> str:
    """Best-effort description of what Settings currently shows (for failures)."""
    try:
        return f"settings body={' '.join(page.inner_text('body').split())[:500]!r}"
    except PlaywrightError as e:
        return f"(snapshot unavailable: {e})"


def _wait_for_device_provider_ok(page: Page, origin: str, account_id: str, provider_name: str) -> str:
    """Wait for Settings' This computer section to report ``provider_name`` as OK; returns the row's text.

    Discovery reaches the device provider through its CLI, so this also pins
    the test's docker use to its own call window for the resource guard.
    """
    page.goto(_this_computer_url(origin, account_id), wait_until="domcontentloaded")

    def provider_row() -> str | None:
        row = page.query_selector(f'#computer-providers [data-provider-name="{provider_name}"]')
        if row is None:
            return None
        text = row.inner_text()
        return text if "OK" in text else None

    return _wait_until(
        f"the {provider_name} device provider to report OK under This computer",
        _SYNC_CONVERGENCE_TIMEOUT_SECONDS,
        provider_row,
    )


def _read_provider_block(mngr_host_dir: Path, instance_name: str) -> dict[str, object] | None:
    """The ``[providers.<instance>]`` block of the app's active mngr profile, or None until it is written."""
    profile_dir = read_active_profile_dir(mngr_host_dir)
    if profile_dir is None or not (profile_dir / "settings.toml").is_file():
        return None
    providers = tomllib.loads((profile_dir / "settings.toml").read_text()).get("providers", {})
    block = providers.get(instance_name)
    return dict(block) if isinstance(block, dict) else None


@pytest.mark.minds_snapshot_resume
@pytest.mark.docker
@pytest.mark.timeout(900, func_only=False)
def test_cloud_connection_added_on_one_device_reaches_the_app_on_another(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sync_e2e_env: SyncE2EEnv,
    sync_e2e_account: SyncE2EAccount,
    snapshot_sandbox_dockerd: None,
    xvfb_display: str,
) -> None:
    """A cloud connection added on one device reaches the app on another, end to end through the real app.

    Device A (store-level, its own mngr profile) sets the master password and
    pushes a Modal connection under the account. Device B is the real Electron
    app on a fresh install: it signs in, its Account tab lists the connection
    among the account's providers (locked), This computer lists the docker
    provider, it unlocks from the account's card, and then its mngr profile
    carries the connection's provider block and ``mngr list`` on that profile
    names the instance. The
    token is fake, so discovery reports the instance as errored (not
    authorized) rather than healthy; what is under test is that the
    connection reached the other device and became a provider there.
    """
    runtime = _prepare_runtime(tmp_path, monkeypatch, sync_e2e_env)
    user_id = sync_e2e_account.user_id
    email = sync_e2e_account.email
    master_password = f"pw-{get_short_random_string()}"
    connection_id = ConnectionId.generate()
    instance_name = provider_instance_name_for_connection(ConnectionBackend.MODAL, connection_id)
    alias = f"e2e modal {get_short_random_string()}"

    # Device A: a private mngr profile signed into the account; the env
    # overrides are scoped so the app below resolves its own host dir.
    with monkeypatch.context() as device_a_env:
        mngr_host_dir_a = tmp_path / "device-a-mngr"
        mngr_prefix_a = f"e2ea{get_short_random_string()}"
        device_a_env.setenv("MNGR_HOST_DIR", str(mngr_host_dir_a))
        device_a_env.setenv("MNGR_PREFIX", mngr_prefix_a)
        _initialize_mngr_profile_and_sign_in(mngr_host_dir_a, mngr_prefix_a, sync_e2e_env, sync_e2e_account)
        paths_a = InstallationPaths(data_dir=tmp_path / "device-a")
        with _initialized_mngr_caller() as mngr_caller:
            cli_a = ImbueCloudCli(mngr_caller=mngr_caller, connector_url=AnyUrl(sync_e2e_env.connector_url))
            set_master_password(
                _record_store_of_device(cli_a, paths_a, "device-a"),
                MngrCliBackendResolver(),
                user_id,
                email,
                SecretStr(master_password),
            )
            store_a = ConnectionStore(paths=paths_a, cli=cli_a, device_label="device-a")
            store_a.add_connection(
                user_id,
                connection_id,
                ConnectionBackend.MODAL,
                alias=alias,
                identifier="ak-e…fake",
                placement={},
                credentials=ConnectionCredentials(
                    token_id=f"ak-e2e-{get_short_random_string()}",
                    token_secret=SecretStr(f"as-e2e-{get_short_random_string()}"),
                ),
            )
            pushed = store_a.push_connection(user_id, email, str(connection_id))
            assert pushed.revision >= 1

    # Device B: the real app on a fresh install.
    with electron_app_session(runtime.template_path, find_free_port(), runtime.host_config_root) as (
        _browser,
        page,
    ):
        origin = _sign_in_headless(runtime, page, sync_e2e_account)

        # The connection reaches the account's providers (locked: no DEK here yet)
        # before the unlock, the order a real user sees: the unlock banner only
        # appears once the pulled connection marks the account locked on this device.
        row_text = _wait_for_connection_in_account_settings(page, origin, user_id, instance_name)
        assert alias in row_text
        assert "Modal" in row_text
        # This computer lists its docker provider, whichever account the window is for.
        _wait_for_device_provider_ok(page, origin, user_id, "docker")
        _unlock_via_account_card(page, origin, user_id, master_password)

        mngr_host_dir_b = mngr_host_dir_for(runtime.root_name)
        block = _wait_until(
            f"the {instance_name} provider block in the app's mngr profile",
            _SYNC_CONVERGENCE_TIMEOUT_SECONDS,
            lambda: _read_provider_block(mngr_host_dir_b, instance_name),
        )
        assert block["backend"] == "modal"
        assert block["user_id"] == instance_name.removeprefix("modal_")
        listing = _run_mngr_for_profile(
            ["list", "--provider", instance_name, "--format", "json"],
            mngr_host_dir=mngr_host_dir_b,
            mngr_prefix=runtime.mngr_prefix,
            cwd=runtime.host_config_root,
            timeout=_STATUS_FETCH_SETTLE_SECONDS,
        )
        # The fake token cannot authenticate, so the listing may fail; either way
        # mngr resolved the instance from the materialized block (an unknown
        # provider is refused before any Modal call, with a different message).
        combined = listing.stdout + listing.stderr
        assert "Unknown provider" not in combined and "unknown provider" not in combined, combined
        assert listing.returncode == 0 or instance_name in combined, combined
