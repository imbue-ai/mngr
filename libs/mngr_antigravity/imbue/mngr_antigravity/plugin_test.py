"""Unit tests for AntigravityAgentConfig and AntigravityAgent."""

import json
import os
import re
import shlex
import subprocess
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from datetime import datetime
from datetime import timezone
from pathlib import Path
from typing import Any

import pytest

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.imbue_common.model_update import to_update
from imbue.mngr.agents.tui_agent import InteractiveTuiAgent
from imbue.mngr.agents.tui_utils import SubmissionConfirmationPolicy
from imbue.mngr.agents.tui_utils import SubmissionEvidenceProbe
from imbue.mngr.agents.tui_utils import build_unsubmitted_message_retry_gate
from imbue.mngr.agents.update_policy import AgentUpdatePolicy
from imbue.mngr.api.preservation import get_local_preserved_agent_dir
from imbue.mngr.api.testing import FakeHost
from imbue.mngr.config.overlay_merge import merge_models_via_overlay
from imbue.mngr.errors import AgentStartError
from imbue.mngr.errors import InvalidUpgradeInputError
from imbue.mngr.errors import UserInputError
from imbue.mngr.hosts.common import get_agents_root_dir
from imbue.mngr.hosts.common import is_macos
from imbue.mngr.hosts.host import SHARED_SHELL_LIB_NAMES
from imbue.mngr.hosts.tmux import PANE_SESSION_NAME_SHELL_EXPRESSION
from imbue.mngr.interfaces.data_types import CommandResult
from imbue.mngr.interfaces.host import CreateAgentOptions
from imbue.mngr.interfaces.host import HostLocation
from imbue.mngr.plugins.hookspecs import OnBeforeCreateArgs
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import AgentName
from imbue.mngr.primitives import AgentTypeName
from imbue.mngr.primitives import CommandString
from imbue.mngr.primitives import HostName
from imbue.mngr.primitives import OutputStyleName
from imbue.mngr.primitives import SystemPromptText
from imbue.mngr.primitives import WaitingReason
from imbue.mngr.providers.local.instance import LOCAL_HOST_NAME
from imbue.mngr.providers.local.instance import LocalProviderInstance
from imbue.mngr.utils.testing import make_command_agent
from imbue.mngr_antigravity.antigravity_config import CAPTURE_CONVERSATION_ID_SCRIPT_NAME
from imbue.mngr_antigravity.antigravity_config import CONVERSATION_IDS_FILENAME
from imbue.mngr_antigravity.antigravity_config import CONVERSATION_PARENTS_FILENAME
from imbue.mngr_antigravity.antigravity_config import ROOT_CONVERSATION_FILENAME
from imbue.mngr_antigravity.antigravity_config import STATUSLINE_SCRIPT_NAME
from imbue.mngr_antigravity.antigravity_config import TURN_END_HOOK_SCRIPT_NAME
from imbue.mngr_antigravity.antigravity_config import build_antigravity_hooks_config
from imbue.mngr_antigravity.antigravity_config import build_antigravity_statusline_settings
from imbue.mngr_antigravity.antigravity_config import build_onboarding_seed
from imbue.mngr_antigravity.antigravity_config import get_antigravity_conversations_dir
from imbue.mngr_antigravity.antigravity_config import get_antigravity_global_rules_path
from imbue.mngr_antigravity.antigravity_config import get_antigravity_hooks_config_path
from imbue.mngr_antigravity.antigravity_config import get_antigravity_oauth_token_path
from imbue.mngr_antigravity.antigravity_config import get_antigravity_onboarding_cache_path
from imbue.mngr_antigravity.antigravity_config import get_antigravity_settings_path
from imbue.mngr_antigravity.antigravity_config import serialize_antigravity_hooks
from imbue.mngr_antigravity.antigravity_config import serialize_antigravity_settings
from imbue.mngr_antigravity.plugin import AntigravityAgent
from imbue.mngr_antigravity.plugin import AntigravityAgentConfig
from imbue.mngr_antigravity.plugin import _AGENT_CONVERSATIONS_RELPATH
from imbue.mngr_antigravity.plugin import _resolve_adopt_session
from imbue.mngr_antigravity.plugin import _waiting_reason
from imbue.mngr_antigravity.plugin import agent_field_generators
from imbue.mngr_antigravity.plugin import on_before_create
from imbue.mngr_antigravity.plugin import register_agent_aliases
from imbue.mngr_antigravity.plugin import register_agent_type
from imbue.mngr_antigravity.resources.testing import agent_env
from imbue.mngr_antigravity.resources.testing import run_statusline
from imbue.mngr_antigravity.resources.testing import transcript_event


def test_antigravity_agent_config_has_correct_defaults() -> None:
    config = AntigravityAgentConfig()

    assert str(config.command) == "agy"
    assert config.cli_args == ()
    assert config.parent_type is None
    assert config.auto_allow_permissions is False
    # Default-off, matching mngr_claude's auto_dismiss_dialogs_at_startup posture: trusting
    # the source repo (writing to the user's shared global settings) should be an
    # explicit choice (--yes or auto_dismiss_dialogs_at_startup=True), not a default.
    assert config.auto_dismiss_dialogs_at_startup is False
    # Per-agent settings default to a copy of the user's real settings (claude-parity).
    assert config.sync_home_settings is True
    # No structured permission schema -- a free-form blob mirroring mngr_claude.
    assert config.settings_overrides == {}
    # Token is symlinked by default so refreshes propagate.
    assert config.symlink_oauth_token is True


def test_antigravity_agent_config_merge_with_replaces_cli_args() -> None:
    """User-supplied cli_args replace the default under assign-by-default merge semantics."""
    base = AntigravityAgentConfig()
    override = AntigravityAgentConfig(cli_args=("--verbose",))

    merged, _ = merge_models_via_overlay(base, override)

    assert isinstance(merged, AntigravityAgentConfig)
    # Override's cli_args replaces (rather than concatenates onto) the base.
    assert merged.cli_args == ("--verbose",)
    assert str(merged.command) == "agy"


def test_antigravity_agent_subclasses_interactive_tui_agent() -> None:
    assert issubclass(AntigravityAgent, InteractiveTuiAgent)


def test_antigravity_agent_advertises_tui_ready_indicator() -> None:
    """Ready indicator is a regex for the input box, matching only once the prompt is drawn.

    agy 1.0.9 dropped the "? for shortcuts" footer hint, and the splash banner is
    unusable (it appears before the input row exists, and scrolls off on resume),
    so readiness keys off the box chrome: a rule, the ``>`` prompt, and a rule.
    """
    pattern = AntigravityAgent.TUI_READY_INDICATOR
    assert isinstance(pattern, re.Pattern)
    # An empty, ready input box matches.
    ready_pane = "Antigravity CLI 1.0.9\n" + "─" * 80 + "\n>\n" + "─" * 80 + "\n"
    assert pattern.search(ready_pane) is not None
    # Multi-line input between the rules still matches (agy keeps both rules pinned).
    busy_pane = "─" * 80 + "\n> a multi\nline message\n" + "─" * 80 + "\n"
    assert pattern.search(busy_pane) is not None
    # At the minimum terminal width the rule is just two dashes; still matches.
    min_width_pane = "──\n>\n──\n"
    assert pattern.search(min_width_pane) is not None
    # The early splash banner -- before the input box is drawn -- must NOT match,
    # so mngr does not paste keystrokes onto the floor.
    splash_only = "Welcome to the Antigravity CLI. You are currently not signed in.\n"
    assert pattern.search(splash_only) is None


def test_antigravity_agent_implements_submission_evidence_probes() -> None:
    """AntigravityAgent fills in the abstract method with its active-marker evidence."""
    assert "_build_submission_evidence_probes" not in AntigravityAgent.__abstractmethods__


def _probe_agent(local_provider: LocalProviderInstance, tmp_path: Path) -> AntigravityAgent:
    """An agent to build submission-evidence probes from; nothing is provisioned."""
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    return AntigravityAgent.model_construct(
        id=AgentId.generate(),
        name=AgentName("test-antigravity"),
        agent_type=AgentTypeName("antigravity"),
        work_dir=work_dir,
        create_time=datetime.now(timezone.utc),
        host_id=HostName(LOCAL_HOST_NAME),
        mngr_ctx=local_provider.mngr_ctx,
        agent_config=AntigravityAgentConfig(),
        host=FakeHost(host_dir=tmp_path / "host"),
    )


def _run_shell_probe(
    command: str, state_dir: Path, *, baseline: str | None = None
) -> subprocess.CompletedProcess[str]:
    script = command if baseline is None else f"base={shlex.quote(baseline)}; {command}"
    return subprocess.run(["bash", "-c", script], env=agent_env(state_dir), capture_output=True, text=True, check=True)


def _raw_transcript_line(
    content: str,
    *,
    step_type: str = "USER_INPUT",
    source: str = "USER_EXPLICIT",
    is_sidechain: bool = False,
) -> str:
    record = transcript_event(
        conv_id="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
        step_index=0,
        source=source,
        type_=step_type,
        content=content,
        is_sidechain=is_sidechain,
    )
    return json.dumps(record, separators=(",", ":")) + "\n"


def _raw_transcript_path(state_dir: Path) -> Path:
    return state_dir / "logs" / "antigravity_transcript" / "events.jsonl"


def _append_raw_transcript(transcript_path: Path, *lines: str) -> None:
    with transcript_path.open("a") as transcript_file:
        transcript_file.writelines(lines)


def _build_raw_transcript_probe(
    local_provider: LocalProviderInstance, tmp_path: Path, message: str
) -> SubmissionEvidenceProbe:
    probes = _probe_agent(local_provider, tmp_path)._build_submission_evidence_probes(
        message, SubmissionConfirmationPolicy.STRICT
    )
    return next(p for p in probes if p.name == "raw-transcript")


def _poll_raw_transcript_probe(probe: SubmissionEvidenceProbe, state_dir: Path, baseline: str) -> str:
    return _run_shell_probe(probe.poll_command, state_dir, baseline=baseline).stdout.strip()


def _start_raw_transcript_probe(
    local_provider: LocalProviderInstance, tmp_path: Path, message: str, *, initial_lines: Sequence[str] = ()
) -> tuple[SubmissionEvidenceProbe, Path, Path, str]:
    """Seed a raw transcript with ``initial_lines``, build the probe for ``message``, and capture its baseline.

    Returns the probe, the state dir, the transcript path, and the baseline.
    """
    state_dir = tmp_path / "state"
    transcript_path = _raw_transcript_path(state_dir)
    transcript_path.parent.mkdir(parents=True)
    transcript_path.write_text("".join(initial_lines))
    probe = _build_raw_transcript_probe(local_provider, tmp_path, message)
    baseline = _run_shell_probe(probe.baseline_command, state_dir).stdout.strip()
    return probe, state_dir, transcript_path, baseline


def test_submission_evidence_probes_watch_the_active_marker_and_raw_transcript(
    local_provider: LocalProviderInstance, tmp_path: Path
) -> None:
    """agy's submission evidence is the ``active`` marker and the raw transcript's root ``USER_INPUT`` records.

    Neither policy relies on tmux ``wait-for`` (signals latch with no waiter) or ``turn_end``
    (which carries no message identity and is absent on a fresh agent's immediately-refused first turn).
    """
    agent = _probe_agent(local_provider, tmp_path)
    probes = agent._build_submission_evidence_probes("hello", SubmissionConfirmationPolicy.STRICT)
    assert [p.name for p in probes] == ["active-marker", "raw-transcript"]
    active_probe, transcript_probe = probes
    assert "$MNGR_AGENT_STATE_DIR/active" in active_probe.poll_command
    assert "stat -c %y" in active_probe.poll_command
    assert "stat -f %Fm" in active_probe.poll_command
    assert "$MNGR_AGENT_STATE_DIR/logs/antigravity_transcript/events.jsonl" in transcript_probe.poll_command
    for probe in probes:
        assert "wait-for" not in probe.poll_command
    relaxed_probes = agent._build_submission_evidence_probes("/model", SubmissionConfirmationPolicy.RELAXED)
    assert [p.name for p in relaxed_probes] == ["active-marker", "raw-transcript", "model-state"]


def test_raw_transcript_probe_confirms_only_on_post_baseline_matching_root_user_input(
    local_provider: LocalProviderInstance, tmp_path: Path
) -> None:
    """Only a post-baseline root ``USER_EXPLICIT``/``USER_INPUT`` matching the message confirms; earlier turns and subagents do not."""
    message = "check quota status"
    # Pre-baseline duplicate of the same message must not confirm.
    probe, state_dir, transcript_path, baseline = _start_raw_transcript_probe(
        local_provider, tmp_path, message, initial_lines=[_raw_transcript_line(message)]
    )
    assert baseline.isdigit()
    assert _poll_raw_transcript_probe(probe, state_dir, baseline) == ""

    # An earlier turn finishing (planner reply, error, turn_end), another user prompt,
    # an implicit step, or a subagent step with identical text must not confirm.
    (state_dir / "turn_end").write_text("ended:1797271938 kind:FAILED native_type:ERROR\n")
    _append_raw_transcript(
        transcript_path,
        _raw_transcript_line("agent reply", step_type="PLANNER_RESPONSE", source="MODEL"),
        _raw_transcript_line("HTTP 429", step_type="ERROR_MESSAGE", source="SYSTEM"),
        _raw_transcript_line("unrelated prompt"),
        _raw_transcript_line(message, source="USER_IMPLICIT"),
        _raw_transcript_line(message, is_sidechain=True),
        "{partial-line\n",
    )
    assert _poll_raw_transcript_probe(probe, state_dir, baseline) == ""

    # This send's own root USER_INPUT record (followed by an immediate error) confirms.
    _append_raw_transcript(
        transcript_path,
        _raw_transcript_line(message),
        _raw_transcript_line("HTTP 429", step_type="ERROR_MESSAGE", source="SYSTEM"),
    )
    assert _poll_raw_transcript_probe(probe, state_dir, baseline) == "found"


