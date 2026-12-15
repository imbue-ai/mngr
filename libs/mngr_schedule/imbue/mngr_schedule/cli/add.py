import shlex
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from typing import assert_never
from uuid import uuid4

import click
from click_option_group import optgroup
from loguru import logger

from imbue.imbue_common.pure import pure
from imbue.mngr.api.create import bootstrap_backend_for_host_creation
from imbue.mngr.cli.common_opts import add_common_options
from imbue.mngr.cli.common_opts import setup_command_context
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.errors import MngrError
from imbue.mngr.primitives import ProviderInstanceName
from imbue.mngr.providers.deploy_utils import MngrInstallMode
from imbue.mngr.providers.local.instance import LocalProviderInstance
from imbue.mngr_modal.instance import ModalProviderInstance
from imbue.mngr_schedule.cli.group import add_trigger_options
from imbue.mngr_schedule.cli.group import resolve_positional_name
from imbue.mngr_schedule.cli.group import schedule
from imbue.mngr_schedule.cli.options import ScheduleAddCliOptions
from imbue.mngr_schedule.cli.provider_utils import load_schedule_provider
from imbue.mngr_schedule.data_types import ScheduleTriggerDefinition
from imbue.mngr_schedule.data_types import ScheduledMngrCommand
from imbue.mngr_schedule.data_types import VerifyMode
from imbue.mngr_schedule.errors import ScheduleDeployError
from imbue.mngr_schedule.git import is_github_remote_url
from imbue.mngr_schedule.git import read_origin_url
from imbue.mngr_schedule.git import resolve_current_branch_name
from imbue.mngr_schedule.git import strip_url_credentials
from imbue.mngr_schedule.implementations.local.deploy import deploy_local_schedule
from imbue.mngr_schedule.implementations.modal.deploy import deploy_schedule
from imbue.mngr_schedule.implementations.modal.deploy import parse_upload_spec


@pure
def _split_args_at_separator(parts: Sequence[str]) -> tuple[list[str], list[str]]:
    """Split a list of args at the first '--' separator.

    Returns (mngr_args, passthrough_args) where passthrough_args includes
    the '--' separator itself.
    """
    parts_list = list(parts)
    try:
        separator_idx = parts_list.index("--")
        return parts_list[:separator_idx], parts_list[separator_idx:]
    except ValueError:
        return parts_list, []


@pure
def _arg_matches(arg: str, flag: str) -> bool:
    """Check if an arg matches a flag, handling both '--flag' and '--flag=value' forms."""
    return arg == flag or arg.startswith(f"{flag}=")


@pure
def _has_flag(mngr_args: Sequence[str], flag: str, negative_flag: str | None = None) -> bool:
    """Check if a flag (or its negative counterpart) is present in the args.

    Handles both '--flag' and '--flag=value' forms.
    """
    for arg in mngr_args:
        if _arg_matches(arg, flag):
            return True
        if negative_flag is not None and _arg_matches(arg, negative_flag):
            return True
    return False


@pure
def _has_host_label_with_key(mngr_args: Sequence[str], label_key: str) -> bool:
    """Check if a --host-label with the given key prefix exists in the args.

    Handles both '--host-label KEY=VALUE' (two tokens) and '--host-label=KEY=VALUE' (single token) forms.
    """
    for i, part in enumerate(mngr_args):
        # Two-token form: --host-label KEY=VALUE
        if part == "--host-label" and i + 1 < len(mngr_args) and mngr_args[i + 1].startswith(f"{label_key}="):
            return True
        # Single-token form: --host-label=KEY=VALUE
        if part.startswith(f"--host-label={label_key}="):
            return True
    return False


@pure
def auto_fix_create_args(
    args: str,
    trigger_name: str,
) -> str:
    """Auto-fix args for a create command to ensure they work as expected.

    Adds the following flags if not already present:
    - --headless: so we never attempt interactive prompts
    - --no-connect: so we don't try to automatically connect
    - --host-label SCHEDULE=<name>: to make it easy to filter scheduled agents

    Only the mngr args (before any '--' separator) are checked and modified.
    """
    parts = shlex.split(args) if args else []
    mngr_args, passthrough_args = _split_args_at_separator(parts)

    # FIXME: we should check that "--yes" is specified, and add it if not
    if not _has_flag(mngr_args, "--headless"):
        mngr_args.append("--headless")

    if not _has_flag(mngr_args, "--no-connect", "--connect"):
        mngr_args.append("--no-connect")

    if not _has_host_label_with_key(mngr_args, "SCHEDULE"):
        mngr_args.extend(["--host-label", f"SCHEDULE={trigger_name}"])

    return shlex.join(mngr_args + passthrough_args)


