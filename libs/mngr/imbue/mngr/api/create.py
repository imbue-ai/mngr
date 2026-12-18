import os
from collections.abc import Generator
from contextlib import contextmanager
from contextlib import nullcontext
from pathlib import Path
from typing import Final
from typing import cast

from loguru import logger

from imbue.concurrency_group.concurrency_group import ConcurrencyExceptionGroup
from imbue.concurrency_group.errors import ProcessError
from imbue.imbue_common.logging import log_call
from imbue.imbue_common.logging import log_span
from imbue.mngr.api.activity_events import record_agent_started
from imbue.mngr.api.data_types import CreateAgentResult
from imbue.mngr.api.discovery_events import emit_discovery_events_for_host
from imbue.mngr.api.message import send_message_with_resend_guidance
from imbue.mngr.api.providers import get_provider_instance
from imbue.mngr.config.agent_config_registry import resolve_agent_type
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.errors import AgentStartError
from imbue.mngr.errors import DuplicateAgentIdOnHostError
from imbue.mngr.errors import DuplicateAgentNameError
from imbue.mngr.errors import HostNameConflictError
from imbue.mngr.errors import MngrError
from imbue.mngr.errors import SendMessageError
from imbue.mngr.errors import UserInputError
from imbue.mngr.interfaces.agent import AgentInterface
from imbue.mngr.interfaces.agent import HasSessionAdoptionMixin
from imbue.mngr.interfaces.agent import StreamingHeadlessAgentMixin
from imbue.mngr.interfaces.cleanup_failures import CleanupFailedGroup
from imbue.mngr.interfaces.host import CreateAgentOptions
from imbue.mngr.interfaces.host import HostEnvironmentOptions
from imbue.mngr.interfaces.host import HostLocation
from imbue.mngr.interfaces.host import NewHostOptions
from imbue.mngr.interfaces.host import OnlineHostInterface
from imbue.mngr.interfaces.host import OuterHostInterface
from imbue.mngr.interfaces.provider_instance import ProviderInstanceInterface
from imbue.mngr.plugins.hookspecs import OnBeforeCreateArgs
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import CommandString
from imbue.mngr.primitives import CreatePhase
from imbue.mngr.primitives import HostName
from imbue.mngr.primitives import ProgressStepId
from imbue.mngr.primitives import ProviderInstanceName
from imbue.mngr.providers.registry import resolve_backend_and_config
from imbue.mngr.utils.env_utils import parse_env_file
from imbue.mngr.utils.git_utils import delete_git_branch
from imbue.mngr.utils.git_utils import find_source_repo_of_worktree
from imbue.mngr.utils.git_utils import remove_worktree
from imbue.mngr.utils.progress import ProgressReporterInterface
from imbue.mngr.utils.progress import ProgressStep
from imbue.mngr.utils.progress import command_step_id
from imbue.mngr.utils.progress import summarize_command_for_label

_MAX_HOST_NAME_GENERATION_ATTEMPTS: Final[int] = 100
_MAX_HOST_NAME_CONFLICT_RETRIES: Final[int] = 3

# Set to "1" to retain a host whose create failed (a detached on-host holder
# re-grabs the ``Host.lock_cooperatively`` flock to suppress idle-shutdown, and
# the host teardown below is skipped), so it can be inspected. Mirrors the flag
# used in ``hosts/host.py``.
_RETAIN_FAILED_HOSTS_ENV_VAR: Final[str] = "MNGR_DEBUG_RETAIN_LOCK_FOR_FAILED_HOSTS_DURING_CREATE"


