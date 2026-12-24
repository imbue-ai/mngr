"""Unit tests for the pi-coding plugin."""

import inspect
import json
import os
import shlex
from collections.abc import Callable
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from typing import cast

import pluggy
import pytest
from pydantic import ValidationError

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.mngr.agents.installation import VersionMismatchPolicy
from imbue.mngr.agents.update_policy import AgentUpdatePolicy
from imbue.mngr.api.preservation import get_local_preserved_agent_dir
from imbue.mngr.api.testing import FakeHost
from imbue.mngr.config.data_types import MngrConfig
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.config.overlay_merge import merge_models_via_overlay
from imbue.mngr.errors import AgentInstallationError
from imbue.mngr.errors import AgentStartError
from imbue.mngr.errors import InvalidUpgradeInputError
from imbue.mngr.errors import SendMessageError
from imbue.mngr.errors import UserInputError
from imbue.mngr.hosts.host import Host
from imbue.mngr.interfaces.agent import HasCompactionMixin
from imbue.mngr.interfaces.data_types import CommandResult
from imbue.mngr.interfaces.data_types import FileType
from imbue.mngr.interfaces.data_types import HarnessFileSpec
from imbue.mngr.interfaces.host import AgentEnvironmentOptions
from imbue.mngr.interfaces.host import CreateAgentOptions
from imbue.mngr.interfaces.host import HostLocation
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import AgentName
from imbue.mngr.primitives import AgentTypeName
from imbue.mngr.primitives import CommandString
from imbue.mngr.primitives import OutputStyleName
from imbue.mngr.primitives import SystemPromptText
from imbue.mngr.primitives import WaitingReason
from imbue.mngr.providers.local.instance import LocalProviderInstance
from imbue.mngr.utils.testing import capture_loguru
from imbue.mngr.utils.testing import make_command_agent
from imbue.mngr.utils.testing import make_mngr_ctx
from imbue.mngr_pi_coding.plugin import PiCodingAgent
from imbue.mngr_pi_coding.plugin import PiCodingAgentConfig
from imbue.mngr_pi_coding.plugin import _APPEND_SYSTEM_FILE_NAME
from imbue.mngr_pi_coding.plugin import _INBOX_FILE_NAME
from imbue.mngr_pi_coding.plugin import _LIFECYCLE_EXTENSION_NAME
from imbue.mngr_pi_coding.plugin import _PI_NPM_PACKAGE
from imbue.mngr_pi_coding.plugin import _SESSION_FILE_NAME
from imbue.mngr_pi_coding.plugin import _SESSION_STARTED_SENTINEL_NAME
from imbue.mngr_pi_coding.plugin import _add_hide_thinking_block
from imbue.mngr_pi_coding.plugin import _inbox_append_command
from imbue.mngr_pi_coding.plugin import _load_resource
from imbue.mngr_pi_coding.plugin import _read_pi_trust
from imbue.mngr_pi_coding.plugin import _serialize_pi_trust
from imbue.mngr_pi_coding.plugin import _waiting_reason
from imbue.mngr_pi_coding.plugin import agent_field_generators
from imbue.mngr_pi_coding.plugin import register_agent_aliases
from imbue.mngr_pi_coding.plugin import register_agent_type
from imbue.mngr_pi_coding.testing import make_local_pi_agent

# Test helpers


class _StubHost(FakeHost):
    """FakeHost that stubs specific commands, records them, and provides get_env_var.

    Kept local to this test module for now; if another plugin needs the same
    substring-command-stub + env-var behavior it should be promoted onto the
    shared FakeHost in imbue.mngr.api.testing.
    """

    command_results: dict[str, CommandResult] = {}
    env_vars: dict[str, str] = {}
    executed_commands: list[str] = []

    def _execute_command(
        self,
        command: str,
        user: str | None = None,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        timeout_seconds: float | None = None,
    ) -> CommandResult:
        self.executed_commands.append(command)
        for pattern, result in self.command_results.items():
            if pattern in command:
                return result
        return super()._execute_command(command, user, cwd, env, timeout_seconds)

    def get_env_var(self, key: str) -> str | None:
        return self.env_vars.get(key)


def _fake_host(host_dir: Path, *, is_local: bool = True) -> Any:
    """Create a FakeHost typed as Any to satisfy OnlineHostInterface parameters in tests."""
    return FakeHost(host_dir=host_dir, is_local=is_local)


def _stub_host(
    host_dir: Path,
    *,
    is_local: bool = True,
    command_results: dict[str, CommandResult] | None = None,
) -> Any:
    """Create a _StubHost typed as Any to satisfy OnlineHostInterface parameters in tests."""
    return _StubHost(
        host_dir=host_dir,
        is_local=is_local,
        command_results=command_results or {},
    )


def _make_options(
    *,
    adopt_session: tuple[str, ...] = (),
    source_agent_state_location: HostLocation | None = None,
) -> CreateAgentOptions:
    return CreateAgentOptions(
        name=AgentName("test"),
        agent_type=AgentTypeName("pi-coding"),
        environment=AgentEnvironmentOptions(),
        adopt_session=adopt_session,
        source_agent_state_location=source_agent_state_location,
    )


def _make_test_mngr_ctx(tmp_path: Path, *, is_auto_approve: bool = False) -> MngrContext:
    return make_mngr_ctx(
        config=MngrConfig(),
        pm=pluggy.PluginManager("mngr"),
        profile_dir=tmp_path / "profile",
        is_interactive=False,
        is_auto_approve=is_auto_approve,
        concurrency_group=ConcurrencyGroup(name="test"),
    )


def _setup_home_pi(tmp_path: Path) -> Path:
    """Create a fake ~/.pi/agent/ directory and return the home path."""
    home_pi = tmp_path / "home" / ".pi" / "agent"
    home_pi.mkdir(parents=True)
    return tmp_path / "home"


# PiCodingAgentConfig tests


def test_pi_coding_agent_config_has_correct_defaults() -> None:
    config = PiCodingAgentConfig()

    assert str(config.command) == "pi"
    assert config.cli_args == ()
    assert config.parent_type is None
    assert config.sync_home_settings is True
    assert config.hide_thinking_block is True
    assert config.share_home_npm_dir is False
    assert config.sync_auth is True
    assert config.check_installation is True
    assert config.resume_session is True
    assert config.emit_common_transcript is True
    assert config.emit_raw_transcript is True


def test_pi_coding_agent_config_merge_with_override() -> None:
    base = PiCodingAgentConfig()
    override = PiCodingAgentConfig(cli_args=("--verbose",))

    merged, _ = merge_models_via_overlay(base, override)

    assert isinstance(merged, PiCodingAgentConfig)
    assert merged.cli_args == ("--verbose",)
    assert str(merged.command) == "pi"


# PiCodingAgent method tests


def test_pi_coding_agent_is_concrete_and_instantiable() -> None:
    # PiCodingAgent subclasses BaseAgent directly (not InteractiveTuiAgent) and must
    # implement every abstract method it inherits (e.g. assemble_command,
    # get_expected_process_name, send_message) or it could not be instantiated to
    # create agents. inspect.isabstract is the observable property that guards this;
    # the actual behavior of those methods is exercised by the other unit tests here
    # and by the release e2e.
    assert inspect.isabstract(PiCodingAgent) is False


def test_get_expected_process_name_returns_pi(pi_agent: PiCodingAgent) -> None:
    assert pi_agent.get_expected_process_name() == "pi"


def test_register_agent_type_returns_correct_tuple() -> None:
    name, agent_class, config_class = register_agent_type()

    assert name == "pi-coding"
    assert agent_class is PiCodingAgent
    assert config_class is PiCodingAgentConfig


def test_register_agent_aliases_maps_pi_to_pi_coding() -> None:
    assert register_agent_aliases() == {"pi": "pi-coding"}


def test_modify_env_vars_sets_pi_dir(pi_agent: PiCodingAgent, tmp_path: Path) -> None:
    env_vars: dict[str, str] = {}
    pi_agent.modify_env_vars(_fake_host(tmp_path), env_vars)
    assert "PI_CODING_AGENT_DIR" in env_vars
    assert "plugin/pi_coding" in env_vars["PI_CODING_AGENT_DIR"]


def test_get_pi_config_dir(pi_agent: PiCodingAgent) -> None:
    config_dir = pi_agent.get_pi_config_dir()
    assert str(config_dir).endswith("plugin/pi_coding")