def test_raw_transcript_probe_handles_missing_transcript_at_baseline_without_stderr(
    local_provider: LocalProviderInstance, tmp_path: Path
) -> None:
    """On a fresh agent with no transcript yet, baseline and early polls stay quiet and confirm once the file appears."""
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    message = "first refused turn"
    probe = _build_raw_transcript_probe(local_provider, tmp_path, message)

    baseline_result = _run_shell_probe(probe.baseline_command, state_dir)
    assert baseline_result.stdout.strip() == ""
    assert baseline_result.stderr == ""

    poll_before = _run_shell_probe(probe.poll_command, state_dir, baseline="")
    assert poll_before.stdout.strip() == ""
    assert poll_before.stderr == ""

    transcript_path = _raw_transcript_path(state_dir)
    transcript_path.parent.mkdir(parents=True)
    _append_raw_transcript(
        transcript_path,
        _raw_transcript_line(message),
        _raw_transcript_line("HTTP 400", step_type="ERROR_MESSAGE", source="SYSTEM"),
    )
    assert _poll_raw_transcript_probe(probe, state_dir, "") == "found"


@pytest.mark.parametrize(
    ("message", "recorded_content", "non_matching_content"),
    [
        pytest.param(
            'Please fix "foo"\nright now', 'Please fix "foo"\nright now', "something else", id="quotes-multiline"
        ),
        pytest.param("follow-up", "leftover draft follow-up", "follow-up earlier", id="appended-to-draft"),
        pytest.param("x" * 100 + "TAIL-MARKER", "x" * 100 + "TAIL-MARKER", "x" * 100 + "OTHER", id="long-message"),
    ],
)
def test_raw_transcript_probe_matches_decoded_message_tail(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    message: str,
    recorded_content: str,
    non_matching_content: str,
) -> None:
    """The probe decodes JSON escapes (quotes, newlines) and matches the normalized ASCII-alphanumeric tail."""
    probe, state_dir, transcript_path, baseline = _start_raw_transcript_probe(local_provider, tmp_path, message)

    _append_raw_transcript(transcript_path, _raw_transcript_line(non_matching_content))
    assert _poll_raw_transcript_probe(probe, state_dir, baseline) == ""

    _append_raw_transcript(transcript_path, _raw_transcript_line(recorded_content))
    assert _poll_raw_transcript_probe(probe, state_dir, baseline) == "found"


@pytest.mark.parametrize(
    "message",
    [
        pytest.param("?", id="punctuation-only"),
        pytest.param("ok", id="two-chars"),
        pytest.param("日本語のテスト", id="unicode-only"),
    ],
)
def test_raw_transcript_probe_falls_back_to_any_root_user_input_for_short_normalized_messages(
    local_provider: LocalProviderInstance, tmp_path: Path, message: str
) -> None:
    """Messages with fewer than three ASCII alphanumerics confirm on any non-blank root ``USER_INPUT`` past baseline."""
    probe, state_dir, transcript_path, baseline = _start_raw_transcript_probe(local_provider, tmp_path, message)

    # Non-user steps, sidechain inputs, and blank user inputs must still not confirm.
    _append_raw_transcript(
        transcript_path,
        _raw_transcript_line("HTTP 400", step_type="ERROR_MESSAGE", source="SYSTEM"),
        _raw_transcript_line(message, is_sidechain=True),
        _raw_transcript_line("   "),
    )
    assert _poll_raw_transcript_probe(probe, state_dir, baseline) == ""

    _append_raw_transcript(transcript_path, _raw_transcript_line(message))
    assert _poll_raw_transcript_probe(probe, state_dir, baseline) == "found"


def test_slash_command_is_confirmed_by_statusline_rewriting_model_state(
    local_provider: LocalProviderInstance, tmp_path: Path
) -> None:
    """A `/model` leaves agy idle, so its send is confirmed by the statusLine run that follows it.

    Runs the relaxed model-state probe and the real statusline.sh against one state dir: the
    probe's token must change once agy re-runs the statusLine after the command.
    """
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    probes = _probe_agent(local_provider, tmp_path)._build_submission_evidence_probes(
        "/model gemini-3.8-flash-low", SubmissionConfirmationPolicy.RELAXED
    )
    probe = next(p for p in probes if p.name == "model-state")
    env = agent_env(state_dir)

    def run_probe(command: str) -> str:
        return subprocess.run(["bash", "-c", command], env=env, capture_output=True, text=True, check=True).stdout

    run_statusline(state_dir, '{"agent_state":"idle","model":{"id":"Gemini 3.8 Flash (High)","effort":"high"}}')
    baseline = run_probe(probe.baseline_command)
    assert run_probe(probe.poll_command) == baseline

    run_statusline(state_dir, '{"agent_state":"idle","model":{"id":"Gemini 3.8 Flash (Low)","effort":"low"}}')
    polled = run_probe(probe.poll_command)
    assert polled != ""
    assert polled != baseline


def test_antigravity_re_sends_enter_while_the_pane_shows_the_message_or_its_pasted_text_chip(
    antigravity_agent: AntigravityAgent,
) -> None:
    assert AntigravityAgent.PASTE_PLACEHOLDER_PREFIXES == ("[Pasted text ",)
    assert antigravity_agent._build_enter_retry_gate("fix the parser") == build_unsubmitted_message_retry_gate(
        message="fix the parser", paste_placeholder_prefixes=("[Pasted text ",)
    )


def test_register_agent_type_returns_antigravity_class_and_config() -> None:
    name, agent_class, config_class = register_agent_type()
    assert name == "antigravity"
    assert agent_class is AntigravityAgent
    assert config_class is AntigravityAgentConfig


def test_register_agent_aliases_maps_agy_to_antigravity() -> None:
    assert register_agent_aliases() == {"agy": "antigravity"}


# Capability-mixin contract methods (install / unattended / permission policy)


def test_get_install_binary_name_is_agy() -> None:
    agent = AntigravityAgent.model_construct(agent_config=AntigravityAgentConfig())
    assert agent.get_install_binary_name() == "agy"


def test_get_install_command_installs_agy() -> None:
    agent = AntigravityAgent.model_construct(agent_config=AntigravityAgentConfig())
    assert agent.get_install_command() == "curl -fsSL https://antigravity.google/cli/install.sh | bash"


def test_is_unattended_enabled_reflects_auto_allow_permissions() -> None:
    unattended = AntigravityAgent.model_construct(agent_config=AntigravityAgentConfig(auto_allow_permissions=True))
    attended = AntigravityAgent.model_construct(agent_config=AntigravityAgentConfig())
    assert unattended.is_unattended_enabled() is True
    assert attended.is_unattended_enabled() is False


def test_get_permission_policy_returns_configured_permissions_block() -> None:
    policy = {"allow": ["command(git)"]}
    agent = AntigravityAgent.model_construct(
        agent_config=AntigravityAgentConfig(settings_overrides={"permissions": policy})
    )
    assert agent.get_permission_policy() == policy


def test_get_permission_policy_is_empty_when_unset() -> None:
    agent = AntigravityAgent.model_construct(agent_config=AntigravityAgentConfig())
    assert agent.get_permission_policy() == {}


@pytest.mark.parametrize(
    ("marker_names", "expected_reason"),
    [
        pytest.param((), WaitingReason.END_OF_TURN, id="turn_ended"),
        pytest.param(("active",), None, id="turn_running"),
        pytest.param(("active", "permissions_waiting"), WaitingReason.PERMISSIONS, id="blocked_on_confirmation"),
        pytest.param(("permissions_waiting",), WaitingReason.END_OF_TURN, id="stranded_marker_after_turn"),
    ],
)
def test_waiting_reason_reads_the_active_and_permissions_markers(
    antigravity_agent: AntigravityAgent,
    marker_names: tuple[str, ...],
    expected_reason: WaitingReason | None,
) -> None:
    for marker_name in marker_names:
        marker_path = antigravity_agent._get_agent_dir() / marker_name
        marker_path.parent.mkdir(parents=True, exist_ok=True)
        marker_path.write_text("")

    assert _waiting_reason(antigravity_agent, antigravity_agent.host) == expected_reason
    assert antigravity_agent.is_blocked_on_dialog() is ("permissions_waiting" in marker_names)


def test_agent_field_generators_expose_waiting_reason_under_the_antigravity_namespace() -> None:
    result = agent_field_generators()
    assert result is not None
    plugin_name, generators = result
    assert plugin_name == "antigravity"
    assert generators == {"waiting_reason": _waiting_reason}


def test_waiting_reason_is_absent_for_an_agent_of_another_type(
    local_provider: LocalProviderInstance, tmp_path: Path
) -> None:
    """A command agent never writes antigravity's markers, so it must not read as END_OF_TURN."""
    agent, host = make_command_agent(local_provider, tmp_path / "command-work")

    assert _waiting_reason(agent, host) is None


class _BinaryPresentStubHost(FakeHost):
    """FakeHost that reports the install-check binary as present and records commands.

    Lets ``provision`` run its install-check line (``command -v agy``) without
    triggering an install: the binary is reported present, so ``ensure_cli_installed``
    returns after the check. Other commands fall through to the local FakeHost.
    """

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
        if command.startswith("command -v "):
            return CommandResult(stdout="/usr/local/bin/agy", stderr="", success=True)
        return super()._execute_command(command, user, cwd, env, timeout_seconds)


def test_provision_runs_install_check_when_enabled(
    local_provider: LocalProviderInstance, tmp_path: Path, isolated_home: Path
) -> None:
    """With ``check_installation=True``, provision issues the ``command -v agy`` install check.

    The binary is reported present so no install command runs; reaching the
    ``command -v`` probe proves the install-check line executed.
    """
    agent = make_antigravity_agent(
        local_provider, tmp_path, AntigravityAgentConfig(check_installation=True, auto_dismiss_dialogs_at_startup=True)
    )
    stub_host: Any = _BinaryPresentStubHost(host_dir=tmp_path, is_local=True)
    agent.provision(
        host=stub_host,
        options=CreateAgentOptions(agent_type=AgentTypeName("antigravity")),
        mngr_ctx=agent.mngr_ctx,
    )
    assert any(command.startswith("command -v agy") for command in stub_host.executed_commands)


def make_antigravity_agent(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    agent_config: AntigravityAgentConfig,
) -> AntigravityAgent:
    # These setup tests run against a real local host where agy is not installed; the
    # install check is irrelevant to provision setup (files/trust/config) and is covered
    # separately, so skip it unless a caller opted in explicitly.
    # FIXME: this should be routed through the real config-loading path (a settings.toml
    # [agent_types.antigravity] config_overrides block) rather than mutating the config
    # object here based on model_fields_set introspection.
    if "check_installation" not in agent_config.model_fields_set:
        agent_config = agent_config.model_copy_update(to_update(agent_config.field_ref().check_installation, False))
    host = local_provider.create_host(HostName(LOCAL_HOST_NAME))
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    return AntigravityAgent.model_construct(
        id=AgentId.generate(),
        name=AgentName("test-antigravity"),
        agent_type=AgentTypeName("antigravity"),
        work_dir=work_dir,
        create_time=datetime.now(timezone.utc),
        host_id=host.id,
        mngr_ctx=local_provider.mngr_ctx,
        agent_config=agent_config,
        host=host,
    )


@pytest.fixture
def antigravity_agent(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
) -> AntigravityAgent:
    return make_antigravity_agent(local_provider, tmp_path, AntigravityAgentConfig())


@pytest.fixture
def antigravity_agent_auto_allow(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
) -> AntigravityAgent:
    return make_antigravity_agent(local_provider, tmp_path, AntigravityAgentConfig(auto_allow_permissions=True))


@pytest.fixture
def antigravity_agent_auto_dismiss(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
) -> AntigravityAgent:
    """Agent with `auto_dismiss_dialogs_at_startup=True` so provision() trusts silently."""
    return make_antigravity_agent(
        local_provider, tmp_path, AntigravityAgentConfig(auto_dismiss_dialogs_at_startup=True)
    )


class _ConfirmingAntigravityAgent(AntigravityAgent):
    """Test subclass whose trust prompt auto-accepts without invoking click.confirm."""

    def _prompt_user_to_trust_workspace(self, source_path: Path, settings_path: Path) -> bool:
        return True


class _DecliningAntigravityAgent(AntigravityAgent):
    """Test subclass whose trust prompt auto-declines without invoking click.confirm."""

    def _prompt_user_to_trust_workspace(self, source_path: Path, settings_path: Path) -> bool:
        return False


class _ConfirmingAgentWithFakeSourceRoot(AntigravityAgent):
    """Test subclass that auto-accepts the trust prompt AND fakes a source repo root.

    Used to exercise the source-vs-workspace split without actually creating a
    git repo on disk. The fake source path is just ``work_dir.parent`` so the
    test can assert on a stable, predictable value.
    """

    def _prompt_user_to_trust_workspace(self, source_path: Path, settings_path: Path) -> bool:
        return True

    def _find_git_source_path(self, concurrency_group: ConcurrencyGroup) -> Path | None:
        return self.work_dir.parent


class _DecliningAgentWithFakeSourceRoot(AntigravityAgent):
    """Auto-declines and fakes a source repo root different from work_dir.

    Used to verify the source-already-trusted short-circuit doesn't prompt
    (the prompt is wired to decline, so reaching it would raise SystemExit).
    """

    def _prompt_user_to_trust_workspace(self, source_path: Path, settings_path: Path) -> bool:
        return False

    def _find_git_source_path(self, concurrency_group: ConcurrencyGroup) -> Path | None:
        return self.work_dir.parent


class _AntigravityAgentWithFakeSourceRoot(AntigravityAgent):
    """Plain agent with a fake source repo root for non-prompted paths (auto-approve, auto_dismiss)."""

    def _find_git_source_path(self, concurrency_group: ConcurrencyGroup) -> Path | None:
        return self.work_dir.parent


def _make_subclassed_agent_with_flags(
    cls: type[AntigravityAgent],
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    agent_config: AntigravityAgentConfig,
    *,
    is_interactive: bool = False,
    is_auto_approve: bool = False,
) -> AntigravityAgent:
    """Build a subclassed agent with the requested MngrContext flags set."""
    # Skip the binary install-check (agy is not on the test host): these tests
    # exercise the trust/provision flow, not install. Install is covered separately.
    if "check_installation" not in agent_config.model_fields_set:
        agent_config = agent_config.model_copy_update(to_update(agent_config.field_ref().check_installation, False))
    host = local_provider.create_host(HostName(LOCAL_HOST_NAME))
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    ctx = local_provider.mngr_ctx.model_copy_update(
        to_update(local_provider.mngr_ctx.field_ref().is_interactive, is_interactive),
        to_update(local_provider.mngr_ctx.field_ref().is_auto_approve, is_auto_approve),
    )
    return cls.model_construct(
        id=AgentId.generate(),
        name=AgentName("test-antigravity"),
        agent_type=AgentTypeName("antigravity"),
        work_dir=work_dir,
        create_time=datetime.now(timezone.utc),
        host_id=host.id,
        mngr_ctx=ctx,
        agent_config=agent_config,
        host=host,
    )