@pure
def check_safe_create_command(args: str) -> str | None:
    """Check that create command args are safe for scheduled execution.

    Returns None if args are safe, or an error message string if not.

    Currently checks:
    - Either --branch with a {DATE} placeholder in its NEW part, or --reuse
      must be specified, so that each scheduled run doesn't conflict.

    Skipped entirely when --foreground is present: headless agents auto-destroy
    after each run and never create persistent branches, so neither --branch
    {DATE} nor --reuse is applicable (in fact both are rejected by the
    headless path in create).
    """
    parts = shlex.split(args) if args else []
    mngr_args, _passthrough_args = _split_args_at_separator(parts)

    if _has_flag(mngr_args, "--foreground"):
        return None

    if _has_flag(mngr_args, "--reuse"):
        return None

    # Check for --branch with a {DATE} placeholder in the value.
    # The --branch flag uses [BASE][:NEW] format. We need {DATE} somewhere
    # in the value to ensure unique branch names per run.
    # Handles two forms:
    # 1. "--branch value" (two tokens, space-separated)
    # 2. "--branch=value" (single token, equals-separated)
    for i, part in enumerate(mngr_args):
        # Single-token form: --branch=value
        if part.startswith("--branch="):
            branch_value = part[len("--branch=") :]
            if "{DATE}" in branch_value:
                return None
        # Two-token form: --branch value
        elif part == "--branch" and i + 1 < len(mngr_args):
            next_arg = mngr_args[i + 1]
            if not next_arg.startswith("-") and "{DATE}" in next_arg:
                return None

    return (
        "Create command should either use --branch with a {DATE} placeholder "
        "(e.g. --branch ':run-{DATE}') or --reuse to avoid creating "
        "conflicting agents/branches on each scheduled run."
    )


@schedule.command(name="add")
@add_trigger_options
@optgroup.group("Add-specific")
@optgroup.option(
    "--update",
    is_flag=True,
    help="If a schedule with the same name already exists, update it instead of failing.",
)
@optgroup.option(
    "--auto-fix-args/--no-auto-fix-args",
    "auto_fix_args",
    default=True,
    show_default=True,
    help="Automatically add args to create commands to make sure they work as expected "
    "(e.g. --headless, --no-connect, --host-label SCHEDULE=<name>).",
)
@optgroup.option(
    "--ensure-safe-commands/--no-ensure-safe-commands",
    "ensure_safe_commands",
    default=True,
    show_default=True,
    help="Error if the scheduled command looks unsafe (e.g. missing --branch with {DATE} or --reuse). "
    "Pass --no-ensure-safe-commands to downgrade these errors to warnings.",
)
@add_common_options
@click.pass_context
def schedule_add(ctx: click.Context, **kwargs: Any) -> None:
    """Add a new scheduled trigger.

    Creates a new cron-scheduled trigger that will run the specified mngr
    command at the specified interval on the specified provider.

    For local provider: uses the system crontab to schedule the command.
    For modal provider: packages code and deploys a Modal cron function.

    Note that you are responsible for ensuring the correct env vars and files are passed through (this command
    automatically includes user and project settings for mngr and any enabled plugins, but you may need to include
    additional env vars or files for your specific remote mngr command to run correctly). See the options below for
    how to include env files and uploads in the deployment.

    \b
    Examples:
      mngr schedule add --command create --args "--type claude --message 'fix bugs'" --schedule "0 2 * * *" --provider local
      mngr schedule add --command create --args "--type claude --message 'fix bugs' --provider modal" --schedule "0 2 * * *" --provider modal
    """
    resolve_positional_name(ctx)
    # New schedules default to enabled. The shared options use None so that
    # update can distinguish "not specified" from "explicitly set".
    if ctx.params.get("enabled") is None:
        ctx.params["enabled"] = True
    mngr_ctx, _output_opts, opts = setup_command_context(
        ctx=ctx,
        command_name="schedule_add",
        command_class=ScheduleAddCliOptions,
    )

    # Default --command to "create" when not specified
    effective_command = opts.command if opts.command is not None else "create"

    # Validate required options for add
    if opts.schedule_cron is None:
        raise click.UsageError("--schedule is required for schedule add")
    if opts.provider is None:
        raise click.UsageError("--provider is required for schedule add")

    # Code packaging strategy validation
    if opts.snapshot_id is not None:
        raise NotImplementedError("--snapshot is not yet implemented for schedule add")

    auto_merge_branch = _resolve_auto_merge_branch(opts)

    # A schedule deploys into the provider's environment, which on Modal exists only
    # once a host has been created there; create it first, the way `mngr create` does.
    try:
        bootstrap_backend_for_host_creation(ProviderInstanceName(opts.provider), mngr_ctx)
    except MngrError as e:
        raise click.ClickException(f"Failed to load provider '{opts.provider}': {e}") from e
    provider = load_schedule_provider(opts.provider, mngr_ctx)

    # Generate name if not provided
    trigger_name = opts.name if opts.name else f"trigger-{uuid4().hex[:8]}"

    command = ScheduledMngrCommand(effective_command.upper())
    raw_args = opts.args or ""
    final_args = raw_args

    # Apply auto-fix and safety checks for create commands
    if command == ScheduledMngrCommand.CREATE:
        if opts.auto_fix_args:
            final_args = auto_fix_create_args(raw_args, trigger_name)
            logger.info("Auto-fixed args for create command: {}", final_args)

        safety_issue = check_safe_create_command(final_args)
        if safety_issue is not None:
            if opts.ensure_safe_commands:
                raise click.UsageError(safety_issue)
            else:
                logger.warning(safety_issue)

    trigger = ScheduleTriggerDefinition(
        name=trigger_name,
        command=command,
        args=final_args,
        schedule_cron=opts.schedule_cron,
        provider=opts.provider,
        is_enabled=opts.enabled if opts.enabled is not None else True,
    )

    if isinstance(provider, LocalProviderInstance):
        if opts.timezone is not None:
            raise click.UsageError(
                "--timezone is only supported for the modal provider; the local provider runs "
                "via the system crontab, which uses the machine's own local time."
            )
        if opts.auto_merge:
            raise click.UsageError(
                "--auto-merge is only supported for the modal provider; the local provider runs "
                "the command in the directory the schedule was added from."
            )
        _deploy_local(trigger, mngr_ctx, opts)
    elif isinstance(provider, ModalProviderInstance):
        _deploy_modal(trigger, mngr_ctx, opts, provider, auto_merge_branch)
    else:
        assert_never(provider)


