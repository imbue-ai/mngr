import copy
import fcntl
import functools
import json
import os
import re
import shutil
from collections.abc import Generator
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from typing import Final

from loguru import logger
from pydantic import Field

from imbue.concurrency_group.subprocess_utils import run_local_command_modern_version
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.pure import pure
from imbue.mngr.agents.upgrade import rebuild_hook_groups_keeping_other_entries
from imbue.mngr.errors import ConfigError
from imbue.mngr.errors import PluginMngrError
from imbue.mngr.hosts.background_tasks import BACKGROUND_TASK_DIR_NAME
from imbue.mngr.utils.file_utils import atomic_write


class ClaudeDirectoryNotTrustedError(ConfigError):
    """The source directory is not trusted in Claude's config.

    When creating worktrees, we copy trust settings from the source directory
    to the worktree in ~/.claude.json. If the source directory itself is not
    trusted, the worktree won't be either, so Claude Code will show a trust
    dialog on startup. When mngr then uses tmux send-keys to deliver the
    initial prompt, the keystrokes will instead accept the trust dialog and
    be consumed, and the intended message will be lost. Worse, this silently
    grants trust to a directory the user never explicitly approved.
    """

    def __init__(self, source_path: str) -> None:
        self.source_path = source_path
        super().__init__(
            f"Source directory {source_path} is not trusted by Claude Code. "
            "Run `mngr create` interactively (without --no-connect) to be prompted, "
            f"or run Claude Code manually in {source_path} and accept the trust dialog."
        )


class ClaudeEffortCalloutNotDismissedError(ConfigError):
    """The effort callout has not been dismissed in Claude's global config."""

    def __init__(self) -> None:
        super().__init__(
            "Claude Code's effort callout has not been dismissed in ~/.claude.json. "
            "Run `mngr create` interactively (without --no-connect) to be prompted, "
            "or run Claude Code manually and dismiss the callout."
        )


class ClaudeOnboardingNotCompletedError(ConfigError):
    """Claude Code onboarding has not been completed."""

    def __init__(self) -> None:
        super().__init__(
            "Claude Code onboarding has not been completed in ~/.claude.json. "
            "Run `mngr create` interactively (without --no-connect) to be prompted, "
            "or run Claude Code manually to complete onboarding."
        )


class ClaudeBypassPermissionsNotAcceptedError(ConfigError):
    """The dangerous-mode safety warning has not been dismissed."""

    def __init__(self) -> None:
        super().__init__(
            "Claude Code's dangerous-mode safety warning has not been dismissed in ~/.claude.json. "
            "Run `mngr create` interactively (without --no-connect) to be prompted, "
            "or run Claude Code manually and dismiss the warning."
        )


def get_claude_config_dir() -> Path:
    """Return the Claude Code config directory.

    Reads $CLAUDE_CONFIG_DIR if set, otherwise defaults to ~/.claude/.
    This returns the "current" config directory -- inside an mngr agent it
    points to the per-agent isolated config dir.
    """
    env_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    if env_dir:
        return Path(env_dir)
    return Path.home() / ".claude"


def get_user_claude_config_dir() -> Path:
    """Return the user-scope Claude Code config directory.

    Inside an mngr agent, $CLAUDE_CONFIG_DIR points to the agent's isolated
    config dir, but code that needs the user's original config (e.g. to copy
    credentials or settings) should call this function instead.

    Resolution order:
    1. $ORIGINAL_CLAUDE_CONFIG_DIR (set by mngr when creating agents), but
       only if that path actually exists as a directory on disk.
    2. Falls back to get_claude_config_dir() ($CLAUDE_CONFIG_DIR or ~/.claude/)

    The directory-existence check on $ORIGINAL_CLAUDE_CONFIG_DIR handles
    nested-sandbox scenarios (e.g. a Linux lima VM running on a macOS host):
    the env var is inherited from when the agent was first created on the
    host, so it points at a host path like /Users/<user>/.claude that does
    not exist inside the VM. Treating that as if the var were unset lets
    callers (most importantly the credentials provisioner) fall through to
    the per-agent CLAUDE_CONFIG_DIR, which is where the live credentials
    actually live in that scenario.
    """
    original = os.environ.get("ORIGINAL_CLAUDE_CONFIG_DIR")
    if original and Path(original).is_dir():
        return Path(original)
    return get_claude_config_dir()


def resolve_shared_claude_config_dir() -> Path:
    """Return $CLAUDE_CONFIG_DIR, falling back to ``~/.claude/`` when unset.

    Used by the shared (``isolate_local_config_dir=False``) mode of
    ``ClaudeAgentConfig`` where mngr delegates the claude config dir to whatever
    the user has in their shell env rather than provisioning a per-agent dir. The
    fallback to ``~/.claude/`` matches the directory claude itself picks when
    ``CLAUDE_CONFIG_DIR`` is unset. This resolves a *directory path* for mngr-side
    bookkeeping (e.g. locating shared session files); it is NOT what mngr exports
    into the agent's environment. Exporting ``CLAUDE_CONFIG_DIR=~/.claude`` is not
    equivalent to leaving it unset -- claude reads its global ``.claude.json`` from
    ``$CLAUDE_CONFIG_DIR/.claude.json`` when the var is set but from
    ``~/.claude.json`` when it is unset -- so ``modify_env_vars`` only propagates
    the var when the user's shell already had it set. The fallback path is shared
    (not per-agent), which is the whole point of the flag.
    """
    return get_claude_config_dir()


def find_user_config_in_unisolated_mode() -> Path:
    """Find the global ``.claude.json`` that claude reads in shared (non-isolated) mode.

    In shared mode (``isolate_local_config_dir=False``) mngr does not provision a
    per-agent config dir; the agent's claude reads the user's own global config.
    That file is ``$CLAUDE_CONFIG_DIR/.claude.json`` when the user's shell exports
    ``CLAUDE_CONFIG_DIR`` (the custom-dir convention) and ``~/.claude.json``
    otherwise (claude's default, beside ``~/.claude/``). This mirrors the directory
    resolution in ``resolve_shared_claude_config_dir`` and the ``CLAUDE_CONFIG_DIR``
    propagation in ``ClaudeAgent.modify_env_vars`` so that dialog-dismissal writes
    land in the same file the agent's claude will actually read.

    This differs from ``find_user_config_in_isolated_mode``, which keys off
    ``$ORIGINAL_CLAUDE_CONFIG_DIR`` (set only *inside* an agent) and is the right
    resolver for the isolated path; it would ignore a shared user's
    ``$CLAUDE_CONFIG_DIR`` and point at the wrong file.
    """
    env_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    if env_dir:
        return Path(env_dir) / ".claude.json"
    return Path.home() / ".claude.json"


def find_user_config_in_isolated_mode() -> Path:
    """Find the user-scope Claude config file (.claude.json).

    Returns the first candidate path that exists on disk. If none exist,
    returns the first candidate as the default creation path.

    Inside an mngr agent, $CLAUDE_CONFIG_DIR points to the agent's isolated
    config dir. This function looks for the *user's* original config instead.

    Candidate paths when $ORIGINAL_CLAUDE_CONFIG_DIR is set:
    1. $ORIGINAL_CLAUDE_CONFIG_DIR/.claude.json (custom CLAUDE_CONFIG_DIR convention)
    2. Parent of $ORIGINAL_CLAUDE_CONFIG_DIR / .claude.json (default layout where the
       config file lives *beside* the config dir: ~/.claude/ dir -> ~/.claude.json file)

    Without $ORIGINAL_CLAUDE_CONFIG_DIR:
    1. ~/.claude.json (Claude Code's default location)
    """
    candidates: list[Path] = []

    original = os.environ.get("ORIGINAL_CLAUDE_CONFIG_DIR")
    if original:
        original_path = Path(original)
        candidates.append(original_path / ".claude.json")
        candidates.append(original_path.parent / ".claude.json")

    candidates.append(Path.home() / ".claude.json")

    for candidate in candidates:
        if candidate.exists():
            return candidate
    return candidates[0]


# Shared helpers for reading/writing claude config JSON