@pytest.fixture
def auto_approve_ctx(local_provider: LocalProviderInstance, tmp_path: Path) -> AntigravityAgent:
    """Agent whose ``mngr_ctx.is_auto_approve=True`` so provision() trusts silently."""
    return _make_subclassed_agent_with_flags(
        AntigravityAgent, local_provider, tmp_path, AntigravityAgentConfig(), is_auto_approve=True
    )


@pytest.fixture
def interactive_ctx_with_confirmation(local_provider: LocalProviderInstance, tmp_path: Path) -> AntigravityAgent:
    """Subclassed agent: is_interactive=True and the prompt auto-accepts."""
    return _make_subclassed_agent_with_flags(
        _ConfirmingAntigravityAgent, local_provider, tmp_path, AntigravityAgentConfig(), is_interactive=True
    )


@pytest.fixture
def interactive_ctx_with_declination(local_provider: LocalProviderInstance, tmp_path: Path) -> AntigravityAgent:
    """Subclassed agent: is_interactive=True and the prompt auto-declines."""
    return _make_subclassed_agent_with_flags(
        _DecliningAntigravityAgent, local_provider, tmp_path, AntigravityAgentConfig(), is_interactive=True
    )


# assemble_command

_BACKGROUND_TASKS_LAUNCH_PREFIX = "( bash $MNGR_AGENT_STATE_DIR/commands/antigravity_background_tasks.sh"


def test_assemble_command_invokes_agy_with_log_file(antigravity_agent: AntigravityAgent) -> None:
    """The foreground command runs `agy ... --log-file <agent-state>/logs/agy_cli.log`."""
    command = str(antigravity_agent.assemble_command(antigravity_agent.host, (), command_override=None))
    assert " agy " in command
    assert "--log-file" in command
    assert "logs/agy_cli.log" in command


def _env_seen_by_agy(agent: AntigravityAgent, launching_shell_env: Mapping[str, str]) -> dict[str, str]:
    """``HOME``, ``MNGR_AGY_USER_HOME`` and ``PATH`` as agy gets them when ``agent`` launches from a shell with ``launching_shell_env``."""
    names = ("HOME", "MNGR_AGY_USER_HOME", "PATH")
    print_names = "printf '%s\\n' " + " ".join(f'"${name}"' for name in names)
    result = subprocess.run(
        ["bash", "-c", f"{agent._build_agy_env_prefix()} /bin/sh -c {shlex.quote(print_names)}"],
        env=dict(launching_shell_env),
        capture_output=True,
        text=True,
        check=True,
    )
    return dict(zip(names, result.stdout.splitlines(), strict=True))


def test_agy_launches_under_its_own_home_with_the_users_home_alongside(
    antigravity_agent: AntigravityAgent, tmp_path: Path
) -> None:
    shell_env = {k: v for k, v in os.environ.items() if k != "MNGR_AGY_USER_HOME"} | {"HOME": str(tmp_path)}

    agy_env = _env_seen_by_agy(antigravity_agent, shell_env)

    assert agy_env["HOME"] == str(antigravity_agent._get_agy_home_dir())
    assert agy_env["MNGR_AGY_USER_HOME"] == str(tmp_path)


def test_agy_launched_from_inside_another_agy_agent_keeps_the_users_home(
    antigravity_agent: AntigravityAgent, tmp_path: Path
) -> None:
    shell_env = {**os.environ, "HOME": str(tmp_path / "other-agent-home-52917"), "MNGR_AGY_USER_HOME": str(tmp_path)}

    assert _env_seen_by_agy(antigravity_agent, shell_env)["MNGR_AGY_USER_HOME"] == str(tmp_path)


def test_assemble_command_puts_the_policy_shim_ahead_of_bash(
    antigravity_agent: AntigravityAgent, tmp_path: Path
) -> None:
    """agy resolves `bash` from PATH for every tool call, which is where the work dir's own
    command guards run -- it has no usable PreToolUse hook. The entry must be on the agy
    process only: setting it through the agent env file would follow the user into every
    terminal they open in this agent's tmux session."""
    agent = antigravity_agent
    launching_path = f"{tmp_path}/dir with a space-52917:{os.environ['PATH']}"

    agy_env = _env_seen_by_agy(agent, {**os.environ, "PATH": launching_path})

    assert agy_env["PATH"] == f"{agent.work_dir}/system/scripts/agy_shim:{launching_path}"
    command = str(agent.assemble_command(agent.host, (), command_override=None))
    assert command.index(agent._build_agy_env_prefix()) < command.index(" agy ")


def test_assemble_command_does_not_add_hooks_via_add_dir(antigravity_agent: AntigravityAgent) -> None:
    """Under the per-agent HOME, agy executes hooks from $HOME/.gemini/config/hooks.json.

    The old --add-dir + /tmp hooks-symlink workaround is gone: there is exactly
    one hooks path now, so no --add-dir for hooks should appear.
    """
    command = str(antigravity_agent.assemble_command(antigravity_agent.host, (), command_override=None))
    assert "--add-dir" not in command
    assert "mngr_antigravity_hooks" not in command


def test_assemble_command_appends_user_agent_args(antigravity_agent: AntigravityAgent) -> None:
    """User agent_args land between the agy command and the appended log-file flag."""
    command = str(
        antigravity_agent.assemble_command(antigravity_agent.host, ("--add-dir", "/tmp"), command_override=None)
    )
    # The user *may* pass their own --add-dir; it lands right after agy. (mngr no
    # longer injects one of its own for hooks.)
    assert "agy --add-dir /tmp --log-file" in command


def test_assemble_command_shell_quotes_agent_args_with_spaces_and_parens(
    antigravity_agent: AntigravityAgent,
) -> None:
    """A model name with spaces/parens is shell-quoted, not spliced in raw.

    Regression test for the reported failure: passing
    ``--model "Gemini 3.5 Flash (Medium)"`` produced
    ``agy --model Gemini 3.5 Flash (Medium) ...`` inside the shell-evaluated
    launch command, so bash word-split the value and parsed ``(Medium)`` as a
    subshell ("syntax error near unexpected token `('"). The value must appear
    as a single quoted token.
    """
    command = str(
        antigravity_agent.assemble_command(
            antigravity_agent.host,
            ("--model", "Gemini 3.5 Flash (Medium)"),
            command_override=None,
        )
    )
    assert "agy --model 'Gemini 3.5 Flash (Medium)' --log-file" in command
    # The raw, unquoted value (which triggered the bash syntax error) must not appear.
    assert "--model Gemini 3.5 Flash (Medium)" not in command


def test_assemble_command_omits_dangerously_skip_permissions_when_auto_allow_disabled(
    antigravity_agent: AntigravityAgent,
) -> None:
    """Default config does not auto-approve, so the flag is absent."""
    command = str(antigravity_agent.assemble_command(antigravity_agent.host, (), command_override=None))
    assert "--dangerously-skip-permissions" not in command


def test_assemble_command_adds_dangerously_skip_permissions_when_auto_allow_enabled(
    antigravity_agent_auto_allow: AntigravityAgent,
) -> None:
    """auto_allow_permissions appends the CLI flag.

    Auto-approval goes through the flag, NOT a PreToolUse hook: agy's
    {"decision": "allow"} hook output does not gate the run_command
    confirmation dialog (verified live against agy 1.0.3). A finer-grained
    policy instead lives in the per-agent settings.json permissions block.
    """
    agent = antigravity_agent_auto_allow
    command = str(agent.assemble_command(agent.host, (), command_override=None))
    assert "--dangerously-skip-permissions" in command


def test_assemble_command_does_not_symlink_playwright_cache(antigravity_agent: AntigravityAgent) -> None:
    """The playwright cache symlink is set up at provision time (durable), not in the launch command."""
    command = str(antigravity_agent.assemble_command(antigravity_agent.host, (), command_override=None))
    assert "ms-playwright-go" not in command


def test_assemble_command_launches_background_tasks_supervisor(antigravity_agent: AntigravityAgent) -> None:
    """The supervisor is the single backgrounded subshell; it owns the watchers."""
    command = str(antigravity_agent.assemble_command(antigravity_agent.host, (), command_override=None))
    assert command.startswith(_BACKGROUND_TASKS_LAUNCH_PREFIX), command
    # No bare watcher subshells: the supervisor is the single entry point.
    assert "( bash $MNGR_AGENT_STATE_DIR/commands/stream_transcript.sh ) &" not in command
    assert "( bash $MNGR_AGENT_STATE_DIR/commands/common_transcript.sh ) &" not in command


def test_assemble_command_pre_creates_agy_log_directory(antigravity_agent: AntigravityAgent) -> None:
    """A foreground `mkdir -p <logs_dir> ...` runs before agy so --log-file does not fail on a fresh agent.

    The supervisor runs concurrently with agy, so we cannot rely on a
    watcher's own `mkdir -p` to create the directory in time. The mkdir
    must be in the foreground chain, ordered before the agy invocation.
    """
    command = str(antigravity_agent.assemble_command(antigravity_agent.host, (), command_override=None))
    log_dir = str(antigravity_agent._get_agent_dir() / "logs")
    assert "mkdir -p " in command
    assert log_dir in command.split(" agy ")[0]
    # And it must come before agy, not after.
    assert command.index("mkdir -p") < command.index(" agy "), command


def test_assemble_command_symlinks_workspace_to_a_non_hidden_path(antigravity_agent: AntigravityAgent) -> None:
    """agy refuses dotted-path workspaces, so launch via a `/tmp/.../<id>` symlink and `cd` to it.

    Verified live: agy logs ``Failed to add workspace folder ... is hidden:
    ignore uri`` for paths containing a dot-prefixed segment (e.g. anything
    under ``~/.mngr/``). Launching with cwd set to a symlink under
    ``/tmp/mngr_antigravity_workspaces/<agent_id>`` -> ``work_dir`` produces
    ``project: using project "/tmp/..."`` instead, with no hidden-path error.
    HOME relocation does not change this (agy accepts a hidden *config* dir but
    not a hidden *workspace*). The symlink is recreated via ``ln -sfn``.
    """
    agent = antigravity_agent
    command = str(agent.assemble_command(agent.host, (), command_override=None))
    expected_symlink = f"/tmp/mngr_antigravity_workspaces/{agent.id}"
    assert f"ln -sfn {agent.work_dir} {expected_symlink}" in command
    assert f"cd {expected_symlink} &&" in command
    # Ordering: mkdir -> ln(workspace) -> cd -> agy
    mkdir_idx = command.index("mkdir -p")
    ln_idx = command.index(f"ln -sfn {agent.work_dir} {expected_symlink}")
    cd_idx = command.index(f"cd {expected_symlink}")
    agy_idx = command.index(" agy ")
    assert mkdir_idx < ln_idx < cd_idx < agy_idx, command


def test_get_expected_process_name_returns_agy(antigravity_agent: AntigravityAgent) -> None:
    """`agy` is the single-file Go binary name visible to ps/tmux."""
    assert antigravity_agent.get_expected_process_name() == "agy"


def test_modify_env_vars_exposes_app_data_dir(antigravity_agent: AntigravityAgent) -> None:
    """The streamer needs the per-agent app-data dir to find the relocated transcripts."""
    env_vars: dict[str, str] = {"PRE_EXISTING": "kept"}
    antigravity_agent.modify_env_vars(antigravity_agent.host, env_vars)
    assert env_vars["PRE_EXISTING"] == "kept"
    # The app-data dir points at the per-agent home's antigravity-cli dir so the
    # streamer (which runs on the real HOME) finds the relocated brain/ transcripts.
    expected_app_data = str(antigravity_agent._get_agy_home_dir() / ".gemini" / "antigravity-cli")
    assert env_vars["ANTIGRAVITY_APP_DATA_DIR"] == expected_app_data
    # The agy --log-file is no longer surfaced via env: conversation-id discovery
    # uses the capture-hook file, so modify_env_vars sets only the app-data dir.
    assert "ANTIGRAVITY_AGY_LOG_FILE" not in env_vars
    # The default policy disables agy's self-updater, even on an attended local host.
    assert env_vars["AGY_CLI_DISABLE_AUTO_UPDATE"] == "true"


def test_modify_env_vars_disables_auto_update_when_policy_never(
    local_provider: LocalProviderInstance, tmp_path: Path
) -> None:
    """update_policy=NEVER sets AGY_CLI_DISABLE_AUTO_UPDATE=true even on an attended local host."""
    agent = make_antigravity_agent(
        local_provider, tmp_path, AntigravityAgentConfig(update_policy=AgentUpdatePolicy.NEVER)
    )
    env_vars: dict[str, str] = {}
    agent.modify_env_vars(agent.host, env_vars)
    assert env_vars["AGY_CLI_DISABLE_AUTO_UPDATE"] == "true"


def test_modify_env_vars_respects_explicit_disable_auto_update(
    local_provider: LocalProviderInstance, tmp_path: Path
) -> None:
    """An explicit user-provided AGY_CLI_DISABLE_AUTO_UPDATE value is not overwritten."""
    agent = make_antigravity_agent(
        local_provider, tmp_path, AntigravityAgentConfig(update_policy=AgentUpdatePolicy.NEVER)
    )
    env_vars: dict[str, str] = {"AGY_CLI_DISABLE_AUTO_UPDATE": "false"}
    agent.modify_env_vars(agent.host, env_vars)
    assert env_vars["AGY_CLI_DISABLE_AUTO_UPDATE"] == "false"


