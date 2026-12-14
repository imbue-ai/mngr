import json
import tomllib
from ipaddress import IPv4Network
from itertools import combinations
from pathlib import Path
from typing import Final

import pytest
from inline_snapshot import snapshot
from pydantic import AnyUrl
from pydantic import ValidationError

from imbue.imbue_common.primitives import NonEmptyStr
from imbue.imbue_common.primitives import NonNegativeFloat
from imbue.imbue_common.primitives import NonNegativeInt
from imbue.minds.config.data_types import DeployEnvConfig
from imbue.minds.config.data_types import InstallationPaths
from imbue.minds.config.data_types import MANAGEMENT_OVERLAY_CIDR_BY_TIER
from imbue.minds.config.data_types import MANAGEMENT_OVERLAY_SUPERNET_CIDR
from imbue.minds.config.data_types import ManagementPlaneConfig
from imbue.minds.config.data_types import OriginsConfig
from imbue.minds.config.data_types import PlanQuotasConfig
from imbue.minds.config.data_types import ReferralWaitlistDeployConfig
from imbue.minds.config.data_types import WebWorkspacesConfig
from imbue.minds.config.data_types import management_overlay_for_tier
from imbue.minds.config.data_types import parse_agents_from_mngr_output
from imbue.minds.config.loader import committed_deploy_config_tiers
from imbue.minds.config.loader import load_deploy_config
from imbue.minds.errors import ContentDomainError
from imbue.minds.errors import MalformedMngrOutputError
from imbue.minds.errors import ManagementPlaneConfigError
from imbue.minds.primitives import ContentDomain
from imbue.mngr.primitives import AgentId


def test_installation_paths_workspace_dir_uses_agent_id(tmp_path: Path) -> None:
    """Verify workspace_dir incorporates the agent_id into the path."""
    paths = InstallationPaths(data_dir=tmp_path)
    agent_id = AgentId()

    result = paths.workspace_dir(agent_id)
    assert result.parent == tmp_path
    assert str(agent_id) in str(result)


def test_installation_paths_auth_dir_is_under_data_dir(tmp_path: Path) -> None:
    paths = InstallationPaths(data_dir=tmp_path)
    assert paths.auth_dir == tmp_path / "auth"


def test_installation_paths_mngr_host_dir_is_under_data_dir(tmp_path: Path) -> None:
    paths = InstallationPaths(data_dir=tmp_path)
    assert paths.mngr_host_dir == tmp_path / "mngr"


def test_parse_agents_from_mngr_output_extracts_records() -> None:
    """Verify parse_agents_from_mngr_output extracts agent records from JSON."""
    json_str = json.dumps(
        {
            "agents": [
                {"id": "agent-abc123", "name": "selene", "work_dir": "/tmp/minds/selene"},
            ]
        }
    )
    agents = parse_agents_from_mngr_output(json_str)
    assert len(agents) == 1
    assert agents[0]["id"] == "agent-abc123"
    assert agents[0]["name"] == "selene"


def test_parse_agents_from_mngr_output_handles_empty() -> None:
    """Verify parse_agents_from_mngr_output returns empty list for no agents."""
    json_str = json.dumps({"agents": []})
    agents = parse_agents_from_mngr_output(json_str)
    assert agents == []


def test_parse_agents_from_mngr_output_raises_on_non_json() -> None:
    """Non-JSON output is treated as a real upstream bug rather than soft-failed."""
    with pytest.raises(MalformedMngrOutputError, match="Expected JSON object"):
        parse_agents_from_mngr_output("not json at all")


def test_parse_agents_from_mngr_output_raises_on_mixed_output() -> None:
    """stdout is reserved for JSON; if a log/warning leaks onto stdout the upstream is broken."""
    output = "WARNING: some SSH error\n" + json.dumps({"agents": [{"id": "agent-xyz", "name": "test"}]})
    with pytest.raises(MalformedMngrOutputError, match="Expected JSON object"):
        parse_agents_from_mngr_output(output)


def test_parse_agents_from_mngr_output_raises_on_invalid_json_first_line() -> None:
    """A line that starts with '{' but isn't valid JSON surfaces as JSONDecodeError."""
    valid_json = json.dumps({"agents": [{"id": "agent-abc", "name": "test"}]})
    output = "{invalid json here\n" + valid_json
    with pytest.raises(json.JSONDecodeError):
        parse_agents_from_mngr_output(output)


