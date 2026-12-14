"""Project-level conftest for minds.

When running tests from apps/minds/, this conftest provides the common pytest hooks
that would otherwise come from the monorepo root conftest.py (which is not discovered
when pytest runs from a subdirectory).

When running from the monorepo root, the root conftest.py registers the hooks first,
and this file's register_conftest_hooks() call is a no-op (guarded by a module-level flag).

Also registers the shared plugin test fixtures so tests get the standard autouse
isolation (HOME, MNGR_HOST_DIR, MNGR_PREFIX, MNGR_ROOT_NAME pointed at per-test temp
values, tmux server isolation). The MNGR_PREFIX the shared fixture picks by default
is `mngr_<hex>-`, which the Modal backend guard rejects (it only accepts underscore-
prefixed env names beginning with `mngr_test-`); minds tests spawn real mngr
subprocesses that may create Modal envs, so the `mngr_test_prefix` fixture is
overridden here to produce the `mngr_test-YYYY-MM-DD-HH-MM-SS-` format that the
backend guard AND the CI cleanup script (cleanup_old_modal_test_environments.py)
both recognize.
"""

import os
import subprocess
from collections.abc import Iterator
from collections.abc import Mapping
from pathlib import Path
from uuid import uuid4

import httpx2
import pytest
from loguru import logger
from playwright.sync_api import sync_playwright
from pydantic import AnyUrl
from pydantic import SecretStr

from imbue.imbue_common.conftest_hooks import register_conftest_hooks
from imbue.imbue_common.conftest_hooks import register_marker
from imbue.imbue_common.primitives import NonEmptyStr
from imbue.imbue_common.profiling import disable
from imbue.imbue_common.profiling import enable_collector
from imbue.imbue_common.profiling import enable_writer
from imbue.minds.bootstrap import STUDIO_ROOTS_OVERRIDE_ENV_VAR
from imbue.minds.deployment_tests.helpers import create_verified_user_via_admin_api
from imbue.minds.deployment_tests.helpers import delete_user_via_admin_api
from imbue.minds.desktop_client.e2e_workspace_runner import SignInOnFirstRunProviderPage
from imbue.minds.desktop_client.latchkey.local_doorway import DOORWAY_BINARY_ENV_VAR
from imbue.minds.desktop_client.latchkey.local_doorway import DOORWAY_MACHINE_PACKAGE_DIRECTORY_ENV_VAR
from imbue.minds.testing import RELEASE_E2E_ENV
from imbue.minds.testing import RELEASE_E2E_POOL_REF_ENV
from imbue.minds.testing import RELEASE_E2E_POOL_REGION_ENV
from imbue.minds.testing import RELEASE_E2E_POOL_REPO_URL_ENV
from imbue.minds.testing import ReleaseE2EPool
from imbue.minds.testing import RunningWorkspaceContainer
from imbue.minds.testing import SYNC_E2E_CONNECTOR_URL_ENV
from imbue.minds.testing import SYNC_E2E_LITELLM_URL_ENV
from imbue.minds.testing import SYNC_E2E_SUPERTOKENS_API_KEY_ENV
from imbue.minds.testing import SYNC_E2E_SUPERTOKENS_URI_ENV
from imbue.minds.testing import SyncE2EAccount
from imbue.minds.testing import SyncE2EEnv
from imbue.minds.testing import WebSession
from imbue.minds.testing import WebWorkspace
from imbue.minds.testing import create_workspace_from_web
from imbue.minds.testing import destroy_web_workspace_best_effort
from imbue.minds.testing import resume_snapshot_workspace
from imbue.minds.testing import signed_in_web_session
from imbue.minds.utils.snapshot_container_states_testing import DockerContainerState
from imbue.minds.utils.snapshot_container_states_testing import read_snapshot_container_states
from imbue.minds.utils.snapshot_container_states_testing import record_snapshot_container_states
from imbue.mngr.utils.logging import suppress_warnings
from imbue.mngr.utils.plugin_testing import register_plugin_test_fixtures
from imbue.mngr.utils.testing import generate_test_environment_name
from imbue.mngr.utils.testing import get_short_random_string
from imbue.resource_guards.resource_guards import fixture_uses_resources

