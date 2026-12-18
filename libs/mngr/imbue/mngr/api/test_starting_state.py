import json
import subprocess
import sys
from collections.abc import Callable
from collections.abc import Generator
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime
from datetime import timezone
from pathlib import Path
from typing import Final

import pluggy
import pytest
from click.testing import CliRunner
from pydantic import Field

from imbue.mngr.agents.base_agent import BaseAgent
from imbue.mngr.api.create import create
from imbue.mngr.api.discovery_events import make_provider_discovery_snapshot_event
from imbue.mngr.api.find import ensure_agent_started
from imbue.mngr.api.find import find_all_agents
from imbue.mngr.api.message import send_message_to_agents
from imbue.mngr.api.observe import AgentObserver
from imbue.mngr.api.observe import get_agent_states_events_path
from imbue.mngr.api.observe import get_default_events_base_dir
from imbue.mngr.cli.archive import archive
from imbue.mngr.cli.destroy import destroy
from imbue.mngr.cli.testing import create_test_agent_state
from imbue.mngr.config.agent_class_registry import register_agent_class
from imbue.mngr.config.agent_config_registry import register_agent_config
from imbue.mngr.config.data_types import AgentTypeConfig
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.errors import PluginMngrError
from imbue.mngr.errors import UserInputError
from imbue.mngr.hosts.background_tasks import CREATE_LOCK_GENERATION_FILE_NAME
from imbue.mngr.hosts.common import TMUX_PANES_SNAPSHOT_COMMAND
from imbue.mngr.hosts.common import get_agent_state_dir_path
from imbue.mngr.hosts.host import HOST_LOCK_GENERATION_FILENAME
from imbue.mngr.hosts.host import Host
from imbue.mngr.interfaces.agent import AgentInterface
from imbue.mngr.interfaces.data_types import CommandResult
from imbue.mngr.interfaces.host import AgentLabelOptions
from imbue.mngr.interfaces.host import CreateAgentOptions
from imbue.mngr.interfaces.host import HostLocation
from imbue.mngr.interfaces.host import OnlineHostInterface
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import AgentLifecycleState
from imbue.mngr.primitives import AgentName
from imbue.mngr.primitives import AgentTypeName
from imbue.mngr.primitives import CommandString
from imbue.mngr.primitives import DiscoveredAgent
from imbue.mngr.primitives import DiscoveredHost
from imbue.mngr.primitives import HostName
from imbue.mngr.primitives import ProviderInstanceName
from imbue.mngr.primitives import TransferMode
from imbue.mngr.providers.local.instance import LOCAL_HOST_NAME
from imbue.mngr.providers.local.instance import LocalProviderInstance
from imbue.mngr.utils.polling import wait_for
from imbue.mngr.utils.testing import get_short_random_string
from imbue.mngr.utils.testing import make_local_host_of_class
from imbue.mngr.utils.testing import tmux_session_cleanup
from imbue.mngr.utils.thread_cleanup import start_mngr_thread

_STATE_TIMEOUT_SECONDS: Final[float] = 30.0
_CREATE_TIMEOUT_SECONDS: Final[float] = 60.0
_GATED_LAUNCH_AGENT_TYPE: Final[str] = "gated-launch"
_LAUNCH_REFUSING_AGENT_TYPE: Final[str] = "launch-refusing"
_LAUNCH_WAITING_FILE_NAME: Final[str] = "launch-waiting"
_LAUNCH_GATE_FILE_NAME: Final[str] = "launch-gate"

# Another process that takes the host lock, optionally bumps its generation as every acquirer does,
# creates its held marker, then holds the lock until its stdin closes or it is killed.
_LOCK_HOLDER_PROGRAM: Final[str] = """
import fcntl, sys
lock_path, generation_path, held_marker_path = sys.argv[1], sys.argv[2], sys.argv[3]
is_generation_bumped = sys.argv[4] == "bump"
lock_file = open(lock_path, "a")
fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
if is_generation_bumped:
    try:
        generation = int(open(generation_path).read().strip())
    except (FileNotFoundError, ValueError):
        generation = 0
    open(generation_path, "w").write(f"{generation + 1}\\n")
open(held_marker_path, "w").close()
sys.stdin.read()
"""


