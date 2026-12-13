import hashlib
import importlib.metadata
import importlib.resources
import json
import os
import platform
import re
import shlex
import shutil
import sys
import tarfile
import tempfile
import time
from collections.abc import Mapping
from collections.abc import Sequence
from datetime import datetime
from datetime import timezone
from pathlib import Path
from typing import Any
from typing import Final
from typing import assert_never
from zoneinfo import ZoneInfo
from zoneinfo import ZoneInfoNotFoundError

import modal
import modal.exception
from dotenv import dotenv_values
from loguru import logger
from pydantic import Field
from pydantic import ValidationError

import imbue.mngr.resources as mngr_resources
from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.logging import info_span
from imbue.imbue_common.logging import log_span
from imbue.imbue_common.primitives import NonEmptyStr
from imbue.imbue_common.pure import pure
from imbue.mngr.cli.output_helpers import format_size
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.errors import MngrError
from imbue.mngr.errors import UserInputError
from imbue.mngr.primitives import LogLevel
from imbue.mngr.providers.deploy_utils import MngrInstallMode
from imbue.mngr.providers.deploy_utils import collect_deploy_files
from imbue.mngr.providers.deploy_utils import detect_mngr_install_mode as _shared_detect_mngr_install_mode
from imbue.mngr.providers.deploy_utils import resolve_mngr_install_mode as _shared_resolve_mngr_install_mode
from imbue.mngr_modal.instance import DockerfileLayerPlan
from imbue.mngr_modal.instance import ModalProviderInstance
from imbue.mngr_modal.instance import plan_dockerfile_layers
from imbue.mngr_modal.modal_cli import parse_modal_app_listings
from imbue.mngr_schedule.data_types import ModalScheduleCreationRecord
from imbue.mngr_schedule.data_types import ScheduleTriggerDefinition
from imbue.mngr_schedule.data_types import VerifyMode
from imbue.mngr_schedule.errors import ScheduleDeployError
from imbue.mngr_schedule.errors import UploadSpecError
from imbue.mngr_schedule.git import ensure_current_branch_is_pushed
from imbue.mngr_schedule.git import get_current_mngr_git_hash
from imbue.mngr_schedule.git import resolve_git_ref
from imbue.mngr_schedule.implementations.modal.verification import verify_schedule_deployment

_FALLBACK_TIMEZONE: Final[str] = "UTC"

# Default target directory inside the container where the target repo is extracted
_DEFAULT_TARGET_REPO_PATH: Final[str] = "/code/project"

# Path prefix on the state volume for schedule records
_SCHEDULE_RECORDS_PREFIX: Final[str] = "/plugin/schedule"

_MODAL_DEPLOY_TIMEOUT_SECONDS: Final[float] = 600.0

# Format of the deploy's UTC start time that keys the mngr image's base layer
_BASE_LAYER_REFRESH_KEY_FORMAT: Final[str] = "%Y-%m"

# The line Modal's builder prints as it starts an image, e.g. `Building image im-AlttgJCUbktMhnXecOxLBC`.
_MODAL_IMAGE_BUILD_START_PATTERN: Final[re.Pattern[str]] = re.compile(r"Building image (im-\w+)")


def _forward_output(line: str, is_stdout: bool) -> None:
    if is_stdout:
        logger.log(LogLevel.BUILD.value, "{}", line.rstrip(), source="modal deploy")
    else:
        sys.stderr.write(line)
        sys.stderr.flush()


class _ModalDeployOutputForwarder(FrozenModel):
    """Forwards `modal deploy` output, noting how far into the deploy each image build starts."""

    started_at: float = Field(description="The time.monotonic() reading when `modal deploy` started")

    def forward(self, line: str, is_stdout: bool) -> None:
        _forward_output(line, is_stdout)
        image_build_match = _MODAL_IMAGE_BUILD_START_PATTERN.search(line)
        if image_build_match is not None:
            logger.info(
                "Started building image {} {:.1f}s into `modal deploy`",
                image_build_match.group(1),
                time.monotonic() - self.started_at,
            )


def _run_modal_deploy(
    command: Sequence[str],
    env: Mapping[str, str],
    trigger_name: str,
    timeout_seconds: float,
) -> None:
    """Run `modal deploy` and log how long it took. Raises ScheduleDeployError if it fails or times out."""
    started_at = time.monotonic()
    forwarder = _ModalDeployOutputForwarder(started_at=started_at)
    with ConcurrencyGroup(name=f"modal-deploy-{trigger_name}") as cg:
        result = cg.run_process_to_completion(
            command,
            timeout=timeout_seconds,
            env=env,
            is_checked_after=False,
            on_output=forwarder.forward,
        )
    elapsed_seconds = time.monotonic() - started_at
    if result.is_timed_out:
        raise ScheduleDeployError(
            f"`modal deploy` of schedule '{trigger_name}' did not finish within {timeout_seconds:.0f}s and was stopped. "
            "See output above for how far it got."
        )
    if result.returncode != 0:
        raise ScheduleDeployError(
            f"Failed to deploy schedule '{trigger_name}' to Modal "
            f"(exit code {result.returncode} after {elapsed_seconds:.1f}s). See output above for details."
        )
    logger.info("Finished `modal deploy` in {:.1f}s", elapsed_seconds)


def _describe_directory_size(directory: Path) -> str:
    """Summarize the files under ``directory``, e.g. ``653.0 MB in 12345 files``."""
    files = [path for path in directory.rglob("*") if not path.is_dir()]
    return f"{format_size(sum(path.lstat().st_size for path in files))} in {len(files)} files"


@pure
def get_modal_app_name(trigger_name: str) -> str:
    return f"mngr-schedule-{trigger_name}"


@pure
def _resolve_timezone_from_paths(
    etc_timezone_path: Path,
    etc_localtime_path: Path,
) -> str:
    """Resolve the IANA timezone name from filesystem paths."""
    if etc_timezone_path.exists():
        name = etc_timezone_path.read_text().strip()
        if name:
            return name

    if etc_localtime_path.is_symlink():
        target = str(etc_localtime_path.resolve())
        if "zoneinfo/" in target:
            return target.split("zoneinfo/")[-1]

    return _FALLBACK_TIMEZONE