@contextmanager
def destroy_new_host_on_create_failure(
    host: OnlineHostInterface, provider: ProviderInstanceInterface | None
) -> Generator[None, None, None]:
    """Destroy a freshly-created host if the create fails, so we don't leak it.

    ``provider`` is the provider that created the host for a ``--new-host``
    create, or ``None`` for an existing host the caller already had (which is
    never torn down). ``Host.lock_cooperatively``'s flock auto-releases on
    failure so *idle-shutdown* providers reclaim the host on their own, but
    providers that never idle-shut-down (e.g. imbue_cloud pool leases, which set
    ``idle_mode=disabled``) would otherwise leak the host and its connector
    lease. Destroying here also releases that lease (``destroy_host`` is the same
    path ``mngr destroy`` takes). Gated by
    ``MNGR_DEBUG_RETAIN_LOCK_FOR_FAILED_HOSTS_DURING_CREATE=1``, which retains the
    failed host for debugging (the same flag that retains the lock).
    """
    # Track whether the wrapped create completed normally. Using a try/finally
    # with this flag (rather than a broad catch-all handler) tears the host down
    # on *any* abnormal exit -- exceptions, KeyboardInterrupt, SystemExit --
    # while letting the original exception propagate untouched.
    is_create_successful = False
    try:
        yield
        is_create_successful = True
    finally:
        if not is_create_successful and provider is not None:
            if os.environ.get(_RETAIN_FAILED_HOSTS_ENV_VAR) == "1":
                logger.debug("Retaining failed host {} for debugging ({}=1)", host.id, _RETAIN_FAILED_HOSTS_ENV_VAR)
            else:
                logger.info(
                    "Destroying host {} after failed create (set {}=1 to retain it for debugging)",
                    host.id,
                    _RETAIN_FAILED_HOSTS_ENV_VAR,
                )
                try:
                    provider.destroy_host(host)
                except (MngrError, OSError, CleanupFailedGroup) as destroy_error:
                    # Best-effort rollback in a finally: a destroy failure (including leftover
                    # resources surfaced as a CleanupFailedGroup) must not mask the original
                    # create error that triggered this rollback.
                    logger.opt(exception=destroy_error).warning(
                        "Failed to destroy host {} after a failed create", host.id
                    )


def _validate_session_adoption(agent_options: CreateAgentOptions, mngr_ctx: MngrContext) -> None:
    """Agent-agnostic validation of the ``--adopt`` option, for every create path.

    The target type must support session adoption (``HasSessionAdoptionMixin``). ``--adopt`` may
    be combined with ``--from <agent>``: every named session plus the clone is copied into the new
    agent and the clone is the one resumed (see ``adopt_sessions``). Each adoption-capable plugin
    still runs its own ``on_before_create`` to fail-fast on a bad/ambiguous session id.
    """
    if not agent_options.adopt_session:
        return
    resolved = resolve_agent_type(agent_options.agent_type, mngr_ctx.config)
    if not issubclass(resolved.agent_class, HasSessionAdoptionMixin):
        raise UserInputError(
            f"--adopt can only be used with an agent type that supports session adoption, "
            f"not '{agent_options.agent_type}'."
        )


def _call_on_before_create_hooks(
    mngr_ctx: MngrContext,
    target_host: OnlineHostInterface | NewHostOptions,
    agent_options: CreateAgentOptions,
    create_work_dir: bool,
) -> tuple[OnlineHostInterface | NewHostOptions, CreateAgentOptions, bool]:
    """Call on_before_create hooks in a chain, passing each hook's output to the next.

    Each hook receives an OnBeforeCreateArgs containing the current values.
    If a hook returns a new OnBeforeCreateArgs, those values are used for subsequent hooks.
    If a hook returns None, the current values are passed through unchanged.

    Returns the final (possibly modified) values as a tuple.
    """
    pm = mngr_ctx.pm

    # Bundle args into the hook's expected format
    current_args: OnBeforeCreateArgs = OnBeforeCreateArgs(
        target_host=target_host,
        agent_options=agent_options,
        create_work_dir=create_work_dir,
    )

    # Get all hook implementations and call them in order, chaining results
    hookimpls = pm.hook.on_before_create.get_hookimpls()
    for hookimpl in hookimpls:
        # Call the hook with current args
        result = cast(OnBeforeCreateArgs | None, hookimpl.function(args=current_args, mngr_ctx=mngr_ctx))
        # If the hook returned a new args object, use it for subsequent hooks
        if result is not None:
            current_args = result

    # Return the final values
    return (
        current_args.target_host,
        current_args.agent_options,
        current_args.create_work_dir,
    )