@pytest.mark.parametrize("stdout", ["", "   ", "\n\n", "   \n  \n"])
def test_parse_agents_from_mngr_output_raises_on_empty_stdout(stdout: str) -> None:
    """Empty/blank stdout means mngr produced no output at all, not "no agents"."""
    with pytest.raises(MalformedMngrOutputError, match="stdout was empty/blank"):
        parse_agents_from_mngr_output(stdout)


def test_parse_agents_from_mngr_output_raises_on_missing_agents_key() -> None:
    """A JSON object lacking an 'agents' key is malformed output, not a bare KeyError."""
    output = json.dumps({"not_agents": []})
    with pytest.raises(MalformedMngrOutputError, match="missing 'agents' key"):
        parse_agents_from_mngr_output(output)


def test_plan_quotas_config_to_plan_row_converts_gb_to_bytes() -> None:
    config = PlanQuotasConfig(
        max_remote_workspaces=NonNegativeInt(2),
        max_total_workspaces=NonNegativeInt(10),
        max_buckets=NonNegativeInt(5),
        max_total_bucket_gb=NonNegativeInt(50),
        monthly_llm_spend_usd=NonNegativeFloat(0),
        max_active_synced_workspaces=NonNegativeInt(200),
        max_active_machine_units=NonNegativeInt(16),
        max_total_machine_disk_gb=NonNegativeInt(280),
        max_shared_workspaces=NonNegativeInt(50),
        max_turn_relay_gb_per_month=NonNegativeInt(50),
    )
    row = config.to_plan_row()
    assert row["max_total_bucket_bytes"] == 50 * 1024**3
    assert row["monthly_llm_spend_usd"] == 0.0
    assert row["max_remote_workspaces"] == 2
    # Every quota column the connector's plans table carries is present.
    assert row["max_total_workspaces"] == 10
    assert row["max_active_machine_units"] == 16
    assert row["max_total_machine_disk_gb"] == 280
    assert row["max_shared_workspaces"] == 50
    assert row["max_turn_relay_gb_per_month"] == 50
    assert sorted(row) == [
        "max_active_machine_units",
        "max_active_synced_workspaces",
        "max_buckets",
        "max_remote_workspaces",
        "max_shared_workspaces",
        "max_total_bucket_bytes",
        "max_total_machine_disk_gb",
        "max_total_workspaces",
        "max_turn_relay_gb_per_month",
        "monthly_llm_spend_usd",
    ]


_EXPECTED_DEPLOY_TIERS: Final[frozenset[str]] = frozenset({"ci", "dev", "staging", "production"})


def test_committed_deploy_tomls_all_define_the_launch_plans() -> None:
    """Every tier ships the exact same plan definitions (per-user bumps handle exceptions).

    Tiers are discovered from disk (every ``envs/*/deploy.toml``) rather than
    hardcoded, so a newly-added tier cannot silently diverge; the known four
    are asserted present so a renamed tier cannot drop out of coverage.
    """
    envs_dir = Path(__file__).parent / "envs"
    deploy_paths = sorted(envs_dir.glob("*/deploy.toml"))
    discovered_tiers = {path.parent.name for path in deploy_paths}
    assert _EXPECTED_DEPLOY_TIERS <= discovered_tiers, (
        f"missing deploy.toml for tiers: {sorted(_EXPECTED_DEPLOY_TIERS - discovered_tiers)}"
    )
    plan_blocks_by_tier: dict[str, dict[str, PlanQuotasConfig]] = {}
    for path in deploy_paths:
        raw = tomllib.loads(path.read_text())
        plans = {name: PlanQuotasConfig.model_validate(values) for name, values in raw.get("plans", {}).items()}
        plan_blocks_by_tier[path.parent.name] = plans
    for tier, plans in plan_blocks_by_tier.items():
        assert sorted(plans) == ["ally", "explorer", "free", "guest"], f"tier {tier} is missing a launch plan"
        assert plans == plan_blocks_by_tier["dev"], f"tier {tier} diverges from the shared [plans] values"
    assert plan_blocks_by_tier["dev"]["free"].max_remote_workspaces == 1
    assert plan_blocks_by_tier["dev"]["free"].monthly_llm_spend_usd == 0.0
    assert plan_blocks_by_tier["dev"]["explorer"].monthly_llm_spend_usd == 0.0
    assert plan_blocks_by_tier["dev"]["ally"].monthly_llm_spend_usd == 1000.0
    # The signup-code waitlist's guest plan holds nothing at all (specs/minds-waitlist-signup-codes/spec.md).
    assert all(value == 0 for value in plan_blocks_by_tier["dev"]["guest"].to_plan_row().values())