def detect_local_timezone() -> str:
    """Detect the user's local IANA timezone name (e.g. 'America/Los_Angeles')."""
    return _resolve_timezone_from_paths(
        etc_timezone_path=Path("/etc/timezone"),
        etc_localtime_path=Path("/etc/localtime"),
    )


def resolve_cron_timezone(requested_timezone: str | None) -> str:
    """Resolve the IANA timezone the cron schedule is interpreted in.

    When ``requested_timezone`` is given, validate that it names a real IANA
    zone and use it -- so the schedule fires at the same wall-clock time no
    matter which machine deployed it. When it is ``None``, fall back to the
    deploy machine's local timezone (the historical behavior), which makes the
    fire time depend on where the deploy ran from.

    Raises ScheduleDeployError if ``requested_timezone`` is not a known zone.
    """
    if requested_timezone is None:
        return detect_local_timezone()
    try:
        ZoneInfo(requested_timezone)
    except (ZoneInfoNotFoundError, ValueError) as e:
        raise ScheduleDeployError(
            f"Invalid timezone {requested_timezone!r}: not a known IANA timezone name "
            "(e.g. 'America/Los_Angeles', 'UTC')."
        ) from e
    return requested_timezone


def get_repo_root() -> Path:
    """Find the git repository root directory.

    Raises ScheduleDeployError if not inside a git repository.
    """
    repo_root, error = _try_get_repo_root_with_error()
    if repo_root is None:
        base_message = "Could not find git repository root. Must be run from within a git repository."
        # `error` is guaranteed to be a str when `repo_root` is None -- see
        # _try_get_repo_root_with_error's contract. An empty string just
        # means git ran but produced no stderr, which still warrants its
        # own distinct message for triage.
        if error:
            raise ScheduleDeployError(f"{base_message} git stderr: {error}")
        raise ScheduleDeployError(f"{base_message} git ran but produced no stderr.")
    return repo_root


def try_get_repo_root() -> Path | None:
    """Try to find the git repository root directory.

    Returns the repo root Path if inside a git repo, or None if not.
    """
    return _try_get_repo_root_with_error()[0]


def _try_get_repo_root_with_error() -> tuple[Path | None, str | None]:
    """Internal: like try_get_repo_root but also returns git stderr on failure.

    On success returns ``(repo_root, None)``; on failure returns
    ``(None, result.stderr.strip())`` where the stderr string may be empty.
    The second tuple element is therefore always a ``str`` whenever the
    first is ``None`` -- callers that see ``repo_root is None`` can treat
    ``error`` as a plain (possibly empty) stderr string.
    """
    with ConcurrencyGroup(name="git-toplevel") as cg:
        result = cg.run_process_to_completion(
            ["git", "rev-parse", "--show-toplevel"],
            is_checked_after=False,
        )
    if result.returncode != 0:
        return None, result.stderr.strip()
    return Path(result.stdout.strip()), None


def _ensure_modal_environment(environment_name: str) -> None:
    """Ensure a Modal environment exists, creating it if necessary."""
    with ConcurrencyGroup(name="modal-env-create") as cg:
        result = cg.run_process_to_completion(
            ["uv", "run", "modal", "environment", "create", environment_name],
            is_checked_after=False,
        )
    # Exit code 0 = created. Non-zero with "same name" = already exists (OK).
    if result.returncode != 0 and "same name" not in result.stderr:
        raise ScheduleDeployError(
            f"Failed to create Modal environment '{environment_name}': {result.stderr.strip()}"
        ) from None


def package_repo_at_commit(commit_hash: str, dest_dir: Path, repo_root: Path) -> None:
    """Package the repo at a specific commit into a tarball using make_tar_of_repo.sh.

    The script creates <dest_dir>/current.tar.gz containing the repo at the specified commit.
    Raises ScheduleDeployError if packaging fails.
    """
    script_path = repo_root / "scripts" / "make_tar_of_repo.sh"
    if not script_path.exists():
        raise ScheduleDeployError(f"Packaging script not found at {script_path}") from None

    dest_dir.mkdir(parents=True, exist_ok=True)

    with ConcurrencyGroup(name="package-repo") as cg:
        result = cg.run_process_to_completion(
            ["bash", str(script_path), commit_hash, str(dest_dir)],
            is_checked_after=False,
            cwd=repo_root,
        )
    if result.returncode != 0:
        raise ScheduleDeployError(
            f"Failed to package repo at commit {commit_hash}: {(result.stdout + result.stderr).strip()}"
        ) from None


def export_repo_tree_at_commit(commit_hash: str, dest_dir: Path, repo_root: Path) -> None:
    """Replace dest_dir with the files tracked at a commit, without the repo's git history.

    Raises ScheduleDeployError if the export fails.
    """
    if dest_dir.exists():
        shutil.rmtree(dest_dir)
    dest_dir.mkdir(parents=True)

    with tempfile.TemporaryDirectory(prefix="mngr-schedule-export-") as archive_dir:
        archive_path = Path(archive_dir) / "tree.tar"
        with ConcurrencyGroup(name="export-repo-tree") as cg:
            result = cg.run_process_to_completion(
                ["git", "archive", "--format=tar", "-o", str(archive_path), commit_hash],
                is_checked_after=False,
                cwd=repo_root,
            )
        if result.returncode != 0:
            raise ScheduleDeployError(
                f"Failed to export repo at commit {commit_hash}: {(result.stdout + result.stderr).strip()}"
            )
        with tarfile.open(archive_path, "r:") as tf:
            tf.extractall(dest_dir, filter="data")


def package_directory_as_tarball(source_dir: Path, dest_dir: Path) -> None:
    """Package a directory into a tarball at dest_dir/current.tar.gz.

    Unlike package_repo_at_commit(), this does not use git and simply
    creates a tarball of the entire directory contents. Used for --full-copy
    mode where we want to capture the current working tree state without
    relying on git.

    Raises ScheduleDeployError if packaging fails.
    """
    dest_dir.mkdir(parents=True, exist_ok=True)

    with ConcurrencyGroup(name="package-directory") as cg:
        result = cg.run_process_to_completion(
            ["tar", "-czf", str(dest_dir / "current.tar.gz"), "-C", str(source_dir), "."],
            is_checked_after=False,
        )
    if result.returncode != 0:
        raise ScheduleDeployError(
            f"Failed to package directory {source_dir}: {(result.stdout + result.stderr).strip()}"
        ) from None