def _cleanup_failed_worktree_create(
    work_dir_path: Path,
    created_branch_name: str | None,
    mngr_ctx: MngrContext,
) -> None:
    """Best-effort cleanup of a worktree (and any branch we created) after a failed create.

    Caller must only invoke this when `create()` actually created the work_dir
    (i.e. `create_work_dir=True`); when the work_dir was provided by the
    caller, this function must not be called -- removing a caller-provided
    worktree would silently delete data we do not own.

    The worktree is always removed when we can locate a source repo for it,
    because in worktree mode `host.create_agent_work_dir` always creates the
    worktree itself. The branch is only deleted when we actually created it
    during this invocation (caller passes a non-None `created_branch_name`),
    which mirrors the destroy-time safety so pre-existing branches the user
    attached to are left alone.

    For mirror mode (and other non-worktree work_dirs) `find_source_repo_of_worktree`
    returns None, so this is a no-op. In those modes the branch lives inside the
    work_dir's own .git rather than in a shared source repo, so failing to clean
    it up here does not leak refs into anything the user owns.

    All errors are logged and swallowed so they cannot mask the original
    creation failure.
    """
    cg = mngr_ctx.concurrency_group
    source_repo_path = find_source_repo_of_worktree(work_dir_path)
    if source_repo_path is None:
        return
    try:
        remove_worktree(work_dir_path, source_repo_path, cg)
    except ProcessError as e:
        logger.warning("Failed to remove worktree {} during create cleanup: {}", work_dir_path, e)
    if created_branch_name is not None:
        delete_git_branch(created_branch_name, source_repo_path, cg)