def test_get_provision_file_transfers_returns_empty(pi_agent: PiCodingAgent, tmp_path: Path) -> None:
    host = _fake_host(tmp_path)
    options = _make_options()
    mngr_ctx = _make_test_mngr_ctx(tmp_path)
    assert pi_agent.get_provision_file_transfers(host, options, mngr_ctx) == []


# on_before_provisioning tests


def test_on_before_provisioning_warns_when_no_credentials(
    pi_agent: PiCodingAgent,
    tmp_path: Path,
    log_warnings: list[str],
) -> None:
    """on_before_provisioning warns when no API credentials are found anywhere."""
    # _has_api_credentials_available reads Path.home()/.pi/agent/auth.json; the autouse
    # setup_test_mngr_env fixture points HOME at tmp_path, which has no auth.json.
    host = _stub_host(tmp_path, is_local=False)
    options = _make_options()
    mngr_ctx = _make_test_mngr_ctx(tmp_path)

    pi_agent.on_before_provisioning(host, options, mngr_ctx)

    assert any("No API credentials detected" in message for message in log_warnings)


def test_on_before_provisioning_does_not_warn_when_auth_file_present(
    pi_agent: PiCodingAgent,
    tmp_path: Path,
    log_warnings: list[str],
) -> None:
    """on_before_provisioning stays silent when ~/.pi/agent/auth.json holds credentials."""
    # HOME is redirected to tmp_path by the autouse setup_test_mngr_env fixture.
    pi_auth_dir = tmp_path / ".pi" / "agent"
    pi_auth_dir.mkdir(parents=True)
    (pi_auth_dir / "auth.json").write_text('{"anthropic": {"type": "api_key"}}')
    host = _stub_host(tmp_path, is_local=False)
    options = _make_options()
    mngr_ctx = _make_test_mngr_ctx(tmp_path)

    pi_agent.on_before_provisioning(host, options, mngr_ctx)

    assert not any("No API credentials detected" in message for message in log_warnings)


# Provisioning tests


def test_setup_local_config_dir_symlinks_auth(tmp_path: Path, pi_agent: PiCodingAgent, local_host: Host) -> None:
    home = _setup_home_pi(tmp_path)
    (home / ".pi" / "agent" / "auth.json").write_text('{"anthropic": {}}')

    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True)

    host = local_host
    config = PiCodingAgentConfig()

    pi_agent._setup_local_config_dir(host, config, config_dir, home)

    auth_link = config_dir / "auth.json"
    assert auth_link.is_symlink()
    assert Path(os.readlink(auth_link)) == home / ".pi" / "agent" / "auth.json"


def test_setup_remote_config_dir_copies_auth(tmp_path: Path, pi_agent: PiCodingAgent) -> None:
    home = _setup_home_pi(tmp_path)
    auth_content = '{"anthropic": {"type": "api_key"}}'
    (home / ".pi" / "agent" / "auth.json").write_text(auth_content)

    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True)

    host = _fake_host(tmp_path, is_local=False)
    config = PiCodingAgentConfig()

    pi_agent._setup_remote_config_dir(host, config, config_dir, home)

    assert (config_dir / "auth.json").read_text() == auth_content


def test_setup_local_config_dir_symlinks_settings(tmp_path: Path, pi_agent: PiCodingAgent, local_host: Host) -> None:
    home = _setup_home_pi(tmp_path)
    (home / ".pi" / "agent" / "settings.json").write_text('{"defaultModel": "sonnet"}')

    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True)

    host = local_host
    config = PiCodingAgentConfig(sync_home_settings=True, hide_thinking_block=False)

    pi_agent._setup_local_config_dir(host, config, config_dir, home)

    settings_link = config_dir / "settings.json"
    assert settings_link.is_symlink()
    assert Path(os.readlink(settings_link)) == home / ".pi" / "agent" / "settings.json"


def test_setup_local_config_dir_skips_settings_when_disabled(
    tmp_path: Path, pi_agent: PiCodingAgent, local_host: Host
) -> None:
    home = _setup_home_pi(tmp_path)
    (home / ".pi" / "agent" / "settings.json").write_text('{"defaultModel": "sonnet"}')

    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True)

    host = local_host
    config = PiCodingAgentConfig(sync_home_settings=False, hide_thinking_block=False)

    pi_agent._setup_local_config_dir(host, config, config_dir, home)

    assert not (config_dir / "settings.json").exists()


@pytest.mark.parametrize(
    ("settings_content", "expected"),
    [
        (None, {"hideThinkingBlock": True}),
        ("  \n", {"hideThinkingBlock": True}),
        ('{"defaultModel": "sonnet"}', {"defaultModel": "sonnet", "hideThinkingBlock": True}),
        ('{"externalEditor": "café"}', {"externalEditor": "café", "hideThinkingBlock": True}),
        ('{"hideThinkingBlock": false}', None),
        ("not json", None),
        ("[1, 2]", None),
    ],
)
def test_add_hide_thinking_block(settings_content: str | None, expected: dict[str, Any] | None) -> None:
    result = _add_hide_thinking_block(settings_content)

    assert (None if result is None else json.loads(result)) == expected
    # The user's text is written as is, not as \uXXXX escapes.
    assert result is None or "\\u" not in result


def test_setup_local_config_dir_writes_own_settings_with_hidden_thinking(
    tmp_path: Path, pi_agent: PiCodingAgent, local_host: Host
) -> None:
    home = _setup_home_pi(tmp_path)
    home_settings = home / ".pi" / "agent" / "settings.json"
    home_settings.write_text('{"defaultModel": "sonnet"}')

    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True)
    # A symlink left by an earlier provision must be replaced, not written through.
    (config_dir / "settings.json").symlink_to(home_settings)

    pi_agent._setup_local_config_dir(local_host, PiCodingAgentConfig(), config_dir, home)

    settings = config_dir / "settings.json"
    assert not settings.is_symlink()
    assert json.loads(settings.read_text()) == {"defaultModel": "sonnet", "hideThinkingBlock": True}
    assert home_settings.read_text() == '{"defaultModel": "sonnet"}'


def test_setup_local_config_dir_keeps_symlink_when_user_sets_hidden_thinking(
    tmp_path: Path, pi_agent: PiCodingAgent, local_host: Host
) -> None:
    home = _setup_home_pi(tmp_path)
    home_settings = home / ".pi" / "agent" / "settings.json"
    home_settings.write_text('{"hideThinkingBlock": false}')

    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True)

    pi_agent._setup_local_config_dir(local_host, PiCodingAgentConfig(), config_dir, home)

    settings = config_dir / "settings.json"
    assert settings.is_symlink()
    assert Path(os.readlink(settings)) == home_settings


@pytest.mark.parametrize(
    ("own_settings", "expected"),
    [
        # Settings changed inside the agent survive a re-provision; the user's own choice of the key wins.
        (
            {"defaultModel": "haiku", "hideThinkingBlock": False},
            {"defaultModel": "haiku", "hideThinkingBlock": False},
        ),
        # An own file without the key (e.g. one pi wrote itself) keeps its contents and gains the key.
        ({"defaultModel": "haiku"}, {"defaultModel": "haiku", "hideThinkingBlock": True}),
    ],
)
def test_setup_local_config_dir_keeps_agents_own_settings_on_reprovision(
    tmp_path: Path,
    pi_agent: PiCodingAgent,
    local_host: Host,
    own_settings: dict[str, Any],
    expected: dict[str, Any],
) -> None:
    home = _setup_home_pi(tmp_path)
    (home / ".pi" / "agent" / "settings.json").write_text('{"defaultModel": "sonnet"}')

    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True)
    (config_dir / "settings.json").write_text(json.dumps(own_settings))

    pi_agent._setup_local_config_dir(local_host, PiCodingAgentConfig(), config_dir, home)

    settings = config_dir / "settings.json"
    assert not settings.is_symlink()
    assert json.loads(settings.read_text()) == expected


def test_setup_local_config_dir_hides_thinking_without_synced_settings(
    tmp_path: Path, pi_agent: PiCodingAgent, local_host: Host
) -> None:
    home = _setup_home_pi(tmp_path)
    (home / ".pi" / "agent" / "settings.json").write_text('{"defaultModel": "sonnet"}')

    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True)

    pi_agent._setup_local_config_dir(local_host, PiCodingAgentConfig(sync_home_settings=False), config_dir, home)

    assert json.loads((config_dir / "settings.json").read_text()) == {"hideThinkingBlock": True}