# Point ``MINDS_RESTIC_BINARY`` at the bundled ``resources/restic/restic``
# binary so restic_cli tests don't require a system-wide restic install.
# Mirrors what Electron's backend.js does at runtime: an Imbue Studio end user --
# or a dev running tests -- should never have to ``brew install restic``.
# Run unconditionally before any test module is imported; restic_cli.py
# reads the env var lazily, so a late-setting fixture would also work,
# but doing it here is one line and matches how the runtime flows.
#
# If ``resources/restic/restic`` doesn't exist (``pnpm build`` hasn't run),
# leave the env var unset -- ensure_restic_available() then raises a
# message that points at the right fix.
_BUNDLED_RESTIC = Path(__file__).parent / "resources" / "restic" / "restic"
if _BUNDLED_RESTIC.exists() and "MINDS_RESTIC_BINARY" not in os.environ:
    os.environ["MINDS_RESTIC_BINARY"] = str(_BUNDLED_RESTIC)

# Likewise point the pre-baked-image tools at their bundled binaries so lima_image
# tests do not need a system-wide desync. It is left unset
# when its binary isn't staged (``pnpm build`` / the download hasn't run), so the
# caller falls back to a PATH lookup.
_BUNDLED_DESYNC = Path(__file__).parent / "resources" / "desync" / "desync"
if _BUNDLED_DESYNC.exists() and "MINDS_DESYNC_BINARY" not in os.environ:
    os.environ["MINDS_DESYNC_BINARY"] = str(_BUNDLED_DESYNC)

suppress_warnings()
register_marker(
    "minds_deployment: tests that exercise the minds deploy process itself by minting their own "
    "ephemeral CI env. Driven by `just minds-test-deployment`; never collected by the standard "
    "CI test runs or `just test-quick`."
)
register_marker(
    "minds_services: tests that exercise the deployed services of a pre-stood-up shared CI env. "
    "Driven by `just minds-test-deployment`; never collected by the standard CI test runs or "
    "`just test-quick`."
)
register_marker(
    "minds_snapshot_resume: tests that run in a sandbox booted from a Modal snapshot produced by "
    "`scripts/snapshot_minds_e2e_state.py` (a stopped DEFAULT_WORKSPACE_TEMPLATE workspace Docker container already on "
    "disk, plus a warm Electron/Playwright/Xvfb/Docker toolchain). Includes both the resume "
    "sanity checks (against the baked workspace) and the Electron-driven create+chat test (which "
    "drives the warm toolchain to create a fresh workspace). Run only via "
    "`just test-offload-minds-snapshot <image-id>` -- explicitly excluded from every other "
    "offload run because they need the snapshot's pre-baked state."
)
register_conftest_hooks(globals())
register_plugin_test_fixtures(globals())


