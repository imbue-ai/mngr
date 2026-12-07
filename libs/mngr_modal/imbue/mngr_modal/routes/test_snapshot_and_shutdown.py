"""Tests for the snapshot_and_shutdown Modal function.

Acceptance tests deploy the function to Modal and verify end-to-end functionality.

It is not really possible to unit test those functions (they all rely on Modal SDK calls, and cannot even be imported due to the App context requirements), so we focus on acceptance tests here.
"""

import io
import json
import subprocess
from collections.abc import Generator
from collections.abc import Mapping
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from pathlib import Path
from typing import Any

import httpx2
import modal
import pytest
from loguru import logger
from pydantic import Field
from tenacity import RetryCallState
from tenacity import retry
from tenacity import retry_if_exception
from tenacity import retry_if_exception_type
from tenacity import stop_after_attempt
from tenacity import stop_after_delay
from tenacity import wait_exponential

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.mngr.primitives import HostState
from imbue.mngr.primitives import UserId
from imbue.mngr.utils.testing import get_short_random_string
from imbue.mngr.utils.testing import register_modal_test_app
from imbue.mngr.utils.testing import register_modal_test_volume
from imbue.mngr_modal.backend import STATE_VOLUME_FS_VERSION
from imbue.mngr_modal.backend import STATE_VOLUME_SUFFIX
from imbue.mngr_modal.constants import MODAL_TEST_APP_PREFIX
from imbue.mngr_modal.routes.deployment import ensure_function_deployed
from imbue.modal_proxy.direct import DirectModalInterface
from imbue.modal_proxy.errors import ModalProxyError
from imbue.modal_proxy.interface import ModalInterface
from imbue.resource_guards.resource_guards import fixture_uses_resources

_MAX_MODAL_ENVIRONMENT_NAME_LENGTH = 64

# Acceptance tests (require Modal network access)


class DeploymentError(RuntimeError):
    """Raised when deploying the Modal function fails."""


class URLParseError(RuntimeError):
    """Raised when the function URL cannot be parsed from deploy output."""


class CleanupError(RuntimeError):
    """A Modal cleanup subprocess exited non-zero after retries."""


class EndpointNotRoutedError(RuntimeError):
    """Modal's HTTP frontend kept answering a request in place of the deployed endpoint."""


class EndpointNotAnsweringError(RuntimeError):
    """Modal accepted a request to the deployed endpoint and gave no answer within the request's timeout."""


class DeployedSnapshotFunction(FrozenModel):
    """The snapshot_and_shutdown endpoint the module fixture deployed, and where it lives."""

    app_name: str = Field(description="Modal app the endpoint was deployed into")
    url: str = Field(description="The endpoint's web URL")
    environment_name: str = Field(description="Modal environment holding the app")
    deployed_at: datetime = Field(description="When the deploy returned, in UTC")


_SNAPSHOT_FUNCTION_NAME = "snapshot_and_shutdown"


# Modal's HTTP frontend gives this answer when it has no function to call for
# the URL, so the request never reached the endpoint and is safe to send again.
# Its other answers, such as a function killed mid-request, can follow a call
# that did run.
_MODAL_NOT_ROUTED_STATUS_CODE = 404
_MODAL_NOT_ROUTED_BODY = "modal-http: invalid function call"

# How long Modal may go on not routing to a freshly deployed endpoint before
# the deploy counts as broken.
_MODAL_ROUTING_DEADLINE_SECONDS = 60.0


def _get_test_app_name() -> str:
    """Generate a unique test app name with the mngr-test prefix."""
    return f"{MODAL_TEST_APP_PREFIX}snapshot-{get_short_random_string()}"


def _ensure_modal_environment(modal_interface: ModalInterface, environment_name: str) -> None:
    """Create the Modal environment if it doesn't already exist."""
    try:
        modal_interface.environment_create(environment_name)
    except ModalProxyError as e:
        # Modal CLI returns this exact wording when the env already exists;
        # any other error indicates a real problem and should propagate.
        if "Can not create an environment with the same name" not in str(e):
            raise


def _is_modal_permission_propagation_error(exc: BaseException) -> bool:
    """Modal propagates per-user permissions asynchronously after env create.

    For ~3-7 seconds after `modal environment create` returns success, any
    operation in the new env fails with a read/write-access error.
    """
    message = str(exc)
    return "does not have read access" in message or "does not have write access" in message