def test_setup_local_config_dir_symlinks_resource_dirs(
    tmp_path: Path, pi_agent: PiCodingAgent, local_host: Host
) -> None:
    home = _setup_home_pi(tmp_path)
    (home / ".pi" / "agent" / "skills").mkdir()
    (home / ".pi" / "agent" / "prompts").mkdir()
    # `agents` holds subagent definitions read by subagent extensions.
    (home / ".pi" / "agent" / "agents").mkdir()

    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True)

    host = local_host
    config = PiCodingAgentConfig(sync_home_settings=True)

    pi_agent._setup_local_config_dir(host, config, config_dir, home)

    skills_link = config_dir / "skills"
    prompts_link = config_dir / "prompts"
    agents_link = config_dir / "agents"
    assert skills_link.is_symlink()
    assert prompts_link.is_symlink()
    assert agents_link.is_symlink()
    assert Path(os.readlink(skills_link)) == home / ".pi" / "agent" / "skills"
    assert Path(os.readlink(prompts_link)) == home / ".pi" / "agent" / "prompts"
    assert Path(os.readlink(agents_link)) == home / ".pi" / "agent" / "agents"


@pytest.mark.rsync
def test_setup_local_config_dir_seeds_npm_as_copy(tmp_path: Path, pi_agent: PiCodingAgent, local_host: Host) -> None:
    """The home npm extension install is copied (never symlinked) into the per-agent dir.

    The seed is what keeps pi's first boot from spending 45-55s in npm before
    the readiness sentinel; a symlinked node_modules would race across
    concurrent agent startups.
    """
    home = _setup_home_pi(tmp_path)
    npm_package_dir = home / ".pi" / "agent" / "npm" / "node_modules" / "pi-subagents"
    npm_package_dir.mkdir(parents=True)
    (npm_package_dir / "package.json").write_text('{"name": "pi-subagents"}')

    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True)

    pi_agent._setup_local_config_dir(local_host, PiCodingAgentConfig(sync_home_settings=True), config_dir, home)

    seeded = config_dir / "npm"
    assert not seeded.is_symlink()
    assert (seeded / "node_modules" / "pi-subagents" / "package.json").read_text() == '{"name": "pi-subagents"}'


def test_setup_local_config_dir_shares_npm_as_symlink_when_enabled(
    tmp_path: Path, pi_agent: PiCodingAgent, local_host: Host
) -> None:
    """With share_home_npm_dir, the per-agent npm dir is a symlink to the shared home npm.

    The stable shared path is what lets pi's jiti transpile cache (keyed by absolute
    path) hit across agents; a per-agent copy sits at a unique path and misses.
    """
    home = _setup_home_pi(tmp_path)
    npm_package_dir = home / ".pi" / "agent" / "npm" / "node_modules" / "pi-subagents"
    npm_package_dir.mkdir(parents=True)
    (npm_package_dir / "package.json").write_text('{"name": "pi-subagents"}')

    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True)

    pi_agent._setup_local_config_dir(
        local_host, PiCodingAgentConfig(sync_home_settings=True, share_home_npm_dir=True), config_dir, home
    )

    seeded = config_dir / "npm"
    assert seeded.is_symlink()
    assert Path(os.readlink(seeded)) == home / ".pi" / "agent" / "npm"
    # The symlink resolves to the real shared package, so pi reads the seeded extension.
    assert (seeded / "node_modules" / "pi-subagents" / "package.json").read_text() == '{"name": "pi-subagents"}'


def test_setup_local_config_dir_skips_npm_seed_when_home_has_none(
    tmp_path: Path, pi_agent: PiCodingAgent, local_host: Host
) -> None:
    home = _setup_home_pi(tmp_path)

    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True)

    pi_agent._setup_local_config_dir(local_host, PiCodingAgentConfig(sync_home_settings=True), config_dir, home)

    assert not (config_dir / "npm").exists()


def test_setup_remote_config_dir_copies_settings(tmp_path: Path, pi_agent: PiCodingAgent) -> None:
    home = _setup_home_pi(tmp_path)
    settings_content = '{"defaultModel": "sonnet"}'
    (home / ".pi" / "agent" / "settings.json").write_text(settings_content)

    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True)

    host = _fake_host(tmp_path, is_local=False)
    config = PiCodingAgentConfig(sync_home_settings=True, sync_auth=False, hide_thinking_block=False)

    pi_agent._setup_remote_config_dir(host, config, config_dir, home)

    assert (config_dir / "settings.json").read_text() == settings_content


def test_setup_remote_config_dir_adds_hidden_thinking_to_settings(tmp_path: Path, pi_agent: PiCodingAgent) -> None:
    home = _setup_home_pi(tmp_path)
    (home / ".pi" / "agent" / "settings.json").write_text('{"defaultModel": "sonnet"}')

    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True)

    host = _fake_host(tmp_path, is_local=False)
    pi_agent._setup_remote_config_dir(host, PiCodingAgentConfig(sync_auth=False), config_dir, home)

    assert json.loads((config_dir / "settings.json").read_text()) == {
        "defaultModel": "sonnet",
        "hideThinkingBlock": True,
    }


def test_setup_remote_config_dir_copies_resource_files(tmp_path: Path, pi_agent: PiCodingAgent) -> None:
    home = _setup_home_pi(tmp_path)
    skills_dir = home / ".pi" / "agent" / "skills"
    skills_dir.mkdir()
    (skills_dir / "test-skill.md").write_text("# Test Skill")

    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True)

    host = _fake_host(tmp_path, is_local=False)
    config = PiCodingAgentConfig(sync_home_settings=True, sync_auth=False)

    # Resource dirs are transferred via host.copy_local_directory (rsync). FakeHost's
    # copy_local_directory does a local shutil copytree, so the files land under config_dir.
    # NOTE: FakeHost ignores the rsync --include/--exclude args this code passes, so
    # this test only confirms resource files get transferred -- it does NOT verify the
    # include/exclude filtering (e.g. it would not catch a broken dir_name list). The
    # real rsync filter mechanism is exercised by the host.copy_directory tests in
    # libs/mngr (test_host.py).
    pi_agent._setup_remote_config_dir(host, config, config_dir, home)

    assert (config_dir / "skills" / "test-skill.md").read_text() == "# Test Skill"


def test_setup_skips_sync_when_disabled(tmp_path: Path, pi_agent: PiCodingAgent) -> None:
    home = _setup_home_pi(tmp_path)
    (home / ".pi" / "agent" / "auth.json").write_text('{"test": true}')
    (home / ".pi" / "agent" / "settings.json").write_text('{"test": true}')

    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True)

    host = _fake_host(tmp_path, is_local=True)
    config = PiCodingAgentConfig(sync_home_settings=False, sync_auth=False, hide_thinking_block=False)

    pi_agent._setup_local_config_dir(host, config, config_dir, home)

    assert not (config_dir / "auth.json").exists()
    assert not (config_dir / "settings.json").exists()


def test_provision_raises_when_pi_not_installed_locally(tmp_path: Path, pi_agent: PiCodingAgent) -> None:
    host = _stub_host(
        tmp_path,
        is_local=True,
        command_results={"command -v pi": CommandResult(stdout="", stderr="", success=False)},
    )
    options = _make_options()
    mngr_ctx = _make_test_mngr_ctx(tmp_path, is_auto_approve=False)

    with pytest.raises(AgentInstallationError, match="pi is not installed"):
        pi_agent.provision(host, options, mngr_ctx)


def test_provision_auto_installs_on_remote(tmp_path: Path, make_pi_agent: Callable[..., PiCodingAgent]) -> None:
    host = _stub_host(
        tmp_path,
        is_local=False,
        command_results={
            "command -v pi": CommandResult(stdout="", stderr="", success=False),
            "npm install -g": CommandResult(stdout="installed", stderr="", success=True),
            "mkdir -p": CommandResult(stdout="", stderr="", success=True),
        },
    )
    config = PiCodingAgentConfig(check_installation=True, sync_auth=False, sync_home_settings=False)
    agent = make_pi_agent(agent_config=config, host=host)
    options = _make_options()
    # is_auto_approve so the workspace-trust gate proceeds silently (the autouse
    # HOME redirect keeps the global trust write inside the test's temp home).
    mngr_ctx = _make_test_mngr_ctx(tmp_path, is_auto_approve=True)

    # The trust gate resolves the git source via the concurrency group, which
    # must be active (it is during real provisioning).
    with mngr_ctx.concurrency_group:
        agent.provision(host, options, mngr_ctx)

    # The install branch must actually run: provision would otherwise complete
    # silently (the only other command, mkdir -p, also succeeds) without installing pi.
    assert any(f"npm install -g {_PI_NPM_PACKAGE}" in command for command in host.executed_commands)