class _GatedLaunchAgent(BaseAgent[AgentTypeConfig]):
    """Agent whose create, holding the host lock, marks its work dir and waits for a gate file there before the launch."""

    def wait_for_ready_signal(
        self, is_readiness_awaited: bool, start_action: Callable[[], None], timeout: float | None = None
    ) -> None:
        (self.work_dir / _LAUNCH_WAITING_FILE_NAME).touch()
        wait_for(
            (self.work_dir / _LAUNCH_GATE_FILE_NAME).exists,
            timeout=_STATE_TIMEOUT_SECONDS,
            error_message="the test never opened the launch gate",
        )
        start_action()


class _LaunchRefusingAgent(BaseAgent[AgentTypeConfig]):
    """Agent whose create fails before the launch, leaving the agent's state behind."""

    def wait_for_ready_signal(
        self, is_readiness_awaited: bool, start_action: Callable[[], None], timeout: float | None = None
    ) -> None:
        raise PluginMngrError("refusing the launch")


def _register_test_agent_types() -> None:
    register_agent_class(_GATED_LAUNCH_AGENT_TYPE, _GatedLaunchAgent)
    register_agent_config(_GATED_LAUNCH_AGENT_TYPE, AgentTypeConfig)
    register_agent_class(_LAUNCH_REFUSING_AGENT_TYPE, _LaunchRefusingAgent)
    register_agent_config(_LAUNCH_REFUSING_AGENT_TYPE, AgentTypeConfig)


def _create_local_host(local_provider: LocalProviderInstance) -> Host:
    _register_test_agent_types()
    host = local_provider.create_host(HostName(LOCAL_HOST_NAME))
    assert isinstance(host, Host)
    return host


def _create_options(agent_type: str) -> CreateAgentOptions:
    return CreateAgentOptions(
        name=AgentName(f"created-{get_short_random_string()}"),
        agent_type=AgentTypeName(agent_type),
        command=CommandString("sleep 615273"),
        transfer_mode=TransferMode.NONE,
        label_options=AgentLabelOptions(),
    )


def _create(
    host: OnlineHostInterface, agent_options: CreateAgentOptions, mngr_ctx: MngrContext, work_dir: Path
) -> None:
    create(
        source_location=HostLocation(host=host, path=work_dir),
        target_host=host,
        agent_options=agent_options,
        mngr_ctx=mngr_ctx,
        create_work_dir=False,
    )


@contextmanager
def _create_waiting_to_launch(
    host: OnlineHostInterface, agent_options: CreateAgentOptions, mngr_ctx: MngrContext, work_dir: Path
) -> Generator[AgentInterface, None, None]:
    """Yield the agent a gated create makes while that create, in another thread, holds the host lock before its launch."""
    with ThreadPoolExecutor(max_workers=1) as executor:
        creation = executor.submit(_create, host, agent_options, mngr_ctx, work_dir)
        try:
            wait_for(
                (work_dir / _LAUNCH_WAITING_FILE_NAME).exists,
                timeout=_STATE_TIMEOUT_SECONDS,
                error_message="the create never reached its launch",
            )
            (agent,) = [agent for agent in host.get_agents() if agent.name == agent_options.name]
            yield agent
        finally:
            (work_dir / _LAUNCH_GATE_FILE_NAME).touch()
        creation.result(timeout=_CREATE_TIMEOUT_SECONDS)


@contextmanager
def _host_lock_held_by_another_process(
    host_dir: Path, is_generation_bumped: bool
) -> Generator[subprocess.Popen[str], None, None]:
    held_marker_path = host_dir / f"lock-holder-held-{get_short_random_string()}"
    with subprocess.Popen(
        [
            sys.executable,
            "-c",
            _LOCK_HOLDER_PROGRAM,
            str(host_dir / "host_lock"),
            str(host_dir / HOST_LOCK_GENERATION_FILENAME),
            str(held_marker_path),
            "bump" if is_generation_bumped else "keep",
        ],
        stdin=subprocess.PIPE,
        text=True,
    ) as holder:
        try:
            wait_for(
                lambda: held_marker_path.exists() or holder.poll() is not None,
                timeout=_STATE_TIMEOUT_SECONDS,
                error_message="the lock holder never took the host lock",
            )
            assert held_marker_path.exists(), f"the lock holder exited with {holder.returncode}"
            yield holder
        finally:
            holder.kill()


