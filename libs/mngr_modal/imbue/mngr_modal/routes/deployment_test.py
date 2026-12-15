import ast
from collections.abc import Mapping
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import Field

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.mngr.errors import MngrError
from imbue.mngr.utils.testing import capture_loguru
from imbue.mngr_modal.backend import STATE_VOLUME_FS_VERSION
from imbue.mngr_modal.errors import ModalDeployRefusedForMissingFunctionMngrError
from imbue.mngr_modal.errors import ModalDeployedFunctionNotFoundMngrError
from imbue.mngr_modal.routes.deployment import ensure_function_deployed
from imbue.mngr_modal.routes.deployment import get_route_script_path
from imbue.mngr_modal.routes.deployment import get_source_marker_function_name
from imbue.modal_proxy.errors import ModalProxyAppLockedError
from imbue.modal_proxy.errors import ModalProxyDeployFunctionNotFoundError
from imbue.modal_proxy.errors import ModalProxyDeployRetryableError
from imbue.modal_proxy.errors import ModalProxyDeployTimeoutError
from imbue.modal_proxy.errors import ModalProxyError
from imbue.modal_proxy.errors import ModalProxyImageBuilderLostError
from imbue.modal_proxy.errors import ModalProxyInvalidError
from imbue.modal_proxy.errors import ModalProxyNotFoundError
from imbue.modal_proxy.interface import FunctionInterface
from imbue.modal_proxy.testing import FakeModalInterface

_FUNCTION = "snapshot_and_shutdown"
_APP = "mngr-test-app"
_ENV = "mngr_test-2026-05-20-12-00-00-shared-abc123def456"


def _publish(interface: FakeModalInterface, app_name: str, url: str) -> None:
    """Publish the route function and its source marker, as a finished deploy would."""
    interface.register_deployed_function(_FUNCTION, app_name=app_name, url=url)
    interface.register_deployed_function(get_source_marker_function_name(_FUNCTION), app_name=app_name)


class _AppLockedUntilAnotherDeployWinsInterface(FakeModalInterface):
    """Refuses the first deploy as app-locked, publishing this source meanwhile.

    Stands in for the cold-app race: several creates against one app all find
    the source marker missing and all deploy, Modal serializes them, and the
    losers are refused while the winner publishes the very source they were
    about to deploy.
    """

    deploy_attempts: int = Field(default=0, description="How many deploys this interface was asked to perform")
    winner_url: str = Field(default="https://winner.example.com", description="URL the winning deploy publishes")

    def deploy(
        self,
        script_path: Path,
        *,
        app_name: str,
        environment_name: str | None = None,
        extra_env: Mapping[str, str] = {},
    ) -> str:
        self.deploy_attempts = self.deploy_attempts + 1
        if self.deploy_attempts == 1:
            _publish(self, app_name, self.winner_url)
            raise ModalProxyAppLockedError("The selected app is locked")
        return super().deploy(script_path, app_name=app_name, environment_name=environment_name, extra_env=extra_env)


class _PermanentlyAppLockedInterface(FakeModalInterface):
    """Refuses every deploy as app-locked, and never publishes anything."""

    deploy_attempts: int = Field(default=0, description="How many deploys this interface was asked to perform")

    def deploy(
        self,
        script_path: Path,
        *,
        app_name: str,
        environment_name: str | None = None,
        extra_env: Mapping[str, str] = {},
    ) -> str:
        self.deploy_attempts = self.deploy_attempts + 1
        raise ModalProxyAppLockedError("The selected app is locked")


class _TransientlyFailingDeployInterface(FakeModalInterface):
    """Fails its first deploy with a Modal-side failure another attempt can clear, then succeeds.

    Stands in for Modal failing a deploy of its own accord, as opposed to
    reaching a verdict on the script being deployed.
    """

    deploy_attempts: int = Field(default=0, description="How many deploys this interface was asked to perform")
    failure_type: type[ModalProxyDeployRetryableError] = Field(
        description="The retryable failure the first deploy raises"
    )

    def deploy(
        self,
        script_path: Path,
        *,
        app_name: str,
        environment_name: str | None = None,
        extra_env: Mapping[str, str] = {},
    ) -> str:
        self.deploy_attempts = self.deploy_attempts + 1
        if self.deploy_attempts == 1:
            raise self.failure_type("Modal failed this deploy without judging it")
        return super().deploy(script_path, app_name=app_name, environment_name=environment_name, extra_env=extra_env)