def test_provision_raises_when_remote_install_disabled(tmp_path: Path, pi_agent: PiCodingAgent) -> None:
    host = _stub_host(
        tmp_path,
        is_local=False,
        command_results={"command -v pi": CommandResult(stdout="", stderr="", success=False)},
    )
    options = _make_options()
    mngr_ctx = make_mngr_ctx(
        config=MngrConfig(is_remote_agent_installation_allowed=False),
        pm=pluggy.PluginManager("mngr"),
        profile_dir=tmp_path / "profile",
        is_interactive=False,
        is_auto_approve=False,
        concurrency_group=ConcurrencyGroup(name="test"),
    )

    with pytest.raises(AgentInstallationError, match="automatic remote installation is disabled"):
        pi_agent.provision(host, options, mngr_ctx)


def test_provision_verifies_pinned_version_through_the_pi_binary_with_check_installation_off(
    tmp_path: Path, make_pi_agent: Callable[..., PiCodingAgent]
) -> None:
    # A wrapper command (like a workspace's OOM launcher) may not resolve where provisioning
    # runs; probing through it would fail and skip the check, so the pin must be verified via
    # the binary -- and with check_installation off, which only governs install-if-missing.
    host = _stub_host(
        tmp_path,
        command_results={
            "launch_wrapper.py": CommandResult(stdout="", stderr="can't open file", success=False),
            "pi --version": CommandResult(stdout="", stderr="0.9.0", success=True),
        },
    )
    config = PiCodingAgentConfig(
        check_installation=False,
        version="1.2.3",
        command=CommandString("python3 ./launch_wrapper.py pi"),
        sync_auth=False,
        sync_home_settings=False,
    )
    agent = make_pi_agent(agent_config=config, host=host)
    mngr_ctx = _make_test_mngr_ctx(tmp_path, is_auto_approve=True)

    with mngr_ctx.concurrency_group, pytest.raises(AgentInstallationError, match="pi version mismatch"):
        agent.provision(host, _make_options(), mngr_ctx)


def test_provision_warns_and_completes_on_version_mismatch_under_warn(
    tmp_path: Path, make_pi_agent: Callable[..., PiCodingAgent]
) -> None:
    # pi writes --version to stderr.
    host = _stub_host(
        tmp_path,
        command_results={"pi --version": CommandResult(stdout="", stderr="0.9.0", success=True)},
    )
    config = PiCodingAgentConfig(
        check_installation=False,
        version="1.2.3",
        version_mismatch=VersionMismatchPolicy.WARN,
        sync_auth=False,
        sync_home_settings=False,
    )
    agent = make_pi_agent(agent_config=config, host=host)
    mngr_ctx = _make_test_mngr_ctx(tmp_path, is_auto_approve=True)

    with mngr_ctx.concurrency_group, capture_loguru() as log_output:
        agent.provision(host, _make_options(), mngr_ctx)

    warning = log_output.getvalue()
    assert "pi version mismatch" in warning
    assert "0.9.0" in warning
    assert agent._get_lifecycle_extension_path().read_text() == _load_resource(_LIFECYCLE_EXTENSION_NAME)


# Transcript mixin


def test_is_common_transcript_enabled_reflects_config(pi_agent: PiCodingAgent) -> None:
    assert pi_agent.is_common_transcript_enabled is True
    object.__setattr__(pi_agent, "agent_config", PiCodingAgentConfig(emit_common_transcript=False))
    assert pi_agent.is_common_transcript_enabled is False


def test_transcript_scripts_are_empty_because_extension_emits(pi_agent: PiCodingAgent) -> None:
    # pi emits both transcript layers from the lifecycle extension, so there are
    # no commands/ converter scripts to provision (unlike claude/agy).
    assert pi_agent.get_raw_transcript_scripts() == {}
    assert pi_agent.get_common_transcript_scripts() == {}


# modify_env_vars: lifecycle-extension knobs


def test_modify_env_vars_sets_extension_knobs(pi_agent: PiCodingAgent, tmp_path: Path) -> None:
    env_vars: dict[str, str] = {}
    pi_agent.modify_env_vars(_fake_host(tmp_path), env_vars)
    assert env_vars["MNGR_PI_AGENT_TYPE"] == "pi-coding"
    assert env_vars["MNGR_PI_EMIT_COMMON_TRANSCRIPT"] == "1"
    assert env_vars["MNGR_PI_EMIT_RAW_TRANSCRIPT"] == "1"


def test_modify_env_vars_reflects_disabled_transcripts(pi_agent: PiCodingAgent, tmp_path: Path) -> None:
    object.__setattr__(
        pi_agent,
        "agent_config",
        PiCodingAgentConfig(emit_common_transcript=False, emit_raw_transcript=False),
    )
    env_vars: dict[str, str] = {}
    pi_agent.modify_env_vars(_fake_host(tmp_path), env_vars)
    assert env_vars["MNGR_PI_EMIT_COMMON_TRANSCRIPT"] == "0"
    assert env_vars["MNGR_PI_EMIT_RAW_TRANSCRIPT"] == "0"


def test_get_install_command_installs_latest_by_default(pi_agent: PiCodingAgent) -> None:
    assert pi_agent.get_install_command() == "npm install -g @earendil-works/pi-coding-agent"


def test_get_install_command_pins_version(make_pi_agent: Callable[..., PiCodingAgent]) -> None:
    agent = make_pi_agent(agent_config=PiCodingAgentConfig(version="1.2.3"))
    assert agent.get_install_command() == "npm install -g @earendil-works/pi-coding-agent@1.2.3"


def test_modify_env_vars_skips_version_check_when_policy_never(
    make_pi_agent: Callable[..., PiCodingAgent], tmp_path: Path
) -> None:
    agent = make_pi_agent(agent_config=PiCodingAgentConfig(update_policy=AgentUpdatePolicy.NEVER))
    env_vars: dict[str, str] = {}
    agent.modify_env_vars(_fake_host(tmp_path), env_vars)
    assert env_vars["PI_SKIP_VERSION_CHECK"] == "1"


def test_modify_env_vars_skips_version_check_by_default_on_attended_local(
    pi_agent: PiCodingAgent, tmp_path: Path
) -> None:
    """The default policy disables pi's startup version check, even on an attended local host."""
    env_vars: dict[str, str] = {}
    pi_agent.modify_env_vars(_fake_host(tmp_path, is_local=True), env_vars)
    assert env_vars["PI_SKIP_VERSION_CHECK"] == "1"


def test_modify_env_vars_leaves_version_check_when_policy_auto(
    make_pi_agent: Callable[..., PiCodingAgent], tmp_path: Path
) -> None:
    """Explicit AUTO opts back into pi's startup version check (no PI_SKIP_VERSION_CHECK)."""
    agent = make_pi_agent(agent_config=PiCodingAgentConfig(update_policy=AgentUpdatePolicy.AUTO))
    env_vars: dict[str, str] = {}
    agent.modify_env_vars(_fake_host(tmp_path, is_local=True), env_vars)
    assert "PI_SKIP_VERSION_CHECK" not in env_vars


# assemble_command


def test_assemble_command_loads_extension_and_resumes(pi_agent: PiCodingAgent, tmp_path: Path) -> None:
    host = _fake_host(tmp_path)
    command = str(pi_agent.assemble_command(host, (), None))
    ext_path = str(pi_agent._get_lifecycle_extension_path())

    assert ext_path.endswith("commands/mngr_pi_lifecycle.ts")
    assert "-e " in command
    assert ext_path in command
    # Resume is shell-evaluated from the recorded session file path.
    assert "pi_session_file" in command
    assert "--session" in command
    # The forwarded args stay last on the invocation itself; only the stderr capture
    # follows them.
    assert command.rstrip().endswith(
        '"$@" 2> >(tee -i ' + shlex.quote(str(pi_agent._get_agent_dir() / "stderr.log")) + " >&2)"
    )
    # No backgrounded helper: the lifecycle-detected process is plain pi.
    assert pi_agent.get_expected_process_name() == "pi"


def test_assemble_command_stamps_process_started_and_clears_active(pi_agent: PiCodingAgent, tmp_path: Path) -> None:
    # Every launch/resume stamps the process-start boundary (so the activity tracker can
    # ignore a stale mid-turn tail) and clears a crash-stale `active` marker.
    command = str(pi_agent.assemble_command(_fake_host(tmp_path), (), None))
    assert "pi_process_started" in command
    assert "touch " in command
    assert "/active" in command