def _create_record_path(host: Host, agent_id: AgentId) -> Path:
    return get_agent_state_dir_path(host.host_dir, agent_id) / CREATE_LOCK_GENERATION_FILE_NAME


@pytest.mark.tmux
def test_an_agent_reads_starting_while_its_create_holds_the_host_lock(
    local_provider: LocalProviderInstance, temp_mngr_ctx: MngrContext, temp_work_dir: Path
) -> None:
    host = _create_local_host(local_provider)
    agent_options = _create_options(_GATED_LAUNCH_AGENT_TYPE)

    with tmux_session_cleanup(f"{temp_mngr_ctx.config.prefix}{agent_options.name}"):
        with _create_waiting_to_launch(host, agent_options, temp_mngr_ctx, temp_work_dir) as agent:
            state_before_launch = agent.get_lifecycle_state()
        state_once_created = agent.get_lifecycle_state()

    assert state_before_launch == AgentLifecycleState.STARTING
    assert state_once_created == AgentLifecycleState.WAITING
    assert not _create_record_path(host, agent.id).exists()


@pytest.mark.tmux
def test_an_agent_left_by_a_failed_create_reads_stopped_even_while_another_create_holds_the_lock(
    local_provider: LocalProviderInstance, temp_mngr_ctx: MngrContext, temp_work_dir: Path
) -> None:
    host = _create_local_host(local_provider)
    with pytest.raises(PluginMngrError):
        _create(host, _create_options(_LAUNCH_REFUSING_AGENT_TYPE), temp_mngr_ctx, temp_work_dir)
    (left_agent,) = host.get_agents()
    state_once_released = left_agent.get_lifecycle_state()
    agent_options = _create_options(_GATED_LAUNCH_AGENT_TYPE)

    with tmux_session_cleanup(f"{temp_mngr_ctx.config.prefix}{agent_options.name}"):
        with _create_waiting_to_launch(host, agent_options, temp_mngr_ctx, temp_work_dir) as created_agent:
            states_during_the_other_create = (left_agent.get_lifecycle_state(), created_agent.get_lifecycle_state())

    assert state_once_released == AgentLifecycleState.STOPPED
    assert states_during_the_other_create == (AgentLifecycleState.STOPPED, AgentLifecycleState.STARTING)


@pytest.mark.tmux
def test_an_agent_whose_create_is_killed_reads_stopped_at_once_and_while_a_later_holder_has_the_lock(
    local_provider: LocalProviderInstance, temp_work_dir: Path
) -> None:
    host = _create_local_host(local_provider)

    with _host_lock_held_by_another_process(host.host_dir, is_generation_bumped=True) as holder:
        agent = create_test_agent_state(host, temp_work_dir, f"killed-{get_short_random_string()}")
        state_while_held = agent.get_lifecycle_state()
        holder.kill()
        holder.wait(timeout=_STATE_TIMEOUT_SECONDS)
        state_once_killed = agent.get_lifecycle_state()
    with host.lock_cooperatively(timeout_seconds=_STATE_TIMEOUT_SECONDS):
        state_under_a_later_hold = agent.get_lifecycle_state()

    assert (state_while_held, state_once_killed, state_under_a_later_hold) == (
        AgentLifecycleState.STARTING,
        AgentLifecycleState.STOPPED,
        AgentLifecycleState.STOPPED,
    )


class _LockProbeCountingHost(Host):
    """Local host that counts its probes of the host lock."""

    lock_probe_count: int = Field(default=0, description="How many times the host lock was probed")

    def is_lock_held(self) -> bool:
        self.lock_probe_count += 1
        return super().is_lock_held()


