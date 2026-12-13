from pathlib import Path

import pytest
from pydantic import AnyUrl
from pydantic import ValidationError

from imbue.imbue_common.primitives import NonEmptyStr
from imbue.minds.bootstrap import BootstrapError
from imbue.minds.config.data_types import ClientEnvConfig
from imbue.minds.config.data_types import DeployEnvConfig
from imbue.minds.config.data_types import ManagementPlaneConfig
from imbue.minds.config.data_types import SshCaConfig
from imbue.minds.config.data_types import management_overlay_for_tier
from imbue.minds.config.loader import EnvConfigError
from imbue.minds.config.loader import _assert_operators_inside_tier_operator_block
from imbue.minds.config.loader import bundled_client_config_path_or_none
from imbue.minds.config.loader import committed_deploy_config_tiers
from imbue.minds.config.loader import load_client_config
from imbue.minds.config.loader import load_deploy_config
from imbue.minds.config.loader import per_env_secret_services
from imbue.minds.config.loader import repo_tier_client_config_path
from imbue.minds.config.loader import resolve_client_config_path
from imbue.mngr_latchkey.doorway_source import DoorwayRepository

_VALID_CLIENT_TOML = (
    'connector_url = "https://connector.example.com/"\nlitellm_proxy_url = "https://litellm.example.com/"\n'
)


def test_load_client_config_round_trip(tmp_path: Path) -> None:
    """A valid client TOML deserializes into the expected ClientEnvConfig."""
    path = tmp_path / "client.toml"
    path.write_text(_VALID_CLIENT_TOML)
    config = load_client_config(path)
    assert config == ClientEnvConfig(
        connector_url=AnyUrl("https://connector.example.com/"),
        litellm_proxy_url=AnyUrl("https://litellm.example.com/"),
    )


def test_a_client_config_that_names_no_doorway_repository_follows_the_release_repository(tmp_path: Path) -> None:
    path = tmp_path / "client.toml"
    path.write_text(_VALID_CLIENT_TOML)

    assert load_client_config(path).doorway_repository is DoorwayRepository.RELEASE


def test_a_client_config_names_the_repository_of_development_builds(tmp_path: Path) -> None:
    path = tmp_path / "client.toml"
    path.write_text(_VALID_CLIENT_TOML + 'doorway_repository = "DEV"\n')

    assert load_client_config(path).doorway_repository is DoorwayRepository.DEV


def test_a_client_config_that_names_a_doorway_repository_nobody_serves_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "client.toml"
    path.write_text(_VALID_CLIENT_TOML + 'doorway_repository = "NIGHTLY"\n')

    with pytest.raises(EnvConfigError, match="Invalid client config"):
        load_client_config(path)


def test_load_client_config_missing_required_field(tmp_path: Path) -> None:
    """A TOML missing connector_url surfaces as EnvConfigError."""
    path = tmp_path / "client.toml"
    path.write_text('litellm_proxy_url = "https://litellm.example.com/"\n')
    with pytest.raises(EnvConfigError, match="Invalid client config"):
        load_client_config(path)


def test_load_client_config_invalid_url(tmp_path: Path) -> None:
    path = tmp_path / "client.toml"
    path.write_text('connector_url = "not-a-url"\nlitellm_proxy_url = "https://litellm.example.com/"\n')
    with pytest.raises(EnvConfigError, match="Invalid client config"):
        load_client_config(path)


def test_load_client_config_missing_file(tmp_path: Path) -> None:
    with pytest.raises(EnvConfigError, match="Cannot read client config"):
        load_client_config(tmp_path / "does_not_exist.toml")


def test_load_client_config_malformed_toml(tmp_path: Path) -> None:
    path = tmp_path / "client.toml"
    path.write_text("this is = not [valid toml")
    with pytest.raises(EnvConfigError, match="Failed to parse client config"):
        load_client_config(path)


def test_load_deploy_config_dev_tier_round_trip() -> None:
    """The committed dev/deploy.toml parses cleanly."""
    config = load_deploy_config("dev")
    assert isinstance(config, DeployEnvConfig)
    assert config.vault_path_prefix == "secrets/minds/dev"
    assert "cloudflare" in config.secrets.services
    assert "supertokens" in config.secrets.services


def test_load_deploy_config_ci_tier_round_trip() -> None:
    """The committed ci/deploy.toml parses cleanly."""
    config = load_deploy_config("ci")
    assert isinstance(config, DeployEnvConfig)
    assert config.vault_path_prefix == "secrets/minds/ci"
    assert "cloudflare" in config.secrets.services
    assert "supertokens" in config.secrets.services