def test_assemble_command_omits_resume_when_disabled(pi_agent: PiCodingAgent, tmp_path: Path) -> None:
    object.__setattr__(pi_agent, "agent_config", PiCodingAgentConfig(resume_session=False))
    host = _fake_host(tmp_path)
    command = str(pi_agent.assemble_command(host, (), None))

    assert "--session" not in command
    assert "pi_session_file" not in command
    assert "-e " in command
    assert str(pi_agent._get_lifecycle_extension_path()) in command
    # A fresh agent needs the stderr capture as much as a resuming one: this branch
    # returns its own command, so it can lose the redirect on its own.
    assert command.rstrip().endswith(
        "2> >(tee -i " + shlex.quote(str(pi_agent._get_agent_dir() / "stderr.log")) + " >&2)"
    )


def test_assemble_command_preserves_cli_and_agent_args(pi_agent: PiCodingAgent, tmp_path: Path) -> None:
    object.__setattr__(pi_agent, "agent_config", PiCodingAgentConfig(cli_args=("--thinking", "high")))
    host = _fake_host(tmp_path)
    command = str(pi_agent.assemble_command(host, ("--model", "claude"), None))

    assert "--thinking high" in command
    assert "--model claude" in command


def test_assemble_command_adds_approve_when_auto_dismiss_dialogs(pi_agent: PiCodingAgent, tmp_path: Path) -> None:
    # auto_dismiss_dialogs_at_startup launches pi with --approve so it auto-trusts the project
    # folder (pi's native unattended path), and the trust dialog never blocks.
    object.__setattr__(pi_agent, "agent_config", PiCodingAgentConfig(auto_dismiss_dialogs_at_startup=True))
    command = str(pi_agent.assemble_command(_fake_host(tmp_path), (), None))
    assert "--approve" in command


def test_assemble_command_omits_approve_by_default(pi_agent: PiCodingAgent, tmp_path: Path) -> None:
    # Default config does not auto-dismiss, so --approve is not added: pi decides
    # trust itself (the dialog, or a previously seeded trust decision).
    command = str(pi_agent.assemble_command(_fake_host(tmp_path), (), None))
    assert "--approve" not in command


# Lifecycle extension provisioning + readiness


def test_provision_lifecycle_extension_writes_resource(pi_agent: PiCodingAgent, tmp_path: Path) -> None:
    host = _fake_host(tmp_path, is_local=True)
    pi_agent._provision_lifecycle_extension(host)
    extension_path = pi_agent._get_lifecycle_extension_path()
    assert extension_path.read_text() == _load_resource(_LIFECYCLE_EXTENSION_NAME)


# System prompt: output style + append_system_prompt -> APPEND_SYSTEM.md


class _StyleReadingHost:
    """Minimal host exposing only what ``read_output_style_files`` touches (mirrors codex's)."""

    def __init__(self, styles_dir: Path, style_body: str) -> None:
        self._styles_dir = styles_dir
        self._style_body = style_body

    def path_exists(self, path: Path) -> bool:
        return path == self._styles_dir

    def list_directory(self, path: Path, recursive: bool = False) -> list[Any]:
        return [SimpleNamespace(path="engineering-subordinate.md", file_type=FileType.FILE)]

    def read_text_file(self, path: Path) -> str:
        return self._style_body


def test_append_system_stacks_prompts_then_style_body(tmp_path: Path) -> None:
    """pi has no output-style setting, so the appended prompts and the style body share one file.

    Stacked prompt blocks come first (in order), the style body verbatim last -- identical to how
    codex builds its developer_instructions. Three sentinels so a dropped/reordered piece is visible.
    """
    styles_dir = tmp_path / "work" / ".agents" / "output-styles"
    style_body = "---\nname: Engineering Subordinate\n---\nSENTINEL_C"
    agent = PiCodingAgent.model_construct(
        agent_config=PiCodingAgentConfig(
            output_style=OutputStyleName("Engineering Subordinate"),
            append_system_prompt=(SystemPromptText("SENTINEL_A"), SystemPromptText("SENTINEL_B")),
        ),
        work_dir=tmp_path / "work",
    )
    blob = agent._build_append_system(cast(Any, _StyleReadingHost(styles_dir, style_body)))
    assert blob is not None
    for sentinel in ("SENTINEL_A", "SENTINEL_B", "SENTINEL_C"):
        assert sentinel in blob, f"{sentinel} missing from APPEND_SYSTEM.md body"
    assert blob.index("SENTINEL_A") < blob.index("SENTINEL_B") < blob.index("SENTINEL_C")


def test_append_system_is_none_when_nothing_contributed() -> None:
    agent = PiCodingAgent.model_construct(agent_config=PiCodingAgentConfig(), work_dir=Path("/nonexistent"))
    assert agent._build_append_system(cast(Any, object())) is None


def test_provision_writes_append_system_md(make_pi_agent: Callable[..., PiCodingAgent], tmp_path: Path) -> None:
    """The appended prompt lands in APPEND_SYSTEM.md in the per-agent pi config dir (pi appends it)."""
    agent = make_pi_agent(agent_config=PiCodingAgentConfig(append_system_prompt=(SystemPromptText("HELLO_APPEND"),)))
    host = _fake_host(tmp_path, is_local=True)
    agent.get_pi_config_dir().mkdir(parents=True, exist_ok=True)
    agent._provision_append_system_prompt(host)
    assert (agent.get_pi_config_dir() / _APPEND_SYSTEM_FILE_NAME).read_text() == "HELLO_APPEND"


def test_wait_for_ready_signal_non_creating_just_runs_start_action(pi_agent: PiCodingAgent) -> None:
    calls: list[int] = []
    pi_agent.wait_for_ready_signal(is_readiness_awaited=False, start_action=lambda: calls.append(1))
    assert calls == [1]


def test_wait_for_ready_signal_returns_once_sentinel_present(pi_agent: PiCodingAgent) -> None:
    # With the readiness sentinel already written, the creation path returns
    # immediately (the sentinel short-circuits before any pane capture).
    sentinel = pi_agent._get_agent_dir() / "pi_session_started"
    sentinel.parent.mkdir(parents=True, exist_ok=True)
    sentinel.write_text("1")
    calls: list[int] = []
    pi_agent.wait_for_ready_signal(is_readiness_awaited=True, start_action=lambda: calls.append(1))
    assert calls == [1]


def test_wait_for_ready_after_restart_returns_on_the_sentinel_get_ready_signal_paths_names(
    pi_agent: PiCodingAgent,
) -> None:
    (ready_signal_path,) = pi_agent.get_ready_signal_paths()
    sentinel = pi_agent._get_agent_dir() / ready_signal_path
    sentinel.parent.mkdir(parents=True, exist_ok=True)
    sentinel.write_text("1")

    pi_agent.wait_for_ready_after_restart(timeout=0.1)

    assert ready_signal_path == Path(_SESSION_STARTED_SENTINEL_NAME)


@pytest.mark.tmux
def test_wait_for_ready_after_restart_raises_when_the_extension_writes_no_sentinel(
    local_provider: LocalProviderInstance, tmp_path: Path
) -> None:
    agent = make_local_pi_agent(local_provider, tmp_path, PiCodingAgentConfig())

    with pytest.raises(AgentStartError, match="pi did not write its readiness sentinel within 0.1s"):
        agent.wait_for_ready_after_restart(timeout=0.1)


@pytest.mark.tmux
def test_wait_for_ready_signal_raises_when_the_extension_writes_no_sentinel_within_the_given_timeout(
    local_provider: LocalProviderInstance, tmp_path: Path
) -> None:
    agent = make_local_pi_agent(local_provider, tmp_path, PiCodingAgentConfig())

    with pytest.raises(AgentStartError, match="pi did not write its readiness sentinel within 0.1s"):
        agent.wait_for_ready_signal(is_readiness_awaited=True, start_action=lambda: None, timeout=0.1)


_SESSION_NOT_RESUMED_DETAIL = (
    "its launch command does not resume its pi session, so a restart would lose its conversation; "
    "first turn resume_session on for its agent type"
)
_NO_SESSION_DETAIL = (
    "its launch command passes --no-session, so a restart would lose its conversation; "
    "first drop --no-session from its arguments"
)