def unpack_current_tarball_in_place(dest_dir: Path) -> None:
    """Extract <dest_dir>/current.tar.gz into <dest_dir>, then delete the tarball + checkpoint markers.

    Producer-side extraction so the resulting directory is a real source tree:
    consumers (the shared mngr Dockerfile, offload, local docker builds) all see
    the same "context_dir is a real source tree" contract instead of needing a
    special-case extract block at the consumer end.
    """
    tarball = dest_dir / "current.tar.gz"
    if not tarball.exists():
        raise ScheduleDeployError(f"Expected tarball at {tarball}, but it was not found") from None
    with tarfile.open(tarball, "r:gz") as tf:
        tf.extractall(dest_dir, filter="data")
    tarball.unlink()
    for marker in dest_dir.glob("*.checkpoint"):
        marker.unlink()


def detect_mngr_install_mode() -> MngrInstallMode:
    """Detect how mngr-schedule is currently installed.

    Delegates to the shared detect_mngr_install_mode utility, but first
    verifies that mngr-schedule is installed (raising ScheduleDeployError
    if not).
    """
    try:
        importlib.metadata.distribution("imbue-mngr-schedule")
    except importlib.metadata.PackageNotFoundError:
        raise ScheduleDeployError(
            "imbue-mngr-schedule package is not installed. Cannot determine install mode."
        ) from None

    return _shared_detect_mngr_install_mode("imbue-mngr-schedule")


def resolve_mngr_install_mode(mode: MngrInstallMode) -> MngrInstallMode:
    """Resolve AUTO mode to a concrete install mode, or pass through others."""
    return _shared_resolve_mngr_install_mode(mode, "imbue-mngr-schedule")


def _get_mngr_schedule_source_dir() -> Path:
    """Get the source directory for an editable install of mngr-schedule.

    Returns the directory containing pyproject.toml for mngr-schedule.
    Raises ScheduleDeployError if it cannot be determined.
    """
    # In editable mode, the source files are at their original location.
    # We can find the package root by walking up from the plugin module file.
    plugin_file = Path(__file__).resolve()
    # __file__ is at: .../libs/mngr_schedule/imbue/mngr_schedule/implementations/modal/deploy.py
    # We need: .../libs/mngr_schedule/
    candidate = plugin_file.parent.parent.parent.parent.parent
    if (candidate / "pyproject.toml").exists():
        return candidate
    raise ScheduleDeployError(f"Could not find mngr-schedule source directory (tried {candidate})")


def _get_mngr_repo_root() -> Path:
    """Get the git repository root of the mngr monorepo.

    When mngr-schedule is installed in editable mode, this finds the git
    repository root by running git rev-parse from the mngr-schedule source
    directory.

    Raises ScheduleDeployError if the source directory cannot be found or
    is not in a git repository.
    """
    mngr_schedule_src = _get_mngr_schedule_source_dir()
    with ConcurrencyGroup(name="git-mngr-toplevel") as cg:
        result = cg.run_process_to_completion(
            ["git", "rev-parse", "--show-toplevel"],
            is_checked_after=False,
            cwd=mngr_schedule_src,
        )
    if result.returncode != 0:
        raise ScheduleDeployError(
            f"Could not find git repository root for mngr-schedule source at {mngr_schedule_src}: "
            f"{result.stderr.strip()}"
        ) from None
    return Path(result.stdout.strip())


def get_mngr_dockerfile_path(mode: MngrInstallMode) -> Path:
    """Get the path to the mngr Dockerfile based on the install mode.

    The Dockerfile is a packaged resource of imbue.mngr (imbue/mngr/resources/
    Dockerfile), so every mode resolves it from the package location via
    importlib.resources: for EDITABLE/SKIP installs that lands in the monorepo
    source tree, and for PACKAGE installs it lands in site-packages. Deriving
    the path from the package rather than the enclosing git root also works
    when the monorepo is vendored inside another git repository (where the git
    root is not the mngr checkout).
    """
    match mode:
        case MngrInstallMode.EDITABLE | MngrInstallMode.SKIP | MngrInstallMode.PACKAGE:
            resources_dir = importlib.resources.files(mngr_resources)
            dockerfile_resource = resources_dir / "Dockerfile"
            dockerfile_path = Path(str(dockerfile_resource))
            if not dockerfile_path.exists():
                raise ScheduleDeployError(
                    f"mngr Dockerfile not found at {dockerfile_path}. "
                    "The imbue.mngr package may be missing its resources."
                )
            return dockerfile_path
        case MngrInstallMode.AUTO:
            raise ScheduleDeployError("AUTO mode must be resolved before getting Dockerfile path.")
        case _ as unreachable:
            assert_never(unreachable)


@pure
def _build_package_mode_dockerfile(mngr_dockerfile_content: str) -> str:
    """Build a Dockerfile for PACKAGE mode from the mngr Dockerfile.

    Replaces the monorepo-specific installation steps (COPY, extraction,
    uv sync, uv tool install -- whether inline in the Dockerfile or
    encapsulated in scripts/post-source-setup.sh) with a pip install from
    PyPI. All preceding layers (system deps, uv, Claude Code) and any
    layers after the install section (e.g. CMD) are preserved.

    The mngr Dockerfile has a section that copies and extracts the monorepo
    tarball, syncs dependencies, and installs mngr as a tool. For PACKAGE
    mode, we replace that entire section with a simple pip install.
    """
    lines = mngr_dockerfile_content.splitlines()
    result_lines: list[str] = []
    is_in_install_section = False
    install_replacement_added = False

    for line in lines:
        stripped = line.strip()

        # Detect start of the mngr monorepo install section: the COPY instruction
        # that copies the build context (containing the monorepo tarball) into /code/
        if not is_in_install_section and stripped.startswith("COPY") and "/code" in stripped:
            is_in_install_section = True
            if not install_replacement_added:
                result_lines.append("")
                result_lines.append("# Install mngr from PyPI (PACKAGE mode)")
                result_lines.append("RUN uv pip install --system imbue-mngr imbue-mngr-schedule")
                install_replacement_added = True
            continue

        # Skip lines until we pass the last monorepo-specific install command.
        # Two Dockerfile shapes are supported:
        #   - Legacy: install commands inline in the Dockerfile, ended by a
        #     `RUN ... uv tool install ...` line.
        #   - Current: install commands consolidated into
        #     scripts/post-source-setup.sh, called via a single
        #     `RUN bash scripts/post-source-setup.sh` line.
        # Either sentinel ends the install section.
        if is_in_install_section:
            if stripped.startswith("RUN") and (
                "uv tool install" in stripped or "scripts/post-source-setup.sh" in stripped
            ):
                is_in_install_section = False
                continue
            # Also skip WORKDIR, RUN uv sync, the tarball extraction lines,
            # and the comment block above the post-source-setup.sh RUN.
            continue

        result_lines.append(line)

    if is_in_install_section:
        raise ScheduleDeployError(
            "Failed to generate PACKAGE mode Dockerfile: could not find the end of the monorepo "
            "install section (expected a 'RUN uv tool install ...' line, or a "
            "'RUN bash scripts/post-source-setup.sh' line, after 'COPY . /code/'). "
            "The mngr Dockerfile structure may have changed."
        )

    return "\n".join(result_lines) + "\n"