@retry(
    retry=retry_if_exception(_is_modal_permission_propagation_error),
    stop=stop_after_attempt(8),
    wait=wait_exponential(multiplier=1, min=1, max=5),
    reraise=True,
)
def _deploy_snapshot_function_with_propagation_retry(
    modal_interface: ModalInterface, app_name: str, environment_name: str
) -> str:
    """Deploy through the entry point a create uses, so this fixture rides its retries too."""
    return ensure_function_deployed(_SNAPSHOT_FUNCTION_NAME, app_name, environment_name, modal_interface)


# Substrings in Modal CLI output that mean the resource is already gone,
# which cleanup treats as success.
_ALREADY_GONE_OUTPUT_MARKERS: tuple[str, ...] = (
    "not found",
    "no such",
    "does not exist",
    "could not find",
    "couldn't find",
)


@retry(
    retry=retry_if_exception_type(CleanupError),
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=1, max=5),
    reraise=True,
)
def _run_modal_cleanup_command(command: Sequence[str], label: str) -> None:
    """Run one Modal cleanup subprocess, retrying transient non-zero exits.

    An already-gone resource counts as success. A persistent non-zero exit
    raises CleanupError, which the decorator retries and the caller then logs.
    """
    try:
        result = subprocess.run(list(command), capture_output=True, text=True, timeout=30)
    except subprocess.TimeoutExpired as e:
        raise CleanupError(f"`{label}` timed out") from e
    if result.returncode == 0:
        return
    combined_output = f"{result.stdout}\n{result.stderr}".lower()
    if any(marker in combined_output for marker in _ALREADY_GONE_OUTPUT_MARKERS):
        return
    raise CleanupError(f"`{label}` exited {result.returncode}: {(result.stderr or result.stdout).strip()}")


def _stop_app_and_delete_volume(app_name: str, volume_name: str, environment_name: str) -> None:
    """Best-effort stop the Modal app and delete its volume, in parallel.

    A cleanup failure that survives retries is logged rather than raised, so a
    flaky Modal teardown cannot turn the test red: the session-end cleanup and
    the `cleanup_old_modal_test_environments.py` CI job are the safety nets for
    leaked resources. Mirrors conftest's `_apply_cleanup_outcome` policy.
    """
    commands_by_label = {
        f"modal app stop {app_name} (env {environment_name})": [
            "uv",
            "run",
            "modal",
            "app",
            "stop",
            "--env",
            environment_name,
            "--yes",
            app_name,
        ],
        f"modal volume delete {volume_name} (env {environment_name})": [
            "uv",
            "run",
            "modal",
            "volume",
            "delete",
            "--env",
            environment_name,
            volume_name,
            "--yes",
        ],
    }
    with ThreadPoolExecutor(max_workers=len(commands_by_label)) as executor:
        futures_by_label = {
            label: executor.submit(_run_modal_cleanup_command, command, label)
            for label, command in commands_by_label.items()
        }
        for label, future in futures_by_label.items():
            try:
                future.result()
            except CleanupError as e:
                logger.warning(
                    "Modal test cleanup for `{}` failed after retries; leaving it for the "
                    "session-end/CI safety net: {}",
                    label,
                    e,
                )


def _log_not_routed_resend(retry_state: RetryCallState) -> None:
    outcome = retry_state.outcome
    logger.warning(
        "{}; sending it again (attempt {}, {:.1f}s spent)",
        outcome.exception() if outcome is not None else "unknown",
        retry_state.attempt_number,
        retry_state.seconds_since_start or 0.0,
    )


def _describe_function_state(endpoint: DeployedSnapshotFunction) -> str:
    """Modal's counts of the endpoint's queued inputs, containers and running inputs, right now."""
    function = modal.Function.from_name(
        endpoint.app_name, _SNAPSHOT_FUNCTION_NAME, environment_name=endpoint.environment_name
    )
    try:
        stats = function.get_current_stats()
    except modal.exception.Error as e:
        return f"Modal could not report on the function: {e!r}"
    return f"Modal reports {stats!r} for function {function.object_id}"


def _read_app_logs(endpoint: DeployedSnapshotFunction) -> str:
    """The app's log lines since just before its deploy, container and Modal system lines included."""
    since = (endpoint.deployed_at - timedelta(minutes=2)).isoformat()
    command = [
        "uv",
        "run",
        "modal",
        "app",
        "logs",
        endpoint.app_name,
        "--env",
        endpoint.environment_name,
        "--since",
        since,
        "--tail",
        "40",
        "--timestamps",
        "--show-container-id",
    ]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=30)
    except subprocess.TimeoutExpired:
        return "`modal app logs` timed out"
    output = f"{result.stdout}\n{result.stderr}".strip()
    if result.returncode != 0:
        return f"`modal app logs` exited {result.returncode}: {output}"
    return output or "(the app has logged nothing)"