@pytest.mark.parametrize("tier", ["dev", "staging", "production", "ci"])
def test_deploy_config_secrets_match_canonical_per_env_services(tier: str) -> None:
    """Every tier must push exactly the per-env secrets the deployed apps reference.

    Regression guard: the connector app references each
    ``<svc>-<tier>-<deploy_id>`` Modal Secret named in
    ``per_env_secret_services()`` via ``Secret.from_name``, so a tier whose
    ``[secrets].services`` omits one makes ``modal deploy`` fail with
    "Secret ... not found in environment".
    """
    config = load_deploy_config(tier)
    assert set(config.secrets.services) == set(per_env_secret_services())


def test_committed_deploy_config_tiers_lists_only_the_directories_with_a_deploy_toml() -> None:
    # ``ci-snapshot/`` (client.toml only) and ``_bundled/`` sit alongside the
    # tiers under envs/ and must not be reported as tiers.
    assert committed_deploy_config_tiers() == ["ci", "dev", "production", "staging"]


def test_load_deploy_config_unknown_tier_raises() -> None:
    with pytest.raises(EnvConfigError, match="No deploy config found for tier"):
        load_deploy_config("not_a_real_tier")


def test_load_client_config_rejects_extra_fields(tmp_path: Path) -> None:
    """The ClientEnvConfig model has extra='forbid' so a stray secrets table is rejected.

    This is one of the layers that keeps secrets out of a committed
    staging/production client.toml.
    """
    path = tmp_path / "client.toml"
    path.write_text(_VALID_CLIENT_TOML + '\n[secrets]\nFOO = "bar"\n')
    with pytest.raises(EnvConfigError, match="Invalid client config"):
        load_client_config(path)


def test_repo_tier_client_config_path_resolves_under_envs_dir() -> None:
    """The returned path is `apps/minds/imbue/minds/config/envs/<tier>/client.toml`."""
    path = repo_tier_client_config_path("staging")
    assert path.name == "client.toml"
    assert path.parent.name == "staging"
    assert path.parent.parent.name == "envs"


def test_bundled_client_config_path_or_none_default_is_none() -> None:
    """The committed repo has no `_bundled/client.toml` -- it ships empty.

    Build-time `bundleClientConfig()` writes the file when
    `MINDS_CLIENT_CONFIG_BUNDLE` is set; an uninstalled dev tree has
    nothing there.
    """
    assert bundled_client_config_path_or_none() is None


@pytest.mark.parametrize(
    ("tier", "is_deployed"),
    [("dev", False), ("staging", True), ("production", True), ("ci", False)],
)
def test_every_committed_deploy_toml_analytics_enablement_matches_bringup_state(tier: str, is_deployed: bool) -> None:
    """Analytics is on only for tiers whose bringup runbook has run (staging + production: 2026-08-26); flipping a tier is a deliberate edit."""
    config = load_deploy_config(tier)
    assert config.analytics.is_deployed is is_deployed


def test_management_plane_loader_rejects_an_operator_outside_the_tier_operator_block() -> None:
    # The block membership check lives in the loader (only it knows the tier);
    # an address in the tier's BOX range would eventually collide with a box.
    config = ManagementPlaneConfig.model_validate(
        {
            "wireguard": {
                "operators": [
                    {
                        "name": "josh",
                        "public_key": "wee0+EFoclrCL2Pdf3oT3dKtL3Z2W2Tr9JsbvLzqwLc=",
                        "address": "10.112.1.5",
                    }
                ]
            }
        }
    )

    with pytest.raises(EnvConfigError, match="operator block"):
        _assert_operators_inside_tier_operator_block(config, "dev", Path("deploy.toml"))


@pytest.mark.parametrize(
    ("tier", "instance_flavor"),
    [("dev", "d2-4"), ("staging", "d2-4"), ("production", "b3-16")],
)
def test_committed_deploy_toml_names_the_machine_of_the_tier_openobserve_instance(
    tier: str, instance_flavor: str
) -> None:
    """The provisioning recipe orders exactly this flavor, so a changed size is a reviewed change here.

    Dev and staging share the small machine on purpose: an instance short of
    room should show on them before it does on production's larger one.
    """
    observability = load_deploy_config(tier).observability
    assert observability is not None
    assert observability.instance_flavor == instance_flavor


def test_committed_ci_deploy_toml_owns_no_openobserve_instance() -> None:
    # ci envs report to the dev tier's instance.
    assert load_deploy_config("ci").observability is None


def test_committed_ci_deploy_toml_has_no_management_plane() -> None:
    # The ci tier's gen-2 boxes stay open on purpose (no Modal Proxy, no :22
    # lockdown); pinned so a [management_plane] table there is deliberate.
    assert load_deploy_config("ci").management_plane is None