class MngrImageLayerPlan(FrozenModel):
    """The cron runner's mngr image as the mngr Dockerfile's layer plan and the key its base layer carries."""

    base_layer_refresh_key: NonEmptyStr = Field(
        description="Built into the base layer, so every layer rebuilds when it changes, e.g. `2026-12`"
    )
    dockerfile_layers: DockerfileLayerPlan = Field(
        description="The mngr Dockerfile's base image and instruction batches"
    )


def plan_mngr_image_layers(dockerfile_contents: str, deploy_started_at: datetime) -> MngrImageLayerPlan:
    """Plan the mngr image's layers, keying its base layer by the deploy's UTC start time."""
    return MngrImageLayerPlan(
        base_layer_refresh_key=NonEmptyStr(
            deploy_started_at.astimezone(timezone.utc).strftime(_BASE_LAYER_REFRESH_KEY_FORMAT)
        ),
        dockerfile_layers=plan_dockerfile_layers(dockerfile_contents),
    )


def parse_upload_spec(spec: str) -> tuple[Path, str]:
    """Parse an upload spec in SOURCE:DEST format.

    Raises ValueError if the spec is malformed or the source does not exist.
    """
    if ":" not in spec:
        raise UploadSpecError(f"Upload spec must be in SOURCE:DEST format, got: {spec}")
    source_str, dest = spec.split(":", 1)
    source_path = Path(source_str)
    if not source_path.exists():
        raise UploadSpecError(f"Upload source does not exist: {source_str}")
    if dest.startswith("/"):
        raise UploadSpecError(f"Upload destination must be relative or start with '~', got: {dest}")
    return source_path, dest


def _collect_deploy_files(
    mngr_ctx: MngrContext,
    repo_root: Path,
    include_user_settings: bool = True,
    include_project_settings: bool = True,
) -> dict[Path, Path | str]:
    """Collect all files for deployment by calling the get_files_for_deploy hook.

    Delegates to the shared collect_deploy_files utility in core mngr.
    Catches MngrError (from absolute path validation) and re-raises as
    ScheduleDeployError for backward compatibility.
    """
    try:
        return collect_deploy_files(
            mngr_ctx=mngr_ctx,
            repo_root=repo_root,
            include_user_settings=include_user_settings,
            include_project_settings=include_project_settings,
        )
    except MngrError as e:
        raise ScheduleDeployError(str(e)) from e


def stage_deploy_files(
    staging_dir: Path,
    mngr_ctx: MngrContext,
    repo_root: Path,
    include_user_settings: bool = True,
    include_project_settings: bool = True,
    pass_env: Sequence[str] = (),
    env_files: Sequence[Path] = (),
    uploads: Sequence[tuple[Path, str]] = (),
) -> None:
    """Stage files for deployment into a directory for baking into the Modal image.

    Collects files from all plugins via the get_files_for_deploy hook and stages
    them into a directory structure that mirrors their destination layout:

    - Paths starting with "~" are user home files, placed under "home/" with
      the "~/" prefix stripped (e.g. "~/.claude.json" -> "home/.claude.json").
    - Relative paths (no "~" prefix) are project files, placed under "project/"
      (e.g. "config/settings.toml" -> "project/config/settings.toml").

    These are then baked into their final locations during the image build via
    dockerfile_commands (home/ -> $HOME, project/ -> WORKDIR).

    Also consolidates environment variables from multiple sources into a single
    secrets/.env file, and stages any user-specified uploads.

    Stages:
    - home/: Files destined for the user's home directory
    - project/: Files destined for the project working directory
    - secrets/.env: Consolidated environment variables from all sources
    """
    # Wipe and recreate the staging dir so stale files from previous builds
    # (including read-only git objects) don't block the new copy.
    if staging_dir.exists():
        shutil.rmtree(staging_dir)
    staging_dir.mkdir(parents=True, exist_ok=True)

    # Collect files from all plugins via the hook
    deploy_files = _collect_deploy_files(
        mngr_ctx,
        repo_root,
        include_user_settings=include_user_settings,
        include_project_settings=include_project_settings,
    )

    # Create both staging subdirectories unconditionally. We no longer need
    # placeholder files: cron_runner's dockerfile commands guard the cp with
    # `if [ -d /staging/{home,project} ]`, so it's fine if Modal's
    # add_local_dir(copy=True) omits the dir when it's empty. Touching a
    # placeholder previously polluted /code/project with a .keep file and
    # tripped headless agents' ensure-clean check.
    home_dir = staging_dir / "home"
    home_dir.mkdir(exist_ok=True)
    project_dir = staging_dir / "project"
    project_dir.mkdir(exist_ok=True)

    def resolve_staged_path(dest_str: str) -> Path:
        """Resolve a destination string to a staged path under home/ or project/."""
        if dest_str.startswith("~"):
            return home_dir / dest_str.removeprefix("~/")
        return project_dir / dest_str

    for dest_path, source in deploy_files.items():
        staged_path = resolve_staged_path(str(dest_path))
        staged_path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(source, Path):
            shutil.copy2(source, staged_path)
        else:
            staged_path.write_text(source)

    if deploy_files:
        logger.info("Staged {} deploy files from plugins", len(deploy_files))

    # Stage user-specified uploads
    for source_path, dest in uploads:
        staged_path = resolve_staged_path(str(dest))
        staged_path.parent.mkdir(parents=True, exist_ok=True)
        if source_path.is_dir():
            shutil.copytree(source_path, staged_path, dirs_exist_ok=True)
        else:
            shutil.copy2(source_path, staged_path)
        logger.debug("Staged upload {} -> {}", source_path, dest)

    if uploads:
        logger.info("Staged {} user-specified uploads", len(uploads))

    # Consolidate environment variables from all sources into a single .env file.
    # Precedence (lowest to highest): --env-file < --pass-env < plugin env vars
    secrets_dir = staging_dir / "secrets"
    secrets_dir.mkdir(exist_ok=True)
    _stage_consolidated_env(secrets_dir, mngr_ctx=mngr_ctx, pass_env=pass_env, env_files=env_files)