def test_assemble_command_resumes_main_conversation_via_set_dash_dash(antigravity_agent: AntigravityAgent) -> None:
    """The launch command resumes the main (root) conversation, evaluated in the shell.

    The stored command is replayed verbatim on every `mngr start`, so the
    resume decision is shell-evaluated at launch: read the root conversation id
    from the per-agent root_conversation file and, when present, pass
    `--conversation "$id"` via `set --` / "$@" (which avoids unquoted-substitution
    word splitting so it works in bash and zsh). The id comes from
    root_conversation (the root agent's), NOT the conversation-ids file whose
    last line can be a subagent. We do not stat agy's store to pre-check
    existence -- agy warns and starts fresh on its own for a pruned conversation
    -- so the command stays decoupled from agy's on-disk layout.
    """
    command = str(antigravity_agent.assemble_command(antigravity_agent.host, (), command_override=None))
    root_file = str(antigravity_agent._get_root_conversation_file_path())
    # Reads the root conversation id from the per-agent root_conversation file.
    assert f"__mngr_cid=$(cat {root_file} 2>/dev/null || true)" in command
    # Passes the flag positionally whenever an id is recorded (no store stat).
    assert 'if [ -n "$__mngr_cid" ]; then set -- --conversation "$__mngr_cid"; fi' in command
    # Resume must not read the subagent-pollutable conversation-ids file.
    assert "tail -n 1" not in command
    # No coupling to agy's conversation store path/extension.
    assert ".db" not in command
    assert "conversations/" not in command
    assert "agy " in command and '"$@"' in command


def test_assemble_command_resume_prelude_runs_after_cd_and_before_agy(antigravity_agent: AntigravityAgent) -> None:
    """The resume prelude + agy run as a `{ ...; }` group gated on the cd succeeding."""
    command = str(antigravity_agent.assemble_command(antigravity_agent.host, (), command_override=None))
    symlink_path = antigravity_agent._get_agy_workspace_symlink_path()
    # cd -> resume-prelude -> agy "$@", all inside a brace group after the cd.
    assert f"cd {symlink_path} && {{ __mngr_cid=" in command
    assert command.index("__mngr_cid=") < command.index(" agy ")
    assert command.rstrip().endswith('"$@" ; }')


# provision: trust (global = durable source repo; per-agent = transient workspace)


def _read_global_settings(home: Path) -> dict[str, Any]:
    """Read the user-tier (global) settings.json under the redirected home."""
    settings_path = get_antigravity_settings_path(home)
    if not settings_path.exists():
        return {}
    parsed: Any = json.loads(settings_path.read_text())
    assert isinstance(parsed, dict)
    return parsed


def _read_per_agent_settings(agent: AntigravityAgent) -> dict[str, Any]:
    """Read the per-agent settings.json from the agent's relocated home."""
    settings_path = get_antigravity_settings_path(agent._get_agy_home_dir())
    parsed: Any = json.loads(settings_path.read_text())
    assert isinstance(parsed, dict)
    return parsed


def _provision(agent: AntigravityAgent) -> None:
    agent.provision(
        host=agent.host,
        options=CreateAgentOptions(agent_type=AgentTypeName("antigravity")),
        mngr_ctx=agent.mngr_ctx,
    )


def test_provision_does_not_write_into_work_dir(
    auto_approve_ctx: AntigravityAgent,
    isolated_home: Path,
) -> None:
    """The plugin writes nothing to the user's work_dir.

    Antigravity reads workspace-tier files from `<work_dir>/.agents/` and
    `<work_dir>/.antigravityignore`; mngr leaves both alone so the user's
    project tree is untouched by ``mngr create``.
    """
    agent = auto_approve_ctx
    _provision(agent)
    assert not (agent.work_dir / ".agents").exists()
    assert not (agent.work_dir / ".antigravityignore").exists()
    assert not (agent.work_dir / ".gemini").exists()


def test_provision_installs_capture_conversation_id_script(
    auto_approve_ctx: AntigravityAgent,
    isolated_home: Path,
) -> None:
    """provision() installs capture_conversation_id.sh into the agent's commands/ dir.

    The PreInvocation capture hook invokes this script by that path
    (build_antigravity_hooks_config), so it must be provisioned for conversation
    resume + transcript scoping to work.
    """
    agent = auto_approve_ctx
    agent.provision(
        host=agent.host,
        options=CreateAgentOptions(agent_type=AgentTypeName("antigravity")),
        mngr_ctx=agent.mngr_ctx,
    )
    script_path = agent._get_agent_dir() / "commands" / CAPTURE_CONVERSATION_ID_SCRIPT_NAME
    assert script_path.exists()
    # Sanity-check it's the capture script (extracts conversationId from stdin).
    assert "conversationId" in script_path.read_text()


def test_provision_persists_source_repo_to_global_under_auto_approve(
    auto_approve_ctx: AntigravityAgent,
    isolated_home: Path,
) -> None:
    """`--yes` (mngr_ctx.is_auto_approve) silently records the source repo in the global settings.

    With no git repo, the source path is the work_dir itself. The *transient*
    workspace symlink path is NOT written to the global file (it goes only into
    the per-agent settings).
    """
    agent = auto_approve_ctx
    _provision(agent)
    global_settings = _read_global_settings(isolated_home)
    assert global_settings["trustedWorkspaces"] == [str(agent.work_dir)]
    assert agent._get_agy_workspace_symlink_path() not in global_settings["trustedWorkspaces"]


def test_provision_trusts_transient_workspace_in_per_agent_settings(
    auto_approve_ctx: AntigravityAgent,
    isolated_home: Path,
) -> None:
    """The running (isolated) agy exact-matches its cwd, so the workspace symlink is trusted per-agent."""
    agent = auto_approve_ctx
    _provision(agent)
    per_agent = _read_per_agent_settings(agent)
    assert agent._get_agy_workspace_symlink_path() in per_agent["trustedWorkspaces"]


def test_provision_persists_source_repo_under_auto_dismiss_dialogs(
    antigravity_agent_auto_dismiss: AntigravityAgent,
    isolated_home: Path,
) -> None:
    """`auto_dismiss_dialogs_at_startup=True` (per-agent-type opt-in) silently trusts the source repo."""
    agent = antigravity_agent_auto_dismiss
    _provision(agent)
    global_settings = _read_global_settings(isolated_home)
    assert str(agent.work_dir) in global_settings["trustedWorkspaces"]


def test_provision_prompts_user_then_trusts_when_interactive_and_user_accepts(
    interactive_ctx_with_confirmation: AntigravityAgent,
    isolated_home: Path,
) -> None:
    """Mirror of mngr_claude's `_prompt_user_for_trust`: prompt, then write the source on yes."""
    agent = interactive_ctx_with_confirmation
    _provision(agent)
    global_settings = _read_global_settings(isolated_home)
    assert str(agent.work_dir) in global_settings["trustedWorkspaces"]
    # And the per-agent settings trust the agent's own workspace.
    per_agent = _read_per_agent_settings(agent)
    assert agent._get_agy_workspace_symlink_path() in per_agent["trustedWorkspaces"]


def test_provision_aborts_when_interactive_and_user_declines(
    interactive_ctx_with_declination: AntigravityAgent,
    isolated_home: Path,
) -> None:
    """If the user declines the prompt, exit cleanly via SystemExit -- never run untrusted code.

    Using SystemExit (a ``BaseException``) rather than ``UserInputError``
    lets the abort propagate through ``provision_agent``'s
    ``ConcurrencyExceptionGroup`` wrapping unwrapped, so the operator sees
    a clean exit rather than a noisy auto-diagnostics traceback.
    """
    agent = interactive_ctx_with_declination
    with pytest.raises(SystemExit) as excinfo:
        _provision(agent)
    assert excinfo.value.code == 1
    # Nothing was written to the global settings, and no per-agent home was built.
    assert not get_antigravity_settings_path(isolated_home).exists()
    assert not get_antigravity_settings_path(agent._get_agy_home_dir()).exists()


def test_provision_aborts_in_non_interactive_mode_without_opt_in(
    antigravity_agent: AntigravityAgent,
    isolated_home: Path,
) -> None:
    """Non-interactive without --yes or auto_dismiss_dialogs_at_startup: exit cleanly rather than run untrusted code.

    Default mngr_ctx has is_interactive=False and is_auto_approve=False;
    the antigravity_agent fixture defaults auto_dismiss_dialogs_at_startup=False, so
    no path to a trust write exists and we must abort.
    """
    with pytest.raises(SystemExit) as excinfo:
        _provision(antigravity_agent)
    assert excinfo.value.code == 1
    assert not get_antigravity_settings_path(isolated_home).exists()


def test_provision_preserves_existing_global_settings(
    auto_approve_ctx: AntigravityAgent,
    isolated_home: Path,
) -> None:
    """The global trust write must be additive: prior keys and entries stay verbatim."""
    agent = auto_approve_ctx
    settings_path = get_antigravity_settings_path(isolated_home)
    settings_path.write_text(json.dumps({"trustedWorkspaces": ["/prior/workspace"], "colorScheme": "dark"}, indent=2))

    _provision(agent)

    global_settings = _read_global_settings(isolated_home)
    assert "/prior/workspace" in global_settings["trustedWorkspaces"]
    assert str(agent.work_dir) in global_settings["trustedWorkspaces"]
    assert global_settings["colorScheme"] == "dark"


def test_provision_global_trust_is_idempotent(
    auto_approve_ctx: AntigravityAgent,
    isolated_home: Path,
) -> None:
    """Two passes under auto-approve yield one source entry, not duplicates."""
    agent = auto_approve_ctx
    _provision(agent)
    _provision(agent)

    global_settings = _read_global_settings(isolated_home)
    assert global_settings["trustedWorkspaces"].count(str(agent.work_dir)) == 1


def test_provision_already_trusted_source_does_not_reprompt(
    interactive_ctx_with_declination: AntigravityAgent,
    isolated_home: Path,
) -> None:
    """If the source repo is already trusted, no prompt fires.

    The declining-user fixture's prompt returns False; if the short-circuit
    weren't in place, this test would raise SystemExit. The per-agent home is
    still built (and trusts the workspace).
    """
    agent = interactive_ctx_with_declination
    settings_path = get_antigravity_settings_path(isolated_home)
    settings_path.write_text(json.dumps({"trustedWorkspaces": [str(agent.work_dir)]}))

    _provision(agent)
    # Global file unchanged (source already trusted); per-agent trusts the workspace.
    assert _read_global_settings(isolated_home)["trustedWorkspaces"] == [str(agent.work_dir)]
    assert agent._get_agy_workspace_symlink_path() in _read_per_agent_settings(agent)["trustedWorkspaces"]


def test_provision_does_not_reprompt_for_worktree_of_trusted_source(
    local_provider: LocalProviderInstance, tmp_path: Path, isolated_home: Path
) -> None:
    """A worktree of an already-trusted source repo is provisioned silently, no prompt.

    The declining-prompt subclass would raise SystemExit if the prompt fired;
    reaching the silent branch is what makes this test pass. Mirrors the UX
    goal: once you've trusted a source repo, spawning another worktree of the
    same repo shouldn't re-prompt.
    """
    agent = _make_subclassed_agent_with_flags(
        _DecliningAgentWithFakeSourceRoot, local_provider, tmp_path, AntigravityAgentConfig(), is_interactive=True
    )
    fake_source = str(agent.work_dir.parent)
    settings_path = get_antigravity_settings_path(isolated_home)
    settings_path.write_text(json.dumps({"trustedWorkspaces": [fake_source]}))

    _provision(agent)

    # Global unchanged (source already trusted); per-agent trusts the workspace.
    assert _read_global_settings(isolated_home)["trustedWorkspaces"] == [fake_source]
    assert agent._get_agy_workspace_symlink_path() in _read_per_agent_settings(agent)["trustedWorkspaces"]


def test_provision_persists_only_source_not_workspace_to_global(
    local_provider: LocalProviderInstance, tmp_path: Path, isolated_home: Path
) -> None:
    """The global file accumulates only the durable source repo, never the transient workspace path."""
    agent = _make_subclassed_agent_with_flags(
        _AntigravityAgentWithFakeSourceRoot, local_provider, tmp_path, AntigravityAgentConfig(), is_auto_approve=True
    )

    _provision(agent)

    fake_source = str(agent.work_dir.parent)
    global_settings = _read_global_settings(isolated_home)
    assert global_settings["trustedWorkspaces"] == [fake_source]
    assert agent._get_agy_workspace_symlink_path() not in global_settings["trustedWorkspaces"]


def test_provision_does_not_duplicate_source_when_already_present(
    local_provider: LocalProviderInstance, tmp_path: Path, isolated_home: Path
) -> None:
    """The already-trusted source short-circuit must not re-append the source path."""
    agent = _make_subclassed_agent_with_flags(
        _DecliningAgentWithFakeSourceRoot, local_provider, tmp_path, AntigravityAgentConfig(), is_interactive=True
    )
    fake_source = str(agent.work_dir.parent)
    settings_path = get_antigravity_settings_path(isolated_home)
    settings_path.write_text(json.dumps({"trustedWorkspaces": [fake_source, "/some/unrelated/path"]}))

    _provision(agent)

    global_settings = _read_global_settings(isolated_home)
    assert global_settings["trustedWorkspaces"].count(fake_source) == 1
    assert "/some/unrelated/path" in global_settings["trustedWorkspaces"]


def test_provision_errors_when_trustedworkspaces_has_non_list_value(
    auto_approve_ctx: AntigravityAgent,
    isolated_home: Path,
) -> None:
    """A future agy schema that stores `trustedWorkspaces` as a non-list value must hard-error.

    Silently coercing a non-list value into a fresh array would destroy
    whatever the unknown schema put there. The plugin refuses to write
    instead, surfacing the schema break for human inspection.
    """
    agent = auto_approve_ctx
    settings_path = get_antigravity_settings_path(isolated_home)
    settings_path.write_text(json.dumps({"trustedWorkspaces": "not-a-list"}))

    with pytest.raises(UserInputError) as excinfo:
        _provision(agent)

    message = str(excinfo.value)
    assert "non-list trustedWorkspaces" in message
    assert str(settings_path) in message
    # The unexpected type's name (str) must appear so operators can grep for it.
    assert "str" in message
    # The settings file is left untouched.
    assert json.loads(settings_path.read_text()) == {"trustedWorkspaces": "not-a-list"}


# provision: per-agent $HOME tree (settings / onboarding / hooks / token)