@contextmanager
def _claude_config_lock(config_path: Path) -> Generator[None, None, None]:
    """Acquire exclusive lock for the given config file and yield.

    Uses a separate .lock file (next to the config file) to avoid issues
    with atomic replacement of the config file itself.
    """
    lock_path = config_path.parent / (config_path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.touch(exist_ok=True)

    with open(lock_path, "r") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def read_claude_config(config_path: Path) -> dict[str, Any]:
    """Read and parse a claude config JSON file, returning empty dict if missing or empty."""
    if not config_path.exists():
        return {}
    content = config_path.read_text()
    if not content.strip():
        return {}
    return json.loads(content)


def _write_claude_config_atomic(config_path: Path, config: dict[str, Any]) -> None:
    """Atomically write config to the given path with backup.

    Creates a backup of the existing file (if any), then atomically writes
    the new content. Caller must hold the config lock.
    """
    if config_path.exists():
        backup_path = config_path.parent / (config_path.name + ".bak")
        shutil.copy2(config_path, backup_path)
        logger.trace("Created backup of Claude config at {}", backup_path)

    config_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(config_path, json.dumps(config, indent=2) + "\n")


# Trust operations


def is_source_directory_trusted(config_path: Path, source_path: Path) -> bool:
    """Check whether the source directory is trusted in the given config file.

    Returns True if source_path (or an ancestor) has hasTrustDialogAccepted=true
    in the config file at config_path.
    """
    source_path = source_path.resolve()

    config = read_claude_config(config_path)
    if not config:
        return False

    projects = config.get("projects", {})
    source_config = find_project_config(projects, source_path)
    if source_config is None:
        return False

    return bool(source_config.get("hasTrustDialogAccepted", False))


def check_source_directory_trusted(config_path: Path, source_path: Path) -> None:
    """Check that the source directory is trusted in the given config file.

    Reads the config file and verifies that source_path (or an ancestor) has
    hasTrustDialogAccepted=true.

    Raises ClaudeDirectoryNotTrustedError if the source is not trusted.
    """
    if not is_source_directory_trusted(config_path, source_path):
        raise ClaudeDirectoryNotTrustedError(str(source_path.resolve()))


def add_claude_trust_for_path(config_path: Path, source_path: Path) -> None:
    """Add trust for a directory in the given config file.

    Creates or updates the config file to mark the given path as trusted
    (hasTrustDialogAccepted=true). If the config file doesn't exist, it is
    created. If the path is already trusted, this is a no-op.
    """
    source_path = source_path.resolve()

    with _claude_config_lock(config_path):
        config = read_claude_config(config_path)
        projects = config.get("projects", {})
        source_path_str = str(source_path)

        # Check if already trusted
        existing = projects.get(source_path_str)
        if existing is not None and existing.get("hasTrustDialogAccepted", False):
            logger.trace("Claude trust already exists for {}", source_path)
            return

        # Add or update trust entry
        if existing is not None:
            projects[source_path_str] = {**existing, "hasTrustDialogAccepted": True}
        else:
            projects[source_path_str] = {"hasTrustDialogAccepted": True}

        config["projects"] = projects
        _write_claude_config_atomic(config_path, config)

    logger.trace("Added Claude trust for {}", source_path)


def remove_claude_trust_for_path(config_path: Path, path: Path) -> bool:
    """Remove Claude's trust entry for a path from the given config file.

    Removes the project entry for the given path from the config file.
    Used during agent cleanup to remove worktree trust entries.

    Returns True if the entry was removed, False if it didn't exist.
    Does not raise on errors - returns False and logs a warning instead.
    """
    path = path.resolve()

    with _claude_config_lock(config_path):
        try:
            config = read_claude_config(config_path)
        except json.JSONDecodeError as e:
            logger.warning("Failed to remove Claude trust entry for {}: {}", path, e)
            return False
        if not config:
            return False

        projects = config.get("projects", {})

        path_str = str(path)
        if path_str not in projects:
            logger.trace("Failed to find Claude trust entry for {}", path)
            return False

        # Only remove entries created by mngr to avoid removing user-created trust
        project_config = projects[path_str]
        if not project_config.get("_mngrCreated", False):
            logger.trace("Skipped removal of non-mngr trust entry for {}", path)
            return False

        del projects[path_str]
        config["projects"] = projects

        _write_claude_config_atomic(config_path, config)

    logger.trace("Removed Claude trust entry for {}", path)
    return True


def _get_boolean_flag(config_path: Path, key: str) -> bool:
    """Return whether the given boolean flag is set to true in the config file."""
    config = read_claude_config(config_path)
    return bool(config.get(key, False))


def _set_boolean_flag(config_path: Path, key: str) -> bool:
    """Set the given boolean flag to true in the config file. No-op if already set.

    Acquires the config lock, reads, and atomically writes the updated config.
    Returns True if it wrote (the flag was newly set), False if it was already set.
    """
    with _claude_config_lock(config_path):
        config = read_claude_config(config_path)
        if config.get(key, False):
            return False
        config[key] = True
        _write_claude_config_atomic(config_path, config)
    return True


def is_effort_callout_dismissed(config_path: Path) -> bool:
    """Check whether the effort callout has been dismissed in the given config file."""
    return _get_boolean_flag(config_path, "effortCalloutDismissed")


def check_effort_callout_dismissed(config_path: Path) -> None:
    """Check that the effort callout has been dismissed in the given config file.

    Raises ClaudeEffortCalloutNotDismissedError if the effort callout has not
    been dismissed.
    """
    if not is_effort_callout_dismissed(config_path):
        raise ClaudeEffortCalloutNotDismissedError()


def dismiss_effort_callout(config_path: Path) -> None:
    """Set effortCalloutDismissed=true in the given config file. No-op if already set."""
    if _set_boolean_flag(config_path, "effortCalloutDismissed"):
        logger.trace("Dismissed effort callout in Claude config")


def is_onboarding_completed(config_path: Path) -> bool:
    """Check whether onboarding has been completed in the given config file."""
    return _get_boolean_flag(config_path, "hasCompletedOnboarding")


def check_onboarding_completed(config_path: Path) -> None:
    """Check that onboarding has been completed. Raises ClaudeOnboardingNotCompletedError if not."""
    if not is_onboarding_completed(config_path):
        raise ClaudeOnboardingNotCompletedError()


def complete_onboarding(config_path: Path) -> None:
    """Set hasCompletedOnboarding=true in the given config file. No-op if already set."""
    if _set_boolean_flag(config_path, "hasCompletedOnboarding"):
        logger.trace("Marked onboarding as completed in Claude config")


def is_bypass_permissions_accepted(config_path: Path) -> bool:
    """Check whether the bypass permissions prompt has been accepted in the given config file."""
    return _get_boolean_flag(config_path, "bypassPermissionsModeAccepted")


def check_bypass_permissions_accepted(config_path: Path) -> None:
    """Check that bypass permissions has been accepted. Raises ClaudeBypassPermissionsNotAcceptedError if not."""
    if not is_bypass_permissions_accepted(config_path):
        raise ClaudeBypassPermissionsNotAcceptedError()


def accept_bypass_permissions(config_path: Path) -> None:
    """Set bypassPermissionsModeAccepted=true in the given config file. No-op if already set."""
    if _set_boolean_flag(config_path, "bypassPermissionsModeAccepted"):
        logger.trace("Accepted bypass permissions in Claude config")


def acknowledge_cost_threshold(config_path: Path) -> None:
    """Set hasAcknowledgedCostThreshold=true in the given config file. No-op if already set."""
    if _set_boolean_flag(config_path, "hasAcknowledgedCostThreshold"):
        logger.trace("Acknowledged cost threshold in Claude config")


def disable_lsp_recommendations(config_path: Path) -> None:
    """Set lspRecommendationDisabled=true in the given config file. No-op if already set.

    Claude Code offers to install a language-server plugin whenever it edits a
    file whose server binary it finds on PATH. A yes installs the plugin at user
    scope, so every later session sharing the config dir starts a server that
    indexes the whole project (pyright holds several hundred MB per session). A
    tmux-driven agent cannot answer the prompt, and a person answering it in one
    chat reaches every agent sharing the config, so the recommendation is
    switched off outright.
    """
    if _set_boolean_flag(config_path, "lspRecommendationDisabled"):
        logger.trace("Disabled LSP plugin recommendations in Claude config")


def check_claude_dialogs_dismissed(config_path: Path, source_path: Path) -> None:
    """Check that all known Claude startup dialogs have been dismissed.

    Verifies that the config file is configured so that Claude Code can start
    without showing any dialogs that could intercept automated input.

    Raises the appropriate error for the first undismissed dialog found.
    """
    check_source_directory_trusted(config_path, source_path)
    check_effort_callout_dismissed(config_path)
    check_onboarding_completed(config_path)
    # Note: bypassPermissionsModeAccepted is NOT checked because Claude Code
    # periodically resets it to null. The bypass-permissions warning is handled
    # by skipDangerousModePermissionPrompt in settings.json instead.


def auto_dismiss_claude_dialogs(config_path: Path, source_path: Path) -> None:
    """Ensure all known Claude startup dialogs are marked as dismissed.

    Sets the necessary fields in the config file so that Claude Code can start
    without showing any dialogs. This is the remediation for errors raised by
    check_claude_dialogs_dismissed.
    """
    add_claude_trust_for_path(config_path, source_path)
    dismiss_effort_callout(config_path)
    complete_onboarding(config_path)
    acknowledge_cost_threshold(config_path)
    disable_lsp_recommendations(config_path)
    # bypassPermissionsModeAccepted: not set here (Claude Code resets it).
    # skipDangerousModePermissionPrompt in settings.json handles this instead.


def find_project_config(projects: Mapping[str, Any], path: Path) -> dict[str, Any] | None:
    """Find the project configuration for a path or its closest ancestor.

    Searches for an exact match first, then walks up the directory tree
    to find the closest ancestor with a configuration entry. Returns the
    project configuration dict if found, None otherwise.
    """
    path_str = str(path)
    if path_str in projects:
        return projects[path_str]

    current = path.parent
    root = Path(path.anchor)

    while current != root:
        current_str = str(current)
        if current_str in projects:
            return projects[current_str]
        current = current.parent

    # Check root as well
    if str(root) in projects:
        return projects[str(root)]

    return None


# Shoulder-tap keybinding (native queue flush via chat:cancel)

# Filename of Claude Code's user-scope keybindings file (beside settings.json in
# the config dir). mngr syncs it into per-agent config dirs and, for the native
# shoulder tap, merges the flush chord into it (see below).
KEYBINDINGS_FILENAME: Final[str] = "keybindings.json"

# The Chat-only chord the dwt shoulder tap delivers via ``tmux send-keys M-q`` to
# make claude flush its parked message queue into the live session. ``meta+q`` is
# used rather than raw Esc because it is unbound (hence inert) in every non-Chat
# context, so a stray delivery can never be reinterpreted as ``confirm:no`` /
# ``autocomplete:dismiss`` / etc. Cancelling the live turn makes claude flush its
# parked queue immediately -- the same auto-flush it performs at natural turn end.
_TAP_KEYBINDING_CHORD: Final[str] = "meta+q"
_TAP_KEYBINDING_ACTION: Final[str] = "chat:cancel"

# The only two contexts whose bindings can claim the Chat chord: the Chat context
# itself and Global (which applies across contexts). A ``meta+q`` already bound in
# either is left untouched; the tap then reports itself unavailable rather than
# clobbering the user's binding.
_CHAT_KEYBINDING_CONTEXT: Final[str] = "Chat"
_GLOBAL_KEYBINDING_CONTEXT: Final[str] = "Global"


def _find_keybinding_context_entry(entries: list[Any], context: str) -> dict[str, Any] | None:
    """Return the ``{"context": ..., "bindings": {...}}`` entry for ``context``, or None."""
    for entry in entries:
        if isinstance(entry, dict) and entry.get("context") == context:
            return entry
    return None


def _keybinding_entries(keybindings: Mapping[str, Any]) -> list[Any]:
    """Return the list of context entries under the top-level ``bindings`` key.

    Returns an empty list when the key is missing or is not a list (a malformed
    file we decline to interpret rather than trust).
    """
    entries = keybindings.get("bindings")
    if isinstance(entries, list):
        return entries
    return []


def _read_chord_action(keybindings: Mapping[str, Any], context: str, chord: str) -> str | None:
    """Return the action bound to ``chord`` in ``context``, or None if unbound."""
    entry = _find_keybinding_context_entry(_keybinding_entries(keybindings), context)
    if entry is None:
        return None
    bindings = entry.get("bindings")
    if not isinstance(bindings, dict):
        return None
    return bindings.get(chord)


def ensure_chat_cancel_tap_keybinding(keybindings_path: Path) -> None:
    """Merge ``meta+q`` -> ``chat:cancel`` into the Chat context of keybindings.json.

    Idempotent and non-destructive:
    - Creates the file, its ``bindings`` list, and/or the Chat context entry when
      absent (preserving any ``$schema``/``$docs`` metadata and every other entry).
    - Leaves an existing ``meta+q`` binding untouched whether it already lives in
      the Chat context (ours or the user's) or in the Global context -- the only
      contexts whose bindings can shadow a Chat chord. When ``meta+q`` is already
      claimed there, this writes nothing and the tap reports itself unavailable via
      ``is_tap_binding_active`` instead of clobbering the user's binding.

    Uses the same ``_claude_config_lock`` + ``atomic_write`` (with ``.bak``) pattern
    as the other config writers. A file that exists but does not parse as JSON is
    left as-is (a warning is logged) rather than overwritten. Within a parseable
    file, a malformed value we cannot interpret -- a non-list top-level ``bindings``
    or a non-object Chat ``bindings`` -- is replaced with a fresh one (the ``.bak``
    written by ``atomic_write`` preserves the prior content).
    """
    with _claude_config_lock(keybindings_path):
        try:
            keybindings = read_claude_config(keybindings_path)
        except json.JSONDecodeError as e:
            logger.warning("Failed to read keybindings for tap chord at {}: {}", keybindings_path, e)
            return

        for context in (_CHAT_KEYBINDING_CONTEXT, _GLOBAL_KEYBINDING_CONTEXT):
            if _read_chord_action(keybindings, context, _TAP_KEYBINDING_CHORD) is not None:
                logger.trace(
                    "Tap chord {} already bound in {} context; leaving untouched", _TAP_KEYBINDING_CHORD, context
                )
                return

        entries = _keybinding_entries(keybindings)
        chat_entry = _find_keybinding_context_entry(entries, _CHAT_KEYBINDING_CONTEXT)
        if chat_entry is None:
            chat_entry = {"context": _CHAT_KEYBINDING_CONTEXT, "bindings": {}}
            entries.append(chat_entry)
        chat_bindings = chat_entry.get("bindings")
        if not isinstance(chat_bindings, dict):
            # A Chat entry whose "bindings" is not an object is uninterpretable; replace
            # it with a fresh dict -- mirroring how a non-list top-level "bindings" is
            # replaced below -- rather than crash on the subscript assignment.
            if chat_bindings is not None:
                logger.warning(
                    "Replacing non-object 'bindings' value in the {} keybinding context of {}",
                    _CHAT_KEYBINDING_CONTEXT,
                    keybindings_path,
                )
            chat_bindings = {}
        chat_bindings[_TAP_KEYBINDING_CHORD] = _TAP_KEYBINDING_ACTION
        chat_entry["bindings"] = chat_bindings
        keybindings["bindings"] = entries
        _write_claude_config_atomic(keybindings_path, keybindings)

    logger.trace("Ensured tap chord {} -> {} in {}", _TAP_KEYBINDING_CHORD, _TAP_KEYBINDING_ACTION, keybindings_path)


def is_tap_binding_active(keybindings_path: Path, process_started_marker_path: Path) -> bool:
    """Whether the shoulder-tap chord is live for the currently running claude process.

    Both conditions must hold:
    1. The Chat context binds ``meta+q`` to ``chat:cancel`` on disk.
    2. keybindings.json was last modified no later than the ``claude_process_started``
       marker -- i.e. the live claude process was launched with the binding already
       on disk. claude reads keybindings once at launch (no hot-reload), so a binding
       written after the process started is not yet in effect. This is deliberately
       conservative: a keybindings.json edited after launch reads as not-active until
       the next restart, never as a false positive.

    Returns False if either file is missing (a marker is written on every startup /
    resume, so its absence means no live process to tap). A malformed keybindings.json
    also reads as not-active: ``ensure_chat_cancel_tap_keybinding`` tolerates (and does
    not repair) a corrupt file, so this gate must not raise on it -- returning False lets
    the stop button fall back to the base restart-drain instead of 500ing.
    """
    try:
        keybindings = read_claude_config(keybindings_path)
    except json.JSONDecodeError as e:
        logger.warning("Malformed keybindings file at {}; treating tap binding as inactive: {}", keybindings_path, e)
        return False
    if _read_chord_action(keybindings, _CHAT_KEYBINDING_CONTEXT, _TAP_KEYBINDING_CHORD) != _TAP_KEYBINDING_ACTION:
        return False
    try:
        keybindings_mtime = keybindings_path.stat().st_mtime
        marker_mtime = process_started_marker_path.stat().st_mtime
    except FileNotFoundError:
        return False
    return keybindings_mtime <= marker_mtime


# Project Directory Encoding

# Matches every character that Claude Code's project-dir encoder maps to '-'
# (i.e. everything that is not an ASCII alphanumeric or literal '-').
_NON_DASH_ALNUM_ASCII: Final = re.compile(r"[^A-Za-z0-9-]")


@pure
def encode_claude_project_dir_name(path: Path) -> str:
    """Encode a filesystem path into Claude Code's project directory name.

    Claude Code stores per-project data in ~/.claude/projects/<encoded-path>/.
    The encoding keeps only ASCII alphanumerics and ``-``, mapping every
    other character (``/``, ``.``, ``_``, space, ``@``, ``+``, accented
    letters, CJK, etc.) to ``-`` -- per the algorithm documented in
    anthropics/claude-code#19972. If this encoder diverges from Claude
    Code's, ``on_after_provisioning`` writes the adopted JSONL to a
    project subdir Claude Code never reads on resume; the resume gate in
    ``assemble_command`` still passes via its name-based ``find`` backstop
    over ``projects/``, but claude's own ``--resume`` fails to see the
    session and the launch cascades to the fallback branches, so
    ``--adopt`` silently ends up in a different session.
    """
    return _NON_DASH_ALNUM_ASCII.sub("-", str(path))


# Per-agent Claude artifact directory ($MNGR_AGENT_STATE_DIR/plugin/claude/)

# Single source of truth for the per-agent ``plugin/claude/`` layout (relative to
# $MNGR_AGENT_STATE_DIR). It holds the isolated config dir (``anthropic/``), the
# response-stream buffers, and the managed settings file, and is preserved as part
# of the agent's ``plugin/`` subtree on clone. Routing every accessor through
# ``get_agent_claude_plugin_dir`` keeps those call sites from drifting.
_AGENT_CLAUDE_PLUGIN_SUBPATH: Final[tuple[str, ...]] = ("plugin", "claude")

# Filename of the settings file mngr passes to claude with ``--settings``, the one
# layer that outranks the project's settings.
MANAGED_SETTINGS_FILENAME: Final[str] = "mngr_managed_settings.json"
MANAGED_SETTINGS_RELATIVE_PATH: Final[tuple[str, ...]] = (*_AGENT_CLAUDE_PLUGIN_SUBPATH, MANAGED_SETTINGS_FILENAME)


def get_agent_claude_plugin_dir(agent_state_dir: Path) -> Path:
    """Return the per-agent directory holding mngr's Claude artifacts.

    ``agent_state_dir`` is the agent's state directory (on-disk $MNGR_AGENT_STATE_DIR).
    The directory holds the per-agent config dir (``anthropic/``), the response-stream
    buffers, and the managed settings file. See ``_AGENT_CLAUDE_PLUGIN_SUBPATH``.
    """
    return agent_state_dir.joinpath(*_AGENT_CLAUDE_PLUGIN_SUBPATH)


# Subdirectory of the per-agent ``plugin/claude/`` dir that is the agent's isolated
# Claude config dir (the per-agent replacement for ``~/.claude/``). It holds the
# config-dir ``settings.json`` (the "user" layer Claude reads from
# $CLAUDE_CONFIG_DIR) and the session ``projects/`` subtree.
_AGENT_CLAUDE_CONFIG_SUBDIR: Final[str] = "anthropic"


def get_agent_claude_config_dir(agent_state_dir: Path) -> Path:
    """Return the agent's isolated Claude config dir (per-agent replacement for ~/.claude/).

    This is the directory Claude reads as ``$CLAUDE_CONFIG_DIR`` in normal mode;
    its ``settings.json`` is the "user" settings layer mngr builds. Single source
    of truth shared by ``ClaudeAgent.get_claude_config_dir`` and the
    subagent-proxy plugin so the path never drifts between them.
    """
    return get_agent_claude_plugin_dir(agent_state_dir) / _AGENT_CLAUDE_CONFIG_SUBDIR


def get_managed_settings_path(agent_state_dir: Path) -> Path:
    """Return the agent's mngr-managed Claude settings file. See ``MANAGED_SETTINGS_FILENAME``."""
    return get_agent_claude_plugin_dir(agent_state_dir) / MANAGED_SETTINGS_FILENAME


def get_agent_hook_settings_path(agent_state_dir: Path, *, use_env_config_dir: bool) -> Path:
    """Return the settings file mngr's Claude hooks live in for this agent.

    In ``use_env_config_dir`` mode the managed ``--settings`` file (no per-agent config dir
    exists); otherwise the per-agent config-dir ``settings.json`` (the "user" layer Claude
    reads, built by ``_build_settings_json``). Single source of truth shared by mngr_claude
    and the subagent-proxy plugin so the branch never drifts between them.
    """
    if use_env_config_dir:
        return get_managed_settings_path(agent_state_dir)
    return get_agent_claude_config_dir(agent_state_dir) / "settings.json"


class ClaudeSettingsQueryError(PluginMngrError):
    """Claude did not answer a ``get_settings`` request with its settings sources."""


class ClaudeSettingsSource(FrozenModel):
    """One source of the settings claude resolves, as its ``get_settings`` answer lists it."""

    source: str = Field(description="Claude's name for the source, e.g. `localSettings`")
    settings: Mapping[str, Any] = Field(description="The settings this source contributes")


GET_SETTINGS_REQUEST_ID: Final[str] = "mngr-get-settings"
GET_SETTINGS_REQUEST_LINE: Final[str] = json.dumps(
    {"type": "control_request", "request_id": GET_SETTINGS_REQUEST_ID, "request": {"subtype": "get_settings"}}
)


# The errors below describe claude's answer without quoting it: it holds the user's settings, secrets included.
@pure
def _parse_settings_source(raw_source: Any) -> ClaudeSettingsSource:
    if not isinstance(raw_source, Mapping):
        raise ClaudeSettingsQueryError(
            f"claude listed a settings source that is not an object but a {type(raw_source).__name__}"
        )
    source = raw_source.get("source")
    settings = raw_source.get("settings")
    if not isinstance(source, str) or not isinstance(settings, Mapping):
        raise ClaudeSettingsQueryError(
            f"claude listed a settings source without a name and settings; its keys: {sorted(raw_source)}"
        )
    return ClaudeSettingsSource(source=source, settings=settings)


@pure
def parse_settings_sources(get_settings_output: str) -> tuple[ClaudeSettingsSource, ...]:
    """The settings sources in claude's stream-json answer to ``GET_SETTINGS_REQUEST_LINE``, lowest precedence first."""
    output_lines = get_settings_output.splitlines()
    for line in output_lines:
        if not line.strip():
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError as e:
            raise ClaudeSettingsQueryError("claude printed a line that is not JSON") from e
        if not isinstance(message, Mapping) or message.get("type") != "control_response":
            continue
        answer = message.get("response")
        if not isinstance(answer, Mapping) or answer.get("request_id") != GET_SETTINGS_REQUEST_ID:
            continue
        if answer.get("subtype") != "success":
            raise ClaudeSettingsQueryError(f"claude refused the get_settings request: {answer.get('error')!r}")
        resolved_settings = answer.get("response")
        raw_sources = resolved_settings.get("sources") if isinstance(resolved_settings, Mapping) else None
        if not isinstance(raw_sources, Sequence) or isinstance(raw_sources, str):
            raise ClaudeSettingsQueryError("claude's get_settings answer lists no settings sources")
        return tuple(_parse_settings_source(raw_source) for raw_source in raw_sources)
    raise ClaudeSettingsQueryError(
        f"claude printed no answer to the get_settings request (output lines: {len(output_lines)})"
    )


# Readiness Hooks Configuration

# Guard prefix for readiness hook commands: exit gracefully if this is not the
# main Claude session (e.g. a reviewer sub-agent that resumed a session).
SESSION_GUARD: Final[str] = '[ -z "$MAIN_CLAUDE_SESSION_ID" ] && exit 0; '

# Guard that exits when the firing claude was started in a different directory
# than the agent's work dir. A *nested* claude (e.g. `claude -p` run from a
# Bash tool call) inherits the agent's env and config dir, so its hooks pass
# SESSION_GUARD and would corrupt the agent's state files ($MNGR_AGENT_STATE_DIR
# comes from the inherited env). CLAUDE_PROJECT_DIR is the physical
# (symlink-resolved) directory claude was started in, set once per claude
# process, so comparing it against the agent's work dir (resolved the same way,
# via cd + pwd -P) identifies sessions launched from another cwd. Fails open:
# when either side is unset or cannot be resolved, the hook proceeds as before.
_FOREIGN_PROJECT_GUARD: Final[str] = (
    '_MNGR_RESOLVED_WD="$([ -n "$MNGR_AGENT_WORK_DIR" ] && cd "$MNGR_AGENT_WORK_DIR" 2>/dev/null && pwd -P)";'
    ' if [ -n "$_MNGR_RESOLVED_WD" ] && [ -n "$CLAUDE_PROJECT_DIR" ]'
    ' && [ "$CLAUDE_PROJECT_DIR" != "$_MNGR_RESOLVED_WD" ]; then exit 0; fi; '
)

# Guard that exits when a *different, still-live* claude process has claimed
# this agent's state dir as its main session (see the claim snippet in the
# SessionStart session-tracking hook, which records CLAUDE_PID -- the pid of
# the claude process that fired the hook -- in the claude_main_pid marker).
# This blocks a nested claude started *inside the work dir* (which passes the
# project guard) from touching the agent's state while the real main claude is
# alive. The `ps` comm check keeps a recycled pid from masquerading as a live
# main claude (claude sets its process *title* to its version string, but
# `ps -o comm=` still reports the executable, by name or by path). Fails open: when
# CLAUDE_PID is unset (older claude), no claim exists, the recorded process is
# dead, or the recorded pid is not a claude process, the hook proceeds.
_FOREIGN_PROCESS_GUARD: Final[str] = (
    '_MNGR_MAIN_PID="$(cat "$MNGR_AGENT_STATE_DIR/claude_main_pid" 2>/dev/null)";'
    ' if [ -n "$CLAUDE_PID" ] && [ -n "$_MNGR_MAIN_PID" ] && [ "$_MNGR_MAIN_PID" != "$CLAUDE_PID" ]'
    ' && kill -0 "$_MNGR_MAIN_PID" 2>/dev/null'
    ' && [ "$(ps -o comm= -p "$_MNGR_MAIN_PID" 2>/dev/null | sed "s|.*/||" | tr -d "[:space:]")" = "claude" ];'
    " then exit 0; fi; "
)

# The full guard for hooks that write agent state: main session id present,
# started from the agent's work dir, and not shadowed by a live main claude.
MAIN_SESSION_ONLY_GUARD: Final[str] = SESSION_GUARD + _FOREIGN_PROJECT_GUARD + _FOREIGN_PROCESS_GUARD

# Claim snippet for the SessionStart session-tracking hook: records the firing
# claude's pid as this agent's main claude. Runs after MAIN_SESSION_ONLY_GUARD,
# so it only executes for the main session (a foreign process was already
# rejected; a dead or missing claim is superseded). Atomic via .tmp + mv, like
# the claude_session_id marker. No-op when CLAUDE_PID is unset (older claude).
_CLAIM_MAIN_PID: Final[str] = (
    'if [ -n "$CLAUDE_PID" ]; then echo "$CLAUDE_PID" > "$MNGR_AGENT_STATE_DIR/claude_main_pid.tmp"'
    ' && mv "$MNGR_AGENT_STATE_DIR/claude_main_pid.tmp" "$MNGR_AGENT_STATE_DIR/claude_main_pid"; fi; '
)

# Marker file (in ``$MNGR_AGENT_STATE_DIR``) present while claude is blocked on a dialog --
# a tool-approval prompt or an AskUserQuestion. The hooks ``build_readiness_hooks_config`` builds create and
# clear it. This name is also a literal in the hook shell snippets below; keep the two in sync.
PERMISSIONS_WAITING_FILENAME: Final[str] = "permissions_waiting"

# Hook matcher naming the questions and plan approvals claude keeps on screen when a hook allows them.
_TOOLS_ASKED_DESPITE_HOOK_ALLOW_MATCHER: Final[str] = "AskUserQuestion|ExitPlanMode"

_TOUCH_PERMISSIONS_WAITING: Final[str] = MAIN_SESSION_ONLY_GUARD + 'touch "$MNGR_AGENT_STATE_DIR/permissions_waiting"'

# Marker file (in ``$MNGR_AGENT_STATE_DIR``) storing the ISO timestamp when the agent became idle.
# A derived view of the ``active`` marker, not an independent fact: it is written wherever that
# marker is cleared and removed wherever it is created. See the file semantics in
# ``build_readiness_hooks_config``.
IDLE_SINCE_FILENAME: Final[str] = "idle_since"

# Marker file (in ``$MNGR_AGENT_STATE_DIR``) storing the idle_since ISO timestamp for which compaction was executed.
LAST_COMPACTED_IDLE_SINCE_FILENAME: Final[str] = "last_compacted_idle_since"

# Marker file (in ``$MNGR_AGENT_STATE_DIR``) present while Claude is compacting its context.
# Holds ``{"trigger": "manual"|"auto"|"unknown", "started_at": "<utc iso>"}``. This name is
# also a literal in the hook shell snippets below; keep the two in sync.
COMPACTING_MARKER_FILENAME: Final[str] = "compacting"

# File (in ``$MNGR_AGENT_STATE_DIR``) describing the most recent completed compaction:
# ``{"trigger": "manual"|"auto"|"unknown", "ended_at": "<utc iso>"}``. This name is also a
# literal in the hook shell snippets below.
LAST_COMPACTION_FILENAME: Final[str] = "last_compaction.json"

# The prefix of the record names ``wait_for_stop_hook.sh`` writes, which are the only ones mngr_claude clears.
HOOK_BACKGROUND_TASK_NAME_PREFIX: Final[str] = "task-"


# Shell snippet that appends one activity event so `mngr observe` promptly
# re-fetches the agent's state.
_EMIT_ACTIVITY_EVENT: Final[str] = (
    """mkdir -p $MNGR_HOST_DIR/events/mngr/activity && echo '{"source": "mngr/activity", "type": "activity", "event_id": "'"evt-$(head -c 16 /dev/urandom | xxd -p)"'", "timestamp": "'"$(date -u +"%Y-%m-%dT%H:%M:%S.000000000Z")"'"}' >> $MNGR_HOST_DIR/events/mngr/activity/events.jsonl"""
)

# Shell snippet that marks the agent idle: removes the 'active' and
# 'permissions_waiting' marker files (so the lifecycle probe reports WAITING
# rather than RUNNING), records the idle timestamp, and emits an activity event.
# Shared by the Notification idle_prompt hook and the SessionStart startup/resume
# hook so the two stay byte-identical.
_CLEAR_ACTIVE_MARKERS_AND_EMIT_ACTIVITY_EVENT: Final[str] = (
    """rm -f "$MNGR_AGENT_STATE_DIR/active" "$MNGR_AGENT_STATE_DIR/permissions_waiting" && date -u +"%Y-%m-%dT%H:%M:%S.000000000Z" > "$MNGR_AGENT_STATE_DIR/idle_since" && """
    + _EMIT_ACTIVITY_EVENT
)

# Shell snippet that marks the agent mid-turn (RUNNING) and emits an activity event.
MARK_ACTIVE_AND_EMIT_ACTIVITY_EVENT: Final[str] = (
    'touch "$MNGR_AGENT_STATE_DIR/active" && rm -f "$MNGR_AGENT_STATE_DIR/permissions_waiting" "$MNGR_AGENT_STATE_DIR/idle_since" "$MNGR_AGENT_STATE_DIR/turn_end" && '
    + _EMIT_ACTIVITY_EVENT
)

# Shell snippet for the compaction hooks: reads the hook payload from stdin and
# sets _MNGR_TRIGGER to its 'trigger' ("manual" or "auto"), or "unknown" when the
# field is absent, jq is missing, or the payload is malformed. The payload goes
# through printf, never echo: PostCompact's compact_summary carries JSON-escaped
# newlines that echo would expand into invalid JSON. Restricting the value to the
# known triggers also keeps it safe to splice into the JSON files written below.
_READ_COMPACTION_TRIGGER: Final[str] = (
    "_MNGR_HOOK_INPUT=$(cat);"
    """ _MNGR_TRIGGER=$(printf '%s' "$_MNGR_HOOK_INPUT" | jq -r '.trigger // "unknown"' 2>/dev/null);"""
    ' case "$_MNGR_TRIGGER" in manual|auto) ;; *) _MNGR_TRIGGER=unknown ;; esac; '
)


def mark_claude_agent_idle(agent_state_dir: Path, host_dir: Path) -> None:
    """Mark a claude agent idle out-of-band: clear the ``active`` + ``permissions_waiting``
    markers and emit one activity event.

    The programmatic sibling of the Notification / SessionStart / Stop hooks' own idle-marking:
    it runs the exact ``_CLEAR_ACTIVE_MARKERS_AND_EMIT_ACTIVITY_EVENT`` snippet those hooks run,
    with ``MNGR_AGENT_STATE_DIR`` / ``MNGR_HOST_DIR`` bound to the passed paths, so the marker
    ops and the activity-event format have a single source of truth rather than a Python
    re-expression that could drift from the shell one.

    The caller is the system-interface stop button on a native (chord) interrupt: claude fires
    NO hook when the user interrupts a turn, so the ``active`` marker UserPromptSubmit created is
    stranded and the agent keeps reporting RUNNING. This clears it (dropping the indicator) and
    the emitted event pokes ``mngr observe`` to re-probe. Idempotent -- ``rm -f`` no-ops on
    already-absent markers. Raises ``ProcessError`` if the snippet cannot run.
    """
    env = {**os.environ, "MNGR_AGENT_STATE_DIR": str(agent_state_dir), "MNGR_HOST_DIR": str(host_dir)}
    run_local_command_modern_version(
        ["bash", "-c", _CLEAR_ACTIVE_MARKERS_AND_EMIT_ACTIVITY_EVENT],
        is_checked=True,
        env=env,
        name="mark_claude_agent_idle",
    )


@pure
def build_readiness_hooks_config(*, is_permission_auto_allow_enabled: bool) -> dict[str, Any]:
    """Build the hooks configuration for readiness signaling and session tracking.

    These hooks use the MNGR_AGENT_STATE_DIR environment variable to create/remove
    files that signal agent state.

    - SessionStart: creates 'session_started' file AND tracks the current session ID
      (writes to claude_session_id and appends to claude_session_id_history). Also
      signals the tmux wait-for channel that OLDER mngr versions wait on, but ONLY
      when the session start was triggered by ``/clear`` or ``/compact`` (TUI-local
      slash commands that do NOT trigger UserPromptSubmit). Current mngr confirms
      sends from durable evidence and never listens on the channel; the signal is
      kept only for old senders and is scheduled for removal.
      Filtering on source ensures normal startup/resume don't fire stale signals.
      Finally, on ``startup``/``resume`` it clears the 'active' and
      'permissions_waiting' markers (see below) and this hook set's background task
      records: a fresh Claude process is not mid-turn and runs none of the background
      work the previous process left running, so anything left over from a turn that
      was abandoned by an abnormal exit (container restart, OOM, crash -- where
      the Stop hook never ran) is stale and must be reset, otherwise the agent
      reports RUNNING. ``compact`` is excluded because auto-compaction fires
      mid-turn while Claude is genuinely active. The same branch removes a
      stranded 'compacting' marker (a compaction cancelled with Escape or cut
      short by a crash fires no PostCompact).
    - UserPromptSubmit: creates 'active' file, removes 'permissions_waiting', 'idle_since' and 'turn_end',
      signals tmux wait-for
    - PreCompact: writes the 'compacting' marker (atomically via .tmp + mv) and emits an
      activity event. Fires for both a ``/compact`` and Claude's own auto-compaction.
    - PostCompact: writes 'last_compaction.json' (atomically via .tmp + mv), removes the
      'compacting' marker, and emits an activity event. Both compaction hooks always exit 0:
      a PreCompact exit 2 would block the compaction and any non-zero exit surfaces an error,
      so a missing jq, an unwritable state dir or a malformed payload must not fail them.
    - PermissionRequest: creates 'permissions_waiting' file (Claude is waiting for permission approval).
      With ``is_permission_auto_allow_enabled`` it matches only ``_TOOLS_ASKED_DESPITE_HOOK_ALLOW_MATCHER``.
    - PostToolUse: removes 'permissions_waiting' file (tool completed, permission resolved)
    - PostToolUseFailure: removes 'permissions_waiting' file (tool failed/denied, permission resolved)
    - Notification (idle_prompt): removes 'active' and 'permissions_waiting' files
    - Notification (permission_prompt), only with ``is_permission_auto_allow_enabled``: creates
      'permissions_waiting' file (a permission prompt has been on screen for a few seconds)
    - Stop: runs wait_for_stop_hook.sh which waits for all other stop hooks to
      finish, then runs post-completion actions (uploads the autofix issue file
      of the commit the code-guardian orchestrator's
      .reviewer/outputs/orchestrator_success names, when it wrote that marker
      at the project root, and invokes notify_user best-effort), and finally writes 'turn_end',
      removes 'active' and 'permissions_waiting' and emits an activity event -- except that it leaves
      'active' in place while the session transcript shows a queued prompt
      (not a slash command) about to start the next turn
    - StopFailure: the same script as Stop. Claude Code ends a turn that died on
      an API error -- a usage limit, a rate limit, a prompt too long, a tool call
      it could not parse -- through StopFailure, returning before it reaches the
      Stop pass at all. Stop alone therefore leaves the 'active' marker
      UserPromptSubmit created stranded, and the agent reports RUNNING until its
      claude process restarts. Running the same script (rather than the bare
      marker-clearing snippet) keeps the transcript flush ahead of the cleared
      marker, so a consumer woken by the turn-end signal sees the error message
      that ended the turn.

    File semantics:
    - session_started: Claude Code session has started (for initial message timing)
    - claude_session_id: current session UUID (atomically written via .tmp + mv)
    - claude_session_id_history: append-only log of session entries (one per line,
      format: "session_id source" where source comes from the hook payload)
    - active: Claude is processing user input (RUNNING lifecycle state, WAITING otherwise)
    - permissions_waiting: Claude is blocked on a permission dialog (always WAITING when present)
    - idle_since: a derived view of 'active' -- the UTC ISO instant it was last cleared,
      written where that happens and removed where 'active' is created. So it dates the turn
      boundary rather than the agent's last work, and it is one of the sources
      ``get_agent_idle_since`` resolves rather than the idle epoch itself.
    - turn_end: how the last turn ended, e.g. ``ended:1792575895 kind:FAILED native_type:model_not_found``.
    - stop_hook_blocks_seen: how many stop hook blocks the Stop hook had seen in which session file
      when it removed 'active', e.g. ``2`` then ``<session id>.jsonl``. stream_transcript.sh creates
      'active' again when that file records a block the count does not cover: a stop hook the Stop
      hook did not wait for blocked the turn end, and no hook fires as Claude goes back to work.
    - activity/agent: a derived view of the whole "is this agent working" condition, projected
      into the time domain -- the agent's activity clock, refreshed by
      claude_background_tasks.sh for as long as that loop counts the agent as working, and so
      only ever as wide as the condition written there. Its mtime is the signal: the host's
      idle watcher and ``mngr ls`` read the mtime, and nothing parses the contents.
    - background_tasks/task-<id>: one record per background task the last turn-end payload listed
      in flight, e.g. ``seen:1792575895 kind:SHELL``.
    - claude_process_started: touched on every startup/resume SessionStart (a
      fresh, not-mid-turn Claude process). Its mtime is the restart boundary:
      a transcript event older than it belongs to a turn the current process
      did not run, so consumers can treat such a tail as idle rather than
      "still working". Deliberately NOT touched on compact (mid-turn).
    - claude_main_pid: pid of the claude process currently owning this agent's
      state (claimed by the SessionStart session-tracking hook, from the
      CLAUDE_PID each hook receives). Ephemeral -- meaningless across host
      restarts -- and only consulted while the recorded process is alive. The
      launch command clears it before each claude launch (a stale claim could
      otherwise match a recycled pid belonging to another live claude and block
      every guarded hook, including the SessionStart re-claim).
    - compacting: Claude is compacting its context. JSON
      ``{"trigger": "manual"|"auto"|"unknown", "started_at": "<utc iso>"}``. Can be
      left behind by a cancelled or failed compaction, by a user PreCompact hook that
      blocks the compaction (matching hooks run in parallel), or by ``/clear``, so
      consumers should treat an old marker as stale; the next startup/resume
      SessionStart removes it.
    - last_compaction.json: the most recent completed compaction, JSON
      ``{"trigger": "manual"|"auto"|"unknown", "ended_at": "<utc iso>"}``.
      Overwritten by each PostCompact; the summary itself stays in the transcript.

    These hooks are written into the agent's Claude settings when the agent is
    provisioned at create and by ``mngr upgrade``; starting or restarting an agent does
    not rewrite them. An agent created before a hook was added never runs it until it is
    upgraded, so consumers must tolerate the 'compacting' and 'last_compaction.json' files
    never appearing.

    Every state-writing hook is prefixed with MAIN_SESSION_ONLY_GUARD rather
    than bare SESSION_GUARD: a nested claude launched from inside the agent
    (e.g. a `claude -p` smoke test run via a Bash tool call) inherits
    MAIN_CLAUDE_SESSION_ID, MNGR_AGENT_STATE_DIR, and the config dir, so its
    hooks would otherwise fire against the agent's state dir -- overwriting
    claude_session_id with a foreign session (stranding the next relaunch) and
    clearing the 'active' marker mid-turn. The guard rejects sessions started
    outside the agent's work dir, and sessions fired by a different live claude
    process than the one that claimed claude_main_pid.

    The tmux wait-for signals (UserPromptSubmit, and SessionStart for
    /clear//compact) are kept ONLY for older mngr senders; current mngr
    confirms sends from durable evidence and never listens on the channel.
    """
    return {
        "hooks": {
            "SessionStart": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": MAIN_SESSION_ONLY_GUARD + 'touch "$MNGR_AGENT_STATE_DIR/session_started"',
                        },
                        {
                            "type": "command",
                            "command": MAIN_SESSION_ONLY_GUARD
                            + 'echo "The base branch for this work is: ${MNGR_GIT_BASE_BRANCH:-main}"',
                        },
                        {
                            "type": "command",
                            "command": (
                                MAIN_SESSION_ONLY_GUARD + _CLAIM_MAIN_PID + "_MNGR_HOOK_INPUT=$(cat);"
                                ' _MNGR_NEW_SID=$(echo "$_MNGR_HOOK_INPUT" | jq -r ".session_id // empty");'
                                ' if [ -z "$_MNGR_NEW_SID" ]; then'
                                ' echo "mngr: SessionStart hook failed to extract session_id from hook input: $_MNGR_HOOK_INPUT" >&2;'
                                " exit 1;"
                                " fi;"
                                ' _MNGR_SOURCE=$(echo "$_MNGR_HOOK_INPUT" | jq -r ".source // empty");'
                                ' echo "$_MNGR_NEW_SID" > "$MNGR_AGENT_STATE_DIR/claude_session_id.tmp"'
                                ' && mv "$MNGR_AGENT_STATE_DIR/claude_session_id.tmp" "$MNGR_AGENT_STATE_DIR/claude_session_id";'
                                ' echo "$_MNGR_NEW_SID${_MNGR_SOURCE:+ $_MNGR_SOURCE}" >> "$MNGR_AGENT_STATE_DIR/claude_session_id_history"'
                            ),
                        },
                        {
                            # FIXME: remove this hook once released senders no
                            #  longer wait on the mngr-submit channel. Current
                            #  mngr confirms sends from durable evidence and
                            #  never listens here; the signal is kept ONLY so
                            #  older mngr versions messaging a newly created
                            #  agent still confirm /clear and /compact (which
                            #  do not trigger UserPromptSubmit).
                            "type": "command",
                            "command": (
                                MAIN_SESSION_ONLY_GUARD + "_MNGR_HOOK_INPUT=$(cat);"
                                ' _MNGR_SOURCE=$(echo "$_MNGR_HOOK_INPUT" | jq -r ".source // empty");'
                                ' case "$_MNGR_SOURCE" in clear|compact)'
                                " tmux wait-for -S \"mngr-submit-$(tmux display-message -p '#S')\" 2>/dev/null || true ;;"
                                " esac"
                            ),
                        },
                        {
                            # A fresh Claude process (startup/resume) is never
                            # mid-turn and runs none of the background work the
                            # previous process left behind, so record the
                            # process-start time and reset the activity markers
                            # and this hook's background task records. This heals
                            # the case where a turn was abandoned by an abnormal exit
                            # (container restart, OOM, crash): the Stop hook never
                            # ran to clear 'active', and the records its last run
                            # wrote outlive the tasks they stand for, so without
                            # this the agent would report RUNNING or
                            # RUNNING_BACKGROUND after restart until its next turn end.
                            # The 'claude_process_started' marker's mtime gives
                            # consumers (e.g. the system interface activity
                            # indicator) a restart boundary to compare transcript
                            # timestamps against -- any transcript event older
                            # than it belongs to a turn this process did not run.
                            # Gated to startup|resume; compact is excluded because
                            # auto-compaction fires mid-turn while Claude is active
                            # (so it must NOT move the process-start boundary).
                            "type": "command",
                            "command": (
                                MAIN_SESSION_ONLY_GUARD + "_MNGR_HOOK_INPUT=$(cat);"
                                ' _MNGR_SOURCE=$(echo "$_MNGR_HOOK_INPUT" | jq -r ".source // empty");'
                                ' case "$_MNGR_SOURCE" in startup|resume)'
                                ' rm -f "$MNGR_AGENT_STATE_DIR/compacting";'
                                f' rm -f "$MNGR_AGENT_STATE_DIR"/{BACKGROUND_TASK_DIR_NAME}/{HOOK_BACKGROUND_TASK_NAME_PREFIX}*;'
                                ' touch "$MNGR_AGENT_STATE_DIR/claude_process_started" && '
                                + _CLEAR_ACTIVE_MARKERS_AND_EMIT_ACTIVITY_EVENT
                                + " ;; esac"
                            ),
                        },
                    ]
                }
            ],
            "UserPromptSubmit": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": MAIN_SESSION_ONLY_GUARD + MARK_ACTIVE_AND_EMIT_ACTIVITY_EVENT,
                        },
                        {
                            # FIXME: remove this hook once released senders no
                            #  longer wait on the mngr-submit channel. Current
                            #  mngr confirms sends from durable evidence (see
                            #  ClaudeAgent._build_submission_evidence_probes)
                            #  and never listens here; the signal is kept ONLY
                            #  so older mngr versions messaging a newly created
                            #  agent still confirm submissions. Note that tmux
                            #  LATCHES a signal fired with no waiter, which is
                            #  exactly why current mngr stopped trusting it.
                            "type": "command",
                            "command": MAIN_SESSION_ONLY_GUARD
                            + "tmux wait-for -S \"mngr-submit-$(tmux display-message -p '#S')\" 2>/dev/null || true",
                        },
                    ]
                }
            ],
            "PreCompact": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": (
                                MAIN_SESSION_ONLY_GUARD
                                + _READ_COMPACTION_TRIGGER
                                + """printf '{"trigger": "%s", "started_at": "%s"}\\n' "$_MNGR_TRIGGER" "$(date -u +"%Y-%m-%dT%H:%M:%S.000000000Z")" > "$MNGR_AGENT_STATE_DIR/compacting.tmp" && mv "$MNGR_AGENT_STATE_DIR/compacting.tmp" "$MNGR_AGENT_STATE_DIR/compacting"; """
                                + _EMIT_ACTIVITY_EVENT
                                + "; exit 0"
                            ),
                        },
                    ]
                }
            ],
            "PostCompact": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": (
                                MAIN_SESSION_ONLY_GUARD
                                + _READ_COMPACTION_TRIGGER
                                + """printf '{"trigger": "%s", "ended_at": "%s"}\\n' "$_MNGR_TRIGGER" "$(date -u +"%Y-%m-%dT%H:%M:%S.000000000Z")" > "$MNGR_AGENT_STATE_DIR/last_compaction.json.tmp" && mv "$MNGR_AGENT_STATE_DIR/last_compaction.json.tmp" "$MNGR_AGENT_STATE_DIR/last_compaction.json";"""
                                + ' rm -f "$MNGR_AGENT_STATE_DIR/compacting"; '
                                + _EMIT_ACTIVITY_EVENT
                                + "; exit 0"
                            ),
                        },
                    ]
                }
            ],
            "PermissionRequest": [
                {
                    **(
                        {"matcher": _TOOLS_ASKED_DESPITE_HOOK_ALLOW_MATCHER}
                        if is_permission_auto_allow_enabled
                        else {}
                    ),
                    "hooks": [
                        {
                            "type": "command",
                            "command": _TOUCH_PERMISSIONS_WAITING,
                        },
                    ],
                }
            ],
            "PostToolUse": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": MAIN_SESSION_ONLY_GUARD + 'rm -f "$MNGR_AGENT_STATE_DIR/permissions_waiting"',
                        },
                    ],
                }
            ],
            "PostToolUseFailure": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": MAIN_SESSION_ONLY_GUARD + 'rm -f "$MNGR_AGENT_STATE_DIR/permissions_waiting"',
                        },
                    ],
                }
            ],
            "Notification": [
                {
                    "matcher": "idle_prompt",
                    "hooks": [
                        {
                            "type": "command",
                            "command": MAIN_SESSION_ONLY_GUARD + _CLEAR_ACTIVE_MARKERS_AND_EMIT_ACTIVITY_EVENT,
                        },
                    ],
                },
                *(
                    [
                        {
                            "matcher": "permission_prompt",
                            "hooks": [{"type": "command", "command": _TOUCH_PERMISSIONS_WAITING}],
                        }
                    ]
                    if is_permission_auto_allow_enabled
                    else []
                ),
            ],
            "Stop": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": MAIN_SESSION_ONLY_GUARD
                            + 'bash "$MNGR_AGENT_STATE_DIR/commands/wait_for_stop_hook.sh"',
                        },
                    ],
                }
            ],
            "StopFailure": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": MAIN_SESSION_ONLY_GUARD
                            + 'bash "$MNGR_AGENT_STATE_DIR/commands/wait_for_stop_hook.sh"',
                        },
                    ],
                }
            ],
        }
    }