@pytest.mark.tmux
def test_an_agent_whose_create_record_a_later_holder_passed_reads_stopped_without_a_probe_of_the_lock(
    local_provider: LocalProviderInstance, temp_work_dir: Path
) -> None:
    host = make_local_host_of_class(local_provider, _LockProbeCountingHost)
    with _host_lock_held_by_another_process(host.host_dir, is_generation_bumped=True):
        agent = create_test_agent_state(host, temp_work_dir, f"left-{get_short_random_string()}")

    with host.lock_cooperatively(timeout_seconds=_STATE_TIMEOUT_SECONDS):
        state_under_a_later_hold = agent.get_lifecycle_state()

    assert (state_under_a_later_hold, host.lock_probe_count) == (AgentLifecycleState.STOPPED, 0)


@pytest.mark.tmux
def test_a_created_then_stopped_agent_reads_stopped_while_another_process_holds_the_lock_at_its_generation(
    local_provider: LocalProviderInstance, temp_mngr_ctx: MngrContext, temp_work_dir: Path
) -> None:
    """The holder never bumps the generation, as a prober or a holder between its acquire and its bump does."""
    host = _create_local_host(local_provider)
    agent_options = _create_options(_GATED_LAUNCH_AGENT_TYPE)
    (temp_work_dir / _LAUNCH_GATE_FILE_NAME).touch()

    with tmux_session_cleanup(f"{temp_mngr_ctx.config.prefix}{agent_options.name}"):
        _create(host, agent_options, temp_mngr_ctx, temp_work_dir)
        (agent,) = host.get_agents()
        host.stop_agents([agent.id])
        with _host_lock_held_by_another_process(host.host_dir, is_generation_bumped=False):
            state_while_held = agent.get_lifecycle_state()

    assert state_while_held == AgentLifecycleState.STOPPED


class _CreateEndingAfterPanesListingHost(Host):
    """Local host on which a pending create ends right after the next command that lists the tmux panes."""

    pending_create_end: Callable[[], None] | None = Field(
        default=None, description="Ends the create; run once, right after the next tmux panes listing"
    )

    def execute_idempotent_command(
        self,
        command: str,
        user: str | None = None,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        timeout_seconds: float | None = None,
        raise_on_timeout: bool = False,
    ) -> CommandResult:
        result = super().execute_idempotent_command(command, user, cwd, env, timeout_seconds, raise_on_timeout)
        if TMUX_PANES_SNAPSHOT_COMMAND in command and self.pending_create_end is not None:
            end_create = self.pending_create_end
            self.pending_create_end = None
            end_create()
        return result


@pytest.mark.tmux
def test_an_agent_whose_create_ends_right_after_the_panes_are_listed_reads_its_pane_up(
    local_provider: LocalProviderInstance, temp_mngr_ctx: MngrContext, temp_work_dir: Path
) -> None:
    _register_test_agent_types()
    host = make_local_host_of_class(local_provider, _CreateEndingAfterPanesListingHost)
    agent_options = _create_options(_GATED_LAUNCH_AGENT_TYPE)

    with tmux_session_cleanup(f"{temp_mngr_ctx.config.prefix}{agent_options.name}"):
        with _host_lock_held_by_another_process(host.host_dir, is_generation_bumped=True) as holder:
            agent = host.create_agent_state(temp_work_dir, agent_options)

            def end_create() -> None:
                host.start_agents([agent.id])
                _create_record_path(host, agent.id).unlink()
                holder.kill()
                holder.wait(timeout=_STATE_TIMEOUT_SECONDS)

            host.pending_create_end = end_create
            state_read_across_the_end = agent.get_lifecycle_state()
        state_once_ended = agent.get_lifecycle_state()

    assert host.pending_create_end is None
    assert (state_read_across_the_end, state_once_ended) == (AgentLifecycleState.WAITING, AgentLifecycleState.WAITING)


def _published_states(events_base_dir: Path, agent_id: AgentId) -> list[str]:
    events_path = get_agent_states_events_path(events_base_dir)
    if not events_path.exists():
        return []
    events = [json.loads(line) for line in events_path.read_text().splitlines() if line.strip()]
    return [event["new_state"] for event in events if event["agent"]["id"] == str(agent_id)]