@log_call
def create(
    source_location: HostLocation,
    target_host: OnlineHostInterface | NewHostOptions,
    agent_options: CreateAgentOptions,
    mngr_ctx: MngrContext,
    create_work_dir: bool = True,
    created_branch_name: str | None = None,
    checked_out_branch_name: str | None = None,
) -> CreateAgentResult:
    """Create and run an agent.

    This function:
    - Resolves the target host (using existing or creating new)
    - Resolves the source location to concrete host and path
    - Sets up the agent's work_dir (cloning from source if specified)
    - Creates the agent state directory
    - Runs provisioning for the agent
    - Starts the agent process
    - Returns information about the running agent and host.
    """
    # Agent-agnostic --adopt validation (fail fast before any plugin-specific work).
    _validate_session_adoption(agent_options, mngr_ctx)

    # Allow plugins to modify the create arguments before we do anything else
    target_host, agent_options, create_work_dir = _call_on_before_create_hooks(
        mngr_ctx, target_host, agent_options, create_work_dir
    )

    # Announce the phases this create will run before any of them starts, so a
    # JSONL consumer can weigh its whole bar from the first event.
    is_new_host = isinstance(target_host, NewHostOptions)
    progress = mngr_ctx.progress_reporter
    progress.announce_plan(plan_create_steps(is_new_host=is_new_host, create_work_dir=create_work_dir), None)

    # Run agent-type-specific preflight checks before creating the host.
    # This lets agent types fail fast on configuration errors (e.g. missing
    # gitignore entries) before expensive operations like host creation.
    agent_type = agent_options.agent_type
    resolved = resolve_agent_type(agent_type, mngr_ctx.config)
    agent_class = cast(type[AgentInterface], resolved.agent_class)
    # Resolve the provider that owns a newly-created host so we can tear it down
    # if the rest of the create fails (None when adopting an existing host).
    # Bootstrap first so backends with one-time bootstrap (Modal's per-user
    # environment) don't raise ProviderEmptyError here: this is the create path.
    # ``resolve_target_host`` below bootstraps + builds the same (cached) instance
    # to actually create the host; bootstrap is idempotent, so doing it here too
    # is cheap.
    new_host_provider: ProviderInstanceInterface | None = None
    with progress.step(CreatePhase.PREPARING.step_id, _CREATE_PHASE_LABELS[CreatePhase.PREPARING]):
        with log_span("Running preflight checks for agent type {}", agent_type):
            agent_class.preflight_check(
                source_host=source_location.host,
                source_path=source_location.path,
                agent_options=agent_options,
                agent_config=resolved.agent_config,
                mngr_ctx=mngr_ctx,
            )
        if isinstance(target_host, NewHostOptions):
            bootstrap_backend_for_host_creation(target_host.provider, mngr_ctx)
            new_host_provider = get_provider_instance(target_host.provider, mngr_ctx)
    creating_host_step = (
        progress.step(CreatePhase.CREATING_HOST.step_id, _CREATE_PHASE_LABELS[CreatePhase.CREATING_HOST])
        if is_new_host
        else nullcontext()
    )
    with log_span("Resolving target host"), creating_host_step:
        host = resolve_target_host(target_host, mngr_ctx)

    # Wrap everything from here through the return in a single destroy-on-failure
    # guard so a new host we just created is torn down (and, for imbue_cloud, its
    # lease released) if ANY step below fails -- env-var write, on_host_created
    # hooks, post-host-create commands, locking, provisioning, agent start, or
    # the initial-message send. This is a no-op when ``new_host_provider`` is
    # None (an existing host the caller already owned), so wrapping
    # unconditionally is safe.
    with destroy_new_host_on_create_failure(host, new_host_provider):
        # Notify plugins that a new host was created (only for new hosts)
        if is_new_host:
            with progress.step(CreatePhase.SETTING_UP_HOST.step_id, _CREATE_PHASE_LABELS[CreatePhase.SETTING_UP_HOST]):
                # Write the host's env vars first, before any hook or command runs,
                # so an env-var-write failure also tears the new host down. This is
                # the new host's first post-create step (``target_host`` is a
                # ``NewHostOptions`` here, so ``.environment`` is available).
                _write_host_env_vars(host, target_host.environment)

                with log_span("Calling on_host_created hooks"):
                    mngr_ctx.pm.hook.on_host_created(host=host, mngr_ctx=mngr_ctx)

                # Run post-host-create commands synchronously. The host is fully
                # online (sshd/exec ready) but no agent work_dir has been touched
                # yet, so this is the safe window for an image to do first-boot
                # setup (e.g. seed a volume from an in-image bake) that any
                # subsequent exec depends on.
                _run_post_host_create_commands(host, target_host.provisioning.post_host_create_commands, progress)

                # Run post-host-create commands on the outer machine (the underlying
                # VM/daemon host). This is the only create-time hook that targets the
                # outer rather than the host/container itself -- e.g. installing a
                # VM-level systemd unit. Skipped (with a warning) for providers that
                # expose no outer host.
                _run_post_host_create_outer_commands(
                    host, target_host.provisioning.post_host_create_outer_commands, progress
                )

        # ``host.pre_baked_agent_id`` (default None on the base Host class,
        # populated by providers whose ``create_host`` returns a host with a
        # baked-in agent -- ``ImbueCloudHost`` is the only one today) marks
        # a specific agent id that ``host.create_agent_state`` knows how to
        # adopt in place when ``agent_options.name`` matches. Pulled out
        # before the lock so the duplicate-name check below can recognize
        # the adopt scenario. Keep hooks/post-host-create above this read and
        # before the lock is acquired.
        pre_baked_agent_id: AgentId | None = host.pre_baked_agent_id

        # While we are deploying an agent, lock the host. Block indefinitely (a
        # contended create waits for the other operation rather than failing).
        with host.lock_cooperatively(timeout_seconds=None):
            # Prevent duplicate agent names and duplicate agent ids on the same
            # host. The tmux session name is derived from the agent name, so two
            # agents with the same name would collide on the same tmux session;
            # the state dir path and MNGR_AGENT_ID env matching are derived from
            # the agent id, so two agents with the same id on one host would
            # clobber each other's state. (The same agent id on *different*
            # hosts is allowed -- that is how an agent exists on both hosts
            # while it is migrated between them.) These checks must be inside
            # the lock to prevent TOCTOU races between concurrent create calls.
            # In update mode, the agent already exists so we skip both checks.
            # Also skip when the existing agent IS the host's pre-baked agent
            # (imbue_cloud lease-adopt): the bake intentionally seeds the host
            # with the same agent name (and id) the caller is creating, and
            # ``host.create_agent_state`` will hydrate it in place. Without this
            # skip the post-lease duplicate check fires immediately and aborts
            # every fresh imbue_cloud create with ``DuplicateAgentNameError``.
            if not agent_options.is_update and (agent_options.name is not None or agent_options.agent_id is not None):
                for existing_agent in host.get_agents():
                    if pre_baked_agent_id is not None and existing_agent.id == pre_baked_agent_id:
                        continue
                    if agent_options.name is not None and existing_agent.name == agent_options.name:
                        raise DuplicateAgentNameError(agent_options.name, existing_agent.id)
                    if agent_options.agent_id is not None and existing_agent.id == agent_options.agent_id:
                        raise DuplicateAgentIdOnHostError(agent_options.agent_id, host.id)

            # Create the agent's work_dir on the host
            if create_work_dir:
                with progress.step(
                    CreatePhase.TRANSFERRING_PROJECT.step_id, _CREATE_PHASE_LABELS[CreatePhase.TRANSFERRING_PROJECT]
                ):
                    with log_span("Calling on_before_initial_file_copy hooks"):
                        mngr_ctx.pm.hook.on_before_initial_file_copy(agent_options=agent_options, host=host)
                    with log_span("Creating agent work directory from source {}", source_location.path):
                        work_dir_result = host.create_agent_work_dir(
                            source_location.host, source_location.path, agent_options
                        )
                        work_dir_path = work_dir_result.path
                        created_branch_name = work_dir_result.created_branch_name
                        checked_out_branch_name = work_dir_result.checked_out_branch_name
            else:
                # Work dir was already created (e.g. by CLI's early copy).
                # Use target_path if set (it should contain the actual work_dir path),
                # otherwise fall back to source path (in-place mode).
                work_dir_path = (
                    agent_options.target_path if agent_options.target_path is not None else source_location.path
                )

            # If anything below fails, the worktree (and any branch we created for
            # it) is orphaned. On failure, remove the worktree we created and -- if
            # we also created a new branch -- delete that branch, so neither leaks
            # into the source repo. The branch deletion is gated on created_branch_name
            # so pre-existing branches the user attached to are left alone (mirrors
            # the destroy-path safety check); the worktree removal is unconditional
            # for worktree mode because we always create the worktree ourselves
            # there. Cleanup is also gated on create_work_dir, since when False the
            # work_dir was provided by the caller and we must not remove it.
            is_success = False
            try:
                if create_work_dir:
                    with log_span("Calling on_after_initial_file_copy hooks"):
                        mngr_ctx.pm.hook.on_after_initial_file_copy(
                            agent_options=agent_options, host=host, work_dir_path=work_dir_path
                        )

                with progress.step(CreatePhase.PROVISIONING.step_id, _CREATE_PHASE_LABELS[CreatePhase.PROVISIONING]):
                    # Create the agent state (registers the agent with the host)
                    with log_span("Creating agent state in work directory {}", work_dir_path):
                        agent = host.create_agent_state(
                            work_dir_path,
                            agent_options,
                            created_branch_name=created_branch_name,
                            checked_out_branch_name=checked_out_branch_name,
                        )

                    # Run provisioning for the agent (hooks, dependency installation, etc.)
                    with log_span("Calling on_before_provisioning hooks"):
                        mngr_ctx.pm.hook.on_before_provisioning(agent=agent, host=host, mngr_ctx=mngr_ctx)
                    with log_span("Provisioning agent {}", agent.name):
                        try:
                            host.provision_agent(agent, agent_options, mngr_ctx)
                        except ConcurrencyExceptionGroup as group:
                            # provision_agent runs its body inside a concurrency group, which
                            # re-raises any body exception wrapped in a ConcurrencyExceptionGroup
                            # (and flattens a nested group's single leaf up to this level). Surface
                            # a single expected error -- e.g. a settings-narrowing ConfigParseError
                            # raised while building settings.json -- cleanly rather than as an
                            # "Unexpected error" with a full traceback.
                            if group.only_exception_is_instance_of(MngrError):
                                raise group.get_only_exception() from group
                            raise
                    with log_span("Calling on_after_provisioning hooks"):
                        mngr_ctx.pm.hook.on_after_provisioning(agent=agent, host=host, mngr_ctx=mngr_ctx)

                with progress.step(
                    CreatePhase.STARTING_AGENT.step_id, _CREATE_PHASE_LABELS[CreatePhase.STARTING_AGENT]
                ):
                    # Deliver the initial message (if any) and start the agent.
                    #
                    # Interactive agents do the ready-signal dance and send the message
                    # via the tmux pane after the agent is up. Headless agents cannot
                    # receive messages that way: they communicate via stdout/stdin
                    # pipes, so wait_for_ready_signal / send_message both raise. For
                    # those we stage the message on disk first (the agent's command
                    # cats the file at startup) and then just start the process.
                    #
                    # Both paths record that the agent started once it is up: a running
                    # observe may have read the agent while its process was still starting
                    # and taken it for stopped, and not every agent type's hooks prompt a re-read.
                    # The interactive path records it before the initial message, so the
                    # corrected state is published as early as possible, send failure or not.
                    initial_message = agent.get_initial_message()
                    if isinstance(agent, StreamingHeadlessAgentMixin):
                        if initial_message is not None:
                            agent.stage_initial_message(initial_message)
                        logger.info("Starting agent {} ...", agent.name)
                        host.start_agents([agent.id])
                        record_agent_started(host, agent.id)
                    else:
                        # Start the agent and wait for its readiness signal BEFORE returning,
                        # whether or not there is an initial message to send. Waiting even in
                        # the no-message case means callers -- including the chat UI, which
                        # always creates with no initial message -- only ever see the agent
                        # once it can actually accept input. Otherwise a no-message create
                        # returns the instant the process spawns, which for a slow-booting
                        # harness (pi writes its session + model-state files several seconds
                        # after launch) surfaces a live-looking agent that cannot yet take a
                        # message. wait_for_ready_signal is the same per-harness check the
                        # message path uses (claude/codex poll for the composer prompt in the
                        # pane; pi waits for its session-started sentinel file); its base
                        # implementation just runs start_action, so a plain command agent that
                        # does not override it starts exactly as before, with no wait.
                        # Raises AgentStartError if the agent doesn't signal readiness in time, and
                        # SendMessageError if it cannot take input.
                        logger.info("Starting agent {} ...", agent.name)
                        timeout = (
                            agent_options.ready_timeout_seconds
                            if agent_options.ready_timeout_seconds is not None
                            else mngr_ctx.config.agent_ready_timeout
                        )
                        try:
                            agent.wait_for_ready_signal(
                                is_readiness_awaited=True,
                                start_action=lambda: host.start_agents([agent.id]),
                                timeout=timeout,
                            )
                        except AgentStartError:
                            # The agent process is already running and may well finish booting
                            # after the budget -- without a teardown it would linger as a
                            # registered, running agent while this create reports failure
                            # (and a chat UI showing the failure would later flip to a live
                            # chat when the zombie surfaces). A failed create must leave
                            # nothing behind. destroy_agent is best-effort aggregate; if it
                            # cannot clean up, its CleanupFailedGroup propagates chained to
                            # this readiness error.
                            logger.warning(
                                "Agent {} did not signal readiness within {}s; tearing it down", agent.name, timeout
                            )
                            host.destroy_agent(agent)
                            raise
                        except SendMessageError as e:
                            # The agent never became able to take input, e.g. a startup dialog
                            # holds it or the TUI never drew its ready indicator. One this create
                            # made is torn down for the same reason as above; an updated agent
                            # existed before this create and keeps its state.
                            if not agent_options.is_update:
                                logger.warning("Agent {} could not start; tearing it down", agent.name)
                                host.destroy_agent(agent)
                            raise AgentStartError(str(agent.name), e.reason) from e
                        record_agent_started(host, agent.id)
                        if initial_message is not None:
                            logger.info("Sending initial message...")
                            send_message_with_resend_guidance(agent, initial_message, "created and started")

                # Build and return the result
                result = CreateAgentResult(agent=agent, host=host)

                # Call on_agent_created hooks to notify plugins about the new agent
                with log_span("Calling on_agent_created hooks"):
                    mngr_ctx.pm.hook.on_agent_created(agent=result.agent, host=result.host)

                # Emit discovery events for the host and newly created agent
                emit_discovery_events_for_host(mngr_ctx.config, host)
                is_success = True
            finally:
                if not is_success and create_work_dir:
                    _cleanup_failed_worktree_create(work_dir_path, created_branch_name, mngr_ctx)

        return result