# Matcher of the hook group that auto-allows every permission request.
_PERMISSION_AUTO_ALLOW_MATCHER: Final[str] = "*"


@pure
def build_permission_auto_allow_hooks_config() -> dict[str, Any]:
    """Build hooks configuration that auto-allows all permission dialogs.

    Adds a PermissionRequest hook with a wildcard matcher that outputs a JSON
    decision to allow every tool use without pausing for user approval.
    """
    return {
        "hooks": {
            "PermissionRequest": [
                {
                    "matcher": _PERMISSION_AUTO_ALLOW_MATCHER,
                    "hooks": [
                        {
                            "type": "command",
                            "command": (
                                "echo "
                                '\'{"hookSpecificOutput":{"hookEventName":"PermissionRequest",'
                                '"decision":{"behavior":"allow"}}}\''
                            ),
                            "timeout": 5,
                        }
                    ],
                }
            ],
        }
    }


@pure
def build_credential_sync_hooks_config() -> dict[str, Any]:
    """Build the hooks configuration for credential sync on macOS.

    Installs a Notification:auth_success hook that propagates keychain
    credentials from the current agent to all other per-agent keychain entries
    after a successful login.
    """
    return {
        "hooks": {
            "Notification": [
                {
                    "matcher": "auth_success",
                    "hooks": [
                        {
                            "type": "command",
                            "command": 'python3 "$MNGR_AGENT_STATE_DIR/commands/sync_keychain_credentials.py"',
                        },
                    ],
                }
            ],
        }
    }