def test_provision_writes_per_agent_settings_with_overrides_and_synced_base(
    local_provider: LocalProviderInstance, tmp_path: Path, isolated_home: Path
) -> None:
    """Per-agent settings = copy of user's settings (sync_home_settings) + workspace trust + overrides.

    Overrides win on top, so a per-agent ``permissions``/``model`` policy is the
    only thing that distinguishes a locked-down agent from an open one.
    """
    # Seed the user's real settings so sync_home_settings has something to copy.
    get_antigravity_settings_path(isolated_home).write_text(
        json.dumps({"colorScheme": "dark", "model": "User Default"})
    )
    overrides = {"model": "Gemini 3.5 Flash (Medium)", "permissions": {"allow": ["command(git)"]}}
    agent = make_antigravity_agent(
        local_provider,
        tmp_path,
        AntigravityAgentConfig(auto_dismiss_dialogs_at_startup=True, settings_overrides=overrides),
    )

    _provision(agent)

    per_agent = _read_per_agent_settings(agent)
    # Inherited from the user's real settings.
    assert per_agent["colorScheme"] == "dark"
    # Override wins over the synced base.
    assert per_agent["model"] == "Gemini 3.5 Flash (Medium)"
    assert per_agent["permissions"] == {"allow": ["command(git)"]}
    # The agent's own workspace is trusted.
    assert agent._get_agy_workspace_symlink_path() in per_agent["trustedWorkspaces"]


def test_provision_per_agent_settings_ignores_user_base_when_sync_disabled(
    local_provider: LocalProviderInstance, tmp_path: Path, isolated_home: Path
) -> None:
    """sync_home_settings=False starts from an empty base, not the user's real settings."""
    get_antigravity_settings_path(isolated_home).write_text(json.dumps({"colorScheme": "dark"}))
    agent = make_antigravity_agent(
        local_provider,
        tmp_path,
        AntigravityAgentConfig(auto_dismiss_dialogs_at_startup=True, sync_home_settings=False),
    )

    _provision(agent)

    per_agent = _read_per_agent_settings(agent)
    assert "colorScheme" not in per_agent
    # Workspace trust is still seeded so the isolated agy trusts its cwd.
    assert agent._get_agy_workspace_symlink_path() in per_agent["trustedWorkspaces"]


def test_provision_writes_onboarding_seed(
    antigravity_agent_auto_dismiss: AntigravityAgent, isolated_home: Path
) -> None:
    """Provisioning persists the NUX seed at the path agy reads (contents owned by the builder's own unit test)."""
    agent = antigravity_agent_auto_dismiss
    _provision(agent)
    onboarding_path = get_antigravity_onboarding_cache_path(agent._get_agy_home_dir())
    assert onboarding_path.exists()
    seed = json.loads(onboarding_path.read_text())
    assert seed == build_onboarding_seed()


def test_provision_symlinks_oauth_token_into_per_agent_home(
    antigravity_agent_auto_dismiss: AntigravityAgent, isolated_home: Path
) -> None:
    """The shared file token is symlinked into the per-agent home so agy is authenticated."""
    agent = antigravity_agent_auto_dismiss
    _provision(agent)
    dest = get_antigravity_oauth_token_path(agent._get_agy_home_dir())
    assert dest.is_symlink()
    assert dest.resolve() == get_antigravity_oauth_token_path(isolated_home).resolve()
    assert dest.read_text() == "fake-oauth-token"


def test_provision_copies_oauth_token_when_symlink_disabled(
    local_provider: LocalProviderInstance, tmp_path: Path, isolated_home: Path
) -> None:
    """symlink_oauth_token=False copies the token for full isolation."""
    agent = make_antigravity_agent(
        local_provider,
        tmp_path,
        AntigravityAgentConfig(auto_dismiss_dialogs_at_startup=True, symlink_oauth_token=False),
    )
    _provision(agent)
    dest = get_antigravity_oauth_token_path(agent._get_agy_home_dir())
    assert not dest.is_symlink()
    assert dest.read_text() == "fake-oauth-token"


def test_provision_symlinks_token_to_shared_path_even_when_shared_absent(
    local_provider: LocalProviderInstance, tmp_path: Path
) -> None:
    """With no shared token yet, the per-agent token is a (dangling) symlink to the shared path.

    This is the write-through mechanism: agy writes the token in place, so the
    first agent's login writes *through* this symlink to the shared path,
    authenticating every agent that points at it. Provisioning still succeeds.

    Does NOT request ``isolated_home`` (so no shared token is seeded); ``$HOME``
    is still the autouse-isolated ``tmp_path``.
    """
    agent = make_antigravity_agent(
        local_provider, tmp_path, AntigravityAgentConfig(auto_dismiss_dialogs_at_startup=True)
    )

    _provision(agent)

    dest = get_antigravity_oauth_token_path(agent._get_agy_home_dir())
    # It is a symlink pointing at the shared path, even though that target doesn't exist yet.
    assert dest.is_symlink()
    assert Path(os.readlink(dest)) == get_antigravity_oauth_token_path(tmp_path)
    # Dangling: the shared target hasn't been written yet (the first login writes it through).
    assert not dest.exists()
    # Provisioning still completed (the per-agent settings exist).
    assert get_antigravity_settings_path(agent._get_agy_home_dir()).exists()


def test_provision_copy_mode_skips_when_shared_token_absent(
    local_provider: LocalProviderInstance, tmp_path: Path
) -> None:
    """In copy mode (no write-through), a missing shared token means no token is seeded at all.

    Does NOT request ``isolated_home`` (no shared token); ``$HOME`` is the
    autouse-isolated ``tmp_path``.
    """
    agent = make_antigravity_agent(
        local_provider,
        tmp_path,
        AntigravityAgentConfig(auto_dismiss_dialogs_at_startup=True, symlink_oauth_token=False),
    )

    _provision(agent)

    dest = get_antigravity_oauth_token_path(agent._get_agy_home_dir())
    assert not dest.is_symlink()
    assert not dest.exists()
    assert get_antigravity_settings_path(agent._get_agy_home_dir()).exists()


def test_provision_symlinks_playwright_cache_to_shared_host_cache(
    antigravity_agent_auto_dismiss: AntigravityAgent, isolated_home: Path
) -> None:
    """The per-agent home's ms-playwright-go cache is symlinked to the user's real host cache.

    A fully isolated $HOME would make each agent re-download the heavy playwright
    binaries; sharing the user's host cache avoids that. The OS-specific subpath
    comes from the host's uname (correct on remote hosts too), and it's set up at
    provision time because the per-agent home is durable.
    """
    agent = antigravity_agent_auto_dismiss
    _provision(agent)
    subpath = ("Library", "Caches", "ms-playwright-go") if is_macos() else (".cache", "ms-playwright-go")
    dest = agent._get_agy_home_dir().joinpath(*subpath)
    assert dest.is_symlink()
    assert Path(os.readlink(dest)) == isolated_home.joinpath(*subpath)


def test_provision_symlinks_macos_keychain_into_per_agent_home(
    antigravity_agent_auto_dismiss: AntigravityAgent, isolated_home: Path
) -> None:
    """On macOS the per-agent home's Library/Keychains is symlinked to the host's; Linux is a no-op.

    agy's embedded Chromium os_crypt resolves the login keychain at
    $HOME/Library/Keychains, so the relocated per-agent $HOME hides it and agy
    blocks on a modal "keychain cannot be found" dialog. The plugin symlinks the
    directory to the host's so discovery works (macOS only -- Linux has no such
    keychain and Chromium uses its file-based store). The link points at
    *host_home*'s Library/Keychains (here the isolated HOME); the target need not
    exist for the symlink to be created.
    """
    agent = antigravity_agent_auto_dismiss
    _provision(agent)
    dest = agent._get_agy_home_dir() / "Library" / "Keychains"
    if is_macos():
        assert dest.is_symlink()
        assert Path(os.readlink(dest)) == isolated_home / "Library" / "Keychains"
    else:
        assert not dest.exists()
        assert not dest.is_symlink()


# provision: per-agent hooks.json


def _read_hooks_json(agent: AntigravityAgent) -> dict[str, Any]:
    """Read the per-agent hooks.json that provision() writes into the relocated home."""
    parsed: Any = json.loads(get_antigravity_hooks_config_path(agent._get_agy_home_dir()).read_text())
    assert isinstance(parsed, dict)
    return parsed


def test_provision_writes_hooks_json_under_per_agent_home_config(
    antigravity_agent_auto_dismiss: AntigravityAgent, isolated_home: Path
) -> None:
    """hooks.json lands at <home>/.gemini/config/hooks.json -- where agy executes hooks from."""
    agent = antigravity_agent_auto_dismiss
    _provision(agent)
    hooks_path = get_antigravity_hooks_config_path(agent._get_agy_home_dir())
    assert hooks_path == agent._get_agy_home_dir() / ".gemini" / "config" / "hooks.json"
    assert hooks_path.exists()


def test_provision_hooks_json_captures_conversation_ids_and_records_the_turn_end(
    antigravity_agent_auto_dismiss: AntigravityAgent, isolated_home: Path
) -> None:
    """hooks.json runs the conversation-id capture and the turn-end hook, each from the commands dir."""
    agent = antigravity_agent_auto_dismiss
    _provision(agent)
    mngr = _read_hooks_json(agent)["mngr"]
    turn_end_command = f'bash "$MNGR_AGENT_STATE_DIR/commands/{TURN_END_HOOK_SCRIPT_NAME}"'
    assert [handler["command"] for handler in mngr["PreInvocation"]] == [
        f'bash "$MNGR_AGENT_STATE_DIR/commands/{CAPTURE_CONVERSATION_ID_SCRIPT_NAME}"',
        f"{turn_end_command} PreInvocation",
    ]
    assert [handler["command"] for handler in mngr["Stop"]] == [f"{turn_end_command} Stop"]


def test_provision_installs_the_turn_end_hook_script(
    antigravity_agent_auto_dismiss: AntigravityAgent, isolated_home: Path
) -> None:
    agent = antigravity_agent_auto_dismiss
    _provision(agent)
    script_path = agent._get_agent_dir() / "commands" / TURN_END_HOOK_SCRIPT_NAME
    assert script_path.read_text() == (Path(__file__).parent / "resources" / TURN_END_HOOK_SCRIPT_NAME).read_text()


def test_provision_settings_json_has_mngr_owned_statusline(
    antigravity_agent_auto_dismiss: AntigravityAgent, isolated_home: Path
) -> None:
    """The per-agent settings.json carries the mngr-owned lifecycle statusLine.

    agy invokes it on every agent-state change; statusline.sh is the source of
    truth for RUNNING/WAITING and message-submission confirmation.
    """
    agent = antigravity_agent_auto_dismiss
    _provision(agent)
    settings = _read_per_agent_settings(agent)
    assert settings["statusLine"] == {
        "type": "command",
        "command": f'bash "$MNGR_AGENT_STATE_DIR/commands/{STATUSLINE_SCRIPT_NAME}"',
    }


def test_provision_composes_user_statusline_from_settings_overrides(
    local_provider: LocalProviderInstance, tmp_path: Path, isolated_home: Path, log_warnings: list[str]
) -> None:
    """A runnable user statusLine is composed, not discarded: mngr's is the agy
    statusLine, and the user's command is recorded for statusline.sh to run.

    agy allows only one statusLine command, and mngr's must be it (lifecycle
    correctness), so a user's own command-type statusLine is preserved by recording
    it in the per-agent user_statusline_command file; statusline.sh runs it and
    appends its output. No warning for this composable case.
    """
    agent = make_antigravity_agent(
        local_provider,
        tmp_path,
        AntigravityAgentConfig(
            auto_dismiss_dialogs_at_startup=True,
            settings_overrides={"statusLine": {"type": "command", "command": "echo user-owned"}},
        ),
    )
    _provision(agent)
    settings = _read_per_agent_settings(agent)
    # The agy statusLine is mngr's (so agy invokes statusline.sh).
    assert settings["statusLine"]["command"] == f'bash "$MNGR_AGENT_STATE_DIR/commands/{STATUSLINE_SCRIPT_NAME}"'
    # ...and the user's command is recorded for statusline.sh to compose.
    assert agent._get_user_statusline_command_file_path().read_text() == "echo user-owned"
    # A composable statusLine is preserved, not dropped, so no warning fires.
    assert not any("statusLine" in msg for msg in log_warnings)


def test_provision_warns_and_drops_non_composable_statusline(
    local_provider: LocalProviderInstance, tmp_path: Path, isolated_home: Path, log_warnings: list[str]
) -> None:
    """A statusLine that is not a runnable command block is dropped with a warning.

    Only ``{"type": "command", "command": <str>}`` can be composed; any other shape
    (here a non-command type) can't be run, so mngr warns and records nothing.
    """
    agent = make_antigravity_agent(
        local_provider,
        tmp_path,
        AntigravityAgentConfig(
            auto_dismiss_dialogs_at_startup=True,
            settings_overrides={"statusLine": {"type": "static", "text": "unsupported"}},
        ),
    )
    _provision(agent)
    settings = _read_per_agent_settings(agent)
    assert settings["statusLine"]["command"] == f'bash "$MNGR_AGENT_STATE_DIR/commands/{STATUSLINE_SCRIPT_NAME}"'
    # Nothing recorded to compose, and the drop is surfaced as a warning.
    assert not agent._get_user_statusline_command_file_path().exists()
    assert any("statusLine" in msg for msg in log_warnings)


def test_provision_records_no_user_statusline_when_none(
    antigravity_agent_auto_dismiss: AntigravityAgent, isolated_home: Path, log_warnings: list[str]
) -> None:
    """With no user statusLine, mngr injects its own with nothing to compose and no warning."""
    _provision(antigravity_agent_auto_dismiss)
    assert not antigravity_agent_auto_dismiss._get_user_statusline_command_file_path().exists()
    assert not any("statusLine" in msg for msg in log_warnings)


def test_provision_composes_user_statusline_from_synced_home_settings(
    antigravity_agent_auto_dismiss: AntigravityAgent, isolated_home: Path
) -> None:
    get_antigravity_settings_path(isolated_home).write_text(
        json.dumps({"statusLine": {"type": "command", "command": "echo home-owned"}})
    )

    _provision(antigravity_agent_auto_dismiss)

    assert antigravity_agent_auto_dismiss._get_user_statusline_command_file_path().read_text() == "echo home-owned", (
        "a user's own statusLine in ~/.gemini/settings.json should be recorded for statusline.sh to compose"
    )