@pure
def _format_env_line(key: str, value: str) -> str:
    """Format a key-value pair as a dotenv line with double-quoted value.

    Double-quoting preserves values that would otherwise be misinterpreted
    by dotenv parsers (e.g. values containing ' # ' are treated as inline
    comments when unquoted). Backslashes and double quotes within the value
    are escaped so they survive a round-trip through dotenv_values().
    """
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'{key}="{escaped}"'


def _stage_consolidated_env(
    secrets_dir: Path,
    mngr_ctx: MngrContext,
    pass_env: Sequence[str] = (),
    env_files: Sequence[Path] = (),
) -> None:
    """Consolidate env vars from multiple sources into secrets/.env.

    Sources are merged in order of increasing precedence:
    1. User-specified --env-file entries (in order)
    2. User-specified --pass-env variables from the current process environment
    3. Plugin mutations via the modify_env_vars_for_deploy hook
    """
    env_dict: dict[str, str] = {}

    # 1. User-specified env files (parsed with dotenv for correct handling
    # of quoting, comments, 'export' prefix, etc.)
    for env_file_path in env_files:
        parsed = dotenv_values(env_file_path)
        for key, value in parsed.items():
            if value is not None:
                env_dict[key] = value
        logger.info("Including env file {}", env_file_path)

    # 2. Pass-through env vars from current process (highest user precedence,
    # overrides env file values)
    for var_name in pass_env:
        value = os.environ.get(var_name)
        if value is not None:
            env_dict[var_name] = value
            logger.debug("Passing through env var {}", var_name)
        else:
            logger.warning("Environment variable '{}' not set in current environment, skipping", var_name)

    # 3. Let plugins mutate the env dict (highest precedence)
    pre_plugin_keys = set(env_dict)
    mngr_ctx.pm.hook.modify_env_vars_for_deploy(mngr_ctx=mngr_ctx, env_vars=env_dict)
    post_plugin_keys = set(env_dict)
    added = post_plugin_keys - pre_plugin_keys
    removed = pre_plugin_keys - post_plugin_keys
    if added or removed:
        logger.info("Plugins modified env vars (added: {}, removed: {})", len(added), len(removed))

    if env_dict:
        final_lines = [_format_env_line(key, value) for key, value in env_dict.items()]
        (secrets_dir / ".env").write_text("\n".join(final_lines) + "\n")
        logger.info("Staged consolidated env file with {} variable entries", len(env_dict))
        # also write to json so it's easier for us to load from the modal function:
        (secrets_dir / "env.json").write_text(json.dumps({key: str(value) for key, value in env_dict.items()}))


@pure
def build_deploy_config(
    app_name: str,
    trigger: ScheduleTriggerDefinition,
    cron_schedule: str,
    cron_timezone: str,
    target_repo_path: str,
    auto_merge_branch: str | None,
) -> dict[str, Any]:
    """Build the deploy configuration dict that gets baked into the Modal image."""
    return {
        "app_name": app_name,
        "trigger": json.loads(trigger.model_dump_json()),
        "cron_schedule": cron_schedule,
        "cron_timezone": cron_timezone,
        "target_repo_path": target_repo_path,
        "auto_merge_branch": auto_merge_branch,
    }


def _save_schedule_creation_record(
    record: ModalScheduleCreationRecord,
    provider: ModalProviderInstance,
) -> None:
    """Save a schedule creation record to the provider's state volume."""
    volume = provider.get_state_volume()
    path = f"{_SCHEDULE_RECORDS_PREFIX}/{record.trigger.name}.json"
    data = record.model_dump_json(indent=2).encode("utf-8")
    volume.write_files({path: data})
    logger.debug("Saved schedule creation record to {}", path)


def get_modal_schedule_creation_record(
    provider: ModalProviderInstance,
    trigger_name: str,
) -> ModalScheduleCreationRecord | None:
    """Read a single schedule creation record by trigger name from the state volume.

    Returns None if the record does not exist, is unreadable, or is invalid.
    """
    volume = provider.get_state_volume()
    file_path = f"{_SCHEDULE_RECORDS_PREFIX}/{trigger_name}.json"
    try:
        data = volume.read_file(file_path)
    except (modal.exception.NotFoundError, FileNotFoundError, OSError) as exc:
        logger.debug("Schedule record not found at {}: {}", file_path, exc)
        return None
    try:
        return ModalScheduleCreationRecord.model_validate_json(data)
    except (ValidationError, ValueError) as exc:
        logger.warning("Invalid schedule record at {}: {}", file_path, exc)
        return None


def invoke_modal_trigger_function(record: ModalScheduleCreationRecord) -> str:
    """Invoke the deployed modal function for a trigger.

    Calls modal.Function.from_name() to look up the deployed function and
    invokes it remotely. Returns the captured stdout of the mngr command
    that the runner executed, extracted from the structured result dict
    (shape: {"status": ..., "output": <str>, ...}).

    Raises MngrError if the function is not found or the invocation fails,
    or if the result shape is not the expected dict-with-output.
    """
    try:
        fn = modal.Function.from_name(
            record.app_name,
            "run_scheduled_trigger",
            environment_name=record.environment,
        )
        result = fn.remote()
    except modal.exception.NotFoundError:
        raise MngrError(
            f"Modal function not found (app: {record.app_name}, env: {record.environment}). "
            "The trigger may need to be re-deployed with 'mngr schedule add'."
        ) from None
    except modal.exception.Error as exc:
        raise MngrError(f"Modal invocation failed: {exc}") from None

    if not isinstance(result, dict):
        raise MngrError(
            f"run_scheduled_trigger returned unexpected type {type(result).__name__}; "
            "expected a dict with an 'output' field."
        )
    output = result.get("output")
    if not isinstance(output, str):
        raise MngrError(
            f"run_scheduled_trigger result missing string 'output' field (got {type(output).__name__}). "
            "The trigger may need to be re-deployed with 'mngr schedule add'."
        )
    return output