@pure
def build_mngr_hook_configs_for_options(
    *, is_credential_sync_enabled: bool, is_permission_auto_allow_enabled: bool
) -> list[dict[str, Any]]:
    """mngr's hook configs for these options, in the order they fold into a settings file."""
    hook_configs = [build_readiness_hooks_config(is_permission_auto_allow_enabled=is_permission_auto_allow_enabled)]
    if is_credential_sync_enabled:
        hook_configs.append(build_credential_sync_hooks_config())
    if is_permission_auto_allow_enabled:
        hook_configs.append(build_permission_auto_allow_hooks_config())
    return hook_configs


@pure
def hook_already_exists(existing_hooks: list[dict[str, Any]], new_hook: dict[str, Any]) -> bool:
    """Check if a hook with the same command already exists in the list.

    Compares the inner hooks' commands to detect duplicates.
    """
    new_commands = {h.get("command") for h in new_hook.get("hooks", [])}
    for existing in existing_hooks:
        existing_commands = {h.get("command") for h in existing.get("hooks", [])}
        if new_commands == existing_commands:
            return True
    return False


def merge_hooks_config(existing_settings: dict[str, Any], hooks_config: dict[str, Any]) -> dict[str, Any]:
    """Merge new hooks into existing settings, skipping duplicates.

    Returns a new settings dict with any not-yet-present hooks appended -- equal by value
    to ``existing_settings`` when every hook already existed. Does not mutate the input; a
    caller that must avoid a redundant write compares the result against its input.
    """
    merged = copy.deepcopy(existing_settings)
    if "hooks" not in merged:
        merged["hooks"] = {}

    for event_name, event_hooks in hooks_config["hooks"].items():
        if event_name not in merged["hooks"]:
            merged["hooks"][event_name] = []

        for new_hook in event_hooks:
            if not hook_already_exists(merged["hooks"][event_name], new_hook):
                merged["hooks"][event_name].append(new_hook)

    return merged