def test_committed_deploy_tomls_reap_legacy_buckets_only_where_one_env_owns_the_cloudflare_account() -> None:
    """Dev and ci envs share one Cloudflare account, so only staging and production may reap legacy buckets."""
    envs_dir = Path(__file__).parent / "envs"
    reaping_by_tier = {
        path.parent.name: DeployEnvConfig.model_validate(tomllib.loads(path.read_text())).legacy_backup_buckets
        for path in sorted(envs_dir.glob("*/deploy.toml"))
    }
    assert {tier: config is not None and config.is_reaped for tier, config in reaping_by_tier.items()} == {
        "ci": False,
        "dev": False,
        "production": True,
        "staging": True,
    }


def test_committed_deploy_tomls_signup_code_waitlist_only_the_shared_tiers() -> None:
    """Production and staging put new accounts on the signup-code waitlist; dev and ci stay open so signup tests run unchanged."""
    envs_dir = Path(__file__).parent / "envs"
    signup_code_waitlist_by_tier = {
        path.parent.name: DeployEnvConfig.model_validate(tomllib.loads(path.read_text())).ff_signup_code_waitlist
        for path in sorted(envs_dir.glob("*/deploy.toml"))
    }
    assert {
        tier: config is not None and config.is_enabled for tier, config in signup_code_waitlist_by_tier.items()
    } == {
        "ci": False,
        "dev": False,
        "production": True,
        "staging": True,
    }


def test_committed_deploy_tomls_carry_the_referral_waitlist_flag_and_allowlist() -> None:
    """Production and staging commit the referral waitlist on, dev and ci off, each allowlisting the US alone."""
    envs_dir = Path(__file__).parent / "envs"
    referral_waitlist_by_tier = {
        path.parent.name: DeployEnvConfig.model_validate(tomllib.loads(path.read_text())).ff_referral_waitlist
        for path in sorted(envs_dir.glob("*/deploy.toml"))
    }
    assert referral_waitlist_by_tier == {
        "ci": ReferralWaitlistDeployConfig(is_enabled=False, countries_allowlisted=("US",)),
        "dev": ReferralWaitlistDeployConfig(is_enabled=False, countries_allowlisted=("US",)),
        "production": ReferralWaitlistDeployConfig(is_enabled=True, countries_allowlisted=("US",)),
        "staging": ReferralWaitlistDeployConfig(is_enabled=True, countries_allowlisted=("US",)),
    }


@pytest.mark.parametrize(
    ("allowlist_line", "expected_countries"),
    [
        ('countries_allowlisted = ["US", "ZZ"]', ("US", "ZZ")),
        ("countries_allowlisted = []", ()),
    ],
)
def test_deploy_env_config_parses_the_referral_waitlist_block(
    allowlist_line: str, expected_countries: tuple[str, ...]
) -> None:
    raw = tomllib.loads(_minimal_deploy_toml(f"[ff_referral_waitlist]\nis_enabled = true\n{allowlist_line}"))
    loaded = DeployEnvConfig.model_validate(raw)
    assert loaded.ff_referral_waitlist == ReferralWaitlistDeployConfig(
        is_enabled=True, countries_allowlisted=expected_countries
    )


def test_deploy_env_config_without_a_referral_waitlist_block_has_none() -> None:
    assert DeployEnvConfig.model_validate(tomllib.loads(_minimal_deploy_toml(""))).ff_referral_waitlist is None


def test_deploy_env_config_requires_the_allowlist_whenever_the_referral_waitlist_block_is_present() -> None:
    raw = tomllib.loads(_minimal_deploy_toml("[ff_referral_waitlist]\nis_enabled = false"))
    with pytest.raises(ValidationError, match="countries_allowlisted"):
        DeployEnvConfig.model_validate(raw)


@pytest.mark.parametrize("entry", ["us", "USA", "U", "", "U1", "Us"])
def test_referral_waitlist_block_refuses_an_entry_that_is_not_two_uppercase_letters(entry: str) -> None:
    with pytest.raises(ValidationError, match=f"must be two uppercase letters like 'US', got '{entry}'"):
        ReferralWaitlistDeployConfig.model_validate({"is_enabled": True, "countries_allowlisted": ["US", entry]})


def test_committed_deploy_tomls_pool_two_auth_sandboxes_on_every_tier() -> None:
    settings_by_tier = {}
    for tier in ("dev", "staging", "production"):
        web_workspaces = load_deploy_config(tier).web_workspaces
        assert web_workspaces is not None
        settings_by_tier[tier] = (
            int(web_workspaces.auth_sandbox_pool_size),
            web_workspaces.auth_sandbox_pool_regions,
            int(web_workspaces.auth_sandbox_sweep_minutes),
        )
    assert settings_by_tier == {"dev": (2, (), 5), "staging": (2, (), 5), "production": (2, (), 5)}