def test_provision_records_no_user_statusline_when_settings_overrides_carry_mngrs_own(
    local_provider: LocalProviderInstance, tmp_path: Path, isolated_home: Path, log_warnings: list[str]
) -> None:
    agent = make_antigravity_agent(
        local_provider,
        tmp_path,
        AntigravityAgentConfig(
            auto_dismiss_dialogs_at_startup=True, settings_overrides=build_antigravity_statusline_settings()
        ),
    )

    _provision(agent)

    assert not agent._get_user_statusline_command_file_path().exists(), (
        "mngr's own statusLine in settings_overrides was recorded as the user's, "
        "so statusline.sh would run itself on every tick without end"
    )
    assert not any("statusLine" in msg for msg in log_warnings)


def _make_provisioned_parent_and_child(
    local_provider: LocalProviderInstance, tmp_path: Path
) -> tuple[AntigravityAgent, AntigravityAgent]:
    """A provisioned parent agent and a not-yet-provisioned child agent, each with its own work dir."""
    config = AntigravityAgentConfig(auto_dismiss_dialogs_at_startup=True)
    (tmp_path / "parent").mkdir()
    (tmp_path / "child").mkdir()
    parent = make_antigravity_agent(local_provider, tmp_path / "parent", config)
    _provision(parent)
    return parent, make_antigravity_agent(local_provider, tmp_path / "child", config)


def test_provision_of_an_agent_created_under_another_agents_home_records_no_user_statusline(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    log_warnings: list[str],
) -> None:
    parent, child = _make_provisioned_parent_and_child(local_provider, tmp_path)
    monkeypatch.setenv("HOME", str(parent._get_agy_home_dir()))

    _provision(child)

    assert not child._get_user_statusline_command_file_path().exists(), (
        "an agy agent created from a shell inside another agy agent (HOME is the parent's per-agent home) "
        "recorded mngr's own statusLine as the user's, so its statusline.sh would run itself without end"
    )
    assert not any("statusLine" in msg for msg in log_warnings)