def fold_hook_configs(base: dict[str, Any], hook_configs: list[dict[str, Any]]) -> dict[str, Any]:
    """Fold a sequence of hook configs onto a base settings dict via ``merge_hooks_config``.

    Each config is merged in order, skipping duplicate hooks. Returns the resulting
    settings dict (equal by value to ``base`` if every hook already existed).
    """
    return functools.reduce(merge_hooks_config, hook_configs, base)


# Substrings that together mark the command of the permission auto-allow hook.
_PERMISSION_AUTO_ALLOW_COMMAND_MARKERS: Final[tuple[str, ...]] = (
    '"hookEventName":"PermissionRequest"',
    '"behavior":"allow"',
)

# Substring that marks the command of the credential-sync hook.
_CREDENTIAL_SYNC_COMMAND_MARKER: Final[str] = "commands/sync_keychain_credentials.py"

# Start of a hook command that runs a plugin's python module behind SESSION_GUARD; mngr_claude writes no such hook.
_PLUGIN_MODULE_HOOK_COMMAND_PREFIX: Final[str] = SESSION_GUARD + "exec uv run python -m "


@pure
def _get_hook_entry_command(hook_entry: Any) -> str | None:
    command = hook_entry.get("command") if isinstance(hook_entry, dict) else None
    return command if isinstance(command, str) else None