def test_committed_ci_deploy_toml_enables_web_creates_and_pools_no_auth_sandbox() -> None:
    web_workspaces = load_deploy_config("ci").web_workspaces
    assert web_workspaces is not None
    assert (web_workspaces.template_repo, int(web_workspaces.auth_sandbox_pool_size)) == (
        "github.com/imbue-ai/default-workspace-template",
        0,
    )


def test_web_workspaces_auth_sandbox_pool_defaults_to_no_pool_and_a_five_minute_sweep() -> None:
    web_workspaces = WebWorkspacesConfig()
    assert (web_workspaces.auth_sandbox_pool_size, web_workspaces.auth_sandbox_pool_regions) == (0, ())
    assert web_workspaces.auth_sandbox_sweep_minutes == 5


@pytest.mark.parametrize(
    "overrides",
    [
        {"auth_sandbox_pool_regions": ["us1", "US-2"]},
        {"auth_sandbox_pool_regions": ["1us"]},
        {"auth_sandbox_sweep_minutes": 60},
    ],
)
def test_web_workspaces_rejects_a_bad_auth_sandbox_pool_setting(overrides: dict[str, object]) -> None:
    with pytest.raises(ValidationError, match="auth_sandbox_"):
        WebWorkspacesConfig.model_validate(overrides)


def test_committed_deploy_tomls_gate_the_web_on_the_release_desktops_on_the_shared_tiers() -> None:
    """Production and staging name the release; the dev tier names none, and its deploy writes no gate."""
    minimum_by_tier = {}
    for tier in ("dev", "staging", "production"):
        web_workspaces = load_deploy_config(tier).web_workspaces
        assert web_workspaces is not None
        minimum_by_tier[tier] = web_workspaces.minimum_desktop_version
    assert minimum_by_tier == {"dev": None, "staging": "0.11.0", "production": "0.11.0"}


@pytest.mark.parametrize("value", ["0.11.0", "0", "10.2.33"])
def test_web_workspaces_takes_a_release_or_zero_as_the_minimum_desktop_version(value: str) -> None:
    assert WebWorkspacesConfig.model_validate({"minimum_desktop_version": value}).minimum_desktop_version == value


@pytest.mark.parametrize("value", ["0.11", "v0.11.0", "latest", "0.11.0-beta.1", ""])
def test_web_workspaces_rejects_a_minimum_desktop_version_that_is_no_release(value: str) -> None:
    with pytest.raises(ValidationError, match="minimum_desktop_version"):
        WebWorkspacesConfig.model_validate({"minimum_desktop_version": value})


def test_web_workspaces_takes_no_image_id() -> None:
    with pytest.raises(ValidationError, match="auth_sandbox_image_id"):
        WebWorkspacesConfig.model_validate({"auth_sandbox_image_id": "im-0123"})


def test_web_workspaces_rejects_a_zero_minute_sweep() -> None:
    with pytest.raises(ValidationError):
        WebWorkspacesConfig.model_validate({"auth_sandbox_sweep_minutes": 0})


def test_origins_config_accepts_https_subdomains_of_the_cookie_domain() -> None:
    origins = OriginsConfig(
        accounts_origin=AnyUrl("https://accounts.imbue-staging.com"),
        chrome_origin=AnyUrl("https://minds.imbue-staging.com"),
        cookie_domain=NonEmptyStr("imbue-staging.com"),
    )
    assert origins.accounts_origin.host == "accounts.imbue-staging.com"
    assert origins.chrome_origin.host == "minds.imbue-staging.com"


def test_origins_config_rejects_non_https_origins() -> None:
    with pytest.raises(ValueError, match="must be https"):
        OriginsConfig(
            accounts_origin=AnyUrl("http://accounts.imbue-staging.com"),
            chrome_origin=AnyUrl("https://minds.imbue-staging.com"),
            cookie_domain=NonEmptyStr("imbue-staging.com"),
        )


def test_origins_config_rejects_a_host_outside_the_cookie_domain() -> None:
    with pytest.raises(ValueError, match="not a subdomain"):
        OriginsConfig(
            accounts_origin=AnyUrl("https://accounts.imbue-staging.com"),
            chrome_origin=AnyUrl("https://minds.somewhere-else.com"),
            cookie_domain=NonEmptyStr("imbue-staging.com"),
        )