@retry(
    retry=retry_if_exception_type(EndpointNotRoutedError),
    stop=stop_after_delay(_MODAL_ROUTING_DEADLINE_SECONDS),
    wait=wait_exponential(multiplier=1, min=1, max=5),
    before_sleep=_log_not_routed_resend,
    reraise=True,
)
def _post_to_endpoint(
    endpoint: DeployedSnapshotFunction, request_body: Mapping[str, str], timeout_seconds: float
) -> httpx2.Response:
    """POST to the deployed endpoint and return the endpoint's own answer, for the test to judge.

    Every request is checked, not just the first: Modal gives no signal that it
    routes to a new deployment, and can stop again after it has started.

    A request Modal holds without answering is not sent again, since it may
    have run. Its error records what Modal reports about the endpoint at that
    moment, because the app is gone once the run ends.
    """
    sent_at = datetime.now(timezone.utc)
    try:
        response = httpx2.post(endpoint.url, json=request_body, timeout=timeout_seconds)
    except httpx2.ReadTimeout as e:
        seconds_after_deploy = (sent_at - endpoint.deployed_at).total_seconds()
        raise EndpointNotAnsweringError(
            f"Modal gave no answer within {timeout_seconds:.0f}s to a request sent {seconds_after_deploy:.0f}s "
            f"after the deploy returned. {_describe_function_state(endpoint)}.\n"
            f"Endpoint {endpoint.url} in app {endpoint.app_name}, environment {endpoint.environment_name}. "
            f"App logs:\n{_read_app_logs(endpoint)}"
        ) from e
    if response.status_code == _MODAL_NOT_ROUTED_STATUS_CODE and response.text.startswith(_MODAL_NOT_ROUTED_BODY):
        raise EndpointNotRoutedError(
            f"Modal answered {endpoint.url} instead of the endpoint: {response.status_code} {response.text.strip()}"
        )
    return response


def _create_test_sandbox(app_name: str, environment_name: str) -> tuple[modal.Sandbox, str]:
    """Create a test sandbox within the given app.

    Creates a simple sandbox that sleeps, suitable for testing snapshot functionality.
    """
    app = modal.App.lookup(app_name, create_if_missing=True, environment_name=environment_name)
    sandbox = modal.Sandbox.create(
        app=app,
        image=modal.Image.debian_slim(),
        timeout=300,
    )
    sandbox.exec("sleep", "3600")
    return sandbox, sandbox.object_id


def _write_host_record_to_volume(app_name: str, host_id: str, environment_name: str) -> None:
    """Write a host record to the Modal volume for testing.

    Creates a minimal host record that the snapshot function can update.
    The structure matches HostRecord model with nested certified_host_data.
    """
    volume_name = f"{app_name}{STATE_VOLUME_SUFFIX}"
    register_modal_test_volume(volume_name)
    volume = modal.Volume.from_name(volume_name, create_if_missing=True, environment_name=environment_name)

    host_record = {
        "certified_host_data": {
            "host_id": host_id,
            "host_name": "test-host",
            "snapshots": [],
        },
    }

    content = json.dumps(host_record, indent=2).encode("utf-8")
    with volume.batch_upload() as batch:
        batch.put_file(io.BytesIO(content), f"/hosts/{host_id}.json")


def _read_host_record_from_volume(app_name: str, host_id: str, environment_name: str) -> dict[str, Any] | None:
    """Read a host record from the Modal volume."""
    volume_name = f"{app_name}{STATE_VOLUME_SUFFIX}"
    register_modal_test_volume(volume_name)
    volume = modal.Volume.from_name(volume_name, environment_name=environment_name)

    try:
        content = b"".join(volume.read_file(f"/hosts/{host_id}.json"))
        return json.loads(content.decode("utf-8"))
    except modal.exception.NotFoundError:
        return None