def _resolve_auto_merge_branch(opts: ScheduleAddCliOptions) -> str | None:
    """The branch to merge from the project's GitHub origin before each run, or None without --auto-merge."""
    if not opts.auto_merge:
        if opts.auto_merge_branch is not None:
            raise click.UsageError("--auto-merge-branch only applies with --auto-merge.")
        return None

    origin_url = read_origin_url(Path.cwd())
    if origin_url is None:
        raise click.ClickException(
            "--auto-merge fetches from the project's origin remote on GitHub, but the project has no origin remote."
        )
    if not is_github_remote_url(origin_url):
        raise click.ClickException(
            "--auto-merge fetches from the project's origin remote on GitHub, "
            f"but origin is {strip_url_credentials(origin_url)}."
        )

    if opts.auto_merge_branch is not None:
        auto_merge_branch = opts.auto_merge_branch
    else:
        try:
            auto_merge_branch = resolve_current_branch_name()
        except ScheduleDeployError as e:
            raise click.ClickException(
                f"--auto-merge requires a git branch, but could not resolve one: {e}. "
                "Pass --auto-merge-branch to specify one."
            ) from e
    return auto_merge_branch


def _deploy_local(
    trigger: ScheduleTriggerDefinition,
    mngr_ctx: MngrContext,
    opts: ScheduleAddCliOptions,
) -> None:
    """Deploy a schedule to the local provider using crontab."""
    try:
        deploy_local_schedule(
            trigger,
            mngr_ctx,
            sys_argv=sys.argv,
            pass_env=opts.pass_env,
            env_files=tuple(Path(f) for f in opts.env_files),
        )
    except ScheduleDeployError as e:
        raise click.ClickException(str(e)) from e

    logger.info("Schedule '{}' deployed to local crontab", trigger.name)
    click.echo(f"Deployed schedule '{trigger.name}' to local crontab")


def _deploy_modal(
    trigger: ScheduleTriggerDefinition,
    mngr_ctx: MngrContext,
    opts: ScheduleAddCliOptions,
    provider: ModalProviderInstance,
    auto_merge_branch: str | None,
) -> None:
    """Deploy a schedule to a Modal provider."""
    # Resolve verification mode from CLI option.
    # Only apply verification for create commands (other commands don't produce agents).
    verify_mode = VerifyMode(opts.verify.upper())
    if verify_mode != VerifyMode.NONE and trigger.command != ScheduledMngrCommand.CREATE:
        logger.debug(
            "Skipping verification for command '{}': only applicable to 'create' commands",
            trigger.command,
        )
        verify_mode = VerifyMode.NONE

    # Resolve deploy file options (default to True for add)
    include_user_settings = opts.include_user_settings if opts.include_user_settings is not None else True
    include_project_settings = opts.include_project_settings if opts.include_project_settings is not None else True

    # Parse upload specs
    parsed_uploads: list[tuple[Path, str]] = []
    for upload_spec in opts.uploads:
        try:
            parsed_uploads.append(parse_upload_spec(upload_spec))
        except ValueError as e:
            raise click.UsageError(str(e)) from e

    if auto_merge_branch is not None:
        logger.info("Auto-merge enabled for branch '{}'", auto_merge_branch)

    try:
        app_name = deploy_schedule(
            trigger,
            mngr_ctx,
            provider=provider,
            verify_mode=verify_mode,
            sys_argv=sys.argv,
            include_user_settings=include_user_settings,
            include_project_settings=include_project_settings,
            pass_env=opts.pass_env,
            env_files=tuple(Path(f) for f in opts.env_files),
            uploads=parsed_uploads,
            mngr_install_mode=MngrInstallMode(opts.mngr_install_mode.upper()),
            target_repo_path=opts.target_dir,
            auto_merge_branch=auto_merge_branch,
            requested_timezone=opts.timezone,
        )
    except ScheduleDeployError as e:
        raise click.ClickException(str(e)) from e

    logger.info("Schedule '{}' deployed as Modal app '{}'", trigger.name, app_name)
    click.echo(f"Deployed schedule '{trigger.name}' as Modal app '{app_name}'")