def test_origins_config_rejects_an_origin_with_a_path() -> None:
    with pytest.raises(ValueError, match="bare origin"):
        OriginsConfig(
            accounts_origin=AnyUrl("https://accounts.imbue-staging.com/login"),
            chrome_origin=AnyUrl("https://minds.imbue-staging.com"),
            cookie_domain=NonEmptyStr("imbue-staging.com"),
        )


@pytest.mark.parametrize(
    ("tier", "apex", "content_domain"),
    [
        ("staging", "imbue-staging.com", "personal-imbue-staging.com"),
        ("production", "imbue.com", "imbue.space"),
    ],
)
def test_committed_browser_tier_deploy_tomls_name_the_studio_origins(
    tier: str, apex: str, content_domain: str
) -> None:
    """The cutover configuration (specs/imbue-studio-rename/04_cutover_rollout.md), pinned so a typo fails here rather than at a deploy."""
    config = load_deploy_config(tier)
    assert config.origins is not None
    assert str(config.origins.cookie_domain) == apex
    assert config.origins.accounts_origin.host == f"accounts.{apex}"
    assert config.origins.chrome_origin.host == f"studio.{apex}"
    assert [origin.host for origin in config.origins.legacy_chrome_origins] == [f"minds.{apex}"]
    assert config.origins.api_origin is not None and config.origins.api_origin.host == f"api.studio.{apex}"
    assert config.origins.llm_origin is not None and config.origins.llm_origin.host == f"llm.studio.{apex}"
    assert config.content_domain == content_domain


def test_every_committed_deploy_toml_names_the_tier_content_domain() -> None:
    """Every tier stamps its own user-content apex; the dev and ci tiers share one and set no origins."""
    expected_content_domain_by_tier = {
        "production": "imbue.space",
        "staging": "personal-imbue-staging.com",
        "dev": "personal-imbue-dev.com",
        "ci": "personal-imbue-dev.com",
    }
    for tier in committed_deploy_config_tiers():
        config = load_deploy_config(tier)
        assert config.content_domain == expected_content_domain_by_tier[tier], tier
        if tier in ("dev", "ci"):
            assert config.origins is None, tier


def test_only_production_keeps_a_legacy_content_domain() -> None:
    """Production's shares made before imbue.space keep their addresses; no other tier has any to keep."""
    for tier in committed_deploy_config_tiers():
        expected = (ContentDomain("personal-imbue.com"),) if tier == "production" else ()
        assert load_deploy_config(tier).legacy_content_domains == expected, tier


def _origins_with_every_field() -> OriginsConfig:
    return OriginsConfig(
        accounts_origin=AnyUrl("https://accounts.imbue-staging.com"),
        chrome_origin=AnyUrl("https://studio.imbue-staging.com"),
        cookie_domain=NonEmptyStr("imbue-staging.com"),
        legacy_chrome_origins=(AnyUrl("https://minds.imbue-staging.com"),),
        api_origin=AnyUrl("https://api.studio.imbue-staging.com"),
        llm_origin=AnyUrl("https://llm.studio.imbue-staging.com"),
    )


def test_origins_config_accepts_legacy_api_and_llm_origins_under_the_cookie_domain() -> None:
    origins = _origins_with_every_field()
    assert [label for label, _origin in origins.labeled_origins()] == [
        "accounts_origin",
        "chrome_origin",
        "legacy_chrome_origins[0]",
        "api_origin",
        "llm_origin",
    ]
    assert origins.legacy_chrome_origins[0].host == "minds.imbue-staging.com"


def test_origins_config_new_fields_default_to_nothing() -> None:
    origins = OriginsConfig(
        accounts_origin=AnyUrl("https://accounts.imbue-staging.com"),
        chrome_origin=AnyUrl("https://minds.imbue-staging.com"),
        cookie_domain=NonEmptyStr("imbue-staging.com"),
    )
    assert origins.legacy_chrome_origins == ()
    assert origins.api_origin is None
    assert origins.llm_origin is None
    assert len(origins.labeled_origins()) == 2


@pytest.mark.parametrize(
    ("field_name", "value", "expected_message"),
    [
        ("legacy_chrome_origins", (AnyUrl("https://minds.somewhere-else.com"),), "not a subdomain"),
        ("legacy_chrome_origins", (AnyUrl("http://minds.imbue-staging.com"),), "must be https"),
        ("api_origin", AnyUrl("https://api.studio.imbue-staging.com/v1"), "bare origin"),
        ("llm_origin", AnyUrl("https://llm.elsewhere.com"), "not a subdomain"),
    ],
)
def test_origins_config_holds_the_new_origins_to_the_same_shape_rule(
    field_name: str, value: object, expected_message: str
) -> None:
    fields = _origins_with_every_field().model_dump()
    fields[field_name] = value
    with pytest.raises(ValueError, match=expected_message):
        OriginsConfig.model_validate(fields)