def _make_upgrade_inputs_with_stored_command(stored_command: str) -> dict[Path, str | None]:
    return {Path("data.json"): json.dumps({"command": stored_command})}


@pytest.mark.parametrize(
    ("resume_session", "agent_args", "expected_detail"),
    [
        pytest.param(True, ("--model", "claude-haiku-4-5"), None, id="resuming"),
        pytest.param(False, ("--model", "claude-haiku-4-5"), _SESSION_NOT_RESUMED_DETAIL, id="not_resuming"),
        pytest.param(True, ("--no-session",), _NO_SESSION_DETAIL, id="no_session"),
        pytest.param(True, ("--append-system-prompt", "keep --no-session out"), None, id="no_session_in_an_argument"),
    ],
)
def test_get_upgrade_unsupported_detail_for_the_launch_command_this_mngr_assembles(
    make_pi_agent: Callable[..., PiCodingAgent],
    tmp_path: Path,
    resume_session: bool,
    agent_args: tuple[str, ...],
    expected_detail: str | None,
) -> None:
    agent = make_pi_agent(
        agent_config=PiCodingAgentConfig(resume_session=resume_session, auto_dismiss_dialogs_at_startup=True)
    )
    stored_command = str(agent.assemble_command(_fake_host(tmp_path), agent_args, None))

    detail = agent.get_upgrade_unsupported_detail(_make_upgrade_inputs_with_stored_command(stored_command))

    assert detail == expected_detail


def test_get_upgrade_unsupported_detail_raises_on_a_launch_command_that_is_not_valid_shell(
    make_pi_agent: Callable[..., PiCodingAgent], tmp_path: Path
) -> None:
    agent = make_pi_agent(agent_config=PiCodingAgentConfig())
    stored_command = f"{agent.assemble_command(_fake_host(tmp_path), (), None)} 'unclosed"

    with pytest.raises(InvalidUpgradeInputError, match="the launch command in data.json is not valid shell"):
        agent.get_upgrade_unsupported_detail(_make_upgrade_inputs_with_stored_command(stored_command))


@pytest.mark.parametrize(
    "agent_config",
    [
        pytest.param(PiCodingAgentConfig(), id="default"),
        pytest.param(
            PiCodingAgentConfig(resume_session=False, emit_common_transcript=False, emit_raw_transcript=False),
            id="options_off",
        ),
        pytest.param(
            PiCodingAgentConfig(
                auto_dismiss_dialogs_at_startup=True, append_system_prompt=(SystemPromptText("HELLO_APPEND"),)
            ),
            id="options_on",
        ),
    ],
)
def test_build_upgraded_files_is_the_lifecycle_extension_whatever_the_config(
    make_pi_agent: Callable[..., PiCodingAgent], tmp_path: Path, agent_config: PiCodingAgentConfig
) -> None:
    agent = make_pi_agent(agent_config=agent_config)
    stored_command = str(agent.assemble_command(_fake_host(tmp_path), (), None))

    upgraded_files = agent.build_upgraded_files(_make_upgrade_inputs_with_stored_command(stored_command))

    assert upgraded_files == {
        Path("commands") / _LIFECYCLE_EXTENSION_NAME: HarnessFileSpec(
            content=_load_resource(_LIFECYCLE_EXTENSION_NAME), mode="0644"
        )
    }


# Workspace trust (pi 0.79+ "Trust project folder?" dialog)


def test_read_pi_trust_parses_bools_and_drops_null(tmp_path: Path) -> None:
    parsed = _read_pi_trust('{"/a": true, "/b": false, "/c": null}', tmp_path / "trust.json")
    assert parsed == {"/a": True, "/b": False}


def test_read_pi_trust_empty_is_empty_map() -> None:
    assert _read_pi_trust(None, Path("/x")) == {}
    assert _read_pi_trust("   ", Path("/x")) == {}


def test_read_pi_trust_rejects_malformed() -> None:
    with pytest.raises(UserInputError):
        _read_pi_trust("{not json", Path("/x"))
    with pytest.raises(UserInputError):
        _read_pi_trust("[1, 2]", Path("/x"))
    with pytest.raises(UserInputError):
        _read_pi_trust('{"/a": "yes"}', Path("/x"))


def test_serialize_pi_trust_is_sorted_with_trailing_newline() -> None:
    assert _serialize_pi_trust({"/b": True, "/a": False}) == '{\n  "/a": false,\n  "/b": true\n}\n'


class _TrustConfirmAgent(PiCodingAgent):
    """Agent whose source-path lookup and trust prompt are stubbed for tests (confirms)."""

    def _find_git_source_path(self, mngr_ctx: MngrContext) -> Path | None:
        # Returning None makes the source fall back to work_dir (no git probe needed).
        return None

    def _prompt_user_to_trust_workspace(self, source_path: Path, trust_path: Path) -> bool:
        return True


class _TrustDeclineAgent(PiCodingAgent):
    """Like _TrustConfirmAgent but declines the trust prompt."""

    def _find_git_source_path(self, mngr_ctx: MngrContext) -> Path | None:
        return None

    def _prompt_user_to_trust_workspace(self, source_path: Path, trust_path: Path) -> bool:
        return False


def _make_trust_agent(cls: type[PiCodingAgent], tmp_path: Path, **config_kwargs: Any) -> PiCodingAgent:
    agent = cls.__new__(cls)
    object.__setattr__(agent, "agent_config", PiCodingAgentConfig(**config_kwargs))
    object.__setattr__(agent, "host", _fake_host(tmp_path))
    object.__setattr__(agent, "id", AgentId.generate())
    object.__setattr__(agent, "name", AgentName("test-pi"))
    work_dir = tmp_path / "work"
    work_dir.mkdir(exist_ok=True)
    object.__setattr__(agent, "work_dir", work_dir)
    return agent


def _make_interactive_mngr_ctx(tmp_path: Path) -> MngrContext:
    return make_mngr_ctx(
        config=MngrConfig(),
        pm=pluggy.PluginManager("mngr"),
        profile_dir=tmp_path / "profile",
        is_interactive=True,
        is_auto_approve=False,
        concurrency_group=ConcurrencyGroup(name="test"),
    )


def _read_global_trust(home: Path) -> dict[str, bool]:
    trust_path = home / ".pi" / "agent" / "trust.json"
    content = trust_path.read_text() if trust_path.exists() else None
    return _read_pi_trust(content, trust_path)


def test_ensure_source_trusted_auto_dismiss_writes_global(tmp_path: Path) -> None:
    home = tmp_path / "home"
    agent = _make_trust_agent(_TrustDeclineAgent, tmp_path, auto_dismiss_dialogs_at_startup=True)
    agent._ensure_source_repo_trusted(_make_test_mngr_ctx(tmp_path), home_dir=home)
    assert _read_global_trust(home)[str(agent.work_dir.resolve())] is True


def test_ensure_source_trusted_auto_approve_writes_global(tmp_path: Path) -> None:
    home = tmp_path / "home"
    agent = _make_trust_agent(_TrustDeclineAgent, tmp_path)
    agent._ensure_source_repo_trusted(_make_test_mngr_ctx(tmp_path, is_auto_approve=True), home_dir=home)
    assert _read_global_trust(home)[str(agent.work_dir.resolve())] is True


def test_ensure_source_trusted_noninteractive_without_optin_exits(tmp_path: Path) -> None:
    home = tmp_path / "home"
    agent = _make_trust_agent(_TrustDeclineAgent, tmp_path)
    with pytest.raises(SystemExit):
        agent._ensure_source_repo_trusted(_make_test_mngr_ctx(tmp_path), home_dir=home)
    assert not (home / ".pi" / "agent" / "trust.json").exists()


def test_ensure_source_trusted_interactive_confirm_writes(tmp_path: Path) -> None:
    home = tmp_path / "home"
    agent = _make_trust_agent(_TrustConfirmAgent, tmp_path)
    agent._ensure_source_repo_trusted(_make_interactive_mngr_ctx(tmp_path), home_dir=home)
    assert _read_global_trust(home)[str(agent.work_dir.resolve())] is True


def test_ensure_source_trusted_interactive_decline_exits(tmp_path: Path) -> None:
    home = tmp_path / "home"
    agent = _make_trust_agent(_TrustDeclineAgent, tmp_path)
    with pytest.raises(SystemExit):
        agent._ensure_source_repo_trusted(_make_interactive_mngr_ctx(tmp_path), home_dir=home)
    assert not (home / ".pi" / "agent" / "trust.json").exists()