# The captions the skeleton phases carry on the wire; a consumer may restate
# them, but a phase it has never seen still arrives with something to show.
_CREATE_PHASE_LABELS: Final[dict[CreatePhase, str]] = {
    CreatePhase.PREPARING: "Preparing",
    CreatePhase.CREATING_HOST: "Creating the host",
    CreatePhase.SETTING_UP_HOST: "Setting up the host",
    CreatePhase.TRANSFERRING_PROJECT: "Transferring the project",
    CreatePhase.PROVISIONING: "Provisioning the agent",
    CreatePhase.STARTING_AGENT: "Starting the agent",
}


def plan_create_steps(*, is_new_host: bool, create_work_dir: bool) -> tuple[ProgressStep, ...]:
    """The skeleton phases this create will run, in order, for its plan announcement."""
    phases = [CreatePhase.PREPARING]
    if is_new_host:
        phases.extend((CreatePhase.CREATING_HOST, CreatePhase.SETTING_UP_HOST))
    if create_work_dir:
        phases.append(CreatePhase.TRANSFERRING_PROJECT)
    phases.extend((CreatePhase.PROVISIONING, CreatePhase.STARTING_AGENT))
    return tuple(ProgressStep(step_id=phase.step_id, label=_CREATE_PHASE_LABELS[phase]) for phase in phases)