@pytest.mark.parametrize(
    "legacy_origin",
    ["https://studio.imbue-staging.com", "https://accounts.imbue-staging.com"],
)
def test_origins_config_rejects_a_legacy_origin_that_is_a_current_origin(legacy_origin: str) -> None:
    fields = _origins_with_every_field().model_dump()
    fields["legacy_chrome_origins"] = (AnyUrl(legacy_origin),)
    with pytest.raises(ValueError, match="current chrome or accounts host"):
        OriginsConfig.model_validate(fields)


@pytest.mark.parametrize(
    ("field_name", "value", "expected_message"),
    [
        ("api_origin", AnyUrl("https://studio.imbue-staging.com"), "browser-facing host"),
        ("api_origin", AnyUrl("https://minds.imbue-staging.com"), "browser-facing host"),
        ("llm_origin", AnyUrl("https://accounts.imbue-staging.com"), "browser-facing host"),
        ("llm_origin", AnyUrl("https://minds.imbue-staging.com"), "browser-facing host"),
        ("llm_origin", AnyUrl("https://api.studio.imbue-staging.com"), "share the host"),
    ],
)
def test_origins_config_rejects_api_and_llm_hosts_that_collide(
    field_name: str, value: AnyUrl, expected_message: str
) -> None:
    fields = _origins_with_every_field().model_dump()
    fields[field_name] = value
    with pytest.raises(ValueError, match=expected_message):
        OriginsConfig.model_validate(fields)


@pytest.mark.parametrize("value", ["personal-imbue.com", "personal-imbue-dev.com", "a1.b2.c3"])
def test_content_domain_accepts_dot_joined_lowercase_dns_labels(value: str) -> None:
    assert ContentDomain(value) == value


@pytest.mark.parametrize(
    "value",
    [
        "Personal-Imbue.com",
        "-personal.com",
        "personal-.com",
        "personal..com",
        "personal.com.",
        "under_score.com",
        "x" * 64 + ".com",
    ],
)
def test_content_domain_rejects_anything_but_dns_labels(value: str) -> None:
    with pytest.raises(ContentDomainError, match="dot-joined lowercase DNS labels"):
        ContentDomain(value)


def test_deploy_env_config_validates_content_domain_at_load() -> None:
    raw = tomllib.loads(_minimal_deploy_toml('content_domain = "Personal.com"'))
    with pytest.raises(ValidationError, match="dot-joined lowercase DNS labels"):
        DeployEnvConfig.model_validate(raw)
    loaded = DeployEnvConfig.model_validate(tomllib.loads(_minimal_deploy_toml('content_domain = "personal.com"')))
    assert loaded.content_domain == ContentDomain("personal.com")
    assert loaded.legacy_content_domains == ()


def test_deploy_env_config_loads_legacy_content_domains_beside_a_different_content_domain() -> None:
    raw = tomllib.loads(
        _minimal_deploy_toml(
            'content_domain = "new.example"\nlegacy_content_domains = ["old.example", "older.example"]'
        )
    )
    loaded = DeployEnvConfig.model_validate(raw)
    assert loaded.legacy_content_domains == (ContentDomain("old.example"), ContentDomain("older.example"))


@pytest.mark.parametrize(
    ("top_level_lines", "message"),
    [
        ('legacy_content_domains = ["old.example"]', "needs content_domain to be set"),
        (
            'content_domain = "new.example"\nlegacy_content_domains = ["old.example", "new.example"]',
            "names the current content_domain",
        ),
        (
            'content_domain = "new.example"\nlegacy_content_domains = ["Old.example"]',
            "dot-joined lowercase DNS labels",
        ),
    ],
)
def test_deploy_env_config_rejects_legacy_content_domains_that_cannot_stand(
    top_level_lines: str, message: str
) -> None:
    with pytest.raises(ValidationError, match=message):
        DeployEnvConfig.model_validate(tomllib.loads(_minimal_deploy_toml(top_level_lines)))


def _minimal_deploy_toml(extra_top_level_line: str) -> str:
    return f"""
modal_workspace = "ws"
vault_path_prefix = "secrets/minds/test"
cloudflare_domain = "ops.example.com"
{extra_top_level_line}

[secrets]
services = ["cloudflare"]

[lifecycle]
creates_resources = true
modal_env_strategy = "PER_ENV"
writes_local_state = true
tracks_generation = false
"""