@pytest.mark.parametrize(
    ("tier", "static_ip"),
    [
        ("staging", "98.90.51.49"),
        ("production", "52.206.40.121"),
    ],
)
def test_committed_shared_tier_deploy_toml_carries_its_management_plane(tier: str, static_ip: str) -> None:
    # Both shared tiers' proxies were created on 2026-09-13 (Modal us-east) and
    # every gen-2 box on the tier allowlists exactly these addresses on :22, so
    # an edit here changes who can reach the fleet's management sshd.
    config = load_deploy_config(tier).management_plane

    assert config is not None
    assert int(config.wireguard.listen_port) == 51820
    assert len(config.wireguard.operators) >= 1
    operator_block = management_overlay_for_tier(tier).operator_block
    assert all(operator.address in operator_block for operator in config.wireguard.operators)
    assert config.modal_proxy is not None
    assert str(config.modal_proxy.proxy_name) == "mind-connector-east"
    assert str(config.modal_proxy.environment_name) == "main"
    assert [str(ip) for ip in config.modal_proxy.static_ips] == [static_ip]


def test_committed_dev_deploy_toml_carries_the_activated_management_plane() -> None:
    # The dev tier's [management_plane] table is activated (the gen-2 canary's
    # management plane): at least one operator peer, and the shared workspace
    # proxy named with its environment and at least one allowlisted static IP.
    config = load_deploy_config("dev").management_plane

    assert config is not None
    assert int(config.wireguard.listen_port) == 51820
    assert len(config.wireguard.operators) >= 1
    # Every committed operator sits inside the dev tier's operator block (the
    # loader enforces it; this pins the committed file itself).
    dev_operator_block = management_overlay_for_tier("dev").operator_block
    assert all(operator.address in dev_operator_block for operator in config.wireguard.operators)
    assert config.modal_proxy is not None
    assert str(config.modal_proxy.proxy_name) == "minds-dev-connector"
    assert str(config.modal_proxy.environment_name) == "main"
    assert len(config.modal_proxy.static_ips) >= 1


def test_ssh_ca_config_accepts_an_openssh_public_key_line_and_rejects_junk() -> None:
    config = SshCaConfig(public_key=NonEmptyStr("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFAKE minds-dev-ssh-ca"))
    assert str(config.public_key).startswith("ssh-ed25519 ")
    with pytest.raises(ValidationError):
        SshCaConfig(public_key=NonEmptyStr("not-a-key"))


@pytest.mark.parametrize(
    ("tier", "ca_key"),
    [
        ("dev", "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAICDn/NBtT5XWAmOSPj2S6kXsvEPAoORm1x3ZSkRIX+XW"),
        ("ci", "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIO1I1Y1NYn86jMrvCxLkIoMq7nXCNiMgxf6Am1BtCUCO"),
        ("staging", "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIImy5mn5Tp2Ofq17LQVNhlq2Ldyb5NQSyvLagAMKx7rq"),
    ],
)
def test_committed_deploy_toml_carries_the_tier_ca_from_its_vault_mount(tier: str, ca_key: str) -> None:
    # dev and ci brought their CAs up on 2026-09-09, staging on 2026-09-13; every
    # gen-2 box, VM, and container on the tier pins exactly this key, so an edit
    # here is a CA rotation, and no two tiers may share a key.
    ssh_ca = load_deploy_config(tier).ssh_ca
    assert ssh_ca is not None
    assert str(ssh_ca.public_key).startswith(ca_key)


def test_resolve_client_config_path_prefers_the_explicit_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("MINDS_ROOT_NAME", "minds-dev-alice")
    explicit = tmp_path / "client.toml"
    assert resolve_client_config_path(explicit) == explicit


def test_resolve_client_config_path_defaults_to_production_when_nothing_is_exported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MINDS_ROOT_NAME", raising=False)
    resolved = resolve_client_config_path(None)
    assert resolved == repo_tier_client_config_path("production")
    assert load_client_config(resolved).connector_url.host is not None


def test_resolve_client_config_path_defaults_to_production_for_the_production_root_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MINDS_ROOT_NAME", "minds")
    assert resolve_client_config_path(None) == repo_tier_client_config_path("production")


def test_resolve_client_config_path_refuses_a_half_activated_non_production_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MINDS_ROOT_NAME", "minds-staging")
    with pytest.raises(EnvConfigError, match="names a non-production env"):
        resolve_client_config_path(None)


def test_resolve_client_config_path_rejects_an_illegal_root_name(monkeypatch: pytest.MonkeyPatch) -> None:
    """A value that is not a root name at all gets the bootstrap pattern error, not the half-activated one."""
    monkeypatch.setenv("MINDS_ROOT_NAME", "devminds")
    with pytest.raises(BootstrapError, match="does not match"):
        resolve_client_config_path(None)