def _run_commands_on_host(
    executor: OuterHostInterface,
    commands: tuple[CommandString, ...],
    *,
    label: str,
    progress: ProgressReporterInterface,
    step_prefix: str,
) -> None:
    """Run a sequence of commands in order on ``executor``, aborting on the first failure.

    Each command runs via ``executor.execute_idempotent_command``; a non-zero
    exit raises ``MngrError`` (which aborts the create). Output goes through the
    standard host exec plumbing so the user sees what ran. ``label`` is woven
    into the log spans and error message to identify the hook that failed, and
    each command is reported as its own progress step under ``step_prefix``.
    """
    setting_up_host = CreatePhase.SETTING_UP_HOST.step_id
    with log_span("Running {} commands", label, count=len(commands)):
        for idx, cmd in enumerate(commands):
            step_id = command_step_id(ProgressStepId(f"{setting_up_host}.{step_prefix}"), idx)
            with progress.step(step_id, summarize_command_for_label(cmd), setting_up_host):
                with log_span("{}: {}", label, cmd):
                    result = executor.execute_idempotent_command(cmd)
                    if not result.success:
                        raise MngrError(
                            f"{label} command failed: {cmd}\nstdout: {result.stdout}\nstderr: {result.stderr}"
                        )


def _run_post_host_create_commands(
    host: OnlineHostInterface,
    commands: tuple[CommandString, ...],
    progress: ProgressReporterInterface,
) -> None:
    """Run the configured post-host-create commands on a freshly-created host.

    Each command runs in order via ``host.execute_idempotent_command``; a
    non-zero exit raises ``MngrError`` and aborts the create. Output goes
    through the standard host exec plumbing so the user sees what ran.
    """
    if not commands:
        return
    _run_commands_on_host(host, commands, label="post-host-create", progress=progress, step_prefix="inner")