def test_management_plane_config_parses_a_full_document() -> None:
    config = ManagementPlaneConfig.model_validate(
        {
            "wireguard": {
                "listen_port": 51820,
                "operators": [
                    {
                        "name": "josh",
                        "public_key": "wee0+EFoclrCL2Pdf3oT3dKtL3Z2W2Tr9JsbvLzqwLc=",
                        "address": "10.112.0.2",
                    },
                    {
                        "name": "alex",
                        "public_key": "aAWhPfhifGs/d9CO0mkiyJc96qHKK8mmeiM7UXSAi3g=",
                        "address": "10.112.0.3",
                    },
                ],
            },
            "modal_proxy": {
                "proxy_name": "minds-dev-connector",
                "environment_name": "main",
                "static_ips": ["203.0.113.10", "203.0.113.11"],
            },
        }
    )

    assert len(config.wireguard.operators) == 2
    assert str(config.wireguard.operators[0].address) == "10.112.0.2"
    assert config.modal_proxy is not None
    assert str(config.modal_proxy.proxy_name) == "minds-dev-connector"
    assert str(config.modal_proxy.environment_name) == "main"
    assert [str(ip) for ip in config.modal_proxy.static_ips] == ["203.0.113.10", "203.0.113.11"]


def test_management_modal_proxy_config_defaults_to_no_environment_name() -> None:
    config = ManagementPlaneConfig.model_validate(
        {"modal_proxy": {"proxy_name": "minds-dev-connector", "static_ips": ["203.0.113.10"]}}
    )

    assert config.modal_proxy is not None
    assert config.modal_proxy.environment_name is None


def test_management_plane_config_rejects_duplicate_operator_addresses() -> None:
    with pytest.raises(ValidationError, match="addresses must be unique"):
        ManagementPlaneConfig.model_validate(
            {
                "wireguard": {
                    "operators": [
                        {
                            "name": "josh",
                            "public_key": "wee0+EFoclrCL2Pdf3oT3dKtL3Z2W2Tr9JsbvLzqwLc=",
                            "address": "10.112.0.2",
                        },
                        {
                            "name": "alex",
                            "public_key": "aAWhPfhifGs/d9CO0mkiyJc96qHKK8mmeiM7UXSAi3g=",
                            "address": "10.112.0.2",
                        },
                    ],
                },
            }
        )


def test_management_plane_config_rejects_duplicate_operator_names() -> None:
    # `minds-admin wireguard config --operator <name>` selects by name, so duplicates
    # would silently resolve to whichever entry comes first.
    with pytest.raises(ValidationError, match="names must be unique"):
        ManagementPlaneConfig.model_validate(
            {
                "wireguard": {
                    "operators": [
                        {
                            "name": "josh",
                            "public_key": "wee0+EFoclrCL2Pdf3oT3dKtL3Z2W2Tr9JsbvLzqwLc=",
                            "address": "10.112.0.2",
                        },
                        {
                            "name": "josh",
                            "public_key": "aAWhPfhifGs/d9CO0mkiyJc96qHKK8mmeiM7UXSAi3g=",
                            "address": "10.112.0.3",
                        },
                    ],
                },
            }
        )


def test_management_plane_config_rejects_duplicate_operator_public_keys() -> None:
    with pytest.raises(ValidationError, match="public keys must be unique"):
        ManagementPlaneConfig.model_validate(
            {
                "wireguard": {
                    "operators": [
                        {
                            "name": "josh",
                            "public_key": "wee0+EFoclrCL2Pdf3oT3dKtL3Z2W2Tr9JsbvLzqwLc=",
                            "address": "10.112.0.2",
                        },
                        {
                            "name": "alex",
                            "public_key": "wee0+EFoclrCL2Pdf3oT3dKtL3Z2W2Tr9JsbvLzqwLc=",
                            "address": "10.112.0.3",
                        },
                    ],
                },
            }
        )


def test_management_overlay_allocations_are_disjoint_carves_of_the_supernet() -> None:
    # Disjointness is what lets one operator machine hold several tiers'
    # tunnels at once; the supernet bound keeps every allocation inside the
    # reserved block (clear of the Tailscale/CGNAT range and the box-local
    # 10.201.0.0/16 per-slice range).
    supernet = IPv4Network(MANAGEMENT_OVERLAY_SUPERNET_CIDR)
    allocations = [management_overlay_for_tier(tier) for tier in sorted(MANAGEMENT_OVERLAY_CIDR_BY_TIER)]
    for allocation in allocations:
        assert allocation.overlay.subnet_of(supernet), allocation
        assert allocation.operator_block.subnet_of(allocation.overlay)
        assert allocation.operator_block.prefixlen == 24
    for first, second in combinations(allocations, 2):
        assert not first.overlay.overlaps(second.overlay), (first, second)