def test_ensure_source_trusted_already_trusted_is_noop(tmp_path: Path) -> None:
    home = tmp_path / "home"
    # Uses the decline agent: if it did not short-circuit on already-trusted, the
    # non-interactive gate (or a decline) would SystemExit instead of passing.
    agent = _make_trust_agent(_TrustDeclineAgent, tmp_path)
    trust_dir = home / ".pi" / "agent"
    trust_dir.mkdir(parents=True)
    key = str(agent.work_dir.resolve())
    (trust_dir / "trust.json").write_text(_serialize_pi_trust({key: True}))
    # Non-interactive, no opt-in: would SystemExit if it did not short-circuit on already-trusted.
    agent._ensure_source_repo_trusted(_make_test_mngr_ctx(tmp_path), home_dir=home)
    assert _read_global_trust(home)[key] is True


def test_seed_per_agent_workspace_trust_writes_per_agent_file(pi_agent: PiCodingAgent) -> None:
    pi_agent._seed_per_agent_workspace_trust(pi_agent.host)
    trust_path = pi_agent.get_pi_config_dir() / "trust.json"
    data = _read_pi_trust(trust_path.read_text(), trust_path)
    assert len(data) == 1
    assert all(value is True for value in data.values())


# Session adoption (--adopt and --from clone)


def _write_pi_session(sessions_dir: Path, subdir: str, session_id: str, cwd: str = "/old/cwd") -> Path:
    """Write a minimal pi session JSONL under ``sessions_dir/subdir`` and return its path.

    The first record is a ``session`` record carrying ``cwd`` (the field adoption
    rebinds); a second message record stands in for conversation content.
    """
    session_subdir = sessions_dir / subdir
    session_subdir.mkdir(parents=True, exist_ok=True)
    session_file = session_subdir / f"20240101_000000_{session_id}.jsonl"
    session_file.write_text(
        json.dumps({"type": "session", "cwd": cwd, "id": session_id}) + "\n" + json.dumps({"type": "message"}) + "\n"
    )
    return session_file


def _read_resume_pointer(agent: PiCodingAgent) -> str:
    return (agent._get_agent_dir() / _SESSION_FILE_NAME).read_text()


@pytest.mark.rsync
def test_adopt_session_multiple_resumes_last(local_provider: LocalProviderInstance, tmp_path: Path) -> None:
    """``--adopt A B`` copies both sessions in and resumes the last (B)."""
    agent = make_local_pi_agent(local_provider, tmp_path, PiCodingAgentConfig())
    source_a = _write_pi_session(tmp_path / "src-a", "encoded-a", "sessA")
    source_b = _write_pi_session(tmp_path / "src-b", "encoded-b", "sessB")
    options = _make_options(adopt_session=(str(source_a), str(source_b)))

    agent.adopt_session(agent.host, options, agent.mngr_ctx)

    sessions_dir = agent.get_pi_config_dir() / "sessions"
    # Both sessions are available in the new agent's store (additive copy).
    assert (sessions_dir / "encoded-a" / source_a.name).exists()
    assert (sessions_dir / "encoded-b" / source_b.name).exists()
    # Only the last (B) is resumed.
    assert _read_resume_pointer(agent) == str(sessions_dir / "encoded-b" / source_b.name)


@pytest.mark.rsync
def test_adopt_session_rebinds_cwd(local_provider: LocalProviderInstance, tmp_path: Path) -> None:
    """An adopted session's embedded cwd is rebound to the new agent's work_dir."""
    agent = make_local_pi_agent(local_provider, tmp_path, PiCodingAgentConfig())
    source = _write_pi_session(tmp_path / "src", "encoded", "sess1", cwd="/no/longer/exists")
    options = _make_options(adopt_session=(str(source),))

    agent.adopt_session(agent.host, options, agent.mngr_ctx)

    adopted = agent.get_pi_config_dir() / "sessions" / "encoded" / source.name
    first_record = json.loads(adopted.read_text().splitlines()[0])
    assert first_record["cwd"] == agent._get_host_canonical_work_dir(agent.host)


@pytest.mark.rsync
def test_adopt_from_clone_with_explicit_resumes_clone(local_provider: LocalProviderInstance, tmp_path: Path) -> None:
    """``--adopt A --from X`` copies both, and the clone (X) is the one resumed."""
    agent = make_local_pi_agent(local_provider, tmp_path, PiCodingAgentConfig())
    source_a = _write_pi_session(tmp_path / "src-a", "encoded-a", "sessA")

    # The --from source's native pi session store, at the preserved relpath.
    source_state_dir = tmp_path / "source-agent-state"
    source_sessions = source_state_dir / "plugin" / "pi_coding" / "sessions"
    clone_session = _write_pi_session(source_sessions, "encoded-clone", "sessClone")
    source_location = HostLocation(host=agent.host, path=source_state_dir)
    options = _make_options(adopt_session=(str(source_a),), source_agent_state_location=source_location)

    agent.adopt_session(agent.host, options, agent.mngr_ctx)

    # The explicit session is still copied in (available, not resumed).
    assert (agent.get_pi_config_dir() / "sessions" / "encoded-a" / source_a.name).exists()
    # The clone's session is the one resumed.
    resumed = agent._get_agent_dir() / "plugin" / "pi_coding" / "sessions" / "encoded-clone" / clone_session.name
    assert _read_resume_pointer(agent) == str(resumed)


def test_adopt_from_clone_no_store_warns(
    local_provider: LocalProviderInstance, tmp_path: Path, log_warnings: list[str]
) -> None:
    """A ``--from`` clone whose source has no pi session store warns and resumes nothing."""
    agent = make_local_pi_agent(local_provider, tmp_path, PiCodingAgentConfig())
    # Source state dir exists but has no plugin/pi_coding/sessions store.
    source_state_dir = tmp_path / "source-agent-state"
    source_state_dir.mkdir()
    source_location = HostLocation(host=agent.host, path=source_state_dir)
    options = _make_options(source_agent_state_location=source_location)

    agent.adopt_session(agent.host, options, agent.mngr_ctx)

    assert any("no pi session store" in message for message in log_warnings)
    assert not (agent._get_agent_dir() / _SESSION_FILE_NAME).exists()


def test_adopt_from_clone_empty_store_warns(
    local_provider: LocalProviderInstance, tmp_path: Path, log_warnings: list[str]
) -> None:
    """A ``--from`` clone whose source store has no session JSONL warns and resumes nothing."""
    agent = make_local_pi_agent(local_provider, tmp_path, PiCodingAgentConfig())
    source_state_dir = tmp_path / "source-agent-state"
    # The store dir exists but holds no .jsonl session.
    (source_state_dir / "plugin" / "pi_coding" / "sessions").mkdir(parents=True)
    source_location = HostLocation(host=agent.host, path=source_state_dir)
    options = _make_options(source_agent_state_location=source_location)

    agent.adopt_session(agent.host, options, agent.mngr_ctx)

    assert any("no session JSONL" in message for message in log_warnings)
    assert not (agent._get_agent_dir() / _SESSION_FILE_NAME).exists()


# Message delivery via the inbox (pi.sendUserMessage injection)


def test_inbox_append_command_json_encodes_and_appends() -> None:
    cmd = _inbox_append_command(Path("/state/pi_inbox"), "hi\nthere")
    assert cmd.startswith("printf '%s\\n' ")
    assert ">> " in cmd
    assert "/state/pi_inbox" in cmd
    # The message is JSON-encoded so embedded newlines stay on one inbox line.
    assert json.dumps("hi\nthere") in cmd


def test_confirm_turn_started_returns_when_marker_present(pi_agent: PiCodingAgent) -> None:
    marker = pi_agent._get_agent_dir() / "active"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("1")
    # Already running -> returns immediately without waiting for a new turn.
    pi_agent._confirm_turn_started(timeout=0.5)


def test_confirm_turn_started_raises_when_no_turn(pi_agent: PiCodingAgent) -> None:
    with pytest.raises(SendMessageError, match="did not start a turn"):
        pi_agent._confirm_turn_started(timeout=0.5)


def test_send_message_appends_inbox_then_confirms(tmp_path: Path, pi_agent: PiCodingAgent) -> None:
    # Stub the inbox append so it succeeds without a shell; pre-create the marker
    # so confirmation returns immediately (no real pi turn).
    host = _stub_host(
        tmp_path,
        is_local=True,
        command_results={"printf": CommandResult(stdout="", stderr="", success=True)},
    )
    object.__setattr__(pi_agent, "host", host)
    marker = pi_agent._get_agent_dir() / "active"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("1")
    # Should append to the inbox and return (no exception) once the marker confirms.
    pi_agent.send_message("hello from mngr")