@pure
def _is_permission_auto_allow_hook_entry(hook_entry: Any, hook_group: Mapping[str, Any]) -> bool:
    command = _get_hook_entry_command(hook_entry)
    return (
        command is not None
        and hook_group.get("matcher") == _PERMISSION_AUTO_ALLOW_MATCHER
        and all(marker in command for marker in _PERMISSION_AUTO_ALLOW_COMMAND_MARKERS)
    )


@pure
def _is_credential_sync_hook_entry(hook_entry: Any) -> bool:
    command = _get_hook_entry_command(hook_entry)
    return command is not None and _CREDENTIAL_SYNC_COMMAND_MARKER in command


@pure
def is_mngr_hook_entry(hook_entry: Any, hook_group: Mapping[str, Any]) -> bool:
    """Whether mngr_claude of any version wrote this entry of ``hook_group``: a readiness, auto-allow or credential-sync hook."""
    command = _get_hook_entry_command(hook_entry)
    if command is None:
        return False
    if command.startswith(SESSION_GUARD):
        return not command.startswith(_PLUGIN_MODULE_HOOK_COMMAND_PREFIX)
    return _is_permission_auto_allow_hook_entry(hook_entry, hook_group) or _is_credential_sync_hook_entry(hook_entry)


@pure
def _iter_hook_entries_with_group(
    hooks: Mapping[str, Sequence[Mapping[str, Any]]],
) -> Iterator[tuple[Any, Mapping[str, Any]]]:
    for hook_groups in hooks.values():
        for hook_group in hook_groups:
            for hook_entry in hook_group.get("hooks", []):
                yield hook_entry, hook_group