def _run_post_host_create_outer_commands(
    host: OnlineHostInterface,
    commands: tuple[CommandString, ...],
    progress: ProgressReporterInterface,
) -> None:
    """Run the configured post-host-create commands on the host's outer machine.

    Opens the outer host (the underlying VM/daemon host) and runs each command
    in order via ``execute_idempotent_command``; a non-zero exit raises
    ``MngrError`` and aborts the create. When outer commands are configured but
    the provider exposes no outer host (e.g. local, ssh, modal, docker over a
    local socket or tcp://), that is a misconfiguration -- the commands can never
    run -- so we raise rather than silently skip.
    """
    if not commands:
        return
    with host.outer_host() as outer:
        if outer is None:
            raise MngrError(
                f"{len(commands)} post-host-create outer command(s) were configured, but this "
                f"provider exposes no outer host to run them on. Remove the post_host_create_outer_command "
                f"setting, or use a provider with an accessible outer host (e.g. docker over ssh://, "
                f"a VPS-backed provider, or imbue_cloud)."
            )
        _run_commands_on_host(outer, commands, label="post-host-create outer", progress=progress, step_prefix="outer")


def _write_host_env_vars(
    host: OnlineHostInterface,
    environment: HostEnvironmentOptions,
) -> None:
    """Collect host env vars from env_files and explicit env_vars, and write to the host env file.

    Env files are read first (in order), then explicit env vars override.
    """
    if not environment.env_vars and not environment.env_files:
        return

    env_vars: dict[str, str] = {}

    # Load from env_files (earlier files are overridden by later ones)
    for env_file in environment.env_files:
        content = env_file.read_text()
        file_vars = parse_env_file(content)
        env_vars.update(file_vars)

    # Add explicit env_vars (override file-loaded values)
    for env_var in environment.env_vars:
        env_vars[env_var.key] = env_var.value

    if env_vars:
        with log_span("Writing host env vars", count=len(env_vars)):
            host.set_env_vars(env_vars)


def _generate_unique_host_name(
    provider: ProviderInstanceInterface,
    target_host: NewHostOptions,
    mngr_ctx: MngrContext,
) -> HostName:
    """Generate a host name that does not collide with existing hosts on the provider."""
    with log_span("Discovering existing hosts for name uniqueness check"):
        existing_hosts = provider.discover_hosts(cg=mngr_ctx.concurrency_group)
    existing_names: set[HostName] = {h.host_name for h in existing_hosts}
    for _ in range(_MAX_HOST_NAME_GENERATION_ATTEMPTS):
        candidate = provider.get_host_name(target_host.name_style)
        if candidate not in existing_names:
            return candidate
    raise MngrError(
        f"Failed to generate a unique host name after {_MAX_HOST_NAME_GENERATION_ATTEMPTS} attempts. "
        f"Use an explicit host name in the address (e.g. NAME@HOST.PROVIDER)."
    )