def test_management_overlay_allocation_table_matches_the_agreed_layout() -> None:
    assert dict(MANAGEMENT_OVERLAY_CIDR_BY_TIER) == snapshot(
        {"production": "10.64.0.0/11", "staging": "10.96.0.0/16", "ci": "10.104.0.0/16", "dev": "10.112.0.0/16"}
    )


def test_management_overlay_for_tier_rejects_an_unknown_tier() -> None:
    with pytest.raises(ManagementPlaneConfigError, match="no management overlay"):
        management_overlay_for_tier("karaoke")


@pytest.mark.parametrize(
    "malformed_key",
    [
        # A 45-character paste with a stray '=': only base64 characters, so a charset check passes it.
        "Ux1S91tQAYjU5lMVdc7ab7dGFebbziqFwiCvvfQfvCw==",
        # 44 characters that decode to 32 bytes but are not canonical (the final group's padding bits
        # are set); wg refuses it, so a length check alone is not enough.
        "Ux1S91tQAYjU5lMVdc7ab7dGFebbziqFwiCvvfQfvCx=",
        # Valid base64, but not 32 bytes.
        "c2hvcnQ=",
        "opkey1=",
        # Not base64 at all.
        "not a key",
    ],
)
def test_management_plane_config_rejects_operator_public_keys_that_are_not_wireguard_keys(malformed_key: str) -> None:
    # The on-box wg check only catches such a key once a sync has reached a
    # box; the loader refuses it before it can be committed or pushed at all.
    with pytest.raises(ValidationError, match="is not a WireGuard public key"):
        ManagementPlaneConfig.model_validate(
            {"wireguard": {"operators": [{"name": "gabriel", "public_key": malformed_key, "address": "10.112.0.4"}]}}
        )


def test_management_plane_config_accepts_a_32_byte_base64_operator_public_key() -> None:
    config = ManagementPlaneConfig.model_validate(
        {
            "wireguard": {
                "operators": [
                    {
                        "name": "josh",
                        "public_key": "Ux1S91tQAYjU5lMVdc7ab7dGFebbziqFwiCvvfQfvCw=",
                        "address": "10.112.0.2",
                    }
                ]
            }
        }
    )

    assert str(config.wireguard.operators[0].public_key) == "Ux1S91tQAYjU5lMVdc7ab7dGFebbziqFwiCvvfQfvCw="


def test_management_plane_config_rejects_operator_values_that_cannot_render_on_one_line() -> None:
    # name and public_key are rendered verbatim into the box's wg0.conf inside
    # a root-executed prep heredoc, so multi-line (or non-base64-key) values
    # must be rejected at parse time.
    with pytest.raises(ValidationError, match="must be a single line"):
        ManagementPlaneConfig.model_validate(
            {
                "wireguard": {
                    "operators": [
                        {
                            "name": "josh\nevil",
                            "public_key": "wee0+EFoclrCL2Pdf3oT3dKtL3Z2W2Tr9JsbvLzqwLc=",
                            "address": "10.112.0.2",
                        }
                    ]
                }
            }
        )
    with pytest.raises(ValidationError, match="base64"):
        ManagementPlaneConfig.model_validate(
            {
                "wireguard": {
                    "operators": [
                        {
                            "name": "josh",
                            "public_key": "wee0+EFoclrCL2Pdf3oT3dKtL3Z2W2Tr9JsbvLzqwLc=\nevil",
                            "address": "10.112.0.2",
                        }
                    ]
                }
            }
        )


def test_management_plane_config_rejects_an_out_of_range_listen_port() -> None:
    # The port is rendered into every box's wg0.conf and every operator client
    # config, so an out-of-range value must fail at parse time instead of
    # on-box when wg-quick rejects the rendered file.
    with pytest.raises(ValidationError, match="not a valid UDP port"):
        ManagementPlaneConfig.model_validate({"wireguard": {"listen_port": 651820}})


def test_management_plane_config_rejects_a_named_proxy_with_no_static_ips() -> None:
    # A named proxy with an empty allowlist would lock the connector out of
    # every gen-2 box the moment prep applies the :22 policy.
    with pytest.raises(ValidationError, match="static_ips must not be empty"):
        ManagementPlaneConfig.model_validate({"modal_proxy": {"proxy_name": "minds-dev-connector", "static_ips": []}})