@pytest.fixture(scope="module")
@fixture_uses_resources("modal")
def deployed_snapshot_function(
    modal_test_session_env_name: str,
    modal_test_session_user_id: UserId,
    modal_test_session_cleanup: None,
) -> Generator[DeployedSnapshotFunction, None, None]:
    """Deploy the snapshot function for testing and clean up after.

    Module-scoped so the expensive deploy runs exactly once per module
    execution. Sends no request to the endpoint, so tests that only need the
    deploy do not depend on Modal routing to it. The fixture-scope resource
    guard authorizes the modal calls inside setup/teardown against the
    fixture's own declaration.

    Uses the session-scoped Modal env (same one threaded through
    `real_modal_provider` and `modal_subprocess_env`) so the deployed app +
    its volume are scoped to a `mngr_test-...` env that the session-end
    cleanup and the CI cleanup job (`cleanup_old_modal_test_environments.py`)
    can both find.
    """
    environment_name = f"{modal_test_session_env_name}-{modal_test_session_user_id}"[
        :_MAX_MODAL_ENVIRONMENT_NAME_LENGTH
    ]
    app_name = _get_test_app_name()
    # The deployed function creates the app's state volume.
    volume_name = f"{app_name}{STATE_VOLUME_SUFFIX}"
    register_modal_test_app(app_name)
    register_modal_test_volume(volume_name)

    try:
        modal_interface = DirectModalInterface()
        _ensure_modal_environment(modal_interface, environment_name)
        url = _deploy_snapshot_function_with_propagation_retry(modal_interface, app_name, environment_name)
        yield DeployedSnapshotFunction(
            app_name=app_name, url=url, environment_name=environment_name, deployed_at=datetime.now(timezone.utc)
        )
    finally:
        _stop_app_and_delete_volume(app_name, volume_name, environment_name)


@pytest.mark.acceptance
@pytest.mark.modal
@pytest.mark.timeout(180)
@pytest.mark.flaky
def test_snapshot_and_shutdown_success(
    deployed_snapshot_function: DeployedSnapshotFunction,
) -> None:
    """Test successful snapshot and shutdown of a sandbox.

    Creates a sandbox, writes a host record, calls the endpoint, and verifies:
    1. The response indicates success
    2. The host record was updated with snapshot info
    3. The sandbox was terminated
    """
    app_name = deployed_snapshot_function.app_name
    environment_name = deployed_snapshot_function.environment_name
    host_id = f"host-test-{get_short_random_string()}"

    # Create a test sandbox
    sandbox, sandbox_id = _create_test_sandbox(app_name, environment_name)

    try:
        # Write initial host record to volume
        _write_host_record_to_volume(app_name, host_id, environment_name)

        # Call the snapshot_and_shutdown endpoint
        response = _post_to_endpoint(
            deployed_snapshot_function,
            {
                "sandbox_id": sandbox_id,
                "host_id": host_id,
            },
            timeout_seconds=120,
        )

        assert response.status_code == 200, f"Expected 200, got {response.status_code}: {response.text}"

        result = response.json()
        assert result["success"] is True, f"Expected success=True: {result}"
        assert "snapshot_id" in result
        # snapshot_id is now the Modal image ID (starts with "im-")
        assert result["snapshot_id"].startswith("im-")

        # Verify the host record was updated
        host_record = _read_host_record_from_volume(app_name, host_id, environment_name)
        assert host_record is not None, "Host record not found after snapshot"
        certified_data = host_record["certified_host_data"]
        assert len(certified_data["snapshots"]) == 1
        # The id IS the Modal image ID now
        assert certified_data["snapshots"][0]["id"] == result["snapshot_id"]
        # Verify stop_reason was set (defaults to PAUSED for idle shutdown)
        assert certified_data["stop_reason"] == HostState.PAUSED.value

        # Success means the route watched the sandbox finish before answering, so both
        # checks hold the instant the response arrives. Do not let either wait: a check
        # that waits cannot tell a completed shutdown from one that was only requested.
        assert result["sandbox_exit_code"] is not None, f"Shutdown was reported without observing it: {result}"
        assert modal.Sandbox.from_id(sandbox_id).poll() is not None, "Sandbox should be terminated"

    finally:
        # Clean up sandbox if still running
        try:
            sandbox.terminate()
        except modal.exception.Error:
            pass


@pytest.mark.acceptance
@pytest.mark.modal
@pytest.mark.timeout(180)
@pytest.mark.flaky
def test_snapshot_and_shutdown_missing_sandbox_id(
    deployed_snapshot_function: DeployedSnapshotFunction,
) -> None:
    """Test that missing sandbox_id returns 400 error."""
    response = _post_to_endpoint(
        deployed_snapshot_function,
        {"host_id": "some-host-id"},
        timeout_seconds=60,
    )

    assert response.status_code == 400, f"Expected 400, got {response.status_code}: {response.text}"
    assert "sandbox_id" in response.text.lower()