def _create_new_host(
    provider: ProviderInstanceInterface,
    host_name: HostName,
    target_host: NewHostOptions,
    mngr_ctx: MngrContext,
) -> OnlineHostInterface:
    """Create a new host.

    The host's environment variables are written by the caller (``create``)
    under the destroy-on-failure guard, so a failed env-var write also tears
    the new host down.
    """
    with log_span("Calling on_before_host_create hooks"):
        mngr_ctx.pm.hook.on_before_host_create(name=host_name, provider_name=target_host.provider, mngr_ctx=mngr_ctx)
    with log_span(
        "Creating new host '{}' using provider '{}'",
        host_name,
        target_host.provider,
        tags=target_host.tags,
        build_args=target_host.build.build_args,
        start_args=target_host.build.start_args,
        lifecycle=target_host.lifecycle,
        known_hosts_count=len(target_host.environment.known_hosts),
        authorized_keys_count=len(target_host.environment.authorized_keys),
        published_ports=[str(declaration) for declaration in target_host.published_ports],
    ):
        new_host = provider.create_host(
            name=host_name,
            tags=target_host.tags,
            build_args=target_host.build.build_args,
            start_args=target_host.build.start_args,
            lifecycle=target_host.lifecycle,
            known_hosts=target_host.environment.known_hosts,
            authorized_keys=target_host.environment.authorized_keys,
            snapshot=target_host.build.snapshot,
            published_ports=target_host.published_ports,
        )

    return new_host


def bootstrap_backend_for_host_creation(
    provider_name: ProviderInstanceName,
    mngr_ctx: MngrContext,
) -> None:
    """Resolve the backend + config for ``provider_name`` and call ``bootstrap_for_host_creation``.

    Shares its resolution logic with ``get_provider_instance`` via
    ``resolve_backend_and_config``. Most backends override
    ``bootstrap_for_host_creation`` to a no-op so the call is cheap.
    """
    backend, provider_config = resolve_backend_and_config(provider_name, mngr_ctx)
    backend.bootstrap_for_host_creation(name=provider_name, config=provider_config, mngr_ctx=mngr_ctx)


def resolve_target_host(
    target_host: OnlineHostInterface | NewHostOptions,
    mngr_ctx: MngrContext,
) -> OnlineHostInterface:
    """Resolve which host to use for the agent."""
    if target_host is not None and isinstance(target_host, NewHostOptions):
        # Bootstrap any one-time backend resources (e.g. Modal's per-user
        # environment) before building the provider instance. The create-host
        # path is the only call site authorized to do this -- read-only paths
        # like ``mngr list`` build the provider directly via
        # ``get_provider_instance`` and skip the provider on ProviderEmptyError
        # instead of bootstrapping silently behind the user's back.
        bootstrap_backend_for_host_creation(target_host.provider, mngr_ctx)
        provider = get_provider_instance(target_host.provider, mngr_ctx)
        is_auto_named = target_host.name is None
        host_name = target_host.name
        if host_name is None:
            host_name = _generate_unique_host_name(provider, target_host, mngr_ctx)

        # When the name was auto-generated, retry on conflict (race with
        # concurrent creation). User-specified names should not be retried.
        max_attempts = _MAX_HOST_NAME_CONFLICT_RETRIES if is_auto_named else 1
        for attempt in range(max_attempts):
            try:
                return _create_new_host(provider, host_name, target_host, mngr_ctx)
            except HostNameConflictError:
                if not is_auto_named or attempt == max_attempts - 1:
                    raise
                logger.warning(
                    "Host name '{}' conflicted, regenerating (attempt {}/{})",
                    host_name,
                    attempt + 1,
                    max_attempts,
                )
                host_name = _generate_unique_host_name(provider, target_host, mngr_ctx)

        # Unreachable, but satisfies the type checker
        raise MngrError("Unexpected: exhausted host name conflict retries")
    else:
        # already have the host
        logger.debug("Used existing host id={}", target_host.id)
        return target_host
