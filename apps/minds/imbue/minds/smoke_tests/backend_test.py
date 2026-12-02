from pathlib import Path

import pytest

from imbue.minds.config.loader import load_deploy_config
from imbue.minds.envs.primitives import DevEnvName
from imbue.minds.smoke_tests.backend import persistent_account_file_or_none
from imbue.minds.smoke_tests.backend import resolve_smoke_backend
from imbue.minds.smoke_tests.backend import resolve_smoke_client_config_path
from imbue.minds.smoke_tests.backend import stop_retention_wait_seconds
from imbue.minds.smoke_tests.primitives import ACTIVATED_CLIENT_CONFIG_PATH_ENV_VAR
from imbue.minds.smoke_tests.primitives import SmokeConfigError

_COMMITTED_TIERS = ("production", "staging")


@pytest.mark.parametrize("tier", _COMMITTED_TIERS)
def test_a_committed_tier_is_resolved_from_the_repo(tier: str) -> None:
    config_path = resolve_smoke_client_config_path(DevEnvName(tier))
    assert config_path.is_file()
    assert config_path.parent.name == tier


@pytest.mark.parametrize("tier", _COMMITTED_TIERS)
def test_a_committed_tier_s_backend_carries_every_surface_a_run_probes(tier: str) -> None:
    backend = resolve_smoke_backend(DevEnvName(tier), resolve_smoke_client_config_path(DevEnvName(tier)))

    assert str(backend.env_name) == tier
    assert str(backend.tier) == tier
    assert str(backend.connector_url).startswith("https://")
    assert str(backend.litellm_proxy_url).startswith("https://")
    assert str(backend.accounts_origin).startswith("https://")


@pytest.mark.parametrize("tier", _COMMITTED_TIERS)
def test_a_committed_tier_s_backend_carries_the_stop_retention_window_its_deploy_config_stamps(tier: str) -> None:
    backend = resolve_smoke_backend(DevEnvName(tier), resolve_smoke_client_config_path(DevEnvName(tier)))

    storage = load_deploy_config(tier).storage
    assert storage is not None
    # A committed tier stamps a window, which the journey's restore from storage waits out.
    assert backend.stop_retention_seconds is not None
    assert backend.stop_retention_seconds == storage.stop_retention_seconds


def test_a_dev_env_without_an_activation_says_how_to_activate_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ACTIVATED_CLIENT_CONFIG_PATH_ENV_VAR, raising=False)
    with pytest.raises(SmokeConfigError, match="env activate"):
        resolve_smoke_client_config_path(DevEnvName("dev-smoke"))


def test_a_dev_env_whose_activated_config_is_absent_says_to_deploy_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ACTIVATED_CLIENT_CONFIG_PATH_ENV_VAR, str(tmp_path / "client.toml"))
    with pytest.raises(SmokeConfigError, match="before smoke-testing it"):
        resolve_smoke_client_config_path(DevEnvName("dev-smoke"))


def test_a_dev_env_is_resolved_from_its_activated_config(activated_dev_env: DevEnvName) -> None:
    backend = resolve_smoke_backend(activated_dev_env, resolve_smoke_client_config_path(activated_dev_env))

    assert str(backend.tier) == "dev"
    assert str(backend.connector_url).startswith("https://rsc-dev-smoke.example.run")
    # A dev tier has no dedicated accounts domain, so the connector serves its pages.
    assert str(backend.accounts_origin).startswith("https://rsc-dev-smoke.example.run")


@pytest.mark.parametrize("tier", _COMMITTED_TIERS)
def test_a_committed_tier_keeps_its_persistent_account_in_no_file(tier: str) -> None:
    assert persistent_account_file_or_none(DevEnvName(tier)) is None


def test_a_dev_env_keeps_its_persistent_account_beside_its_activated_config(
    tmp_path: Path, activated_dev_env: DevEnvName
) -> None:
    account_file = persistent_account_file_or_none(activated_dev_env)

    assert account_file is not None
    assert account_file.parent == tmp_path
    assert account_file != resolve_smoke_client_config_path(activated_dev_env)


def test_the_wait_for_a_stopped_workspace_to_leave_its_server_outlasts_the_tier_s_retention_window() -> None:
    assert stop_retention_wait_seconds(600) > 600
    assert stop_retention_wait_seconds(60) > 60
    # The room left for the finalize that follows the window does not depend on the window.
    assert stop_retention_wait_seconds(600) - 600 == stop_retention_wait_seconds(60) - 60


def test_a_tier_that_stamps_no_retention_window_cannot_run_the_restore() -> None:
    with pytest.raises(SmokeConfigError, match="stop_retention_seconds"):
        stop_retention_wait_seconds(None)