@pytest.mark.acceptance
@pytest.mark.modal
@pytest.mark.timeout(180)
@pytest.mark.flaky
def test_snapshot_and_shutdown_missing_host_id(
    deployed_snapshot_function: DeployedSnapshotFunction,
) -> None:
    """Test that missing host_id returns 400 error."""
    response = _post_to_endpoint(
        deployed_snapshot_function,
        {"sandbox_id": "some-sandbox-id"},
        timeout_seconds=60,
    )

    assert response.status_code == 400, f"Expected 400, got {response.status_code}: {response.text}"
    assert "host_id" in response.text.lower()


@pytest.mark.acceptance
@pytest.mark.modal
@pytest.mark.timeout(180)
@pytest.mark.flaky
def test_snapshot_and_shutdown_nonexistent_sandbox(
    deployed_snapshot_function: DeployedSnapshotFunction,
) -> None:
    """Test that a nonexistent sandbox returns 404 error."""
    app_name = deployed_snapshot_function.app_name
    environment_name = deployed_snapshot_function.environment_name
    host_id = f"host-test-{get_short_random_string()}"

    # Write a host record so we can verify the sandbox lookup fails
    _write_host_record_to_volume(app_name, host_id, environment_name)

    response = _post_to_endpoint(
        deployed_snapshot_function,
        {
            "sandbox_id": "sb-nonexistent-id-12345",
            "host_id": host_id,
        },
        timeout_seconds=60,
    )

    assert response.status_code == 404, f"Expected 404, got {response.status_code}: {response.text}"
    assert "sandbox" in response.text.lower() or "not found" in response.text.lower()


@pytest.mark.acceptance
@pytest.mark.modal
@pytest.mark.timeout(180)
@pytest.mark.flaky
def test_snapshot_and_shutdown_nonexistent_host_record(
    deployed_snapshot_function: DeployedSnapshotFunction,
) -> None:
    """Test that a nonexistent host record returns 404 error."""
    app_name = deployed_snapshot_function.app_name
    environment_name = deployed_snapshot_function.environment_name
    host_id = f"host-nonexistent-{get_short_random_string()}"

    # Create a real sandbox but don't create a host record
    sandbox, sandbox_id = _create_test_sandbox(app_name, environment_name)

    try:
        response = _post_to_endpoint(
            deployed_snapshot_function,
            {
                "sandbox_id": sandbox_id,
                "host_id": host_id,
            },
            timeout_seconds=60,
        )

        assert response.status_code == 404, f"Expected 404, got {response.status_code}: {response.text}"
        assert "host" in response.text.lower() or "not found" in response.text.lower()

    finally:
        try:
            sandbox.terminate()
        except modal.exception.Error:
            pass


class _DeployCountingModalInterface(DirectModalInterface):
    """Real Modal interface that records how many deploys it was asked to perform."""

    deploy_count: int = Field(default=0, description="Number of deploys performed through this interface")

    def deploy(
        self,
        script_path: Path,
        *,
        app_name: str,
        environment_name: str | None = None,
        extra_env: Mapping[str, str] = {},
    ) -> str:
        self.deploy_count = self.deploy_count + 1
        return super().deploy(script_path, app_name=app_name, environment_name=environment_name, extra_env=extra_env)


@pytest.mark.acceptance
@pytest.mark.modal
@pytest.mark.timeout(180)
@pytest.mark.flaky
def test_ensure_function_deployed_reuses_an_app_that_already_carries_this_source(
    deployed_snapshot_function: DeployedSnapshotFunction,
) -> None:
    """A second caller against a freshly deployed app must not deploy again."""
    app_name = deployed_snapshot_function.app_name
    environment_name = deployed_snapshot_function.environment_name
    interface = _DeployCountingModalInterface()

    url = ensure_function_deployed(_SNAPSHOT_FUNCTION_NAME, app_name, environment_name, interface)

    assert url == deployed_snapshot_function.url
    assert interface.deploy_count == 0


@pytest.mark.acceptance
@pytest.mark.modal
@pytest.mark.timeout(180)
@pytest.mark.flaky
def test_the_state_volume_a_deploy_creates_opens_at_the_version_a_host_create_asks_for(
    deployed_snapshot_function: DeployedSnapshotFunction,
) -> None:
    """When the deploy is what creates the state volume, a host create's open of it must not be refused.

    Opened without ``create_if_missing``: a drifted volume name would otherwise
    create a second volume here and pass.
    """
    app_name = deployed_snapshot_function.app_name
    environment_name = deployed_snapshot_function.environment_name

    volume = DirectModalInterface().volume_from_name(
        f"{app_name}{STATE_VOLUME_SUFFIX}",
        create_if_missing=False,
        environment_name=environment_name,
        version=STATE_VOLUME_FS_VERSION,
    )

    volume.listdir("/")