@pytest.fixture(autouse=True)
def isolated_minds_data_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point this test's three minds roots (state / cache / logs) at a directory of its own.

    `setup_test_mngr_env` already redirects HOME, so this is not what keeps a test off real user
    data; it is what gives every test the same three roots under one collectable directory,
    rather than whichever layout the host platform resolves. Autouse because `mngr_host_dir_for`
    reaches almost every test through `apply_bootstrap`.
    """
    # The space mirrors the real state root (~/Library/Application Support/...).
    # Without it the suite runs entirely on space-free paths and cannot see the
    # shell-quoting and whitespace-splitting failures that layout provokes.
    monkeypatch.setenv(STUDIO_ROOTS_OVERRIDE_ENV_VAR, str(tmp_path / "minds data home"))


@pytest.fixture(autouse=True)
def _backends_started_in_process_hold_no_doorway(monkeypatch: pytest.MonkeyPatch) -> None:
    """Have a backend a test starts in its own process hold no doorway, whatever the checkout has built.

    A backend that no Electron shell started runs the doorway its checkout
    built, so a test that starts one would otherwise run the doorway on a
    machine whose checkout built it and the gateway on any other. An empty
    value is how the shell says its build has none. A test that launches the
    app is not affected: the shell names both anew for the backend it starts,
    from what the checkout holds.
    """
    monkeypatch.setenv(DOORWAY_BINARY_ENV_VAR, "")
    monkeypatch.setenv(DOORWAY_MACHINE_PACKAGE_DIRECTORY_ENV_VAR, "")


@pytest.fixture(autouse=True)
def _disable_profiler_after_each_test() -> Iterator[None]:
    """Reset the process-wide profiler so a test that enabled a mode cannot leak it into the next."""
    yield
    disable()


@pytest.fixture
def profile_writer_path(tmp_path: Path) -> Path:
    """Put the process-wide profiler in writer mode on a trace file of the test's own, and return that file.

    Code under test then records into it as the backend would under ``--profile``;
    read it with ``flushed_trace_events`` while the test runs. The autouse teardown
    closes it.
    """
    path = tmp_path / "profile" / "trace.json"
    enable_writer(path, process_name="minds test")
    return path


@pytest.fixture
def profile_collector() -> None:
    """Put the process-wide profiler in collector mode, as a warm mngr process is; ``drain_events`` reads it."""
    enable_collector(process_name="minds test")


@pytest.fixture
def mngr_test_prefix() -> str:
    """Override the shared mngr_test_prefix to use `mngr_test-YYYY-MM-DD-HH-MM-SS-`.

    The shared fixture defaults to `mngr_<hex>-`, which the Modal backend guards
    reject when used to create a Modal env under pytest. Imbue Studio tests spawn real
    mngr subprocesses that can create Modal envs, so the prefix needs to match
    the timestamped format the guards AND the CI cleanup script recognize.

    Why an autouse (via the shared setup_test_mngr_env) instead of a per-call
    subprocess env=... override like other plugins use: the desktop client spawns
    mngr via `ConcurrencyGroup.run_process_to_completion()` with no env= argument,
    so the subprocess inherits os.environ. The only seam for injecting the right
    prefix into that subprocess is os.environ, which the autouse fixture
    (setup_test_mngr_env -> monkeypatch.setenv("MNGR_PREFIX", ...)) already owns.
    Overriding mngr_test_prefix here makes the autouse put the correct value in
    os.environ for the whole test, covering every mngr subprocess the desktop
    client spawns uniformly.
    """
    return f"{generate_test_environment_name()}-"


_SNAPSHOT_START_DOCKERD_SCRIPT = Path("/code/mngr/libs/mngr/imbue/mngr/resources/start-dockerd.sh")
_SNAPSHOT_DOCKERD_STARTUP_TIMEOUT_SECONDS = 180
# Outside the snapshot image and outside any pytest process, because the reading
# belongs to the sandbox: offload runs several batches, each its own pytest
# process, inside one sandbox, and the reading has to reach the batch that checks
# it from whichever batch brought dockerd up.
_SNAPSHOT_CONTAINER_STATES_PATH = Path("/run/minds-snapshot-container-states.json")


def _read_container_states_from_dockerd() -> Mapping[str, str]:
    """Read every container dockerd knows about, mapping container name to its raw state string.

    Left unparsed here: ``read_snapshot_container_states`` resolves the strings
    to ``DockerContainerState``, so a state Docker adds fails the tests that read
    the states rather than this fixture, which every test in the module needs.
    """
    listing = subprocess.run(
        ["docker", "ps", "-a", "--format", "{{.Names}}\t{{.State}}"],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    ).stdout
    rows = [line.split("\t", maxsplit=1) for line in listing.strip().splitlines() if line]
    return {name: state for name, state in rows}


@pytest.fixture(scope="session")
def snapshot_container_states(snapshot_sandbox_dockerd: None) -> Mapping[str, DockerContainerState]:
    """The container states this sandbox's dockerd restored from the minds snapshot.

    Recorded by ``snapshot_sandbox_dockerd`` before any test body could
    ``docker start`` one of them, so this is what the snapshot captured rather
    than what the sandbox happens to look like by the time a test asks.
    """
    return read_snapshot_container_states(_SNAPSHOT_CONTAINER_STATES_PATH)


@pytest.fixture(scope="session")
@fixture_uses_resources("docker")
def snapshot_sandbox_dockerd() -> None:
    """Bring ``dockerd`` back up in a snapshot-resumed sandbox, and record what it restored.

    ``sandbox.snapshot_filesystem`` only captures the disk, not running
    processes -- so a sandbox booted from the minds-workspace snapshot has
    ``/var/lib/docker`` populated (with the stopped workspace container's
    image layers + on-disk state) but no ``dockerd`` running. Re-run the same
    script the snapshot itself used to bring dockerd up, so ``docker``
    invocations in the requesting tests can talk to the daemon.

    Shared by ``test_snapshot_resume.py`` (via its module-autouse wrapper) and
    ``test_sync_e2e.py`` (requested explicitly). Mirrors
    ``_ensure_dockerd_for_release`` in ``libs/mngr/imbue/mngr/conftest.py``
    but for the snapshot's in-tree script location.

    The restored container states are recorded here because every path that can
    ``docker start`` one of them needs this fixture first: this is the last point
    in the sandbox at which the daemon still holds only what the snapshot
    captured.
    """
    _ensure_snapshot_sandbox_dockerd_up()
    record_snapshot_container_states(_SNAPSHOT_CONTAINER_STATES_PATH, _read_container_states_from_dockerd)


@pytest.fixture(scope="session")
def running_workspace(
    snapshot_container_states: Mapping[str, DockerContainerState],
) -> RunningWorkspaceContainer:
    """The minds snapshot's workspace container, resumed, once its system_interface serves.

    A real workspace built from the default workspace template, for
    ``minds_snapshot_resume`` tests that work inside one -- run a workspace
    program there with ``run_workspace_program_in_container``. Session-scoped
    and shared, so a test must leave it as it found it (no agents left RUNNING).
    """
    return resume_snapshot_workspace(snapshot_container_states)


def _ensure_snapshot_sandbox_dockerd_up() -> None:
    """Start the snapshot sandbox's ``dockerd`` unless it is already answering."""
    docker_info = subprocess.run(["docker", "info"], capture_output=True)
    if docker_info.returncode == 0:
        return

    if not _SNAPSHOT_START_DOCKERD_SCRIPT.is_file():
        raise FileNotFoundError(
            f"start-dockerd.sh not found at {_SNAPSHOT_START_DOCKERD_SCRIPT}; this fixture is "
            "only useful inside a sandbox booted from scripts/snapshot_minds_e2e_state.py."
        )

    subprocess.run(["chmod", "+x", str(_SNAPSHOT_START_DOCKERD_SCRIPT)], check=True, timeout=5)
    # dockerd recovers a populated /var/lib/docker under gVisor here, so it can
    # need far longer than a cold start. The subprocess timeout stays above the
    # script's own budget so its specific error surfaces, not TimeoutExpired.
    subprocess.run(
        [str(_SNAPSHOT_START_DOCKERD_SCRIPT)],
        check=True,
        timeout=_SNAPSHOT_DOCKERD_STARTUP_TIMEOUT_SECONDS + 30,
        env={**os.environ, "DOCKERD_STARTUP_TIMEOUT_SECONDS": str(_SNAPSHOT_DOCKERD_STARTUP_TIMEOUT_SECONDS)},
    )