class _FailingDeployInterface(FakeModalInterface):
    """Fails every deploy for a reason another attempt cannot clear."""

    deploy_attempts: int = Field(default=0, description="How many deploys this interface was asked to perform")

    def deploy(
        self,
        script_path: Path,
        *,
        app_name: str,
        environment_name: str | None = None,
        extra_env: Mapping[str, str] = {},
    ) -> str:
        self.deploy_attempts = self.deploy_attempts + 1
        raise ModalProxyError("Image build failed")


def test_an_app_that_already_carries_this_source_is_not_deployed_to_again(
    tmp_path: Path, cg: ConcurrencyGroup
) -> None:
    interface = _PermanentlyAppLockedInterface(root_dir=tmp_path / "modal", concurrency_group=cg)
    _publish(interface, _APP, "https://already-there.example.com")

    url = ensure_function_deployed(_FUNCTION, _APP, _ENV, interface)

    assert url == "https://already-there.example.com"
    assert interface.deploy_attempts == 0


def test_losing_the_deploy_race_takes_the_winners_endpoint_instead_of_deploying_again(
    tmp_path: Path, cg: ConcurrencyGroup
) -> None:
    """A create refused the app lock must adopt the deploy that beat it to this source.

    Deploying anyway is wasted work that holds the lock against every create
    still queued behind it.
    """
    interface = _AppLockedUntilAnotherDeployWinsInterface(root_dir=tmp_path / "modal", concurrency_group=cg)

    url = ensure_function_deployed(_FUNCTION, _APP, _ENV, interface)

    assert url == "https://winner.example.com"
    assert interface.deploy_attempts == 1, "a create that lost the race must not deploy the same source again"