@pytest.mark.parametrize(
    ("stderr", "expected_reason"),
    [
        ("disk full", "failed to write to pi inbox: disk full"),
        ("", r"failed to write to pi inbox: no output \(it may have hit the 15s timeout\)"),
    ],
)
def test_send_message_raises_when_inbox_write_fails(
    tmp_path: Path, pi_agent: PiCodingAgent, stderr: str, expected_reason: str
) -> None:
    host = _stub_host(
        tmp_path,
        is_local=True,
        command_results={"printf": CommandResult(stdout="", stderr=stderr, success=False)},
    )
    object.__setattr__(pi_agent, "host", host)
    with pytest.raises(SendMessageError, match=expected_reason):
        pi_agent.send_message("hello")


def test_lifecycle_extension_contract_matches_python_constants() -> None:
    """Guard against Python<->TypeScript drift in the shared file/env-var contract.

    plugin.py and mngr_pi_lifecycle.ts hardcode the same filenames and env-var names
    independently: the Python side writes/reads them under the agent state dir and sets the
    env vars; the extension reads/writes the same names. The release e2e covers the full
    round-trip but does not run in CI, so this asserts every shared name plugin.py relies on
    appears verbatim in the extension source. A rename on either side fails here instead of
    silently breaking message delivery, resume, readiness, or transcripts.
    """
    extension_source = _load_resource(_LIFECYCLE_EXTENSION_NAME)
    shared_names = (
        # filenames written by one side and read by the other, under $MNGR_AGENT_STATE_DIR
        "active",
        _SESSION_STARTED_SENTINEL_NAME,
        _SESSION_FILE_NAME,
        _INBOX_FILE_NAME,
        # env vars the Python side sets and the extension reads
        "MNGR_AGENT_STATE_DIR",
        "MNGR_PI_AGENT_TYPE",
        "MNGR_PI_EMIT_COMMON_TRANSCRIPT",
        "MNGR_PI_EMIT_RAW_TRANSCRIPT",
    )
    for name in shared_names:
        assert name in extension_source, (
            f"{name!r} is used in plugin.py but absent from {_LIFECYCLE_EXTENSION_NAME} -- "
            "the Python<->TypeScript contract has drifted"
        )


# Preservation on destroy


def test_pi_coding_config_preserves_on_destroy_by_default() -> None:
    assert PiCodingAgentConfig().preserve_on_destroy is True


def _populate_pi_transcripts(agent: PiCodingAgent) -> None:
    """Write the raw/common transcripts and the session-file pointer into the state dir."""
    agent_dir = agent._get_agent_dir()
    (agent_dir / "logs" / "pi-coding_transcript").mkdir(parents=True, exist_ok=True)
    (agent_dir / "logs" / "pi-coding_transcript" / "events.jsonl").write_text('{"type":"raw"}\n')
    (agent_dir / "events" / "pi-coding" / "common_transcript").mkdir(parents=True, exist_ok=True)
    (agent_dir / "events" / "pi-coding" / "common_transcript" / "events.jsonl").write_text('{"type":"common"}\n')
    (agent_dir / _SESSION_FILE_NAME).write_text("/path/to/session.json\n")


@pytest.mark.rsync
def test_on_destroy_preserves_transcripts(local_provider: LocalProviderInstance, tmp_path: Path) -> None:
    """on_destroy copies transcripts and the session-file pointer to the mirrored preserved layout."""
    agent = make_local_pi_agent(local_provider, tmp_path, PiCodingAgentConfig(preserve_on_destroy=True))
    _populate_pi_transcripts(agent)

    agent.on_destroy(agent.host)

    dest_dir = get_local_preserved_agent_dir(agent.mngr_ctx, agent.name, agent.id)
    assert (dest_dir / "logs" / "pi-coding_transcript" / "events.jsonl").read_text() == '{"type":"raw"}\n'
    assert (
        dest_dir / "events" / "pi-coding" / "common_transcript" / "events.jsonl"
    ).read_text() == '{"type":"common"}\n'
    assert (dest_dir / _SESSION_FILE_NAME).read_text() == "/path/to/session.json\n"


def test_on_destroy_skips_preservation_when_disabled(local_provider: LocalProviderInstance, tmp_path: Path) -> None:
    """on_destroy preserves nothing when preserve_on_destroy is False."""
    agent = make_local_pi_agent(local_provider, tmp_path, PiCodingAgentConfig(preserve_on_destroy=False))
    _populate_pi_transcripts(agent)

    agent.on_destroy(agent.host)

    dest_dir = get_local_preserved_agent_dir(agent.mngr_ctx, agent.name, agent.id)
    assert not dest_dir.exists()


def test_pi_config_defaults_to_unattended() -> None:
    # pi has no tool-approval gate, so auto_allow_permissions is pinned on.
    assert PiCodingAgentConfig().auto_allow_permissions is True


def test_pi_config_rejects_disabling_auto_allow() -> None:
    # pi cannot enforce a deny, so explicitly disabling auto-allow is an error
    # (pydantic wraps the PiAutoAllowRequiredError raised by the field validator).
    with pytest.raises(ValidationError, match="cannot honor"):
        PiCodingAgentConfig(auto_allow_permissions=False)


def test_agent_field_generators_exposes_pi_waiting_reason() -> None:
    result = agent_field_generators()
    assert result is not None
    plugin_name, generators = result
    assert plugin_name == "pi-coding"
    assert "waiting_reason" in generators
    assert callable(generators["waiting_reason"])


def test_pi_waiting_reason_is_end_of_turn_when_idle(local_provider: LocalProviderInstance, tmp_path: Path) -> None:
    # No active marker -> the agent is idle, so the (single-value) reason is END_OF_TURN.
    agent = make_local_pi_agent(local_provider, tmp_path, PiCodingAgentConfig())
    agent._get_agent_dir().mkdir(parents=True, exist_ok=True)
    assert _waiting_reason(agent, agent.host) == WaitingReason.END_OF_TURN


def test_pi_waiting_reason_is_absent_for_an_agent_of_another_type(
    local_provider: LocalProviderInstance, tmp_path: Path
) -> None:
    agent, host = make_command_agent(local_provider, tmp_path / "command-work")

    assert _waiting_reason(agent, host) is None


def test_pi_waiting_reason_is_none_when_active(local_provider: LocalProviderInstance, tmp_path: Path) -> None:
    # Active marker present -> the agent is running, so there is no waiting reason.
    agent = make_local_pi_agent(local_provider, tmp_path, PiCodingAgentConfig())
    marker = agent._get_agent_dir() / "active"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("1")
    assert _waiting_reason(agent, agent.host) is None


def test_inbox_append_command_accepts_mapping() -> None:
    cmd = _inbox_append_command(Path("/state/pi_inbox"), {"mngr_compact": True})
    assert json.dumps({"mngr_compact": True}) in cmd


def test_pi_agent_implements_has_compaction_mixin(pi_agent: PiCodingAgent) -> None:
    assert isinstance(pi_agent, HasCompactionMixin)


def test_pi_agent_request_compaction(tmp_path: Path, pi_agent: PiCodingAgent) -> None:
    host = _stub_host(
        tmp_path,
        is_local=True,
        command_results={"printf": CommandResult(stdout="", stderr="", success=True)},
    )
    object.__setattr__(pi_agent, "host", host)
    agent_dir = pi_agent._get_agent_dir()
    agent_dir.mkdir(parents=True, exist_ok=True)

    pi_agent.request_compaction(instructions="keep it brief")

    last_compacted_file = agent_dir / "last_compacted_idle_since"
    assert last_compacted_file.exists()


def test_pi_agent_request_compaction_records_on_failure(tmp_path: Path, pi_agent: PiCodingAgent) -> None:
    host = _stub_host(
        tmp_path,
        is_local=True,
        command_results={"printf": CommandResult(stdout="", stderr="disk full", success=False)},
    )
    object.__setattr__(pi_agent, "host", host)
    agent_dir = pi_agent._get_agent_dir()
    agent_dir.mkdir(parents=True, exist_ok=True)

    with pytest.raises(SendMessageError):
        pi_agent.request_compaction(instructions="keep it brief")

    last_compacted_file = agent_dir / "last_compacted_idle_since"
    assert last_compacted_file.exists()