def remove_modal_schedule(
    provider: ModalProviderInstance,
    trigger_name: str,
) -> None:
    """Remove a modal scheduled trigger.

    Idempotent: missing artifacts are logged as warnings, not errors.
    Cleans up in order:
    1. Stop the Modal app (via modal CLI -- no Python SDK method exists)
    2. Delete the creation record from the state volume
    """
    app_name = get_modal_app_name(trigger_name)
    environment_name = provider.environment_name

    # 1. Stop the Modal app
    # First find the app ID by listing apps and matching the description
    with ConcurrencyGroup(name=f"modal-app-list-{trigger_name}") as cg:
        list_result = cg.run_process_to_completion(
            ["uv", "run", "modal", "app", "list", "--json", "--env", environment_name],
            is_checked_after=False,
            timeout=30.0,
        )

    if list_result.returncode == 0:
        # Intentionally unguarded: a malformed JSON response from `modal app
        # list --json` is rare enough that crashing here is preferable to a
        # guard that would have to decide whether to treat it as "list
        # failed" or "no apps" (see the reverted commits 51151b405 and
        # 4212dadde for why that branching is not obviously correct).
        apps = parse_modal_app_listings(json.loads(list_result.stdout))
        app_id = next((app.app_id for app in apps if app.description == app_name), None)

        if app_id is not None:
            with ConcurrencyGroup(name=f"modal-app-stop-{trigger_name}") as cg:
                stop_result = cg.run_process_to_completion(
                    # --yes: newer Modal CLIs prompt to confirm `app stop` and
                    # abort with "no interactive terminal detected" when run
                    # non-interactively (e.g. from a deploy script).
                    ["uv", "run", "modal", "app", "stop", app_id, "--env", environment_name, "--yes"],
                    is_checked_after=False,
                    timeout=30.0,
                )
            if stop_result.returncode == 0:
                logger.info("Stopped Modal app '{}' (id: {})", app_name, app_id)
            else:
                logger.warning("Failed to stop Modal app '{}': {}", app_name, stop_result.stderr)
        else:
            logger.warning("Modal app '{}' not found in environment '{}'", app_name, environment_name)
    else:
        logger.warning("Failed to list Modal apps: {}", list_result.stderr)

    # 2. Delete the creation record from the state volume
    volume = provider.get_state_volume()
    record_path = f"{_SCHEDULE_RECORDS_PREFIX}/{trigger_name}.json"
    try:
        volume.remove_file(record_path)
        logger.info("Removed creation record from state volume: {}", record_path)
    except (modal.exception.NotFoundError, FileNotFoundError):
        logger.warning("Creation record not found on state volume: {}", record_path)
    except OSError as exc:
        logger.warning("Failed to remove creation record {}: {}", record_path, exc)


def list_schedule_creation_records(
    provider: ModalProviderInstance,
) -> list[ModalScheduleCreationRecord]:
    """Read all schedule creation records from the provider's state volume.

    Returns an empty list if no schedules directory exists on the volume.
    """
    volume = provider.get_state_volume()

    try:
        entries = volume.listdir(_SCHEDULE_RECORDS_PREFIX)
    except (modal.exception.NotFoundError, FileNotFoundError):
        return []

    # Sort so the returned records are ordered deterministically regardless
    # of the volume's listing order.
    entries = sorted(entries, key=lambda e: e.path)
    records: list[ModalScheduleCreationRecord] = []
    for entry in entries:
        if not entry.path.endswith(".json"):
            continue
        # entry.path from volume.listdir() is relative to the volume root,
        # not relative to the listdir prefix, so don't prepend the prefix again.
        file_path = entry.path
        try:
            data = volume.read_file(file_path)
        except (modal.exception.NotFoundError, FileNotFoundError, OSError) as exc:
            logger.warning("Skipped unreadable schedule record at {}: {}", file_path, exc)
            continue
        try:
            record = ModalScheduleCreationRecord.model_validate_json(data)
        except (ValidationError, ValueError) as exc:
            logger.warning("Skipped invalid schedule record at {}: {}", file_path, exc)
            continue
        records.append(record)
    return records


@pure
def _build_full_commandline(sys_argv: list[str]) -> str:
    """Reconstruct the full command line from sys.argv with proper shell escaping."""
    return shlex.join(sys_argv)


def resolve_commit_hash_for_deploy(commit_hash_file: Path, repo_root: Path) -> str:
    if commit_hash_file.exists():
        cached_hash = commit_hash_file.read_text().strip()
        if cached_hash:
            logger.info("Using cached commit hash: {}", cached_hash)
            return cached_hash

    # Resolve HEAD to full SHA
    commit_hash = resolve_git_ref("HEAD", cwd=repo_root)

    # Verify the branch is pushed before caching
    ensure_current_branch_is_pushed(cwd=repo_root)

    # Cache for future builds
    commit_hash_file.write_text(commit_hash)

    raise UserInputError(
        "No cached commit was found, so created one. See output of git diff, add the file, commit, and try again"
    )