class _XvfbStartupError(RuntimeError):
    """Raised when the Xvfb display server fails to start for an Electron test."""


@pytest.fixture(scope="session")
def xvfb_server_display() -> Iterator[str]:
    """An X display for the session's Electron tests, from an Xvfb started here if none is set.

    Two contexts:
    - Local runs go through ``xvfb-run -a`` (the ``just minds-test-electron``
      recipe), which already sets ``DISPLAY``; this fixture then just yields it.
    - The snapshot offload stage runs ``uv run pytest`` directly (no
      ``xvfb-run`` wrapper) in a sandbox booted from the snapshot image, which
      has the ``Xvfb`` binary baked in but no running display server. There this
      fixture starts ``Xvfb`` so the Electron renderer has somewhere to draw.

    Uses Xvfb's ``-displayfd`` so there is no poll/sleep: Xvfb picks a free
    display itself and writes its number to the pipe once the server is ready
    (and EOFs if it dies first), so a single blocking read both waits for
    readiness and learns the display number.

    The display is yielded, not exported: ``xvfb_display`` puts it in
    ``DISPLAY`` for each test.
    """
    existing = os.environ.get("DISPLAY")
    if existing:
        yield existing
        return

    read_fd, write_fd = os.pipe()
    try:
        process = subprocess.Popen(
            ["Xvfb", "-displayfd", str(write_fd), "-screen", "0", "1280x1024x24", "-nolisten", "tcp"],
            pass_fds=(write_fd,),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    finally:
        # Close the parent's copy so the read end EOFs if Xvfb dies before writing.
        os.close(write_fd)

    with os.fdopen(read_fd, "r") as ready_reader:
        display_number = ready_reader.readline().strip()
    if not display_number:
        process.terminate()
        raise _XvfbStartupError("Xvfb exited before reporting a display number; cannot run the Electron test")

    try:
        yield f":{display_number}"
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()


@pytest.fixture
def xvfb_display(xvfb_server_display: str, monkeypatch: pytest.MonkeyPatch) -> str:
    """The session's X display, exported as ``DISPLAY`` for the Electron this test launches to inherit.

    Exported per test: the resource guards restore ``os.environ`` after every
    test to what it was before that test's fixtures ran, so a variable a
    session-scoped fixture wrote there would reach only the first test.
    """
    monkeypatch.setenv("DISPLAY", xvfb_server_display)
    return xvfb_server_display


@pytest.fixture
def sync_e2e_env() -> SyncE2EEnv:
    """The real connector env the workspace-sync e2e tests target, or skip.

    The coordinates are forwarded into the snapshot offload sandbox only on
    ``run_minds_release_tests`` CI runs (and can be exported by an operator
    pointing at a dev env for local iteration); on every other run the vars
    are absent and the sync e2e tests skip.
    """
    values: dict[str, str] = {}
    for env_var in (
        SYNC_E2E_CONNECTOR_URL_ENV,
        SYNC_E2E_LITELLM_URL_ENV,
        SYNC_E2E_SUPERTOKENS_URI_ENV,
        SYNC_E2E_SUPERTOKENS_API_KEY_ENV,
    ):
        value = os.environ.get(env_var)
        if not value:
            pytest.skip(f"{env_var} is not set; the sync e2e tests need a real connector env")
        values[env_var] = value
    return SyncE2EEnv(
        connector_url=values[SYNC_E2E_CONNECTOR_URL_ENV],
        litellm_proxy_url=values[SYNC_E2E_LITELLM_URL_ENV],
        supertokens_connection_uri=SecretStr(values[SYNC_E2E_SUPERTOKENS_URI_ENV]),
        supertokens_api_key=SecretStr(values[SYNC_E2E_SUPERTOKENS_API_KEY_ENV]),
    )


@pytest.fixture
def sync_e2e_account(sync_e2e_env: SyncE2EEnv) -> Iterator[SyncE2EAccount]:
    """A unique, pre-verified, paid account on the sync e2e env; deleted on teardown.

    The address lives under ``imbue.com`` because the ci/dev deploy tiers seed
    that domain into ``paid_domains`` -- imbue-cloud backups (R2 bucket
    provisioning) are paid-gated, and these tests exercise them for real. The
    account is provisioned through the SuperTokens admin API (setup machinery,
    not part of the user journey under test); the tests then sign in
    headlessly with the returned email + password via ``mngr imbue_cloud auth
    signin`` (the in-app form was replaced by the hosted browser flow).
    """
    email = f"sync-e2e-{get_short_random_string()}@imbue.com"
    password = SecretStr(f"pw-{uuid4().hex}")
    user_id, access_token = create_verified_user_via_admin_api(
        connection_uri=sync_e2e_env.supertokens_connection_uri,
        api_key=sync_e2e_env.supertokens_api_key,
        connector_url=AnyUrl(sync_e2e_env.connector_url),
        email=NonEmptyStr(email),
        password=password,
    )
    yield SyncE2EAccount(email=email, password=password, user_id=str(user_id), access_token=access_token)
    try:
        delete_user_via_admin_api(
            connection_uri=sync_e2e_env.supertokens_connection_uri,
            api_key=sync_e2e_env.supertokens_api_key,
            user_id=NonEmptyStr(str(user_id)),
        )
    except httpx2.HTTPError as e:
        logger.warning("Could not delete sync e2e account {}: {}", email, e)


@pytest.fixture
def release_e2e_pool() -> ReleaseE2EPool:
    """What the release run's pool bake stamped on its slices, or skip.

    Forwarded into the snapshot offload sandbox with the sync e2e env's coordinates, on the same runs.
    """
    values: dict[str, str] = {}
    for env_var in (RELEASE_E2E_POOL_REPO_URL_ENV, RELEASE_E2E_POOL_REF_ENV, RELEASE_E2E_POOL_REGION_ENV):
        value = os.environ.get(env_var)
        if not value:
            pytest.skip(f"{env_var} is not set; this test needs a release run's baked pool")
        values[env_var] = value
    return ReleaseE2EPool(
        repo_url=NonEmptyStr(values[RELEASE_E2E_POOL_REPO_URL_ENV]),
        ref=NonEmptyStr(values[RELEASE_E2E_POOL_REF_ENV]),
        region=NonEmptyStr(values[RELEASE_E2E_POOL_REGION_ENV]),
    )


@pytest.fixture
def release_e2e_run() -> None:
    """Skip unless this is a release run.

    For a release test in the snapshot stage that needs nothing of the per-run CI env, and so has no fixture
    of that env to skip it on every other run.
    """
    if not os.environ.get(RELEASE_E2E_ENV):
        pytest.skip(f"{RELEASE_E2E_ENV} is not set; this test runs on release dispatches only")


@pytest.fixture
def web_session(sync_e2e_env: SyncE2EEnv, sync_e2e_account: SyncE2EAccount) -> Iterator[WebSession]:
    """A browser signed in to the env's hosted web client as the test's own account."""
    with sync_playwright() as playwright:
        with signed_in_web_session(playwright.chromium, sync_e2e_env.connector_url, sync_e2e_account) as session:
            yield session


@pytest.fixture
def web_workspace(
    request: pytest.FixtureRequest, web_session: WebSession, release_e2e_pool: ReleaseE2EPool
) -> Iterator[WebWorkspace]:
    """A workspace created from the web client on a slice of the run's pool, with its AI account connected.

    Destroyed afterwards from its own settings, unless the test already destroyed it. A destroy that fails
    here is logged and not raised: the slice is then left to the CI slice sweep.
    """
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        pytest.skip("ANTHROPIC_API_KEY is not set; the workspace's AI account is connected with it")
    workspace = create_workspace_from_web(
        web_session,
        f"web-{get_short_random_string()}",
        str(release_e2e_pool.region),
        SignInOnFirstRunProviderPage(api_key=SecretStr(api_key)),
        test_id=request.node.nodeid,
    )
    yield workspace
    destroy_web_workspace_best_effort(workspace)