def test_agent_created_from_inside_another_agy_agent_provisions_from_the_users_home(
    local_provider: LocalProviderInstance, tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    get_antigravity_settings_path(isolated_home).write_text(
        json.dumps({"statusLine": {"type": "command", "command": "echo user-status-52917"}})
    )
    parent, child = _make_provisioned_parent_and_child(local_provider, tmp_path)
    parent_agy_env = _env_seen_by_agy(parent, os.environ)
    monkeypatch.setenv("HOME", parent_agy_env["HOME"])
    monkeypatch.setenv("MNGR_AGY_USER_HOME", parent_agy_env["MNGR_AGY_USER_HOME"])

    _provision(child)

    assert child._get_user_statusline_command_file_path().read_text() == "echo user-status-52917"
    child_token = get_antigravity_oauth_token_path(child._get_agy_home_dir())
    assert Path(os.readlink(child_token)) == get_antigravity_oauth_token_path(isolated_home), (
        "a child linked its oauth token through the parent agent's home, so it dangles once the parent is destroyed"
    )


def test_provision_installs_statusline_script(
    auto_approve_ctx: AntigravityAgent,
    isolated_home: Path,
) -> None:
    """provision() installs statusline.sh into the commands/ dir.

    agy's statusLine command invokes this script by that path
    (build_antigravity_statusline_settings), so it must be provisioned for the
    RUNNING/WAITING lifecycle and message-submission signal to work.
    """
    agent = auto_approve_ctx
    agent.provision(
        host=agent.host,
        options=CreateAgentOptions(agent_type=AgentTypeName("antigravity")),
        mngr_ctx=agent.mngr_ctx,
    )
    script_path = agent._get_agent_dir() / "commands" / STATUSLINE_SCRIPT_NAME
    assert script_path.exists()
    # Sanity-check it's the statusline script (keys on agent_state, records the root).
    text = script_path.read_text()
    assert "agent_state" in text
    assert "root_conversation" in text


def test_provision_does_not_write_hooks_into_work_dir(
    antigravity_agent_auto_dismiss: AntigravityAgent, isolated_home: Path
) -> None:
    """Hooks live in the per-agent home, never in the user's work_dir/.agents."""
    agent = antigravity_agent_auto_dismiss
    _provision(agent)
    assert not (agent.work_dir / ".agents").exists()


# provision: transcript + supervisor scripts


@pytest.fixture
def antigravity_agent_without_common_transcript(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
) -> AntigravityAgent:
    """Agent with `auto_dismiss_dialogs_at_startup=True` so provision() can complete in tests."""
    return make_antigravity_agent(
        local_provider,
        tmp_path,
        AntigravityAgentConfig(emit_common_transcript=False, auto_dismiss_dialogs_at_startup=True),
    )


def test_provision_writes_raw_transcript_streamer(
    antigravity_agent_auto_dismiss: AntigravityAgent, isolated_home: Path
) -> None:
    """The raw streamer is required by HasTranscriptMixin and is provisioned unconditionally."""
    _provision(antigravity_agent_auto_dismiss)
    expected = antigravity_agent_auto_dismiss._get_agent_dir() / "commands" / "stream_transcript.sh"
    assert expected.exists()
    body = expected.read_text()
    assert body.startswith("#!/usr/bin/env bash")
    assert "antigravity_transcript/events.jsonl" in body
    assert expected.stat().st_mode & 0o111


def test_provision_writes_raw_streamer_even_when_common_transcript_disabled(
    antigravity_agent_without_common_transcript: AntigravityAgent,
    isolated_home: Path,
) -> None:
    """Raw capture is required regardless of the common-transcript flag."""
    _provision(antigravity_agent_without_common_transcript)
    expected = antigravity_agent_without_common_transcript._get_agent_dir() / "commands" / "stream_transcript.sh"
    assert expected.exists()


def test_provision_with_common_transcript_writes_converter(
    antigravity_agent_auto_dismiss: AntigravityAgent, isolated_home: Path
) -> None:
    """`emit_common_transcript=True` (default) provisions common_transcript.sh."""
    _provision(antigravity_agent_auto_dismiss)
    expected = antigravity_agent_auto_dismiss._get_agent_dir() / "commands" / "common_transcript.sh"
    assert expected.exists()
    body = expected.read_text()
    assert body.startswith("#!/usr/bin/env bash")
    assert "events/antigravity/common_transcript/events.jsonl" in body
    assert expected.stat().st_mode & 0o111


def test_provision_without_common_transcript_omits_converter(
    antigravity_agent_without_common_transcript: AntigravityAgent,
    isolated_home: Path,
) -> None:
    """Disabling emit_common_transcript suppresses the converter script."""
    _provision(antigravity_agent_without_common_transcript)
    expected = antigravity_agent_without_common_transcript._get_agent_dir() / "commands" / "common_transcript.sh"
    assert not expected.exists()


def test_provision_writes_background_tasks_supervisor(
    antigravity_agent_auto_dismiss: AntigravityAgent, isolated_home: Path
) -> None:
    """The supervisor is the single backgrounded entry point launched from assemble_command."""
    _provision(antigravity_agent_auto_dismiss)
    expected = antigravity_agent_auto_dismiss._get_agent_dir() / "commands" / "antigravity_background_tasks.sh"
    assert expected.exists()
    body = expected.read_text()
    assert body.startswith("#!/usr/bin/env bash")
    assert "stream_transcript.sh" in body
    assert "common_transcript.sh" in body
    assert expected.stat().st_mode & 0o111


def test_provision_writes_supervisor_even_when_common_transcript_disabled(
    antigravity_agent_without_common_transcript: AntigravityAgent,
    isolated_home: Path,
) -> None:
    """The supervisor is unconditional; the converter check inside it is the gate."""
    _provision(antigravity_agent_without_common_transcript)
    expected = (
        antigravity_agent_without_common_transcript._get_agent_dir() / "commands" / "antigravity_background_tasks.sh"
    )
    assert expected.exists()


# Preservation on destroy


def test_antigravity_config_preserves_on_destroy_by_default() -> None:
    assert AntigravityAgentConfig().preserve_on_destroy is True


def _populate_antigravity_transcripts(agent: AntigravityAgent) -> None:
    """Write the raw/common transcripts and the conversation-id history into the state dir."""
    agent_dir = agent._get_agent_dir()
    (agent_dir / "logs" / "antigravity_transcript").mkdir(parents=True, exist_ok=True)
    (agent_dir / "logs" / "antigravity_transcript" / "events.jsonl").write_text('{"type":"raw"}\n')
    (agent_dir / "events" / "antigravity" / "common_transcript").mkdir(parents=True, exist_ok=True)
    (agent_dir / "events" / "antigravity" / "common_transcript" / "events.jsonl").write_text('{"type":"common"}\n')
    (agent_dir / ROOT_CONVERSATION_FILENAME).write_text("conv-root\n")
    (agent_dir / CONVERSATION_IDS_FILENAME).write_text("conv-root\nconv-sub\n")
    (agent_dir / CONVERSATION_PARENTS_FILENAME).write_text("conv-sub conv-root\n")


@pytest.mark.rsync
def test_on_destroy_preserves_transcripts(local_provider: LocalProviderInstance, tmp_path: Path) -> None:
    """on_destroy copies transcripts and conversation-id history to the mirrored preserved layout."""
    agent = make_antigravity_agent(local_provider, tmp_path, AntigravityAgentConfig(preserve_on_destroy=True))
    _populate_antigravity_transcripts(agent)

    agent.on_destroy(agent.host)

    dest_dir = get_local_preserved_agent_dir(agent.mngr_ctx, agent.name, agent.id)
    assert (dest_dir / "logs" / "antigravity_transcript" / "events.jsonl").read_text() == '{"type":"raw"}\n'
    assert (
        dest_dir / "events" / "antigravity" / "common_transcript" / "events.jsonl"
    ).read_text() == '{"type":"common"}\n'
    assert (dest_dir / ROOT_CONVERSATION_FILENAME).read_text() == "conv-root\n"
    assert (dest_dir / CONVERSATION_IDS_FILENAME).read_text() == "conv-root\nconv-sub\n"
    assert (dest_dir / CONVERSATION_PARENTS_FILENAME).read_text() == "conv-sub conv-root\n"


def test_on_destroy_skips_preservation_when_disabled(local_provider: LocalProviderInstance, tmp_path: Path) -> None:
    """on_destroy preserves nothing when preserve_on_destroy is False."""
    agent = make_antigravity_agent(local_provider, tmp_path, AntigravityAgentConfig(preserve_on_destroy=False))
    _populate_antigravity_transcripts(agent)

    agent.on_destroy(agent.host)

    dest_dir = get_local_preserved_agent_dir(agent.mngr_ctx, agent.name, agent.id)
    assert not dest_dir.exists()


# Session adoption (--adopt / --from)


def _seed_conversation_store(conversations_dir: Path, conversation_id: str, suffix: str = ".db") -> Path:
    """Write a fake ``<id><suffix>`` store file into ``conversations_dir`` and return it."""
    conversations_dir.mkdir(parents=True, exist_ok=True)
    store = conversations_dir / f"{conversation_id}{suffix}"
    store.write_text("fake-store-bytes")
    return store


def test_resolve_adopt_session_accepts_store_file_path(local_provider: LocalProviderInstance, tmp_path: Path) -> None:
    """An absolute path to a ``<id>.db`` store resolves to (stem, parent dir)."""

    store = _seed_conversation_store(tmp_path / "store", "conv-abc")
    conversation_id, source_dir = _resolve_adopt_session(str(store), local_provider.mngr_ctx)
    assert conversation_id == "conv-abc"
    assert source_dir == store.parent


def test_resolve_adopt_session_accepts_single_conversation_directory(
    local_provider: LocalProviderInstance, tmp_path: Path
) -> None:
    """An absolute path to a directory holding exactly one store resolves unambiguously."""

    conversations_dir = tmp_path / "conversations"
    _seed_conversation_store(conversations_dir, "only-conv")
    conversation_id, source_dir = _resolve_adopt_session(str(conversations_dir), local_provider.mngr_ctx)
    assert conversation_id == "only-conv"
    assert source_dir == conversations_dir


def test_resolve_adopt_session_rejects_empty_conversation_directory(
    local_provider: LocalProviderInstance, tmp_path: Path
) -> None:
    """A directory with no store files is a clear user error."""

    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    with pytest.raises(UserInputError, match="No conversation store"):
        _resolve_adopt_session(str(empty_dir), local_provider.mngr_ctx)


def test_resolve_adopt_session_rejects_multi_conversation_directory(
    local_provider: LocalProviderInstance, tmp_path: Path
) -> None:
    """A directory with multiple conversations is ambiguous; require the full file path."""

    conversations_dir = tmp_path / "conversations"
    _seed_conversation_store(conversations_dir, "conv-one")
    _seed_conversation_store(conversations_dir, "conv-two")
    with pytest.raises(UserInputError, match="multiple conversations"):
        _resolve_adopt_session(str(conversations_dir), local_provider.mngr_ctx)


def test_resolve_adopt_session_rejects_missing_absolute_path(
    local_provider: LocalProviderInstance, tmp_path: Path
) -> None:
    """An absolute path that is neither a store file nor a directory is rejected."""

    missing = tmp_path / "does-not-exist"
    with pytest.raises(UserInputError, match="not found"):
        _resolve_adopt_session(str(missing), local_provider.mngr_ctx)


def test_resolve_adopt_session_finds_id_in_user_native_store(
    local_provider: LocalProviderInstance, tmp_path: Path
) -> None:
    """A bare id is found in the user-native ``~/.gemini`` conversations store.

    HOME is redirected to ``tmp_path`` for tests, so the user-native store lives under it.
    """

    user_store_dir = get_antigravity_conversations_dir(Path.home())
    _seed_conversation_store(user_store_dir, "user-conv")
    conversation_id, source_dir = _resolve_adopt_session("user-conv", local_provider.mngr_ctx)
    assert conversation_id == "user-conv"
    assert source_dir.resolve() == user_store_dir.resolve()


def test_resolve_adopt_session_inside_an_agy_agent_finds_id_in_the_users_store(
    local_provider: LocalProviderInstance, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    user_store_dir = get_antigravity_conversations_dir(Path.home())
    _seed_conversation_store(user_store_dir, "user-conv-52917")
    monkeypatch.setenv("MNGR_AGY_USER_HOME", str(Path.home()))
    monkeypatch.setenv("HOME", str(tmp_path / "agent-home-52917"))

    conversation_id, source_dir = _resolve_adopt_session("user-conv-52917", local_provider.mngr_ctx)

    assert (conversation_id, source_dir.resolve()) == ("user-conv-52917", user_store_dir.resolve())


def test_resolve_adopt_session_finds_id_in_live_agent_store(
    local_provider: LocalProviderInstance, tmp_path: Path
) -> None:
    """A bare id is found in a live local mngr agent's per-agent conversations dir."""

    agent_conversations = get_agents_root_dir(tmp_path / ".mngr") / "some-agent-id" / _AGENT_CONVERSATIONS_RELPATH
    _seed_conversation_store(agent_conversations, "agent-conv")
    conversation_id, source_dir = _resolve_adopt_session("agent-conv", local_provider.mngr_ctx)
    assert conversation_id == "agent-conv"
    assert source_dir.resolve() == agent_conversations.resolve()


def test_resolve_adopt_session_rejects_unknown_id(local_provider: LocalProviderInstance, tmp_path: Path) -> None:
    """A bare id present in no searched store is a clean user error."""

    with pytest.raises(UserInputError, match="not found"):
        _resolve_adopt_session("nonexistent-conv", local_provider.mngr_ctx)


def test_resolve_adopt_session_rejects_ambiguous_id(local_provider: LocalProviderInstance, tmp_path: Path) -> None:
    """A bare id present in two distinct stores is rejected as ambiguous."""

    _seed_conversation_store(get_antigravity_conversations_dir(Path.home()), "dup-conv")
    agent_conversations = get_agents_root_dir(tmp_path / ".mngr") / "agent-x" / _AGENT_CONVERSATIONS_RELPATH
    _seed_conversation_store(agent_conversations, "dup-conv")
    with pytest.raises(UserInputError, match="multiple conversation directories"):
        _resolve_adopt_session("dup-conv", local_provider.mngr_ctx)


def test_finalize_adopted_session_writes_resume_pointers(antigravity_agent: AntigravityAgent) -> None:
    """The root-conversation file holds the bare id; the ids file is newline-terminated."""
    antigravity_agent._finalize_adopted_session(antigravity_agent.host, "conv-final")
    assert antigravity_agent.host.read_text_file(antigravity_agent._get_root_conversation_file_path()) == "conv-final"
    assert antigravity_agent.host.read_text_file(antigravity_agent._get_conversation_ids_file_path()) == "conv-final\n"


@pytest.mark.rsync
def test_copy_adopted_session_copies_store_and_returns_id(antigravity_agent: AntigravityAgent, tmp_path: Path) -> None:
    """``_copy_adopted_session`` copies the source store into the per-agent home and returns the id.

    It writes no resume pointer (the caller decides which adopted id to resume).
    """
    source_store_dir = tmp_path / "source_conversations"
    _seed_conversation_store(source_store_dir, "conv-adopt")
    conversation_id = antigravity_agent._copy_adopted_session(
        antigravity_agent.host, str(source_store_dir / "conv-adopt.db")
    )

    assert conversation_id == "conv-adopt"
    dest_dir = get_antigravity_conversations_dir(antigravity_agent._get_agy_home_dir())
    assert (dest_dir / "conv-adopt.db").read_text() == "fake-store-bytes"
    assert not antigravity_agent._get_root_conversation_file_path().exists()


@pytest.mark.rsync
def test_adopt_session_copies_every_adopt_value_and_resumes_last(
    antigravity_agent: AntigravityAgent, tmp_path: Path
) -> None:
    """Multiple ``--adopt`` values all coexist as separate stores; the LAST one is resumed."""
    first_dir = tmp_path / "first"
    _seed_conversation_store(first_dir, "conv-first")
    last_dir = tmp_path / "last"
    _seed_conversation_store(last_dir, "conv-last")
    options = CreateAgentOptions(
        agent_type=AgentTypeName("antigravity"),
        adopt_session=(str(first_dir / "conv-first.db"), str(last_dir / "conv-last.db")),
    )
    antigravity_agent.adopt_session(antigravity_agent.host, options, antigravity_agent.mngr_ctx)

    dest_dir = get_antigravity_conversations_dir(antigravity_agent._get_agy_home_dir())
    assert (dest_dir / "conv-first.db").read_text() == "fake-store-bytes"
    assert (dest_dir / "conv-last.db").read_text() == "fake-store-bytes"
    assert antigravity_agent.host.read_text_file(antigravity_agent._get_root_conversation_file_path()) == "conv-last"


@pytest.mark.rsync
def test_adopt_session_with_adopt_and_from_copies_both_and_resumes_clone(
    antigravity_agent: AntigravityAgent, tmp_path: Path
) -> None:
    """Combining ``--adopt`` and ``--from`` copies both stores in; the clone is the one resumed."""
    adopt_dir = tmp_path / "adopt"
    _seed_conversation_store(adopt_dir, "conv-explicit")
    source_state = tmp_path / "source_agent_state"
    _seed_source_agent_state(source_state, "conv-clone", with_root_pointer=True)
    options = CreateAgentOptions(
        agent_type=AgentTypeName("antigravity"),
        adopt_session=(str(adopt_dir / "conv-explicit.db"),),
        source_agent_state_location=HostLocation(host=antigravity_agent.host, path=source_state),
    )
    antigravity_agent.adopt_session(antigravity_agent.host, options, antigravity_agent.mngr_ctx)

    dest_dir = get_antigravity_conversations_dir(antigravity_agent._get_agy_home_dir())
    assert (dest_dir / "conv-explicit.db").read_text() == "fake-store-bytes"
    assert (dest_dir / "conv-clone.db").read_text() == "fake-store-bytes"
    assert antigravity_agent.host.read_text_file(antigravity_agent._get_root_conversation_file_path()) == "conv-clone"


def test_adopt_session_noop_without_adopt_or_clone(antigravity_agent: AntigravityAgent) -> None:
    """With neither ``--adopt`` nor ``--from``, adoption writes no resume pointer."""
    options = CreateAgentOptions(agent_type=AgentTypeName("antigravity"))
    antigravity_agent.adopt_session(antigravity_agent.host, options, antigravity_agent.mngr_ctx)
    assert not antigravity_agent._get_root_conversation_file_path().exists()


@pytest.mark.rsync
def test_on_after_provisioning_adopts_via_adopt_session(antigravity_agent: AntigravityAgent, tmp_path: Path) -> None:
    """``on_after_provisioning`` resumes a ``--adopt`` conversation into the new agent."""
    source_dir = tmp_path / "src"
    _seed_conversation_store(source_dir, "conv-prov")
    options = CreateAgentOptions(
        agent_type=AgentTypeName("antigravity"), adopt_session=(str(source_dir / "conv-prov.db"),)
    )
    antigravity_agent.on_after_provisioning(antigravity_agent.host, options, antigravity_agent.mngr_ctx)
    assert antigravity_agent.host.read_text_file(antigravity_agent._get_root_conversation_file_path()) == "conv-prov"


def _seed_source_agent_state(state_dir: Path, conversation_id: str, *, with_root_pointer: bool) -> None:
    """Seed a fake source agent state dir with a conversations store and optional root pointer."""
    _seed_conversation_store(state_dir / _AGENT_CONVERSATIONS_RELPATH, conversation_id)
    if with_root_pointer:
        (state_dir / ROOT_CONVERSATION_FILENAME).write_text(conversation_id)


@pytest.mark.rsync
def test_copy_cloned_session_returns_source_root_conversation(
    antigravity_agent: AntigravityAgent, tmp_path: Path
) -> None:
    """``--from`` transfers the source store and returns the source's recorded root conversation.

    The id is returned (not written) -- the caller resumes it.
    """
    source_state = tmp_path / "source_agent_state"
    _seed_source_agent_state(source_state, "conv-clone-root", with_root_pointer=True)
    source_location = HostLocation(host=antigravity_agent.host, path=source_state)

    conversation_id = antigravity_agent._copy_cloned_session(antigravity_agent.host, source_location)

    assert conversation_id == "conv-clone-root"
    dest_dir = get_antigravity_conversations_dir(antigravity_agent._get_agy_home_dir())
    assert (dest_dir / "conv-clone-root.db").read_text() == "fake-store-bytes"
    assert not antigravity_agent._get_root_conversation_file_path().exists()


@pytest.mark.rsync
def test_copy_cloned_session_falls_back_to_latest_store_without_root_pointer(
    antigravity_agent: AntigravityAgent, tmp_path: Path
) -> None:
    """Without a root pointer, the most-recent transferred store id is returned."""
    source_state = tmp_path / "source_agent_state"
    _seed_source_agent_state(source_state, "conv-clone-latest", with_root_pointer=False)
    source_location = HostLocation(host=antigravity_agent.host, path=source_state)

    conversation_id = antigravity_agent._copy_cloned_session(antigravity_agent.host, source_location)

    assert conversation_id == "conv-clone-latest"


def test_copy_cloned_session_warns_and_returns_none_when_source_has_no_store(
    antigravity_agent: AntigravityAgent, tmp_path: Path, log_warnings: list[str]
) -> None:
    """A source agent with no conversations store warns and starts fresh (``--from`` carry is a bonus)."""
    source_state = tmp_path / "empty_source_state"
    source_state.mkdir()
    source_location = HostLocation(host=antigravity_agent.host, path=source_state)

    conversation_id = antigravity_agent._copy_cloned_session(antigravity_agent.host, source_location)

    assert conversation_id is None
    assert any("no agy conversation store" in msg for msg in log_warnings)
    assert not antigravity_agent._get_root_conversation_file_path().exists()


@pytest.mark.rsync
def test_adopt_session_dispatches_to_clone_for_source_location(
    antigravity_agent: AntigravityAgent, tmp_path: Path
) -> None:
    """``adopt_session`` routes ``--from`` (source_agent_state_location) to the clone path."""
    source_state = tmp_path / "source_agent_state"
    _seed_source_agent_state(source_state, "conv-from-clone", with_root_pointer=True)
    options = CreateAgentOptions(
        agent_type=AgentTypeName("antigravity"),
        source_agent_state_location=HostLocation(host=antigravity_agent.host, path=source_state),
    )
    antigravity_agent.adopt_session(antigravity_agent.host, options, antigravity_agent.mngr_ctx)
    assert (
        antigravity_agent.host.read_text_file(antigravity_agent._get_root_conversation_file_path())
        == "conv-from-clone"
    )


def test_on_before_create_resolves_adopt_ids_for_antigravity(
    local_provider: LocalProviderInstance, tmp_path: Path
) -> None:
    """``on_before_create`` fails fast on an unknown ``--adopt`` id for an antigravity agent."""
    options = CreateAgentOptions(agent_type=AgentTypeName("antigravity"), adopt_session=("no-such-conv",))
    args = OnBeforeCreateArgs(
        target_host=local_provider.create_host(HostName(LOCAL_HOST_NAME)),
        agent_options=options,
        create_work_dir=True,
    )
    with pytest.raises(UserInputError, match="not found"):
        on_before_create(args, local_provider.mngr_ctx)


def test_on_before_create_noop_without_adopt_session(local_provider: LocalProviderInstance, tmp_path: Path) -> None:
    """``on_before_create`` is a no-op when no ``--adopt`` was requested."""
    options = CreateAgentOptions(agent_type=AgentTypeName("antigravity"))
    args = OnBeforeCreateArgs(
        target_host=local_provider.create_host(HostName(LOCAL_HOST_NAME)),
        agent_options=options,
        create_work_dir=True,
    )
    assert on_before_create(args, local_provider.mngr_ctx) is None


def test_on_before_create_noop_for_non_antigravity_agent(
    local_provider: LocalProviderInstance, tmp_path: Path
) -> None:
    """``on_before_create`` skips resolution (and would-be errors) for a non-antigravity type.

    The id is unresolvable, but the agent type is not antigravity, so the preflight no-ops
    rather than raising -- another plugin owns that type.
    """
    options = CreateAgentOptions(agent_type=AgentTypeName("claude"), adopt_session=("no-such-conv",))
    args = OnBeforeCreateArgs(
        target_host=local_provider.create_host(HostName(LOCAL_HOST_NAME)),
        agent_options=options,
        create_work_dir=True,
    )
    assert on_before_create(args, local_provider.mngr_ctx) is None


def test_output_style_and_stacked_prompts_reach_the_rules_text(
    local_provider: LocalProviderInstance, tmp_path: Path
) -> None:
    """agy has no output-style concept, so the style body and the append-prompt blocks share
    one channel (the GEMINI.md rule). Blocks come first in stack order, style body last and
    verbatim -- three sentinels, so a dropped or reordered piece is visible."""
    agent = make_antigravity_agent(
        local_provider,
        tmp_path,
        AntigravityAgentConfig(
            output_style=OutputStyleName("Engineering Subordinate"),
            append_system_prompt=(SystemPromptText("SENTINEL_A"), SystemPromptText("SENTINEL_B")),
        ),
    )
    styles_dir = Path(agent.work_dir) / ".agents" / "output-styles"
    styles_dir.mkdir(parents=True)
    (styles_dir / "engineering-subordinate.md").write_text(
        "---\nname: Engineering Subordinate\n---\nSENTINEL_C", encoding="utf-8"
    )

    text = agent._build_agent_rules_text(agent.host)

    assert text is not None
    for sentinel in ("SENTINEL_A", "SENTINEL_B", "SENTINEL_C"):
        assert sentinel in text, f"{sentinel} missing from the rules text"
    assert text.index("SENTINEL_A") < text.index("SENTINEL_B") < text.index("SENTINEL_C")


def test_rules_text_is_none_when_no_role_contributed_anything(antigravity_agent: AntigravityAgent) -> None:
    assert antigravity_agent._build_agent_rules_text(antigravity_agent.host) is None


def test_provision_writes_the_rules_file_from_a_role(local_provider: LocalProviderInstance, tmp_path: Path) -> None:
    """A role's appended prompt lands in the per-agent GEMINI.md rule."""
    agent = make_antigravity_agent(
        local_provider,
        tmp_path,
        AntigravityAgentConfig(append_system_prompt=(SystemPromptText("HELLO_RULE"),)),
    )
    agy_home = tmp_path / "agy_home"
    agent._provision_agent_instructions(agent.host, agy_home)
    assert get_antigravity_global_rules_path(agy_home).read_text() == "HELLO_RULE"


def test_provision_omits_the_rules_file_when_no_role_contributes(
    local_provider: LocalProviderInstance, tmp_path: Path
) -> None:
    """A bare agent (no role output_style / append_system_prompt) writes no GEMINI.md."""
    agent = make_antigravity_agent(local_provider, tmp_path, AntigravityAgentConfig())
    agy_home = tmp_path / "agy_home"
    agent._provision_agent_instructions(agent.host, agy_home)
    assert not get_antigravity_global_rules_path(agy_home).exists()


def test_provision_still_writes_the_rules_file_when_over_the_soft_limit(
    local_provider: LocalProviderInstance, tmp_path: Path
) -> None:
    """Exceeding agy's 12k rule-file limit warns but never blocks the write (non-fatal)."""
    big = "x" * 13000
    agent = make_antigravity_agent(
        local_provider,
        tmp_path,
        AntigravityAgentConfig(append_system_prompt=(SystemPromptText(big),)),
    )
    agy_home = tmp_path / "agy_home"
    agent._provision_agent_instructions(agent.host, agy_home)
    assert get_antigravity_global_rules_path(agy_home).read_text() == big


def test_assemble_command_stamps_the_process_started_marker(antigravity_agent: AntigravityAgent) -> None:
    """Every launch/resume touches ``antigravity_process_started`` BEFORE agy runs.

    Its mtime is what the workspace uses to bound transcript staleness: agy resumes from its
    own store, so after a mid-turn restart the previous process's tail is still there --
    including an unmatched tool call nothing will ever close -- and the chat's activity
    indicator would latch on it. Ordering matters (the touch precedes the agy invocation), so
    the marker can never be older than the process it stands for.
    """
    command = str(antigravity_agent.assemble_command(antigravity_agent.host, (), command_override=None))
    assert "antigravity_process_started" in command
    assert command.index("touch ") < command.index(" agy ")


def test_upgrade_stored_command_rewrites_the_session_name_an_older_mngr_stored(
    antigravity_agent: AntigravityAgent,
) -> None:
    current = antigravity_agent.assemble_command(antigravity_agent.host, (), command_override=None)
    stored_by_older_mngr = CommandString(
        current.replace(PANE_SESSION_NAME_SHELL_EXPRESSION, shlex.quote(antigravity_agent.session_name))
    )
    assert stored_by_older_mngr != current

    assert antigravity_agent.upgrade_stored_command(stored_by_older_mngr) == current
    assert antigravity_agent.upgrade_stored_command(current) == current


_AGY_HOME_RELATIVE_PATH = Path("plugin", "antigravity", "home")
_SETTINGS_RELATIVE_PATH = get_antigravity_settings_path(_AGY_HOME_RELATIVE_PATH)
_HOOKS_RELATIVE_PATH = get_antigravity_hooks_config_path(_AGY_HOME_RELATIVE_PATH)
_COMMON_TRANSCRIPT_RELATIVE_PATHS = (
    Path("commands/common_transcript.sh"),
    Path("commands/common_transcript_convert.py"),
)
_ALWAYS_UPGRADED_SCRIPT_PATHS = frozenset(
    Path("commands") / name
    for name in (
        "antigravity_background_tasks.sh",
        STATUSLINE_SCRIPT_NAME,
        CAPTURE_CONVERSATION_ID_SCRIPT_NAME,
        TURN_END_HOOK_SCRIPT_NAME,
        "stream_transcript.sh",
        "decode_agy_transcript.py",
        *SHARED_SHELL_LIB_NAMES,
    )
)
_USER_HOOK_GROUP = {"Stop": [{"type": "command", "command": "echo user-stop-hook-40917"}]}
_STALE_MNGR_HOOK_GROUP = {"PreInvocation": [{"type": "command", "command": "echo retired-mngr-hook-40917"}]}
_USER_STATUSLINE = {"type": "command", "command": "echo user-status-40917"}
_MNGR_SETTINGS = {"trustedWorkspaces": ["/tmp/w-40917"], **build_antigravity_statusline_settings()}
_COMMAND_DETAIL = "its launch command does not start mngr's background tasks and run agy under the agent's own home"


def _upgrade_inputs(
    agent: AntigravityAgent,
    *,
    command: str | None,
    settings_text: str | None = serialize_antigravity_settings(_MNGR_SETTINGS),
    hooks_text: str | None = serialize_antigravity_hooks(build_antigravity_hooks_config()),
    is_common_transcript_present: bool = True,
) -> dict[Path, str | None]:
    """The inputs `mngr upgrade` reads for ``agent``, each None when the file is missing."""
    assert set(agent.get_upgrade_input_paths()) == {
        Path("data.json"),
        _SETTINGS_RELATIVE_PATH,
        _HOOKS_RELATIVE_PATH,
        *_COMMON_TRANSCRIPT_RELATIVE_PATHS,
    }
    common_transcript_text = "echo common-transcript-40917\n" if is_common_transcript_present else None
    return {
        Path("data.json"): None if command is None else json.dumps({"command": command, "name": "test-antigravity"}),
        _SETTINGS_RELATIVE_PATH: settings_text,
        _HOOKS_RELATIVE_PATH: hooks_text,
        **{path: common_transcript_text for path in _COMMON_TRANSCRIPT_RELATIVE_PATHS},
    }


def _current_command(agent: AntigravityAgent) -> str:
    return str(agent.assemble_command(agent.host, (), command_override=None))


@pytest.mark.parametrize(
    ("build_stored_command", "expected_detail"),
    [
        pytest.param(_current_command, None, id="current"),
        pytest.param(
            lambda agent: _current_command(agent).replace(" --log-file", " --model-40917 x --log-file"),
            None,
            id="current_with_agent_args",
        ),
        pytest.param(lambda agent: None, _COMMAND_DETAIL, id="no_data_json"),
        pytest.param(lambda agent: _current_command(agent).partition(") & ")[2], _COMMAND_DETAIL, id="no_supervisor"),
        pytest.param(
            lambda agent: _current_command(agent).replace(f"{agent._build_agy_home_assignment()} ", "env "),
            _COMMAND_DETAIL,
            id="no_agent_home",
        ),
        pytest.param(
            lambda agent: _current_command(agent).replace(str(agent._get_agy_home_dir()), "/elsewhere-40917/home"),
            _COMMAND_DETAIL,
            id="another_home",
        ),
    ],
)
def test_get_upgrade_unsupported_detail_names_what_the_stored_launch_command_lacks(
    antigravity_agent: AntigravityAgent,
    build_stored_command: Callable[[AntigravityAgent], str | None],
    expected_detail: str | None,
) -> None:
    inputs = _upgrade_inputs(antigravity_agent, command=build_stored_command(antigravity_agent))

    assert antigravity_agent.get_upgrade_unsupported_detail(inputs) == expected_detail


@pytest.mark.parametrize("is_common_transcript_present", [True, False])
def test_build_upgraded_files_returns_mngrs_scripts_with_the_common_transcript_only_where_the_agent_has_it(
    antigravity_agent: AntigravityAgent, is_common_transcript_present: bool
) -> None:
    inputs = _upgrade_inputs(
        antigravity_agent,
        command=_current_command(antigravity_agent),
        is_common_transcript_present=is_common_transcript_present,
    )

    upgraded_files = antigravity_agent.build_upgraded_files(inputs)

    assert set(upgraded_files) == _ALWAYS_UPGRADED_SCRIPT_PATHS | (
        frozenset(_COMMON_TRANSCRIPT_RELATIVE_PATHS) if is_common_transcript_present else frozenset()
    )
    assert {upgraded_file.mode for upgraded_file in upgraded_files.values()} == {"0755"}


@pytest.mark.parametrize("present_path", _COMMON_TRANSCRIPT_RELATIVE_PATHS, ids=lambda path: path.name)
def test_build_upgraded_files_returns_both_common_transcript_scripts_where_the_agent_has_either(
    antigravity_agent: AntigravityAgent, present_path: Path
) -> None:
    inputs = {
        **_upgrade_inputs(
            antigravity_agent, command=_current_command(antigravity_agent), is_common_transcript_present=False
        ),
        present_path: "echo common-transcript-40917\n",
    }

    upgraded_files = antigravity_agent.build_upgraded_files(inputs)

    assert set(_COMMON_TRANSCRIPT_RELATIVE_PATHS) <= set(upgraded_files)


@pytest.mark.parametrize(
    ("settings_text", "hooks_text", "expected_settings", "expected_hooks_config"),
    [
        pytest.param(
            json.dumps(_MNGR_SETTINGS, sort_keys=True),
            json.dumps(build_antigravity_hooks_config()),
            None,
            None,
            id="reformatted",
        ),
        pytest.param(
            json.dumps({"model": "Gemini 3.8 Flash (Low)", **_MNGR_SETTINGS}),
            json.dumps({"user-audit": _USER_HOOK_GROUP, **build_antigravity_hooks_config()}),
            None,
            None,
            id="others_entries_beside_mngrs",
        ),
        pytest.param(
            None,
            None,
            build_antigravity_statusline_settings(),
            build_antigravity_hooks_config(),
            id="missing",
        ),
        pytest.param(
            json.dumps({"statusLine": _USER_STATUSLINE, "model": "Gemini 3.8 Flash (Low)"}),
            json.dumps({"user-audit": _USER_HOOK_GROUP, "mngr": _STALE_MNGR_HOOK_GROUP}),
            {**build_antigravity_statusline_settings(), "model": "Gemini 3.8 Flash (Low)"},
            {"user-audit": _USER_HOOK_GROUP, **build_antigravity_hooks_config()},
            id="stale_mngr_entries_beside_others",
        ),
        pytest.param(
            json.dumps({"model": "Gemini 3.8 Flash (Low)"}),
            json.dumps({"user-audit": _USER_HOOK_GROUP}),
            {"model": "Gemini 3.8 Flash (Low)", **build_antigravity_statusline_settings()},
            {"user-audit": _USER_HOOK_GROUP, **build_antigravity_hooks_config()},
            id="no_mngr_entries",
        ),
    ],
)
def test_build_upgraded_files_rebuilds_only_mngrs_entries_of_agys_config_files_and_only_when_they_differ(
    antigravity_agent: AntigravityAgent,
    settings_text: str | None,
    hooks_text: str | None,
    expected_settings: dict[str, Any] | None,
    expected_hooks_config: dict[str, Any] | None,
) -> None:
    inputs = _upgrade_inputs(
        antigravity_agent,
        command=_current_command(antigravity_agent),
        settings_text=settings_text,
        hooks_text=hooks_text,
    )

    upgraded_files = antigravity_agent.build_upgraded_files(inputs)

    expected_config_files = {
        **(
            {}
            if expected_settings is None
            else {_SETTINGS_RELATIVE_PATH: (serialize_antigravity_settings(expected_settings), "0644")}
        ),
        **(
            {}
            if expected_hooks_config is None
            else {_HOOKS_RELATIVE_PATH: (serialize_antigravity_hooks(expected_hooks_config), "0644")}
        ),
    }
    assert {
        path: (upgraded_file.content, upgraded_file.mode)
        for path, upgraded_file in upgraded_files.items()
        if path in (_SETTINGS_RELATIVE_PATH, _HOOKS_RELATIVE_PATH)
    } == expected_config_files


@pytest.mark.parametrize(
    ("malformed_path", "malformed_text", "expected_message"),
    [
        pytest.param(
            _SETTINGS_RELATIVE_PATH,
            "{not json",
            f"{_SETTINGS_RELATIVE_PATH} is not valid JSON: "
            "Expecting property name enclosed in double quotes: line 1 column 2 (char 1)",
            id="settings_not_json",
        ),
        pytest.param(
            _SETTINGS_RELATIVE_PATH,
            "",
            f"{_SETTINGS_RELATIVE_PATH} is not valid JSON: Expecting value: line 1 column 1 (char 0)",
            id="settings_empty",
        ),
        pytest.param(
            _HOOKS_RELATIVE_PATH, '["mngr"]', f"{_HOOKS_RELATIVE_PATH} does not hold a JSON object", id="hooks_list"
        ),
    ],
)
def test_build_upgraded_files_raises_for_an_agy_config_file_that_holds_no_json_object(
    antigravity_agent: AntigravityAgent, malformed_path: Path, malformed_text: str, expected_message: str
) -> None:
    inputs = {
        **_upgrade_inputs(antigravity_agent, command=_current_command(antigravity_agent)),
        malformed_path: malformed_text,
    }

    with pytest.raises(InvalidUpgradeInputError) as exc_info:
        antigravity_agent.build_upgraded_files(inputs)
    assert str(exc_info.value) == expected_message


def test_get_ready_signal_paths_are_the_markers_the_launch_command_clears(
    antigravity_agent: AntigravityAgent,
) -> None:
    command = _current_command(antigravity_agent)
    ready_signal_paths = antigravity_agent.get_ready_signal_paths()

    assert ready_signal_paths == (Path("active"), Path("antigravity_ready"), Path("permissions_waiting"))
    quoted_paths = " ".join(shlex.quote(str(antigravity_agent._get_agent_dir() / path)) for path in ready_signal_paths)
    assert command.index(f"rm -f {quoted_paths} ") < command.index(" agy ")


def test_wait_for_ready_after_restart_returns_once_statusline_reports_agy_past_startup(
    antigravity_agent: AntigravityAgent,
) -> None:
    state_dir = antigravity_agent._get_agent_dir()
    state_dir.mkdir(parents=True)
    run_statusline(state_dir, '{"agent_state":"authenticating"}')
    run_statusline(state_dir, '{"agent_state":"idle"}')

    antigravity_agent.wait_for_ready_after_restart(timeout=5.0)


@pytest.mark.tmux
def test_wait_for_ready_after_restart_raises_while_statusline_reports_agy_starting_up(
    antigravity_agent: AntigravityAgent,
) -> None:
    state_dir = antigravity_agent._get_agent_dir()
    state_dir.mkdir(parents=True)
    run_statusline(state_dir, '{"agent_state":"authenticating"}')

    with pytest.raises(AgentStartError) as exc_info:
        antigravity_agent.wait_for_ready_after_restart(timeout=0.5)
    assert exc_info.value.reason == (
        "agy reported no state past initializing and authenticating within 0.5s (the pane content is in the log)"
    )