def test_a_deploy_refused_the_app_lock_without_a_winner_is_retried(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    """Contention with nothing published yet still has to deploy -- just not forever."""
    interface = _PermanentlyAppLockedInterface(root_dir=tmp_path / "modal", concurrency_group=cg)

    with pytest.raises(MngrError):
        ensure_function_deployed(_FUNCTION, _APP, _ENV, interface, retry_budget_seconds=0.2, max_backoff_seconds=0.05)

    assert interface.deploy_attempts > 1, "app-lock contention is transient and must be retried"


@pytest.mark.parametrize(
    "failure_type",
    [ModalProxyImageBuilderLostError, ModalProxyDeployTimeoutError],
)
def test_a_deploy_modal_failed_without_judging_it_is_retried(
    failure_type: type[ModalProxyDeployRetryableError], tmp_path: Path, cg: ConcurrencyGroup
) -> None:
    """Modal failing a deploy of its own accord is not a verdict on the script, so deploy it again."""
    interface = _TransientlyFailingDeployInterface(
        root_dir=tmp_path / "modal", concurrency_group=cg, failure_type=failure_type
    )

    url = ensure_function_deployed(_FUNCTION, _APP, _ENV, interface, max_backoff_seconds=0.05)

    assert url.endswith(f"/{_APP}/{_FUNCTION}")
    assert interface.deploy_attempts == 2


def test_a_deploy_that_fails_for_any_other_reason_is_not_retried(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    interface = _FailingDeployInterface(root_dir=tmp_path / "modal", concurrency_group=cg)

    with pytest.raises(MngrError):
        ensure_function_deployed(_FUNCTION, _APP, _ENV, interface)

    assert interface.deploy_attempts == 1


class _RefusedOverMissingFunctionsInterface(FakeModalInterface):
    """Refuses its first deploys because Modal cannot find a function id, then deploys.

    Deploy N is refused over the Nth id, so whether consecutive refusals name
    one id or different ones is up to the test.
    """

    missing_function_ids: tuple[str, ...] = Field(description="The id each refused deploy names, in order")
    deploy_attempts: int = Field(default=0, description="How many deploys this interface was asked to perform")

    def deploy(
        self,
        script_path: Path,
        *,
        app_name: str,
        environment_name: str | None = None,
        extra_env: Mapping[str, str] = {},
    ) -> str:
        self.deploy_attempts = self.deploy_attempts + 1
        if self.deploy_attempts <= len(self.missing_function_ids):
            function_id = self.missing_function_ids[self.deploy_attempts - 1]
            raise ModalProxyDeployFunctionNotFoundError(function_id, f"Function {function_id} not found")
        return super().deploy(script_path, app_name=app_name, environment_name=environment_name, extra_env=extra_env)


def test_a_deploy_refused_again_over_the_same_missing_function_is_not_attempted_a_third_time(
    tmp_path: Path, cg: ConcurrencyGroup
) -> None:
    """A deploy reuses the function ids of the app's current deployment, so every later attempt would name it too."""
    function_id = f"fu-{uuid4().hex}"
    interface = _RefusedOverMissingFunctionsInterface(
        root_dir=tmp_path / "modal", concurrency_group=cg, missing_function_ids=(function_id,) * 1000
    )

    with pytest.raises(ModalDeployRefusedForMissingFunctionMngrError) as exc_info:
        ensure_function_deployed(_FUNCTION, _APP, _ENV, interface, retry_budget_seconds=60.0, max_backoff_seconds=0.01)

    assert interface.deploy_attempts == 2
    message = str(exc_info.value)
    assert f"into app {_APP!r} in environment {_ENV!r} because it cannot find function {function_id}," in message
    assert message.endswith(f"Modal's last refusal: Function {function_id} not found")


def test_deploys_refused_over_different_missing_functions_are_retried(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    """Each deploy losing a race to a concurrent one names an id it minted itself, so the ids differ."""
    interface = _RefusedOverMissingFunctionsInterface(
        root_dir=tmp_path / "modal",
        concurrency_group=cg,
        missing_function_ids=(f"fu-{uuid4().hex}", f"fu-{uuid4().hex}"),
    )

    url = ensure_function_deployed(_FUNCTION, _APP, _ENV, interface, max_backoff_seconds=0.01)

    assert url.endswith(f"/{_APP}/{_FUNCTION}")
    assert interface.deploy_attempts == 3


class _AppPresenceAtDeployInterface(FakeModalInterface):
    """Counts deploys arriving before their app exists."""

    deploy_count_with_app_absent: int = Field(
        default=0, description="Deploys that arrived while the target app did not exist"
    )

    def deploy(
        self,
        script_path: Path,
        *,
        app_name: str,
        environment_name: str | None = None,
        extra_env: Mapping[str, str] = {},
    ) -> str:
        if environment_name is None:
            raise ModalProxyInvalidError("Recording app presence needs a named environment to look the app up in")
        try:
            self.app_lookup(app_name, create_if_missing=False, environment_name=environment_name)
        except ModalProxyNotFoundError:
            self.deploy_count_with_app_absent = self.deploy_count_with_app_absent + 1
        return super().deploy(script_path, app_name=app_name, environment_name=environment_name, extra_env=extra_env)


def test_a_deploy_is_never_what_brings_its_app_into_existence(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    """Concurrent first deploys of one app name knock each other over."""
    interface = _AppPresenceAtDeployInterface(root_dir=tmp_path / "modal", concurrency_group=cg)

    url = ensure_function_deployed(_FUNCTION, _APP, _ENV, interface)

    assert _FUNCTION in url
    assert len(interface.get_deployments()) == 1
    assert interface.deploy_count_with_app_absent == 0


# What `modal deploy` prints as it finishes a deploy that published the route function.
_DEPLOY_OUTPUT = (
    "Created web function snapshot_and_shutdown => https://example--mngr-test-app-snapshot-and-shutdown.modal.run\n"
    "App deployed in 3.142s!"
)


class _DeployReportingSuccessWithoutPublishingInterface(FakeModalInterface):
    """Reports its first deploys as successful without their function ever becoming visible.

    Stands in for the deploy Modal says it performed and then answers
    not-found for, however long it is asked.
    """

    unpublished_deploy_count: int = Field(description="How many deploys report success and publish nothing")
    deploy_output: str = Field(default=_DEPLOY_OUTPUT, description="What each deploy that publishes nothing prints")
    deploy_attempts: int = Field(default=0, description="How many deploys this interface was asked to perform")

    def deploy(
        self,
        script_path: Path,
        *,
        app_name: str,
        environment_name: str | None = None,
        extra_env: Mapping[str, str] = {},
    ) -> str:
        self.deploy_attempts = self.deploy_attempts + 1
        if self.deploy_attempts <= self.unpublished_deploy_count:
            return self.deploy_output
        return super().deploy(script_path, app_name=app_name, environment_name=environment_name, extra_env=extra_env)


class _SlowToAnswerForADeployInterface(FakeModalInterface):
    """Publishes on deploy, but answers not-found for the function until it has been asked enough times.

    Stands in for a function that is published and that Modal is slow to
    answer for, as opposed to one that was never published.
    """

    not_found_lookups_remaining: int = Field(description="How many more function lookups answer not-found")
    deploy_attempts: int = Field(default=0, description="How many deploys this interface was asked to perform")

    def deploy(
        self,
        script_path: Path,
        *,
        app_name: str,
        environment_name: str | None = None,
        extra_env: Mapping[str, str] = {},
    ) -> str:
        self.deploy_attempts = self.deploy_attempts + 1
        deploy_output = super().deploy(
            script_path, app_name=app_name, environment_name=environment_name, extra_env=extra_env
        )
        # The route script publishes its marker under the name it is handed.
        self.register_deployed_function(extra_env["MNGR_MODAL_SOURCE_MARKER_NAME"], app_name=app_name)
        return deploy_output

    def function_from_name(
        self,
        name: str,
        *,
        app_name: str,
        environment_name: str | None = None,
    ) -> FunctionInterface:
        if self.not_found_lookups_remaining > 0:
            self.not_found_lookups_remaining = self.not_found_lookups_remaining - 1
            raise ModalProxyNotFoundError(f"Function not found: {name} in app {app_name}")
        return super().function_from_name(name, app_name=app_name, environment_name=environment_name)


class _UnreadableAppListingInterface(_DeployReportingSuccessWithoutPublishingInterface):
    """Never publishes, and cannot say which apps an environment holds either."""

    # None for a listing that fails outright.
    app_listing: str | None = Field(description="What listing the apps of an environment returns")

    def app_list_json(self, *, environment_name: str) -> str:
        if self.app_listing is None:
            raise ModalProxyError("modal app list refused")
        return self.app_listing


def test_a_deploy_whose_function_cannot_be_found_afterwards_is_deployed_again(
    tmp_path: Path, cg: ConcurrencyGroup
) -> None:
    """A deploy that reported success and left nothing to look up did not establish the function."""
    interface = _DeployReportingSuccessWithoutPublishingInterface(
        root_dir=tmp_path / "modal", concurrency_group=cg, unpublished_deploy_count=1
    )

    url = ensure_function_deployed(
        _FUNCTION, _APP, _ENV, interface, max_backoff_seconds=0.05, lookup_max_backoff_seconds=0.01
    )

    assert url.endswith(f"/{_APP}/{_FUNCTION}")
    assert interface.deploy_attempts == 2


def test_a_function_modal_is_slow_to_answer_for_is_adopted_without_another_deploy(
    tmp_path: Path, cg: ConcurrencyGroup
) -> None:
    """Deploying again is for a function that is still missing, not for one that has since shown up."""
    interface = _SlowToAnswerForADeployInterface(
        root_dir=tmp_path / "modal", concurrency_group=cg, not_found_lookups_remaining=5
    )

    url = ensure_function_deployed(
        _FUNCTION, _APP, _ENV, interface, max_backoff_seconds=0.05, lookup_max_backoff_seconds=0.01
    )

    assert url.endswith(f"/{_APP}/{_FUNCTION}")
    assert interface.not_found_lookups_remaining == 0
    assert interface.deploy_attempts == 1


def test_a_function_that_never_shows_up_fails_with_what_would_explain_it(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    """Nothing else survives a deploy that reported success, so the failure has to carry it."""
    interface = _DeployReportingSuccessWithoutPublishingInterface(
        root_dir=tmp_path / "modal", concurrency_group=cg, unpublished_deploy_count=1000
    )

    with (
        capture_loguru(level="WARNING") as log_output,
        pytest.raises(ModalDeployedFunctionNotFoundMngrError) as exc_info,
    ):
        ensure_function_deployed(
            _FUNCTION,
            _APP,
            _ENV,
            interface,
            retry_budget_seconds=0.3,
            max_backoff_seconds=0.05,
            lookup_max_backoff_seconds=0.01,
        )

    assert interface.deploy_attempts > 1, "the function not showing up is re-attempted until the budget is spent"
    app_id = interface.app_lookup(_APP, create_if_missing=False, environment_name=_ENV).get_app_id()
    message = str(exc_info.value)
    assert f"into app {_APP!r} (id {app_id}) in environment {_ENV!r}" in message
    assert f"Apps named {_APP!r} in that environment: {app_id} (deployed)\n" in message
    assert _DEPLOY_OUTPUT in message
    assert message.endswith(
        f"Failed to look up deployed {_FUNCTION} function after deploy: Function not found: {_FUNCTION} in app {_APP}"
    )
    warnings = log_output.getvalue()
    assert warnings.count("Re-attempting the deploy after attempt") == interface.deploy_attempts - 1
    assert _DEPLOY_OUTPUT in warnings
    assert f"{app_id} (deployed)" in warnings


def test_only_the_end_of_what_a_deploy_printed_is_kept(tmp_path: Path, cg: ConcurrencyGroup) -> None:
    """A deploy that built an image prints its whole build log first, and what it published last."""
    interface = _DeployReportingSuccessWithoutPublishingInterface(
        root_dir=tmp_path / "modal",
        concurrency_group=cg,
        unpublished_deploy_count=1000,
        deploy_output="start-of-the-build-log\n" + "a build log line\n" * 1000 + _DEPLOY_OUTPUT,
    )

    with pytest.raises(ModalDeployedFunctionNotFoundMngrError) as exc_info:
        ensure_function_deployed(
            _FUNCTION,
            _APP,
            _ENV,
            interface,
            retry_budget_seconds=0.0,
            max_backoff_seconds=0.05,
            lookup_max_backoff_seconds=0.01,
        )

    message = str(exc_info.value)
    assert _DEPLOY_OUTPUT in message
    assert "start-of-the-build-log" not in message
    assert len(message) < 3000


@pytest.mark.parametrize(
    ("app_listing", "expected_description"),
    [
        pytest.param(None, "could not be listed (modal app list refused)", id="listing_fails"),
        pytest.param("not json", "could not be read from the listing (", id="listing_is_not_json"),
        pytest.param('[{"id": "ap-1"}]', "could not be read from the listing (", id="listing_lacks_the_keys_read"),
        pytest.param("[]", "none\n", id="no_app_carries_the_name"),
    ],
)
def test_an_app_listing_that_cannot_be_had_does_not_displace_the_failure_it_annotates(
    app_listing: str | None, expected_description: str, tmp_path: Path, cg: ConcurrencyGroup
) -> None:
    interface = _UnreadableAppListingInterface(
        root_dir=tmp_path / "modal", concurrency_group=cg, unpublished_deploy_count=1000, app_listing=app_listing
    )

    with pytest.raises(ModalDeployedFunctionNotFoundMngrError) as exc_info:
        ensure_function_deployed(
            _FUNCTION,
            _APP,
            _ENV,
            interface,
            retry_budget_seconds=0.0,
            max_backoff_seconds=0.05,
            lookup_max_backoff_seconds=0.01,
        )

    message = str(exc_info.value)
    assert f"Apps named {_APP!r} in that environment: {expected_description}" in message
    assert _DEPLOY_OUTPUT in message


def test_the_route_script_creates_the_state_volume_at_the_version_the_backend_opens() -> None:
    """Whichever of the deploy and the backend creates the volume first, the other must be able to open it.

    The route script is standalone and cannot import the constant, so it
    restates it.
    """
    tree = ast.parse(get_route_script_path(_FUNCTION).read_text())
    volume_from_name_calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "from_name"
        and isinstance(node.func.value, ast.Attribute)
        and node.func.value.attr == "Volume"
    ]
    assert len(volume_from_name_calls) == 1
    requested_versions = [keyword.value for keyword in volume_from_name_calls[0].keywords if keyword.arg == "version"]
    assert len(requested_versions) == 1, "the route script must say which version it creates the volume at"
    assert isinstance(requested_versions[0], ast.Constant)
    assert requested_versions[0].value == STATE_VOLUME_FS_VERSION