@pure
def has_permission_auto_allow_hook(hooks: Mapping[str, Sequence[Mapping[str, Any]]]) -> bool:
    return any(
        _is_permission_auto_allow_hook_entry(hook_entry, hook_group)
        for hook_entry, hook_group in _iter_hook_entries_with_group(hooks)
    )


@pure
def has_credential_sync_hook(hooks: Mapping[str, Sequence[Mapping[str, Any]]]) -> bool:
    return any(_is_credential_sync_hook_entry(hook_entry) for hook_entry, _ in _iter_hook_entries_with_group(hooks))


@pure
def has_mngr_hook_entry(hooks: Mapping[str, Sequence[Mapping[str, Any]]]) -> bool:
    return any(
        is_mngr_hook_entry(hook_entry, hook_group) for hook_entry, hook_group in _iter_hook_entries_with_group(hooks)
    )


@pure
def rebuild_hooks_keeping_agent_options(live_hooks: Mapping[str, Sequence[Mapping[str, Any]]]) -> dict[str, Any]:
    """This mngr's hooks for an agent whose settings hold ``live_hooks``, keeping every entry mngr did not write.

    The auto-allow and credential-sync hooks are built only when ``live_hooks`` has them.
    """
    mngr_hooks = fold_hook_configs(
        {},
        build_mngr_hook_configs_for_options(
            is_credential_sync_enabled=has_credential_sync_hook(live_hooks),
            is_permission_auto_allow_enabled=has_permission_auto_allow_hook(live_hooks),
        ),
    )["hooks"]
    return rebuild_hook_groups_keeping_other_entries(live_hooks, mngr_hooks, is_mngr_hook_entry)