def _discovery_snapshot_line(host: Host, agent: AgentInterface) -> str:
    """The local provider's discovery snapshot line listing ``host`` with ``agent`` on it."""
    now = datetime.now(timezone.utc)
    provider_name = ProviderInstanceName("local")
    snapshot = make_provider_discovery_snapshot_event(
        provider_name,
        agents=(
            DiscoveredAgent(host_id=host.id, agent_id=agent.id, agent_name=agent.name, provider_name=provider_name),
        ),
        hosts=(DiscoveredHost(host_id=host.id, host_name=host.get_name(), provider_name=provider_name),),
        discovery_started_at=now,
        discovery_finished_at=now,
    )
    return json.dumps(snapshot.model_dump(mode="json"))


@pytest.mark.tmux
def test_the_observer_publishes_stopped_once_a_create_that_dies_without_an_event_releases_the_lock(
    local_provider: LocalProviderInstance, temp_mngr_ctx: MngrContext, temp_work_dir: Path, noop_binary: str
) -> None:
    host = _create_local_host(local_provider)
    events_base_dir = get_default_events_base_dir(temp_mngr_ctx.config)
    observer = AgentObserver(mngr_ctx=temp_mngr_ctx, events_base_dir=events_base_dir, mngr_binary=noop_binary)

    with observer._concurrency_group:
        observer._start_discovery_stream()
        with _host_lock_held_by_another_process(host.host_dir, is_generation_bumped=True) as holder:
            agent = create_test_agent_state(host, temp_work_dir, f"observed-{get_short_random_string()}")
            observer._on_discovery_stream_output(_discovery_snapshot_line(host, agent), is_stdout=True)
            observer._fetch_and_emit_agent_state_for_host(str(host.id))
            holder.kill()
            holder.wait(timeout=_STATE_TIMEOUT_SECONDS)
        assert observer._activity_queue.get_nowait() == str(host.id)
        assert observer._activity_queue.empty()
        worker = start_mngr_thread(
            concurrency_group=observer._concurrency_group, target=observer._activity_worker, name="activity-worker"
        )
        try:
            wait_for(
                lambda: _published_states(events_base_dir, agent.id)[-1:] == [AgentLifecycleState.STOPPED.value],
                timeout=_STATE_TIMEOUT_SECONDS,
                error_message="the observer never published the agent's state once its create died",
            )
        finally:
            observer.stop()
            observer._activity_queue.put("")
            worker.join(timeout=_STATE_TIMEOUT_SECONDS)

    assert _published_states(events_base_dir, agent.id) == [
        AgentLifecycleState.STARTING.value,
        AgentLifecycleState.STOPPED.value,
    ]


@pytest.mark.tmux
def test_destroy_archive_message_and_a_start_free_connect_refuse_an_agent_whose_create_holds_the_host_lock(
    local_provider: LocalProviderInstance,
    temp_mngr_ctx: MngrContext,
    temp_work_dir: Path,
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    host = _create_local_host(local_provider)
    agent_options = _create_options(_GATED_LAUNCH_AGENT_TYPE)

    with tmux_session_cleanup(f"{temp_mngr_ctx.config.prefix}{agent_options.name}"):
        with _create_waiting_to_launch(host, agent_options, temp_mngr_ctx, temp_work_dir) as agent:
            destroy_result = cli_runner.invoke(
                destroy, [str(agent_options.name)], input="y\n", obj=plugin_manager, catch_exceptions=False
            )
            archive_result = cli_runner.invoke(
                archive, [str(agent_options.name)], obj=plugin_manager, catch_exceptions=False
            )
            message_result = send_message_to_agents(
                mngr_ctx=temp_mngr_ctx,
                message_content="hello while created",
                agents_to_message=find_all_agents(
                    addresses=(), filter_all=True, target_state=None, mngr_ctx=temp_mngr_ctx
                ),
            )
            with pytest.raises(UserInputError, match="is starting and automatic starting is disabled"):
                ensure_agent_started(agent, host, is_start_desired=False)
        state_once_created = agent.get_lifecycle_state()

    assert "is being created. Use --force" in destroy_result.output
    assert "No agents to archive" in archive_result.output
    assert [(failure.agent_name, failure.reason) for failure in message_result.failures] == [
        (str(agent_options.name), "Agent is not running (state: STARTING)")
    ]
    assert state_once_created == AgentLifecycleState.WAITING