def deploy_schedule(
    trigger: ScheduleTriggerDefinition,
    mngr_ctx: MngrContext,
    provider: ModalProviderInstance,
    verify_mode: VerifyMode = VerifyMode.NONE,
    sys_argv: list[str] | None = None,
    include_user_settings: bool = True,
    include_project_settings: bool = True,
    pass_env: Sequence[str] = (),
    env_files: Sequence[Path] = (),
    uploads: Sequence[tuple[Path, str]] = (),
    mngr_install_mode: MngrInstallMode = MngrInstallMode.AUTO,
    target_repo_path: str = _DEFAULT_TARGET_REPO_PATH,
    auto_merge_branch: str | None = None,
    is_full_copy: bool = False,
    requested_timezone: str | None = None,
) -> str:
    """Deploy a scheduled trigger to Modal, optionally verifying it works.

    The image is built in two stages:
    1. Base image: built from the mngr Dockerfile, which provides a complete
       environment with system deps, Python, uv, Claude Code, and mngr installed.
       For EDITABLE mode, the mngr monorepo's files at HEAD, without git history,
       are the build context.
       For PACKAGE mode, a modified Dockerfile installs mngr from PyPI instead.
    2. Target repo layer: the user's project is packaged as a tarball and
       extracted to target_repo_path (default /code/project), with WORKDIR set
       to that location.

    Code packaging modes (controlled by is_full_copy):
    - Incremental (default): resolves a cached git commit hash and packages
      the repo at that commit. Requires a git repo with a pushed branch.
    - Full copy (is_full_copy=True): packages the project at the current HEAD
      commit (if in a git repo, which excludes gitignored files like venvs)
      or tarballs the entire directory (if not in a git repo). Skips the
      incremental caching and branch-push validation.

    Full deployment flow:
    1. Find project root (git root, or cwd for full-copy outside a git repo)
    2. Resolve mngr install mode (auto-detect if needed)
    3. Package target repo (incremental: via git commit, full-copy: entire directory)
    4. Prepare the mngr base image's build context (EDITABLE: export the monorepo's files,
       PACKAGE: modified Dockerfile) and write its image layer plan
    5. Stage deploy files (collected from plugins via hook) and env vars
    6. Write deploy config as a single JSON file
    7. Run modal deploy cron_runner.py with --env for the correct Modal environment
    8. If verify_mode is not NONE, invoke the function once via modal run to verify
    9. Save creation record to the provider's state volume
    10. Return the Modal app name

    Raises ScheduleDeployError if any step fails.
    """
    deploy_started_at = time.monotonic()
    deploy_started_at_utc = datetime.now(timezone.utc)
    # FIXME: we really should have a source repo path in the CLI that is passed through into here (not just assuming it is the current directory), eg, these defaults should happen at a higher level
    # Resolve the project root directory.
    # In full-copy mode, fall back to cwd if not in a git repo.
    if is_full_copy:
        maybe_git_root = try_get_repo_root()
        repo_root = maybe_git_root or Path.cwd()
    else:
        maybe_git_root = get_repo_root()
        repo_root = maybe_git_root

    app_name = get_modal_app_name(trigger.name)
    cron_timezone = resolve_cron_timezone(requested_timezone)
    modal_env_name = provider.environment_name

    repo_root_hash = hashlib.md5(str(repo_root.absolute()).encode("utf-8")).hexdigest()
    deploy_build_path = Path(os.path.expanduser(mngr_ctx.config.default_host_dir)) / "build" / repo_root_hash
    deploy_build_path.mkdir(parents=True, exist_ok=True)

    # Resolve mngr install mode (auto-detect if needed)
    resolved_install_mode = resolve_mngr_install_mode(mngr_install_mode)
    logger.info("mngr install mode: {}", resolved_install_mode.value.lower())

    logger.info("Deploying schedule '{}' (app: {}, env: {})", trigger.name, app_name, modal_env_name)

    # Resolve and package the target repo
    target_repo_dir: Path | None = deploy_build_path / "target_repo"
    target_packaging_started_at = time.monotonic()

    # FIXME: obviously full copy should be the default, please adjust CLI, docs, and code to account for that
    if is_full_copy:
        # Full-copy mode: skip the incremental caching and branch-push validation.
        # If in a git repo, export at current HEAD (excludes gitignored files like
        # venvs and node_modules). Otherwise, tar the whole directory.
        if maybe_git_root is not None:
            # FIXME: we should just complain for now (raise an exception) if the git repo is not completely clean (no uncommitted or untracked changes)
            head_hash = resolve_git_ref("HEAD", cwd=repo_root)
            trigger = trigger.model_copy(update={"git_image_hash": head_hash})
            logger.info("Full-copy from git repo at HEAD ({})", head_hash)
            with info_span("Packaging repo at HEAD {} (full copy)", head_hash):
                package_repo_at_commit(head_hash, target_repo_dir, repo_root)
        else:
            logger.info("Full-copy from non-git directory {}", repo_root)
            with info_span("Packaging project directory (full copy)"):
                package_directory_as_tarball(repo_root, target_repo_dir)
    else:
        # Incremental mode: resolve commit hash and package via git.
        commit_hash = resolve_commit_hash_for_deploy(repo_root / ".mngr" / "image_commit_hash", repo_root)
        trigger = trigger.model_copy(update={"git_image_hash": commit_hash})
        logger.info("Using commit {} for target repo packaging", commit_hash)
        with info_span("Packaging target repo at commit {}", commit_hash):
            package_repo_at_commit(commit_hash, target_repo_dir, repo_root)

    target_tarball = target_repo_dir / "current.tar.gz"
    if not target_tarball.exists():
        raise ScheduleDeployError(
            f"Expected tarball at {target_tarball} after packaging target repo, but it was not found"
        ) from None
    logger.info(
        "Packaged target repo in {:.1f}s: {} tarball",
        time.monotonic() - target_packaging_started_at,
        format_size(target_tarball.stat().st_size),
    )

    # Ensure the Modal environment exists (modal deploy does not auto-create it)
    environment_started_at = time.monotonic()
    _ensure_modal_environment(modal_env_name)
    logger.info(
        "Ensured Modal environment '{}' exists in {:.1f}s", modal_env_name, time.monotonic() - environment_started_at
    )

    # Build the mngr base image context
    # For EDITABLE: export the mngr monorepo's files at HEAD as the build context for the mngr Dockerfile.
    # For PACKAGE: use a modified Dockerfile that installs mngr from PyPI (no monorepo needed).
    mngr_dockerfile_path = get_mngr_dockerfile_path(resolved_install_mode)

    # Stage deploy files (collected from plugins via hook)
    staging_dir = deploy_build_path / "staging"
    staging_started_at = time.monotonic()
    with log_span("Staging deploy files"):
        stage_deploy_files(
            staging_dir,
            mngr_ctx,
            repo_root,
            include_user_settings=include_user_settings,
            include_project_settings=include_project_settings,
            pass_env=pass_env,
            env_files=env_files,
            uploads=uploads,
        )
    logger.info("Staged deploy files in {:.1f}s", time.monotonic() - staging_started_at)

    mngr_build_dir = deploy_build_path / "mngr_build"
    mngr_build_dir.mkdir(parents=True, exist_ok=True)
    build_context_started_at = time.monotonic()

    match resolved_install_mode:
        case MngrInstallMode.SKIP:
            effective_dockerfile_path = mngr_dockerfile_path
            mngr_build_dir = target_repo_dir
            target_repo_dir = None
            # The shared mngr Dockerfile expects context_dir to be a real source
            # tree. package_repo_at_commit produced current.tar.gz; unpack here
            # so the consumer side stays uniform with offload + local docker.
            unpack_current_tarball_in_place(mngr_build_dir)
        case MngrInstallMode.EDITABLE:
            mngr_repo_root = _get_mngr_repo_root()
            mngr_head_commit = resolve_git_ref("HEAD", cwd=mngr_repo_root)
            with info_span("Exporting mngr monorepo files at commit {}", mngr_head_commit):
                export_repo_tree_at_commit(mngr_head_commit, mngr_build_dir, mngr_repo_root)
            effective_dockerfile_path = mngr_dockerfile_path
        case MngrInstallMode.PACKAGE:
            # Generate a modified Dockerfile that installs mngr from PyPI
            mngr_dockerfile_content = mngr_dockerfile_path.read_text()
            package_mode_content = _build_package_mode_dockerfile(mngr_dockerfile_content)
            effective_dockerfile_path = mngr_build_dir / "Dockerfile.package"
            effective_dockerfile_path.write_text(package_mode_content)
            logger.info("Generated PACKAGE mode Dockerfile at {}", effective_dockerfile_path)
        case MngrInstallMode.AUTO:
            raise ScheduleDeployError(
                "MngrInstallMode.AUTO should have been resolved before reaching this point. "
                "Call resolve_mngr_install_mode() first."
            )
        case _ as unreachable:
            assert_never(unreachable)
    logger.info(
        "Prepared mngr build context in {:.1f}s: {}",
        time.monotonic() - build_context_started_at,
        _describe_directory_size(mngr_build_dir),
    )

    # Validate that GH_TOKEN will be available at runtime when auto-merge is enabled.
    # It must be present either in the consolidated env (via --pass-env or --env-file)
    # or already staged into the secrets directory.
    if auto_merge_branch is not None:
        secrets_env_path = staging_dir / "secrets" / "env.json"
        has_gh_token = False
        if secrets_env_path.exists():
            staged_env = json.loads(secrets_env_path.read_text())
            has_gh_token = "GH_TOKEN" in staged_env
        if not has_gh_token:
            raise ScheduleDeployError(
                "Auto-merge is enabled but no GH_TOKEN was found in the deployed "
                "environment. Pass it via --pass-env GH_TOKEN or include it in an --env-file."
            )

    # Plan the image layers the cron runner builds
    mngr_image_layers_path = deploy_build_path / "mngr_image_layers.json"
    mngr_image_layers_path.write_text(
        plan_mngr_image_layers(effective_dockerfile_path.read_text(), deploy_started_at_utc).model_dump_json()
    )

    # Write deploy config as a single JSON file into the staging dir
    deploy_config = build_deploy_config(
        app_name=app_name,
        trigger=trigger,
        cron_schedule=trigger.schedule_cron,
        cron_timezone=cron_timezone,
        target_repo_path=target_repo_path,
        auto_merge_branch=auto_merge_branch,
    )
    deploy_config_json = json.dumps(deploy_config)
    (staging_dir / "deploy_config.json").write_text(deploy_config_json)

    # Build env vars: deploy config as single JSON + local-only paths for image building
    env = os.environ.copy()
    env["SCHEDULE_DEPLOY_CONFIG"] = deploy_config_json
    env["SCHEDULE_BUILD_CONTEXT_DIR"] = str(mngr_build_dir)
    env["SCHEDULE_STAGING_DIR"] = str(staging_dir)
    env["SCHEDULE_MNGR_IMAGE_LAYERS"] = str(mngr_image_layers_path)
    if target_repo_dir:
        env["SCHEDULE_TARGET_REPO_DIR"] = str(target_repo_dir)

    cron_runner_path = Path(__file__).parent / "cron_runner.py"
    cmd = ["uv", "run", "modal", "deploy", "--env", modal_env_name, str(cron_runner_path)]

    with info_span("Deploying to Modal as app '{}' in env '{}'", app_name, modal_env_name):
        _run_modal_deploy(cmd, env, trigger.name, _MODAL_DEPLOY_TIMEOUT_SECONDS)

    logger.info(
        "Schedule '{}' deployed to Modal app '{}' in {:.1f}s",
        trigger.name,
        app_name,
        time.monotonic() - deploy_started_at,
    )

    # FIXME: split this verification logic out and up a layer, this function is already more complicated than necessary
    # Post-deploy verification (must happen while temp dir is still alive).
    # The runner does the real verify work inside the container and reports
    # back via a sentinel line; this side just streams logs and interprets
    # the result.
    if verify_mode != VerifyMode.NONE:
        with log_span("Verifying deployment of schedule '{}'", trigger.name):
            verify_schedule_deployment(
                trigger_name=trigger.name,
                modal_env_name=modal_env_name,
                verify_mode=verify_mode,
                env=env,
                cron_runner_path=cron_runner_path,
            )

    # Save the creation record to the provider's state volume.
    # This is best-effort: the deploy already succeeded, so a failure here
    # should not cause the command to report failure.
    effective_sys_argv = sys_argv if sys_argv is not None else []
    with log_span("Saving schedule creation record"):
        creation_record = ModalScheduleCreationRecord(
            trigger=trigger,
            full_commandline=_build_full_commandline(effective_sys_argv),
            hostname=platform.node(),
            working_directory=str(Path.cwd()),
            mngr_git_hash=get_current_mngr_git_hash(),
            created_at=datetime.now(timezone.utc),
            app_name=app_name,
            environment=modal_env_name,
        )
        try:
            _save_schedule_creation_record(creation_record, provider)
        except (modal.exception.Error, OSError) as exc:
            logger.warning(
                "Schedule '{}' was deployed successfully but failed to save creation record: {}",
                trigger.name,
                exc,
            )

    return app_name
